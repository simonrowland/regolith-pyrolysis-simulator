from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

import pytest

from simulator.accounting import resolve_species_formula
from simulator.chemistry.kernel import ProviderUnavailableError
from simulator.condensation import _chapman_enskog_d_ab_m2_s
from simulator.core import FE_REDOX_OXYGEN_SOURCE_OVERHEAD
from simulator.optimize import sso_r_owner_surface
from simulator.physical_constants import GAS_CONSTANT
from simulator.reduced_real_determinism import (
    GateCurveProviderOutcome,
    _gate_curve_provider_role,
)
from scripts import sso_r_validation_map as validation_map


# stateful validation-map smoke fixture errors under xdist coscheduling.
pytestmark = [pytest.mark.serial, pytest.mark.xdist_group("serial")]

# Canonical configured view from the corrected studio pytest capture.
CONFIGURED_GOLDEN_PATH = Path(
    "tests/goldens/sso_r_validation_map_lunar_mare_low_ti.json"
)
CONFIGLESS_GOLDEN_PATH = Path(
    "tests/goldens/sso_r_validation_map_lunar_mare_low_ti_configless.json"
)
# Pool/escape anchors confirmed inside pytest on Mac-Studio-256-2 at green pins;
# the c3 route-dependent receipt is derived below.
CONFIGURED_OWNER_PN2_ANCHORS = {
    "native_fe_pool_mol": 1572.6800886957762,
    "native_fe_tap_mol": 1570.5846976173568,
    "native_fe_vapor_mol": 2.095391078419451,
    "native_fe_vapor_escape_fraction_of_pool": 0.0013323695603962018,
    # c3: the exposed native-Fe parcel arrives first; the subsequent alkali-rich
    # SiO parcel is refused, leaving a Fe-only receipt (100 wt%, no SiO2).
    "stage_3_Fe_wt_pct": 100.0,
}
# docs-private/research/2026-11-29-b1338/flux-drop-justification.md (owner)
# and 2026-12-20-b1405/ruling.md amendment 1. At 1650 C coproduct O2
# suppresses SiO via Peq ~ pO2**(-1/2), and finite sweep limits escape.
# On Studio 1, 184ebbc677 -> 8281a0aab7 corrected carrier oxygen references
# and sink selection. Surface pO2 fell 5.604227 -> 5.580792 Pa, raising
# Peq from 0.01801562 to 0.01805341 Pa. With zero sink, q=K*C*Peq/(K+C)
# rose from 1.4870943e-7 to 1.4902337e-7 mol/s. After inventory depletion,
# q*0.044084*3600 rose from 2.3600542165904898e-5 kg/h to the value below.
OWNER_SIO_FLUX_KG_HR_REGEN = 2.365036601325711e-05
# Configless fallback, not canonical. Used when the consumed curve did not
# come from the gate liquid-fraction path.
CONFIGLESS_FALLBACK_NOT_CANONICAL = {
    "native_fe_pool_mol": 786.3400448197306,
    "stage_3_Fe_wt_pct": 100.0,
}

_SMOKE_FREEZE_GATE_CURVE_RECORDS = []
_SMOKE_SURFACE_CLOSURES = {}


def _curve_record_uses_gate_liquid_fraction_source(record):
    if not isinstance(record, Mapping):
        return False
    curve = record.get("curve")
    return (
        isinstance(curve, Mapping)
        and _gate_curve_provider_role(curve) is not None
    )


@pytest.fixture(scope="module", autouse=True)
def _allow_prototype_crmn_alpha_fallback():
    original_load_data = validation_map._load_data

    def load_data_with_alpha_fallback():
        setpoints, feedstocks, vapor_pressures = original_load_data()
        # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
        setpoints.setdefault("chemistry_kernel", {})["allow_unmeasured_alpha_fallback"] = True
        return setpoints, feedstocks, vapor_pressures

    validation_map._load_data = load_data_with_alpha_fallback
    try:
        yield
    finally:
        validation_map._load_data = original_load_data


@pytest.fixture(scope="module")
def smoke_payload():
    records = []
    closures = {}
    simulator_type = validation_map.PyrolysisSimulator
    original_gate_record = simulator_type._melt_redox_liquidus_gate_record
    original_surface_solve = simulator_type._calculate_surface_closed_evaporation
    original_run_row = validation_map.run_row
    active_grid_row = {"dose_fraction": None}

    def capture_gate_record(self, *args, **kwargs):
        record = original_gate_record(self, *args, **kwargs)
        records.append(record)
        return record

    def capture_surface_solve(self, *args, **kwargs):
        flux = original_surface_solve(self, *args, **kwargs)
        cover = self.overhead_model.surface_cover_partials_Pa(self.melt)
        if (
            math.isclose(
                float(self.melt.temperature_C),
                sso_r_owner_surface.OWNER_RECIPE_T_C,
            )
            and math.isclose(
                float(cover.get("N2", 0.0)) / 100.0,
                sso_r_owner_surface.OWNER_RECIPE_PN2_MBAR,
            )
        ):
            diagnostic = dict(
                getattr(self, "_surface_backpressure_diagnostic", {}) or {}
            )
            closures.setdefault(float(self.melt.pO2_mbar), []).append({
                "sim": self,
                "source": (
                    "grid"
                    if active_grid_row["dose_fraction"] is not None
                    else "live"
                ),
                "dose_fraction": active_grid_row["dose_fraction"],
                "balance_flux_kg_hr": dict(
                    diagnostic.get("balance_flux_kg_hr") or {}
                ),
                "diagnostic": diagnostic,
                "cover_partials_Pa": cover,
            })
        return flux

    def capture_run_row(*args, **kwargs):
        dose_fraction = args[2] if len(args) > 2 else kwargs["dose_fraction"]
        active_grid_row["dose_fraction"] = float(dose_fraction)
        try:
            return original_run_row(*args, **kwargs)
        finally:
            active_grid_row["dose_fraction"] = None

    simulator_type._melt_redox_liquidus_gate_record = capture_gate_record
    simulator_type._calculate_surface_closed_evaporation = capture_surface_solve
    validation_map.run_row = capture_run_row
    try:
        return validation_map.run_validation_map(smoke=True)
    finally:
        simulator_type._melt_redox_liquidus_gate_record = original_gate_record
        simulator_type._calculate_surface_closed_evaporation = original_surface_solve
        validation_map.run_row = original_run_row
        _SMOKE_FREEZE_GATE_CURVE_RECORDS[:] = records
        _SMOKE_SURFACE_CLOSURES.clear()
        _SMOKE_SURFACE_CLOSURES.update(closures)


def _surface_capture(pO2_mbar, *, source="grid"):
    candidates = [
        capture
        for capture in _SMOKE_SURFACE_CLOSURES[float(pO2_mbar)]
        if capture["source"] == source
        and (
            source == "live"
            or capture["dose_fraction"]
            == sso_r_owner_surface.OWNER_RECIPE_DOSE_FRACTION
        )
    ]
    assert len(candidates) == 1
    return candidates[0]


def _surface_dilution_closure(captured):
    sim = captured["sim"]
    balance_flux = captured["balance_flux_kg_hr"]
    diagnostic = captured["diagnostic"]
    cover = captured["cover_partials_Pa"]
    carrier = str(diagnostic["carrier_gas"])
    carrier_flow_mol_s = float(diagnostic["carrier_molar_flow_mol_s"])
    sweep_mol_hr = carrier_flow_mol_s * 3600.0
    # Convert commanded cover composition into the paired inlet flow:
    # nO2,in = n_sweep * pO2,in/pN2,in. Pressure units cancel, leaving mol/h.
    inlet_o2_mol_hr = (
        sweep_mol_hr
        * float(cover.get("O2", 0.0))
        / float(cover[carrier])
    )
    o2_formula = resolve_species_formula("O2", sim.species_formula_registry)
    fe_formula = resolve_species_formula("Fe", sim.species_formula_registry)
    native_partition = dict(
        getattr(sim, "_last_native_fe_partition_diagnostic", {}) or {}
    )
    native_fe_mol_hr = 0.0
    native_transition_o2_mol_hr = 0.0
    if native_partition.get("native_fe_source_account") == "process.metal_phase":
        transition = next(
            candidate
            for candidate in reversed(sim.atom_ledger.transitions)
            if candidate.reason == "native_fe_metal_partition"
        )
        native_fe_mol_hr = sim._transition_species_mol(
            transition,
            side="credits",
            account="process.overhead_gas",
            species="Fe",
        )
        native_transition_o2_mol_hr = sim._transition_species_mol(
            transition,
            side="credits",
            account="process.overhead_gas",
            species="O2",
        )

    vapor_mol_hr = 0.0
    dynamic_stoichiometric_o2_mol_hr = 0.0
    # For each vapor, kg/hour divided by kg/mol gives mol/hour; the owning
    # stoichiometry gives kg O2/kg product, then division by O2 kg/mol gives
    # coproduct mol/hour. Subtract committed Fe0 first because that transition
    # carries no oxide oxygen.
    for species, raw_kg_hr in balance_flux.items():
        rate_kg_hr = float(raw_kg_hr or 0.0)
        if rate_kg_hr <= 0.0 or species == "O2":
            continue
        if species == "Fe" and native_fe_mol_hr > 0.0:
            native_fe_kg_hr = (
                native_fe_mol_hr * fe_formula.molar_mass_kg_per_mol()
            )
            assert rate_kg_hr >= native_fe_kg_hr - 1.0e-15
            vapor_mol_hr += native_fe_mol_hr
            rate_kg_hr = max(0.0, rate_kg_hr - native_fe_kg_hr)
        if rate_kg_hr <= 0.0:
            continue
        formula = resolve_species_formula(species, sim.species_formula_registry)
        vapor_mol_hr += rate_kg_hr / formula.molar_mass_kg_per_mol()
        vapor_data = dict(
            (sim.vapor_pressures.get("metals", {}) or {}).get(species)
            or (sim.vapor_pressures.get("oxide_vapors", {}) or {}).get(species)
            or {}
        )
        stoich = sim._evaporation_stoich(species, vapor_data)
        if stoich.get("oxygen_destination") != "reservoir.fo2_buffer":
            dynamic_stoichiometric_o2_mol_hr += (
                rate_kg_hr
                * float(stoich["O2_per_product_kg"])
                / o2_formula.molar_mass_kg_per_mol()
            )

    expected_source_o2_mol_hr = (
        dynamic_stoichiometric_o2_mol_hr
        + native_transition_o2_mol_hr
    )
    reported_o2_mol_hr = (
        float(balance_flux.get("O2", 0.0) or 0.0)
        / o2_formula.molar_mass_kg_per_mol()
    )
    assert reported_o2_mol_hr == pytest.approx(
        expected_source_o2_mol_hr, rel=1.0e-9, abs=1.0e-15
    )
    # p = P (n_in + q - U)/(n_sweep + n_vapour + n_in + q - U) + (q - U) R T L/(Sh D A)
    uptake_mol_hr = sim._last_fe_redox_respeciation_diagnostic["melt_o2_uptake_mol"]
    net_o2_mol_hr = reported_o2_mol_hr - uptake_mol_hr
    outlet_o2_mol_hr = max(0.0, inlet_o2_mol_hr + net_o2_mol_hr)
    total_mol_hr = sweep_mol_hr + vapor_mol_hr + outlet_o2_mol_hr
    # One-hour fluxes all share mol/hour units. The mole fraction multiplies
    # total cover pressure in bar to recover the reported surface pO2.
    total_pressure_bar = sum(float(value) for value in cover.values()) / 1.0e5
    bulk_pO2_bar = (
        outlet_o2_mol_hr
        / total_mol_hr
        * total_pressure_bar
    )
    # The melt sees the bulk plus the drop of its own O2 across the gas film.
    # Molar flux J = Sh D (p_s - p_b)/(R T L) [mol/(m2 s)], so the drop is
    # (q - U) R T L/(Sh D A) [Pa]. Sweep inlet O2 never crosses the film.
    temperature_K = float(sim.melt.temperature_C) + 273.15
    diffusivity_m2_s = _chapman_enskog_d_ab_m2_s(
        "O2", temperature_K, total_pressure_bar * 1.0e5, carrier=carrier
    )
    film_Pa = (
        net_o2_mol_hr / 3600.0
        * GAS_CONSTANT * temperature_K * 0.12
        / (3.66 * diffusivity_m2_s * sim.melt.melt_surface_area_m2)
    )
    predicted_pO2_bar = bulk_pO2_bar + film_Pa / 1.0e5
    return {
        "predicted_pO2_bar": predicted_pO2_bar,
        # p = bulk + film. With net uptake the film term is negative: at
        # 1 mbar inlet the two nearly cancel, so rounding in the terms, not
        # in p, sets the error. One part in 1e10 of the larger term.
        "pO2_rounding_bar": 1.0e-10 * max(bulk_pO2_bar, abs(film_Pa) / 1.0e5),
        "bulk_pO2_bar": bulk_pO2_bar,
        "inlet_o2_mol_hr": inlet_o2_mol_hr,
        "coproduct_o2_mol_hr": reported_o2_mol_hr,
        "native_fe_mol_hr": native_fe_mol_hr,
        "native_transition_o2_mol_hr": native_transition_o2_mol_hr,
    }


def test_freeze_gate_liquidus_path_selector_uses_consumed_curve_source():
    configured_record = {
        "provider_outcome": GateCurveProviderOutcome.STABLE_REFUSAL,
        "curve": {
            "source": (
                "gate_liquid_fraction:fallback:magemin-shadow:"
                "composition_projected"
            ),
            "composition_projected_notice": {
                "kind": "composition_projected",
            },
        },
    }
    # _build_sim uses backend=None; a configless run with no usable gate bounds
    # reaches the Kress calibration floor.
    configless_record = {
        "provider_outcome": GateCurveProviderOutcome.NO_PROVIDER,
        "curve": {"source": "kress91_liquid_calibration_floor"},
    }

    assert _curve_record_uses_gate_liquid_fraction_source(
        configured_record
    ) is True
    assert _curve_record_uses_gate_liquid_fraction_source(
        configless_record
    ) is False


@pytest.fixture(scope="module")
def configured_freeze_gate_liquidus_path_consumed(smoke_payload):
    # Observe the resolved curve records consumed by the redox path; they also
    # cover curves returned through either cache.
    return any(
        _curve_record_uses_gate_liquid_fraction_source(record)
        for record in _SMOKE_FREEZE_GATE_CURVE_RECORDS
    )


def test_full_grid_count_is_1512_rows():
    assert len(validation_map.full_grid()) == 1512
    assert validation_map.expected_grid_count(smoke=False) == 1512
    assert validation_map.expected_grid_count(smoke=True) == 36


def test_owner_recipe_surface_constants_are_shared():
    assert validation_map.OWNER_RECIPE_PO2_MBAR == pytest.approx(
        sso_r_owner_surface.OWNER_RECIPE_PO2_MBAR
    )
    assert validation_map.OWNER_RECIPE_PN2_MBAR == pytest.approx(
        sso_r_owner_surface.OWNER_RECIPE_PN2_MBAR
    )
    assert validation_map.OWNER_RECIPE_TOTAL_PRESSURE_MBAR == pytest.approx(
        sso_r_owner_surface.OWNER_RECIPE_TOTAL_PRESSURE_MBAR
    )
    assert validation_map.OWNER_RECIPE_DOSE_FRACTION == (
        sso_r_owner_surface.OWNER_RECIPE_DOSE_FRACTION
    )


def test_owner_certification_row_selects_exact_literal_recipe_vector():
    owner_row = {
        "temperature_C": 1650.0,
        "requested_pO2_mbar": 1.0e-6,
        "requested_pN2_mbar": 10.0,
        "dose_fraction_of_full_FeO_equiv": 1.0,
    }
    different_pO2_row = {**owner_row, "requested_pO2_mbar": 1.0e-4}
    half_dose_row = {**owner_row, "dose_fraction_of_full_FeO_equiv": 0.5}
    float_noise_row = {**owner_row, "requested_pN2_mbar": 10.0 + 1e-12}

    assert sso_r_owner_surface.owner_certification_row(
        [different_pO2_row, half_dose_row, float_noise_row, owner_row]
    ) is owner_row
    assert sso_r_owner_surface.owner_certification_row([different_pO2_row]) is None
    assert sso_r_owner_surface.owner_certification_row([half_dose_row]) is None
    assert sso_r_owner_surface.owner_certification_row([float_noise_row]) is None


def _assertion(payload, name):
    return {a["name"]: a for a in payload["assertions"]}[name]


def _calibrated_inputs():
    setpoints, feedstocks, vapor_pressures = validation_map._load_data()
    calibration = validation_map.calibrate_dose(
        setpoints,
        feedstocks,
        vapor_pressures,
    )
    return setpoints, feedstocks, vapor_pressures, calibration


def _owner_recipe_row(payload):
    return sso_r_owner_surface.owner_certification_row(payload["rows"])


def test_manual_fO2_anchors_match_native_fe_design_window():
    anchors = {
        anchor["fO2_log"]: anchor
        for anchor in validation_map.manual_fO2_anchors()
    }

    assert anchors[-9.0]["reference_source"].startswith("docs-private/research/")
    assert anchors[-9.5]["reference_source"].startswith("docs-private/research/")
    assert anchors[-9.0]["native_fe_frac"] == pytest.approx(
        anchors[-9.0]["reference_native_fe_frac"],
        rel=0.0,
        abs=anchors[-9.0]["reference_abs_tolerance"],
    )
    assert anchors[-9.5]["native_fe_frac"] == pytest.approx(
        anchors[-9.5]["reference_native_fe_frac"],
        rel=0.0,
        abs=anchors[-9.5]["reference_abs_tolerance"],
    )
    assert anchors[-9.0]["diagnostic_only"] is True
    assert anchors[-9.5]["diagnostic_only"] is True


def test_grid_count_assertion_uses_requested_grid_size(smoke_payload):
    assert _assertion(smoke_payload, "grid_count")["passed"] is True
    assert _assertion(smoke_payload, "grid_count")["detail"] == (
        "rows=36 expected=36 scope=36-smoke"
    )

    truncated = smoke_payload["rows"][:-1]
    smoke_assertions = validation_map.evaluate_assertions(
        truncated,
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
    )
    full_assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=False),
        grid_scope_label=validation_map.GRID_SCOPE_FULL,
    )

    assert {a["name"]: a for a in smoke_assertions}["grid_count"]["passed"] is False
    full_grid_count = {a["name"]: a for a in full_assertions}["grid_count"]
    assert full_grid_count["passed"] is False
    assert full_grid_count["detail"] == "rows=36 expected=1512 scope=1512-full"


def test_corrected_monotonic_metrics_report_native_response(smoke_payload):
    pO2 = _assertion(smoke_payload, "pO2_SiO_suppression_monotonicity")
    dose = _assertion(smoke_payload, "dose_reduction_monotonicity")

    assert pO2["passed"] is True
    assert "sio_nonincreasing_failures=0" in pO2["detail"]
    assert "native_response_nonmonotone_reported=" in pO2["detail"]
    assert dose["passed"] is True
    assert "feo_reduced_failures=0" in dose["detail"]
    assert "native_response_nonmonotone_reported=" in dose["detail"]


def test_monotonicity_assertions_are_not_vacuous(smoke_payload):
    # The smoke grid exercises the pO2 and dose axes but has a single pN2
    # point: the pN2 assertion must say so instead of passing silently.
    pO2 = _assertion(smoke_payload, "pO2_SiO_suppression_monotonicity")
    dose = _assertion(smoke_payload, "dose_reduction_monotonicity")
    pn2 = _assertion(smoke_payload, "pN2_escape_monotonicity")

    assert "qualifying_slices=9" in pO2["detail"]
    assert "qualifying_slices=12" in dose["detail"]
    assert pn2["passed"] is True
    assert "qualifying_slices=0" in pn2["detail"]
    assert "not_exercised_on_smoke_grid" in pn2["detail"]

    # Under the full-grid scope label, zero qualifying slices is a harness
    # defect and must FAIL loud, not pass vacuously.
    full_assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=False),
        grid_scope_label=validation_map.GRID_SCOPE_FULL,
    )
    full_pn2 = {a["name"]: a for a in full_assertions}["pN2_escape_monotonicity"]
    assert full_pn2["passed"] is False
    assert "qualifying_slices=0" in full_pn2["detail"]


def test_smoke_rows_have_owner_readable_schema_and_source_label_reader(
    smoke_payload,
):
    assert smoke_payload["grid"]["row_count"] == 36
    assert smoke_payload["grid"]["expected_row_count"] == 36
    assert smoke_payload["grid_scope"] == validation_map.GRID_SCOPE_SMOKE
    row = smoke_payload["rows"][0]

    required = {
        "grid_scope",
        "sample_time_h",
        "temperature_C",
        "requested_pO2_mbar",
        "requested_pN2_mbar",
        "total_pressure_mbar",
        "gas_regime",
        "transport_property_basis",
        "map_scope_note",
        "dose_species",
        "dose_kg",
        "post_exchange_fO2_log_diagnostic",
        "post_exchange_delta_IW_diagnostic",
        "fO2_diagnostic_status",
        "redox_source_terms_mol_o2_equiv_by_label",
        "redox_source_reader",
        "native_fe_event_type",
        "native_fe_pool_mol",
        "native_fe_tap_mol",
        "native_fe_vapor_mol",
        "native_fe_vapor_escape_fraction_denominator",
        "retained_FeO_mol",
        "retained_Fe2O3_mol",
        "retained_native_Fe_mol",
        "redox_source_delta_ln_fO2",
        "redox_source_skip_reason",
        "Fe_vapor_kg_hr",
        "SiO_flux_kg_hr",
        "SiO_vapor_pressure_Pa",
        "SiO_P_reference_Antoine_Pa",
        "SiO_activity_factor",
        "SiO_provider_pO2_bar",
        "SiO_alpha_s",
        "SiO_alpha_effective",
        "SiO_r_interface",
        "SiO_r_gas",
        "SiO_r_melt",
        "melt_surface_area_m2",
        "freeze_gate_liquid_fraction_factor",
        "SiO_provider_flux_pre_depletion_kg_hr",
        "SiO_flux_pre_analytic_depletion_kg_hr",
        "SiO_flux_post_analytic_depletion_kg_hr",
        "redox_source_applied_terms_mol_o2_equiv_by_label",
        "redox_source_skipped_terms_mol_o2_equiv_by_label",
        "redox_source_skipped_reasons_by_label",
        "redox_source_refusal_context",
        "stage_3_Fe_wt_pct",
        "stage_3_SiO2_capture_kg",
        "oxygen_reservoir_exchange_direction",
        "oxygen_reservoir_exchange_o2_mol",
        "mass_balance_error_pct",
    }
    assert required <= set(row)
    assert row["oxygen_reservoir_exchange_o2_mol"] is None
    assert row["oxygen_reservoir_exchange_direction"] == "absent:outflow_single_settlement"
    assert row["first_respeciation_status"] == "absent"
    assert row["first_respeciation_reason"] == "outflow_single_settlement"
    assert "fO2_log" not in row
    assert row["fO2_diagnostic_status"].startswith("diagnostic_only")
    assert row["native_fe_vapor_escape_fraction_denominator"] == (
        "native_fe_pool_mol"
    )
    assert row["redox_source_reader"] == (
        "runner.build_per_hour_summary.redox_source_breakdown"
    )

    labeled = [
        r for r in smoke_payload["rows"]
        if r["redox_source_terms_mol_o2_equiv_by_label"]
    ]
    assert labeled
    for labeled_row in labeled:
        assert labeled_row["redox_source_reader"]


def test_sio_vapor_pressure_responds_to_requested_po2(smoke_payload):
    rows = [
        row for row in smoke_payload["rows"]
        if row["temperature_C"] == pytest.approx(sso_r_owner_surface.OWNER_RECIPE_T_C)
        and row["requested_pN2_mbar"] == pytest.approx(
            sso_r_owner_surface.OWNER_RECIPE_PN2_MBAR
        )
        and row["dose_fraction_of_full_FeO_equiv"] == pytest.approx(
            sso_r_owner_surface.OWNER_RECIPE_DOSE_FRACTION
        )
    ]
    by_pO2 = {float(row["requested_pO2_mbar"]): row for row in rows}
    low = by_pO2[1.0]
    high = by_pO2[10.0]

    for row in (low, high):
        closure = _surface_dilution_closure(
            _surface_capture(float(row["requested_pO2_mbar"]))
        )
        assert row["SiO_provider_pO2_bar"] == pytest.approx(
            closure["predicted_pO2_bar"], rel=0.0, abs=closure["pO2_rounding_bar"]
        )
        assert closure["inlet_o2_mol_hr"] > closure["coproduct_o2_mol_hr"]

    assert high["SiO_provider_pO2_bar"] > low["SiO_provider_pO2_bar"]
    assert low["SiO_P_reference_Antoine_Pa"] == pytest.approx(
        high["SiO_P_reference_Antoine_Pa"]
    )
    assert low["SiO_activity_factor"] == pytest.approx(
        high["SiO_activity_factor"]
    )
    # SiO2(l) <-> SiO(g) + 1/2 O2 gives P_SiO proportional to
    # pO2_surface**-1/2 at fixed temperature and activity. Both rows are
    # commanded-inlet dominated, and the comparison uses the same-hour
    # surface pO2 each provider call actually used.
    assert low["SiO_vapor_pressure_Pa"] / high["SiO_vapor_pressure_Pa"] == (
        pytest.approx(
            math.sqrt(
                high["SiO_provider_pO2_bar"]
                / low["SiO_provider_pO2_bar"]
            ),
            rel=1.0e-6,
        )
    )
    assert low["SiO_flux_kg_hr"] > high["SiO_flux_kg_hr"]


def test_native_fe0_vapor_adds_no_oxygen_when_other_sources_are_off(smoke_payload):
    captured = _surface_capture(
        sso_r_owner_surface.OWNER_RECIPE_PO2_MBAR,
        source="live",
    )
    sim = captured["sim"]
    diagnostic = captured["diagnostic"]
    partition = dict(
        getattr(sim, "_last_native_fe_partition_diagnostic", {}) or {}
    )
    assert partition["native_fe_source_account"] == "process.metal_phase"
    transition = next(
        candidate
        for candidate in reversed(sim.atom_ledger.transitions)
        if candidate.reason == "native_fe_metal_partition"
    )
    native_fe_mol_hr = sim._transition_species_mol(
        transition,
        side="credits",
        account="process.overhead_gas",
        species="Fe",
    )
    native_o2_mol_hr = sim._transition_species_mol(
        transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    )
    assert native_fe_mol_hr > 0.0
    assert native_o2_mol_hr == 0.0

    cover = captured["cover_partials_Pa"]
    carrier_gas = str(diagnostic["carrier_gas"])
    carrier_flow_mol_s = float(diagnostic["carrier_molar_flow_mol_s"])
    inlet_o2_mol_s = sim.overhead_model._surface_inlet_oxygen_flow_mol_s(
        cover,
        carrier_flow_mol_s,
        carrier_gas,
    )
    isolated = sim.overhead_model._solve_carrier_nested_surface_balance(
        records=(),
        cover_Pa=sum(float(value) for value in cover.values()),
        area_m2=1.0,
        reference_film_pressure_Pa=1.0,
        oxygen_species="O2",
        carrier_flow=carrier_flow_mol_s,
        carrier_gas=carrier_gas,
        iteration_count=[0],
        carrier_inlet_o2_flow_mol_s=inlet_o2_mol_s,
        fixed_vapour_flow_mol_s={"Fe": native_fe_mol_hr / 3600.0},
        fixed_o2_flow_mol_s=native_o2_mol_hr / 3600.0,
    )
    # Premise: cover maps species names to their partial pressures in Pa;
    # only its values sum to P_total. With SiO, alkali, and oxide vapours
    # omitted, yO2=nO2,in/(n_sweep+nO2,in+n_Fe0). Units are mol/s in the
    # dimensionless ratio, then Pa after multiplying P_total. Limit: native
    # Fe0 is denominator flow only; Fe(l)->Fe(g) releases no O2.
    expected_o2_Pa = (
        sum(float(value) for value in cover.values())
        * inlet_o2_mol_s
        / (
            carrier_flow_mol_s
            + inlet_o2_mol_s
            + native_fe_mol_hr / 3600.0
        )
    )
    assert isolated["oxygen_partial_Pa"] == pytest.approx(
        expected_o2_Pa, rel=1.0e-12, abs=0.0
    )
    assert isolated["flows_mol_s"]["O2"] == pytest.approx(
        inlet_o2_mol_s, rel=0.0, abs=0.0
    )
    live_probe = smoke_payload["live_owner_probe"]
    closure = _surface_dilution_closure(captured)
    assert live_probe["SiO_provider_pO2_bar"] == pytest.approx(
            closure["predicted_pO2_bar"], rel=0.0, abs=closure["pO2_rounding_bar"]
        )


def test_exact_full_dose_oxidizing_pn2_row_has_redox_neutral_feo_cleanup():
    setpoints, feedstocks, vapor_pressures, calibration = _calibrated_inputs()

    row = validation_map.run_row(
        1600.0,
        validation_map.GasPoint(0.1, 5.0, "n2_carrier"),
        1.0,
        calibration,
        setpoints,
        feedstocks,
        vapor_pressures,
        grid_scope_label=validation_map.GRID_SCOPE_FULL,
    )

    terms = row["redox_source_terms_mol_o2_equiv_by_label"]
    skipped = row["redox_source_skipped_terms_mol_o2_equiv_by_label"]
    assert math.isfinite(row["post_exchange_fO2_log_diagnostic"])
    assert math.isfinite(row["redox_source_delta_ln_fO2"])
    assert "redox_source:evaporative_metal_loss" not in terms
    # b-1405 ruling, amendment 4. For 2 Na + FeO -> Na2O + Fe,
    # the Na dose contributes -2/4 and Fe export +1/2 mol O2 equivalent
    # per mol FeO. Zero net demand leaves no term to skip at zero capacity.
    label = "redox_source:c3_na_shuttle_reduction"
    assert row["dose_feo_reduced_mol"] > 0.0
    assert label not in terms
    assert label not in skipped
    assert label not in row["redox_source_skipped_reasons_by_label"]
    assert row["redox_source_refusal_context"] == {}


def test_axis_covering_validation_rows_never_emit_nonfinite_fo2():
    setpoints, feedstocks, vapor_pressures, calibration = _calibrated_inputs()
    freeze_gate_curve_cache = {}
    exact_gas = validation_map.GasPoint(0.1, 5.0, "n2_carrier")
    cases = {
        (temperature_C, exact_gas, 1.0)
        for temperature_C in validation_map.MAP_TEMPERATURES_C
    }
    cases.update(
        (1600.0, gas, 1.0)
        for gas in validation_map.gas_grid()
    )
    cases.update(
        (1600.0, exact_gas, dose_fraction)
        for dose_fraction in validation_map.DOSE_FRACTIONS
    )

    for temperature_C, gas, dose_fraction in sorted(
        cases,
        key=lambda item: (
            item[0],
            item[1].pO2_mbar,
            item[1].pN2_mbar,
            item[2],
        ),
    ):
        row = validation_map.run_row(
            temperature_C,
            gas,
            dose_fraction,
            calibration,
            setpoints,
            feedstocks,
            vapor_pressures,
            grid_scope_label=validation_map.GRID_SCOPE_FULL,
            freeze_gate_curve_cache=freeze_gate_curve_cache,
        )
        assert math.isfinite(row["post_exchange_fO2_log_diagnostic"])
        assert math.isfinite(row["redox_source_delta_ln_fO2"])


def test_run_row_does_not_classify_evaporation_as_internal_o(
    monkeypatch,
):
    setpoints, feedstocks, vapor_pressures = validation_map._load_data()
    calibration = validation_map.calibrate_dose(
        setpoints,
        feedstocks,
        vapor_pressures,
    )
    calls: list[str] = []
    available_internal_o2_mol: list[float] = []
    original = validation_map.PyrolysisSimulator._apply_fe_redox_respeciation

    def wrapped(self, **kwargs):
        calls.append(str(kwargs.get("oxygen_source", "overhead_gas")))
        available_internal_o2_mol.append(self._remaining_fe_redox_internal_o2_capacity_mol())
        return original(self, **kwargs)

    monkeypatch.setattr(
        validation_map.PyrolysisSimulator,
        "_apply_fe_redox_respeciation",
        wrapped,
    )

    row = validation_map.run_row(
        1650.0,
        validation_map.GasPoint(1.0e-6, 10.0, "n2_carrier"),
        0.0,
        calibration,
        setpoints,
        feedstocks,
        vapor_pressures,
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
    )

    terms = row["redox_source_terms_mol_o2_equiv_by_label"]
    assert "redox_source:evaporative_metal_loss" not in terms
    assert available_internal_o2_mol[-1] == pytest.approx(0.0)
    assert calls[-1] == FE_REDOX_OXYGEN_SOURCE_OVERHEAD


def test_run_row_provider_failure_then_recovery_uses_one_pin(monkeypatch):
    setpoints, feedstocks, vapor_pressures, calibration = _calibrated_inputs()
    provider_outcomes = []
    established = []
    established_context = []
    resolved = []
    cleared_hours = []
    simulator_type = validation_map.PyrolysisSimulator
    original_register = simulator_type._register_freeze_gate_liquid_fraction_providers
    original_establish = (
        simulator_type._establish_melt_redox_gate_authority_for_current_hour
    )
    original_resolve = simulator_type._resolved_melt_redox_gate_authority
    original_clear = simulator_type._clear_melt_redox_gate_authority_for_completed_hour

    def register_fail_then_recover_providers(self):
        from simulator.chemistry.kernel.dto import IntentResult

        original_register(self)
        magemin, alphamelts = self._chem_registry.gate_provider_order

        def magemin_failure(request):
            provider_outcomes.append(('magemin-shadow', 'failed'))
            return IntentResult(
                intent=request.intent,
                status='not_converged',
                diagnostic={'backend_status_reason': 'injected provider failure'},
            )

        def alphamelts_recovery(request):
            provider_outcomes.append(('alphamelts-diagnostic', 'produced'))
            return IntentResult(
                intent=request.intent,
                status='ok',
                diagnostic={
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1700.0,
                    'liquid_fraction_path': (
                        (1000.0, 0.0),
                        (1700.0, 1.0),
                    ),
                },
            )

        monkeypatch.setattr(magemin, 'dispatch', magemin_failure)
        monkeypatch.setattr(alphamelts, 'dispatch', alphamelts_recovery)

    def record_establish(self, *args, **kwargs):
        authority = original_establish(self, *args, **kwargs)
        established.append(authority)
        established_context.append((
            int(self.melt.hour),
            getattr(
                self,
                '_melt_redox_gate_authority_tick_verdict_identity',
                None,
            ),
        ))
        return authority

    def record_resolve(self, *args, **kwargs):
        authority = original_resolve(self, *args, **kwargs)
        resolved.append(authority)
        return authority

    def record_clear(self, completed_hour):
        cleared_hours.append(int(completed_hour))
        return original_clear(self, completed_hour)

    monkeypatch.setattr(
        simulator_type,
        '_register_freeze_gate_liquid_fraction_providers',
        register_fail_then_recover_providers,
    )
    monkeypatch.setattr(
        simulator_type,
        '_establish_melt_redox_gate_authority_for_current_hour',
        record_establish,
    )
    monkeypatch.setattr(
        simulator_type,
        '_resolved_melt_redox_gate_authority',
        record_resolve,
    )
    monkeypatch.setattr(
        simulator_type,
        '_clear_melt_redox_gate_authority_for_completed_hour',
        record_clear,
    )

    row = validation_map.run_row(
        1400.0,
        validation_map.GasPoint(0.1, 5.0, 'n2_carrier'),
        0.0,
        calibration,
        setpoints,
        feedstocks,
        vapor_pressures,
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
    )

    expected_step_down = [
        ('magemin-shadow', 'failed'),
        ('alphamelts-diagnostic', 'produced'),
    ]
    assert provider_outcomes == expected_step_down
    assert row['row_passes_base_integrity'] is True
    unique_authorities = []
    for authority in established:
        if not any(authority is known for known in unique_authorities):
            unique_authorities.append(authority)
    assert len(unique_authorities) == 1, established_context
    assert unique_authorities[0]['source'] == (
        'gate_liquid_fraction:fallback:alphamelts-diagnostic'
    )
    assert resolved
    assert all(authority is unique_authorities[0] for authority in resolved)
    assert cleared_hours == [0]


def test_run_row_establishes_one_production_authority_pin(monkeypatch):
    setpoints, feedstocks, vapor_pressures, calibration = _calibrated_inputs()
    curve_calls = 0
    pin_window = False
    established = []
    resolved = []
    cleared_hours = []
    simulator_type = validation_map.PyrolysisSimulator
    original_establish = (
        simulator_type._establish_melt_redox_gate_authority_for_current_hour
    )
    original_resolve = simulator_type._resolved_melt_redox_gate_authority
    original_clear = (
        simulator_type._clear_melt_redox_gate_authority_for_completed_hour
    )

    def fail_then_recover(self):
        from simulator.engine_binding_admission import write_gate_curve_memo_record

        nonlocal curve_calls
        if not pin_window:
            curve = {
                'source': 'test_setup_real_curve',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1700.0,
                'path': ((1000.0, 0.0), (1700.0, 1.0)),
            }
            return write_gate_curve_memo_record(
                self,
                curve,
                provider_outcome="produced",
            )
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError('validation row pin failure')
        curve = {
            'source': 'test_recovered_real_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
            'path': ((1000.0, 0.0), (1700.0, 1.0)),
        }
        return write_gate_curve_memo_record(
            self,
            curve,
            provider_outcome="produced",
        )

    def record_establish(self, *, redox_state=None):
        nonlocal pin_window
        pin_window = True
        authority = original_establish(self, redox_state=redox_state)
        established.append(authority)
        return authority

    def record_resolve(self, *args, **kwargs):
        authority = original_resolve(self, *args, **kwargs)
        if pin_window:
            resolved.append(authority)
        return authority

    def record_clear(self, completed_hour):
        nonlocal pin_window
        cleared_hours.append(int(completed_hour))
        result = original_clear(self, completed_hour)
        pin_window = False
        return result

    monkeypatch.setattr(
        simulator_type,
        '_freeze_gate_curve_record',
        fail_then_recover,
    )
    monkeypatch.setattr(
        simulator_type,
        '_establish_melt_redox_gate_authority_for_current_hour',
        record_establish,
    )
    monkeypatch.setattr(
        simulator_type,
        '_resolved_melt_redox_gate_authority',
        record_resolve,
    )
    monkeypatch.setattr(
        simulator_type,
        '_clear_melt_redox_gate_authority_for_completed_hour',
        record_clear,
    )

    row = validation_map.run_row(
        1650.0,
        validation_map.GasPoint(1.0e-6, 10.0, 'n2_carrier'),
        1.0,
        calibration,
        setpoints,
        feedstocks,
        vapor_pressures,
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
    )

    assert row['row_passes_base_integrity'] is True
    assert curve_calls == 1
    assert len(established) == 1
    assert resolved
    assert all(authority is established[0] for authority in resolved)
    assert cleared_hours == [0]


@pytest.mark.parametrize(
    (
        'provider_failure',
        'row_integrity',
        'expected_curve_calls',
        'expected_domain_verdicts',
    ),
    (
        (
            False,
            True,
            1,
            (
                ('in_band', 'clear', None),
            ),
        ),
        (
            True,
            True,
            1,
            (
                ('in_band', 'clear', None),
            ),
        ),
    ),
    ids=('live-authority', 'typed-provider-fallback'),
)
def test_run_row_domain_identity_cases_establish_provider_pin(
    monkeypatch,
    provider_failure,
    row_integrity,
    expected_curve_calls,
    expected_domain_verdicts,
):
    setpoints, feedstocks, vapor_pressures, calibration = _calibrated_inputs()
    curve_calls = 0
    pin_window = False
    established = []
    resolved = []
    cleared_hours = []
    established_domain_verdicts = []
    simulator_type = validation_map.PyrolysisSimulator
    original_establish = (
        simulator_type._establish_melt_redox_gate_authority_for_current_hour
    )
    original_resolve = simulator_type._resolved_melt_redox_gate_authority
    original_clear = (
        simulator_type._clear_melt_redox_gate_authority_for_completed_hour
    )

    def synthetic_gate_curve(self, *, redox_state=None):
        from simulator.engine_binding_admission import (
            GateCurveEvidence,
            write_gate_curve_memo_record,
        )

        nonlocal curve_calls

        def add_current_domain_diagnostic(curve):
            if getattr(self, '_liquid_fraction_provider', None) != 'magemin':
                return curve
            identity = getattr(
                self,
                '_freeze_gate_current_magemin_domain_identity',
                None,
            )
            assert identity is not None
            if identity.silica_verdict == 'extrapolated':
                assert identity.certified_band is not None
                curve['authority'] = 'extrapolated'
                curve['certified_band'] = {
                    'sio2_wt_pct': list(identity.certified_band),
                }
            return curve

        # This callback stands in for a produced curve and does not start the
        # MAGEMin backend. Give the fixture a stable same-process producer pin
        # so this test isolates authority pinning, not cold-version refusal.
        evidence = GateCurveEvidence("a" * 64, False)

        if not pin_window:
            curve = add_current_domain_diagnostic({
                'source': 'test_setup_real_curve',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1700.0,
                'path': ((1000.0, 0.0), (1700.0, 1.0)),
            })
            return write_gate_curve_memo_record(
                self,
                curve,
                evidence=evidence,
                redox_state=redox_state,
                provider_outcome="produced",
            )
        curve_calls += 1
        if provider_failure:
            raise ProviderUnavailableError('validation row pin failure')
        curve = add_current_domain_diagnostic({
            'source': 'test_live_real_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
            'path': ((1000.0, 0.0), (1700.0, 1.0)),
        })
        return write_gate_curve_memo_record(
            self,
            curve,
            evidence=evidence,
            redox_state=redox_state,
            provider_outcome="produced",
        )

    def record_establish(self, *args, **kwargs):
        nonlocal pin_window
        pin_window = True
        authority = original_establish(self, *args, **kwargs)
        established.append(authority)
        identity = getattr(
            self,
            '_melt_redox_gate_authority_tick_verdict_identity',
            None,
        )
        established_domain_verdicts.append(
            (
                getattr(identity, 'silica_verdict', None),
                getattr(identity, 'projection_threshold_verdict', None),
                getattr(identity, 'certified_band', None),
            )
        )
        return authority

    def record_resolve(self, *args, **kwargs):
        authority = original_resolve(self, *args, **kwargs)
        if pin_window:
            resolved.append(authority)
        return authority

    def record_clear(self, completed_hour):
        nonlocal pin_window
        cleared_hours.append(int(completed_hour))
        result = original_clear(self, completed_hour)
        pin_window = False
        return result

    monkeypatch.setattr(
        simulator_type,
        '_freeze_gate_curve_record',
        synthetic_gate_curve,
    )
    monkeypatch.setattr(
        simulator_type,
        '_establish_melt_redox_gate_authority_for_current_hour',
        record_establish,
    )
    monkeypatch.setattr(
        simulator_type,
        '_resolved_melt_redox_gate_authority',
        record_resolve,
    )
    monkeypatch.setattr(
        simulator_type,
        '_clear_melt_redox_gate_authority_for_completed_hour',
        record_clear,
    )

    row = validation_map.run_row(
        1650.0,
        validation_map.GasPoint(1.0e-6, 10.0, 'n2_carrier'),
        1.0 if provider_failure else 0.0,
        calibration,
        setpoints,
        feedstocks,
        vapor_pressures,
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
    )

    assert row['row_passes_base_integrity'] is row_integrity
    assert curve_calls == expected_curve_calls, established_domain_verdicts
    assert established_domain_verdicts == list(expected_domain_verdicts)
    unique_authorities = []
    for authority in established:
        if not any(authority is known for known in unique_authorities):
            unique_authorities.append(authority)
    assert len(unique_authorities) == len(set(expected_domain_verdicts))
    assert resolved
    assert all(
        any(authority is known for known in unique_authorities)
        for authority in resolved
    )
    assert cleared_hours == [0]
    if provider_failure:
        # Controller ruling R106zf-sso (green hour-pin invariant,
        # 6d727259cb): keep one authority pin and carry the changed domain
        # identity on that pin without re-establishing it.
        assert type(established[0]).__name__ == (
            '_MeltRedoxLiquidusFloorFallback'
        )


def test_owner_pn2_anchor_reports_current_certification_state(
    smoke_payload,
    configured_freeze_gate_liquidus_path_consumed,
):
    owner = sso_r_owner_surface.owner_certification_row(smoke_payload["rows"])
    assertions = {a["name"]: a for a in smoke_payload["assertions"]}
    if configured_freeze_gate_liquidus_path_consumed:
        expected_owner = CONFIGURED_OWNER_PN2_ANCHORS
        expected_native_fe_pool_mol = expected_owner["native_fe_pool_mol"]
        expected_stage_3_Fe_wt_pct = expected_owner["stage_3_Fe_wt_pct"]
    else:
        expected_owner = json.loads(
            CONFIGLESS_GOLDEN_PATH.read_text(encoding="utf-8")
        )["owner_pn2_row"]
        expected_native_fe_pool_mol = (
            CONFIGLESS_FALLBACK_NOT_CANONICAL["native_fe_pool_mol"]
        )
        expected_stage_3_Fe_wt_pct = (
            CONFIGLESS_FALLBACK_NOT_CANONICAL["stage_3_Fe_wt_pct"]
        )
    assert owner["native_fe_pool_mol"] == pytest.approx(
        expected_native_fe_pool_mol, rel=0.0, abs=1.0e-9
    )
    assert owner["native_fe_tap_mol"] == pytest.approx(
        expected_owner["native_fe_tap_mol"], rel=0.0, abs=1.0e-9
    )
    assert owner["native_fe_vapor_mol"] == pytest.approx(
        expected_owner["native_fe_vapor_mol"], rel=0.0, abs=1.0e-12
    )
    assert owner["native_fe_vapor_escape_fraction_of_pool"] == pytest.approx(
        expected_owner["native_fe_vapor_escape_fraction_of_pool"],
        rel=0.0,
        abs=1.0e-15,
    )
    assert owner["stage_3_Fe_wt_pct"] == pytest.approx(
        expected_stage_3_Fe_wt_pct, rel=0.0, abs=1.0e-15
    )
    assert owner["stage_3_SiO2_capture_kg"] == 0.0
    assert owner["ferric_divergence_material"] is False
    assert abs(owner["mass_balance_error_pct"]) <= 5e-12
    owner_closure = _surface_dilution_closure(
        _surface_capture(sso_r_owner_surface.OWNER_RECIPE_PO2_MBAR)
    )
    assert owner["SiO_provider_pO2_bar"] == pytest.approx(
            owner_closure["predicted_pO2_bar"], rel=0.0, abs=owner_closure["pO2_rounding_bar"]
        )
    # Premise: the nested carrier solve publishes its total outflow S and the
    # SiO term's K, P_eq, C, and q; see simulator/overhead.py:3016-3024,
    # :4385-4387, :4413-4470, and :4561-4567. Algebra: C=S/P and the
    # finite-sweep Hertz-Knudsen identity is q=K*P_eq*C/(K+C). Units: S is
    # mol/s, P and P_eq are Pa, K and C are mol/(s Pa), and q is mol/s.
    # Limits: C→∞ gives q→K*P_eq; finite positive C throttles it, while C=0
    # or K=0 gives q=0.
    owner_surface = _surface_capture(
        sso_r_owner_surface.OWNER_RECIPE_PO2_MBAR,
        source="grid",
    )
    owner_diagnostic = owner_surface["diagnostic"]
    sio_term = owner_diagnostic["closed_form_terms"]["SiO"]
    # Premise: carrier diagnostics publish the empty wall-row list at
    # simulator/overhead.py:5104 and the evaporation report carries the
    # returned state at simulator/evaporation.py:1795-1800. Algebra:
    # report the applicable set as an empty list, preserving diagnostic shape
    # without inventing a pressure. Units are none; nonempty lists are for
    # actual unavailable wall-sink rows.
    assert "sink_wall_pO2_unavailable" in owner_diagnostic
    assert owner_diagnostic["sink_wall_pO2_unavailable"] == []
    # Premise: this owner grid row is the zero-sink surface limit. Algebra:
    # simulator/overhead.py:3016-3024 packs p_sink_Pa in this diagnostic;
    # the zero-sink owner limit makes it exactly zero. Units are Pa. Limit:
    # this source term applies only to the selected owner recipe row.
    assert sio_term["p_sink_Pa"] == 0.0
    # Premise: provider surface pressure and the SiO equilibrium series are
    # stamped from this solved oxygen partial at simulator/evaporation.py:
    # 2038-2082 and surfaced by scripts/sso_r_validation_map.py:652-657.
    # Assert numeric presence before conversion so an absent value is a clear
    # diagnostic failure, not a TypeError at a later arithmetic comparison.
    raw_terms = tuple(
        sio_term.get(key)
        for key in (
            "K_mol_s_Pa",
            "P_eq_Pa",
            "C_mol_s_Pa",
            "q_mol_s",
        )
    )
    assert all(
        isinstance(value, (int, float)) and math.isfinite(float(value))
        for value in raw_terms
    )
    conductance, equilibrium_pressure, escape, q_mol_s = map(
        float, raw_terms
    )
    denominator_mol_s = owner_diagnostic.get("denominator_mol_s")
    total_pressure = owner_diagnostic.get("total_pressure_Pa")
    assert isinstance(denominator_mol_s, (int, float))
    assert isinstance(total_pressure, (int, float))
    denominator_mol_s = float(denominator_mol_s)
    total_pressure = float(total_pressure)
    assert math.isfinite(denominator_mol_s) and denominator_mol_s > 0.0
    assert math.isfinite(total_pressure) and total_pressure > 0.0
    assert conductance > 0.0 and equilibrium_pressure > 0.0 and escape > 0.0
    # Premise: the nested solver defines C as total outflow divided by total
    # pressure at overhead.py:4187-4210. Algebra: C=S/P checks that the
    # published denominator includes carrier, inlet O2, vapours, and
    # stoichiometric O2; units reduce to mol/(s Pa). Limit: this verifies the
    # reported solve operands without substituting carrier-only throughput.
    assert escape == pytest.approx(
        denominator_mol_s / total_pressure, rel=1.0e-12, abs=0.0
    )
    expected_q_mol_s = (
        conductance * equilibrium_pressure * escape
        / (conductance + escape)
    )
    assert q_mol_s == pytest.approx(expected_q_mol_s, rel=1.0e-9, abs=0.0)
    # The owner row selects a grid row in
    # simulator/optimize/sso_r_owner_surface.py:96-115; its SiO flux is sourced
    # from vapor_species at scripts/sso_r_validation_map.py:657.
    # Premise: this magnitude is an independent corrected-studio pin. Algebra:
    # compare owner kg/h directly at rel 1e-8; it is not reconstructed from q.
    # Units are kg/h. Limit: green values above describe old source pins and
    # cannot substitute for the corrected owner receipt.
    assert owner["SiO_flux_kg_hr"] == pytest.approx(
        OWNER_SIO_FLUX_KG_HR_REGEN,
        rel=1.0e-8,
        abs=0.0,
    )
    requested_pO2_assertion = assertions[
        "owner_pN2_recipe_point_requested_pO2_semantics"
    ]
    assert requested_pO2_assertion["passed"] is False
    assert "map/live share PN2 sweep transport-pO2 semantics" in (
        requested_pO2_assertion["detail"]
    )
    assert "map_live_semantics_parity" in requested_pO2_assertion["detail"]


def test_map_live_semantics_parity_is_computed_from_live_owner_tick(smoke_payload):
    parity = _assertion(smoke_payload, "map_live_semantics_parity")
    probe = smoke_payload["live_owner_probe"]

    assert probe["native_split_observed"] is True
    assert probe["native_fe_pool_mol"] > 0.0
    assert probe["native_fe_tap_mol"] + probe["native_fe_vapor_mol"] == pytest.approx(
        probe["native_fe_pool_mol"]
    )
    assert parity["passed"] is True
    assert "state preparation" in parity["detail"]
    assert "map_pO2_bar=" in parity["detail"]
    assert "live_pO2_bar=" in parity["detail"]
    assert "map_SiO_kg_hr=" in parity["detail"]
    assert "live_SiO_kg_hr=" in parity["detail"]
    assert "native_split_observed=True" in parity["detail"]


def test_map_live_semantics_parity_refuses_genuinely_absent_native_split(
    smoke_payload,
):
    live_probe = dict(smoke_payload["live_owner_probe"])
    live_probe["native_split_observed"] = False
    for field in (
        "native_fe_pool_mol",
        "native_fe_tap_mol",
        "native_fe_vapor_mol",
        "native_fe_vapor_escape_fraction_of_pool",
    ):
        live_probe[field] = 0.0

    assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
        live_owner_probe=live_probe,
    )
    parity = _assertion({"assertions": assertions}, "map_live_semantics_parity")

    assert parity["passed"] is False
    assert "native_split_observed=False" in parity["detail"]


def test_owner_live_probe_is_recipe_reachable(smoke_payload):
    probe = smoke_payload["live_owner_probe"]
    owner = _owner_recipe_row(smoke_payload)

    assert probe["recipe_reachable"] is True
    assert probe["recipe_stage_name"] == validation_map.OWNER_RECIPE_STAGE_NAME
    assert probe["recipe_gas_cover_mode"] == "pn2_sweep"
    assert probe["recipe_atmosphere"] == "PN2_SWEEP"
    assert probe["recipe_pO2_mbar"] == pytest.approx(
        validation_map.OWNER_RECIPE_PO2_MBAR
    )
    assert probe["recipe_pN2_mbar"] == pytest.approx(
        validation_map.OWNER_RECIPE_PN2_MBAR
    )
    assert probe["recipe_p_total_mbar"] == pytest.approx(
        validation_map.OWNER_RECIPE_PO2_MBAR
        + validation_map.OWNER_RECIPE_PN2_MBAR
    )
    assert probe["SiO_provider_pO2_bar"] == pytest.approx(
        owner["SiO_provider_pO2_bar"]
    )
    assert probe["SiO_flux_kg_hr"] == pytest.approx(
        owner["SiO_flux_kg_hr"],
        rel=validation_map.MAP_LIVE_PARITY_SIO_REL_TOL,
        abs=validation_map.MAP_LIVE_PARITY_SIO_ABS_TOL_KG_HR,
    )


def test_owner_live_pn2_tick_uses_sweep_floor_and_drains_o2(smoke_payload):
    probe = smoke_payload["live_owner_probe"]
    owner = _owner_recipe_row(smoke_payload)

    assert probe["SiO_provider_pO2_bar"] == pytest.approx(
        owner["SiO_provider_pO2_bar"], abs=validation_map.MAP_LIVE_PARITY_PO2_ABS_TOL_BAR
    )
    assert probe["SiO_provider_pO2_bar"] > 0.0
    assert probe["post_tick_overhead_o2_mol"] == pytest.approx(0.0, abs=1.0e-9)
    terminal_delta = (
        probe["terminal_stored_o2_delta_mol"] + probe["terminal_vented_o2_delta_mol"]
    )
    captured = _surface_capture(
        sso_r_owner_surface.OWNER_RECIPE_PO2_MBAR,
        source="live",
    )
    sim = captured["sim"]
    thermal_splits = [
        transition
        for transition in sim.atom_ledger.transitions
        if transition.name == "native_fe_saturation_split"
    ]
    assert thermal_splits
    thermal_split = thermal_splits[-1]
    thermal_tap_fe_mol = sim._transition_species_mol(
        thermal_split,
        side="credits",
        account="terminal.drain_tap_material",
        species="Fe",
    )
    thermal_split_o2_mol = sim._transition_species_mol(
        thermal_split,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    )
    # FeO -> Fe0 + 1/2 O2 gives 0.5 mol O2 per mol Fe0 in this thermal
    # split. The tap transition's Fe is the split extent; vaporized Fe and
    # pre-existing Na-shuttle metal are separate sources and add no O2 here.
    assert thermal_tap_fe_mol > 1400.0
    assert thermal_split_o2_mol == pytest.approx(
        0.5 * thermal_tap_fe_mol,
        rel=1.0e-12,
        abs=1.0e-12,
    )
    assert probe["native_split_o2_mol"] == pytest.approx(
        thermal_split_o2_mol,
        rel=0.0,
        abs=1.0e-12,
    )
    for transition in sim.atom_ledger.transitions:
        if transition.name == "native_fe_metal_partition":
            assert sim._transition_species_mol(
                transition,
                side="credits",
                account="process.overhead_gas",
                species="O2",
            ) == 0.0
    assert probe["bled_o2_mol"] >= probe["native_split_o2_mol"]
    assert (
        terminal_delta
    ) == pytest.approx(probe["bled_o2_mol"], rel=0.0, abs=1.0e-6)


def test_grind_ready_target_window_opens_with_live_parity(smoke_payload):
    window = _assertion(smoke_payload, "grind_ready_target_window")
    parity = _assertion(smoke_payload, "map_live_semantics_parity")

    # grind_ready_target_window = (first_passing_T is not None) AND
    # certification_pass(owner and live-parity). Live parity is green, but the
    # corrected loaded-melt geometry leaves the owner row above its native-Fe
    # escape limit, so the certification window remains closed.
    assert smoke_payload["live_owner_probe"]["native_split_observed"] is True
    assert parity["passed"] is True
    assert window["passed"] is False
    assert "first_passing_T_C=None" in window["detail"]
    assert "window under PN2 sweep transport semantics" in window["detail"]
    assert "live parity=confirmed" in window["detail"]


def test_certification_requires_live_recipe_reachability_probe(smoke_payload):
    owner = _owner_recipe_row(smoke_payload)
    passing_assertions = {
        validation_map.OWNER_CERTIFICATION_ASSERTION: {"passed": True},
        validation_map.MAP_LIVE_PARITY_ASSERTION: {"passed": True},
    }

    assert validation_map._certification_pass(
        passing_assertions,
        live_owner_probe=None,
        owner_row=owner,
    ) is False
    assert sso_r_owner_surface.certification_reachability_reason(
        None,
        owner,
    ) is sso_r_owner_surface.CertificationReason.LIVE_RECIPE_REACHABILITY_PROBE_MISSING

    assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
        live_owner_probe=None,
    )
    window = _assertion({"assertions": assertions}, "grind_ready_target_window")
    assert window["passed"] is False
    assert "live recipe reachability probe missing" in window["detail"]


def test_certification_requires_reachable_live_recipe(smoke_payload):
    probe = dict(smoke_payload["live_owner_probe"])
    probe["recipe_reachable"] = False
    passing_assertions = {
        validation_map.OWNER_CERTIFICATION_ASSERTION: {"passed": True},
        validation_map.MAP_LIVE_PARITY_ASSERTION: {"passed": True},
    }
    owner = _owner_recipe_row(smoke_payload)

    assert validation_map._certification_pass(
        passing_assertions,
        live_owner_probe=probe,
        owner_row=owner,
    ) is False
    assert sso_r_owner_surface.certification_reachability_reason(
        probe,
        owner,
    ) is sso_r_owner_surface.CertificationReason.LIVE_RECIPE_UNREACHABLE


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    (
        ("recipe_stage_name", "wrong_stage"),
        ("recipe_gas_cover_mode", "hard_vacuum"),
    ),
)
def test_certification_requires_live_recipe_identity_to_match_owner_row(
    smoke_payload,
    field,
    wrong_value,
):
    probe = dict(smoke_payload["live_owner_probe"])
    probe[field] = wrong_value
    passing_assertions = {
        validation_map.OWNER_CERTIFICATION_ASSERTION: {"passed": True},
        validation_map.MAP_LIVE_PARITY_ASSERTION: {"passed": True},
    }
    owner = _owner_recipe_row(smoke_payload)

    assert validation_map._certification_pass(
        passing_assertions,
        live_owner_probe=probe,
        owner_row=owner,
    ) is False
    assert sso_r_owner_surface.certification_reachability_reason(
        probe,
        owner,
    ) is sso_r_owner_surface.CertificationReason.LIVE_RECIPE_IDENTITY_MISMATCH


def test_certification_accepts_reachable_matching_live_recipe(smoke_payload):
    passing_assertions = {
        validation_map.OWNER_CERTIFICATION_ASSERTION: {"passed": True},
        validation_map.MAP_LIVE_PARITY_ASSERTION: {"passed": True},
    }

    assert validation_map._certification_pass(
        passing_assertions,
        live_owner_probe=smoke_payload["live_owner_probe"],
        owner_row=_owner_recipe_row(smoke_payload),
    ) is True


def test_certification_surfaces_require_owner_pass_and_live_parity(
    smoke_payload,
    tmp_path,
):
    owner = _owner_recipe_row(smoke_payload)
    rows = []
    for row in smoke_payload["rows"]:
        updated = dict(row)
        if row is owner:
            updated["ferric_divergence_material"] = True
            updated["row_passes_base_integrity"] = False
        rows.append(updated)
    assertions = validation_map.evaluate_assertions(
        rows,
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
        live_owner_probe=smoke_payload["live_owner_probe"],
    )
    payload = dict(smoke_payload)
    payload["rows"] = rows
    payload["assertions"] = assertions
    report_path = tmp_path / "sso-r-report.md"

    by_name = {a["name"]: a for a in assertions}
    assert by_name["owner_pN2_recipe_point_requested_pO2_semantics"]["passed"] is False
    assert by_name["map_live_semantics_parity"]["passed"] is True
    assert by_name["grind_ready_target_window"]["passed"] is False
    validation_map.write_markdown(payload, report_path, command="pytest synthetic")
    report = report_path.read_text(encoding="utf-8")
    assert "classification=current_physics_blocker; live parity=confirmed" in report
    golden = validation_map.golden_payload(payload)
    assert golden["owner_pn2_row"]["owner_recipe_pass"] is False
    assert golden["owner_pn2_row"]["classification"] == "current_physics_blocker"


def test_map_live_semantics_parity_tolerances_bind(smoke_payload, monkeypatch):
    owner = _owner_recipe_row(smoke_payload)
    canonical_pO2_abs_tol_bar = 1.0e-15
    canonical_sio_rel_tol = 1.0e-9
    canonical_sio_abs_tol_kg_hr = 1.0e-12
    assert validation_map.MAP_LIVE_PARITY_PO2_ABS_TOL_BAR <= canonical_pO2_abs_tol_bar
    assert validation_map.MAP_LIVE_PARITY_SIO_REL_TOL <= canonical_sio_rel_tol
    assert (
        validation_map.MAP_LIVE_PARITY_SIO_ABS_TOL_KG_HR
        <= canonical_sio_abs_tol_kg_hr
    )
    live_probe = dict(smoke_payload["live_owner_probe"])
    live_probe["SiO_provider_pO2_bar"] = (
        owner["SiO_provider_pO2_bar"] + canonical_pO2_abs_tol_bar * 10.0
    )
    live_probe["SiO_flux_kg_hr"] = (
        owner["SiO_flux_kg_hr"]
        + max(
            canonical_sio_abs_tol_kg_hr * 10.0,
            abs(owner["SiO_flux_kg_hr"]) * canonical_sio_rel_tol * 10.0,
        )
    )

    assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
        live_owner_probe=live_probe,
    )
    assert _assertion({"assertions": assertions}, "map_live_semantics_parity")[
        "passed"
    ] is False

    monkeypatch.setattr(validation_map, "MAP_LIVE_PARITY_PO2_ABS_TOL_BAR", 1.0)
    monkeypatch.setattr(validation_map, "MAP_LIVE_PARITY_SIO_REL_TOL", 1.0)
    monkeypatch.setattr(validation_map, "MAP_LIVE_PARITY_SIO_ABS_TOL_KG_HR", 1.0)
    widened_assertions = validation_map.evaluate_assertions(
        smoke_payload["rows"],
        smoke_payload["manual_fO2_anchors"],
        expected_rows=validation_map.expected_grid_count(smoke=True),
        grid_scope_label=validation_map.GRID_SCOPE_SMOKE,
        live_owner_probe=live_probe,
    )
    widened_parity = _assertion(
        {"assertions": widened_assertions}, "map_live_semantics_parity"
    )
    assert live_probe["native_split_observed"] is True
    assert widened_parity["passed"] is True
    assert "native_split_observed=True" in widened_parity["detail"]


def test_distilled_golden_fixture_matches_current_anchors(
    smoke_payload,
    configured_freeze_gate_liquidus_path_consumed,
):
    golden_path = (
        CONFIGURED_GOLDEN_PATH
        if configured_freeze_gate_liquidus_path_consumed
        else CONFIGLESS_GOLDEN_PATH
    )
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    current = validation_map.golden_payload(smoke_payload)

    assert golden["schema_version"] == validation_map.GOLDEN_SCHEMA_VERSION
    assert golden["grid_scope"] == validation_map.GRID_SCOPE_SMOKE
    assert current["grid_scope"] == golden["grid_scope"]
    assert current["grid_expected_row_count"] == golden["grid_expected_row_count"]
    assert current["manual_fO2_anchors"] == golden["manual_fO2_anchors"]
    assert current["owner_pn2_row"]["classification"] == (
        golden["owner_pn2_row"]["classification"]
    )
    if configured_freeze_gate_liquidus_path_consumed:
        assert golden["owner_pn2_row"]["native_fe_pool_mol"] == pytest.approx(
            CONFIGURED_OWNER_PN2_ANCHORS["native_fe_pool_mol"],
            rel=0.0,
            abs=1e-9,
        )
        assert current["owner_pn2_row"]["stage_3_Fe_wt_pct"] == pytest.approx(
            CONFIGURED_OWNER_PN2_ANCHORS["stage_3_Fe_wt_pct"],
            rel=0.0,
            abs=1e-15,
        )
        assert golden["owner_pn2_row"]["stage_3_Fe_wt_pct"] == pytest.approx(
            CONFIGURED_OWNER_PN2_ANCHORS["stage_3_Fe_wt_pct"],
            rel=0.0,
            abs=1e-15,
        )
    else:
        assert golden["owner_pn2_row"]["native_fe_pool_mol"] == pytest.approx(
            CONFIGLESS_FALLBACK_NOT_CANONICAL["native_fe_pool_mol"],
            rel=0.0,
            abs=1e-9,
        )
        assert current["owner_pn2_row"]["stage_3_Fe_wt_pct"] == pytest.approx(
            CONFIGLESS_FALLBACK_NOT_CANONICAL["stage_3_Fe_wt_pct"],
            rel=0.0,
            abs=1e-15,
        )
    assert current["owner_pn2_row"]["native_fe_pool_mol"] == pytest.approx(
        golden["owner_pn2_row"]["native_fe_pool_mol"],
        rel=0.0,
        abs=1e-9,
    )
    # The archived pO2 slice predates the coupled solve. The owner magnitude
    # is pinned separately against the solved carrier row.
    for slice_name in (
        "dose_reduction_slice",
        "pN2_monotonic_slice",
    ):
        assert current[slice_name] == golden[slice_name], slice_name
