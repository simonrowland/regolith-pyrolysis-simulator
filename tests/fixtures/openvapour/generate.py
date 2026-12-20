"""Generate the independent green baselines for the openvapour split."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.chemistry.support import _build_sim, _load_yaml

GREEN_SHA = "d89649a90c2948e44ae550079212849a416c86fa"
FIXTURE_PATH = Path(__file__).with_name("baseline.json")
FEEDSTOCK_MASS_KG = 1000.0
FEEDSTOCKS = (
    "lunar_mare_low_ti",
    "lunar_highland",
    "mars_basalt",
    "ci_carbonaceous_chondrite",
)
BRIDGE_SCORER_OBSERVATION_IDS = (
    "shornikov-2020-cao-tio2-melts::"
    "shornikov_2020_table3_cao_gas_partial_pressure_2278k_x75_18",
    "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
    "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
    "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
    "stolyarova_2023_s1_sample1_sr_partial_pressure::T=2437:h=3718547bf48f",
)
TEMPERATURE_CASES_K = (
    ("cold", 300.0),
    ("out_of_band", 1100.0),
    ("pseudo_fit_1600C", 1873.15),
    ("switch_below_1950K", 1949.9),
    ("switch_above_1950K", 1950.1),
    ("hot_pass_low", 2200.0),
    ("hot_pass_high", 2473.0),
)
PRESSURE_BAR = 1e-6
ABSOLUTE_PRESSURE_FLOOR_PA = 1e-100
STANDARD_OXYGEN = {"intrinsic_fO2_log": -9.0, "transport_pO2_bar": 1e-9}
SPLIT_OXYGEN = {"intrinsic_fO2_log": -12.0, "transport_pO2_bar": 1e-6}
ACTIVITY_INVENTORY_TEMPERATURE_K = 1773.15
ACTIVITY_INVENTORY_BASE_MOL = {
    "SiO2": 4.0,
    "Al2O3": 0.8,
    "CaO": 0.7,
    "Na2O": 0.25,
    "K2O": 0.05,
    "MgO": 1.2,
    "FeO": 0.6,
    "Fe2O3": 0.1,
    "TiO2": 0.1,
    "P2O5": 1.0,
}


def _normalize(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else f"non_finite:{value!r}"
    if isinstance(value, Mapping):
        return {str(key): _normalize(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (set, frozenset)):
        return [_normalize(item) for item in sorted(value, key=repr)]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize(item) for item in value]
    enum_value = getattr(value, "value", None)
    if enum_value is not None:
        return _normalize(enum_value)
    if hasattr(value, "__dict__"):
        return _normalize(vars(value))
    return str(value)


def _diagnostic_for(result: Any) -> dict[str, Any]:
    diagnostic = getattr(result, "diagnostic", None)
    if not isinstance(diagnostic, Mapping):
        diagnostic = getattr(result, "diagnostics", None)
    if not isinstance(diagnostic, Mapping):
        return {}
    merged = dict(diagnostic)
    nested = diagnostic.get("vapor_pressure_diagnostic")
    if isinstance(nested, Mapping):
        merged.update(nested)
    return merged


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _provenance_sha256_by_species(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(species): hashlib.sha256(_canonical_json(details).encode("utf-8")).hexdigest()
        for species, details in sorted(value.items(), key=lambda item: str(item[0]))
    }


# A changed provenance digest with numeric values still inside tolerance means
# "regenerate and review"; it does not alone establish a behaviour change.


def _authority_level_by_species(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    levels: dict[str, str] = {}
    for species, details in sorted(value.items(), key=lambda item: str(item[0])):
        level = None
        if isinstance(details, Mapping):
            level = details.get("authority_level")
            if level is None:
                level = details.get("vapor_pressure_authority_level")
        levels[str(species)] = (
            str(level) if level is not None else "typed:authority_level_not_reported"
        )
    return levels


def _snapshot(result: Any) -> dict[str, Any]:
    diagnostic = _diagnostic_for(result)
    pressures = getattr(result, "vapor_pressures_Pa", None)
    if pressures is None:
        pressures = diagnostic.get("vapor_pressures_Pa", {})
    activities = getattr(result, "activity_coefficients", None)
    if activities is None:
        activities = diagnostic.get("activities", {})
    sources = getattr(result, "vapor_pressures_source", None)
    if sources is None:
        sources = diagnostic.get("vapor_pressures_source", {})
    warnings = getattr(result, "warnings", ()) or ()
    if isinstance(warnings, str):
        warnings = [warnings]
    if isinstance(warnings, (set, frozenset)):
        warnings = sorted(warnings, key=str)
    numerator_provenance = diagnostic.get(
        "vapor_pressure_numerator_provenance", {}
    )
    activity_provenance = diagnostic.get("activity_provenance", {})
    notices_flags = {
        key: value
        for key, value in diagnostic.items()
        if str(key) != "below_reporting_threshold_omissions"
        if any(
            token in str(key).lower()
            for token in (
                "notice",
                "flag",
                "omission",
                "extrapolat",
                "authority",
                "zero_reason",
                "silent_zero",
            )
        )
    }
    composition_projection = diagnostic.get("composition_projection_classification")
    if composition_projection is None:
        composition_projection = (
            "typed:composition_projection_classification_not_reported"
        )
    high_t_activity = diagnostic.get("high_t_melt_activity")
    if high_t_activity is None:
        high_t_activity = "typed:high_t_melt_activity_not_reported"
    return {
        "status": _normalize(getattr(result, "status", diagnostic.get("status", "unknown"))),
        "pressures_Pa": _normalize(pressures or {}),
        "activities": _normalize(activities or {}),
        "omissions": _normalize(
            diagnostic.get("below_reporting_threshold_omissions", {}) or {}
        ),
        "warnings": _normalize(sorted([str(warning) for warning in warnings], key=str)),
        "notice_flags": _normalize(notices_flags),
        "sources": _normalize(sources or {}),
        "source_authority_level_by_species": _authority_level_by_species(
            numerator_provenance or activity_provenance
        ),
        "vapor_pressure_numerator_provenance_sha256_by_species": (
            _provenance_sha256_by_species(numerator_provenance)
        ),
        "activity_provenance_sha256_by_species": (
            _provenance_sha256_by_species(activity_provenance)
        ),
        "composition_projection_classification": _normalize(composition_projection),
        "high_t_melt_activity": _normalize(high_t_activity),
    }


def _refresh_diagnostic_snapshot(value: Any) -> Any:
    if not isinstance(value, Mapping):
        return "typed:refresh_diagnostic_not_reported"
    diagnostic = dict(value)
    for field_name in (
        "vapor_pressure_numerator_provenance",
        "activity_provenance",
    ):
        if field_name in diagnostic:
            diagnostic[f"{field_name}_sha256_by_species"] = (
                _provenance_sha256_by_species(diagnostic.pop(field_name))
            )
    return _normalize(diagnostic)


def _typed_exception(exc: BaseException) -> str:
    return f"exception:{type(exc).__name__}:{exc}"


def _input_record(
    feedstock_key: str,
    temperature_K: float,
    oxygen: Mapping[str, float],
    additives_kg: Mapping[str, float],
) -> dict[str, Any]:
    return {
        "feedstock_key": feedstock_key,
        "feedstock_mass_kg": FEEDSTOCK_MASS_KG,
        "feedstock_additives_kg": dict(additives_kg),
        "temperature_K": temperature_K,
        "temperature_C": temperature_K - 273.15,
        "pressure_bar": PRESSURE_BAR,
        "intrinsic_fO2_log": oxygen["intrinsic_fO2_log"],
        "transport_pO2_bar": oxygen["transport_pO2_bar"],
        "high_t_melt_activity_control": "not supplied",
    }


def _build_baseline_sim(
    feedstock_key: str,
    vapor_pressure_data: Any,
    feedstocks_data: Mapping[str, Any],
    setpoints_data: Mapping[str, Any],
) -> tuple[Any, dict[str, float]]:
    from simulator.core import PyrolysisSimulator

    feedstock = feedstocks_data[feedstock_key]
    required_carbon_kg = PyrolysisSimulator._carbon_reductant_required_kg(
        feedstock,
        FEEDSTOCK_MASS_KG,
    )
    additives_kg = {"C": required_carbon_kg} if required_carbon_kg > 0.0 else {}
    sim = _build_sim(
        feedstock_key,
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg=additives_kg or None,
    )
    return sim, additives_kg


def _set_simulator_state(sim: Any, temperature_K: float, oxygen: Mapping[str, float]) -> None:
    sim.melt.temperature_C = temperature_K - 273.15
    sim.melt.p_total_mbar = PRESSURE_BAR * 1000.0
    sim.melt.fO2_log = oxygen["intrinsic_fO2_log"]
    sim.melt.melt_fO2_log = oxygen["intrinsic_fO2_log"]
    sim.melt.pO2_mbar = oxygen["transport_pO2_bar"] * 1000.0
    reservoir = sim.melt.oxygen_reservoir
    reservoir.melt_intrinsic_fO2_log = oxygen["intrinsic_fO2_log"]
    reservoir.headspace_transport_pO2_bar = oxygen["transport_pO2_bar"]
    reservoir.headspace_ledger_pO2_bar = oxygen["transport_pO2_bar"]


def _provider_request(
    *,
    account_mol: Mapping[str, float],
    species_formula_registry: Mapping[str, Any],
    temperature_K: float,
    oxygen: Mapping[str, float],
):
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(account_mol)},
            species_formula_registry=species_formula_registry,
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=PRESSURE_BAR,
        fO2_log=oxygen["intrinsic_fO2_log"],
        control_inputs={
            "pO2_bar": oxygen["transport_pO2_bar"],
            "intrinsic_fO2_log": oxygen["intrinsic_fO2_log"],
            "process_phase": "hot_train",
        },
    )


def _capture_fe_omitted_oxygen_observation(
    provider: Any,
    species_formula_registry: Mapping[str, Any],
) -> dict[str, Any]:
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    composition_mol = {
        "SiO2": 5.0,
        "MgO": 1.0,
        "CaO": 1.0,
        "Al2O3": 1.0,
        "FeO": 1.0,
        "Fe2O3": 0.5,
    }
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": composition_mol},
            species_formula_registry=species_formula_registry,
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-4.0,
        control_inputs={"pO2_bar": 1e-9},
    )
    result = provider.dispatch(request)
    diagnostic = _diagnostic_for(result)
    numerator_provenance = diagnostic.get(
        "vapor_pressure_numerator_provenance", {}
    )
    return {
        "input": {
            "composition_mol": composition_mol,
            "temperature_C": 1500.0,
            "pressure_bar": 1e-6,
            "fO2_log": -4.0,
            "control_inputs": {"pO2_bar": 1e-9},
            "intrinsic_fO2_log": "omitted",
        },
        "result": _snapshot(result),
        "Fe_provenance": _normalize(
            numerator_provenance.get(
                "Fe",
                "typed:Fe_vapor_pressure_provenance_not_reported",
            )
        ),
    }


def _capture_fallback_via_simulator_refresh(
    sim: Any,
    *,
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    """Capture the fallback result while exercising normal simulator refresh."""
    _set_simulator_state(sim, temperature_K, oxygen)
    captured: dict[str, Any] = {}
    refresh = sim._refresh_vapor_pressures_from_kernel

    def capture_then_refresh(result: Any, **kwargs: Any) -> None:
        captured["fallback"] = _snapshot(result)
        refresh(result, **kwargs)

    sim._refresh_vapor_pressures_from_kernel = capture_then_refresh
    try:
        result = sim._get_equilibrium(run_post_equilibrium_sulfsat=False)
        refreshed = _snapshot(result)
        outcome = "completed"
    except Exception as exc:  # Record typed provider/openimcc outcomes.
        refreshed = {"outcome": _typed_exception(exc)}
        outcome = "exception"
    finally:
        del sim._refresh_vapor_pressures_from_kernel

    diagnostic = _normalize(getattr(sim, "_last_vapor_pressure_diagnostic", {}))
    if isinstance(diagnostic, dict):
        diagnostic.setdefault(
            "high_t_melt_activity",
            "typed:high_t_melt_activity_not_reported",
        )
    return {
        "fallback": captured.get("fallback", {"outcome": "fallback_not_reached"}),
        "simulator_refresh": refreshed,
        "entrypoint_outcome": outcome,
        "refresh_diagnostic": _refresh_diagnostic_snapshot(diagnostic),
    }


def _capture_evaporation_flux_consumer(
    sim: Any,
    *,
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    """Exercise the production flux consumer and retain its pressure input."""

    from simulator.chemistry.kernel import ChemistryIntent

    _set_simulator_state(sim, temperature_K, oxygen)
    pressure_maps: list[Any] = []
    original_dispatch = sim._dispatch_only

    def capture_dispatch(intent: Any, *args: Any, **kwargs: Any) -> Any:
        if intent == ChemistryIntent.EVAPORATION_FLUX:
            controls = kwargs.get("control_inputs", {}) or {}
            pressure_maps.append(
                _normalize(controls.get("vapour_batch_flux_pressures_Pa", {}))
            )
        return original_dispatch(intent, *args, **kwargs)

    sim._dispatch_only = capture_dispatch
    try:
        equilibrium = sim._get_equilibrium(run_post_equilibrium_sulfsat=False)
        flux = sim._calculate_evaporation(equilibrium)
        outcome = "completed"
    except Exception as exc:
        flux = None
        outcome = _typed_exception(exc)
    finally:
        del sim._dispatch_only

    return {
        "temperature_K": temperature_K,
        "transport_pO2_bar": oxygen["transport_pO2_bar"],
        "dispatch_count": len(pressure_maps),
        "batch_pressure_maps_Pa": pressure_maps,
        "outcome": outcome,
        "species_kg_hr": _normalize(
            getattr(flux, "species_kg_hr", {}) if flux is not None else {}
        ),
        "total_kg_hr": _normalize(
            getattr(flux, "total_kg_hr", None) if flux is not None else None
        ),
    }


def _capture_provider(
    provider: Any,
    *,
    account_mol: Mapping[str, float],
    species_formula_registry: Mapping[str, Any],
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    try:
        result = provider.dispatch(
            _provider_request(
                account_mol=account_mol,
                species_formula_registry=species_formula_registry,
                temperature_K=temperature_K,
                oxygen=oxygen,
            )
        )
    except Exception as exc:
        return {"outcome": _typed_exception(exc)}
    return _snapshot(result)


def _capture_battery_point(
    backend: Any,
    *,
    composition_kg: Mapping[str, float],
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
    )

    from simulator.chemistry.kernel.capabilities import ChemistryIntent

    vapor_pressure_dispatches: list[None] = []
    core = backend._core
    original_dispatch = core._dispatch_only

    def capture_dispatch(intent: Any, *args: Any, **kwargs: Any) -> Any:
        if intent == ChemistryIntent.VAPOR_PRESSURE:
            vapor_pressure_dispatches.append(None)
        return original_dispatch(intent, *args, **kwargs)

    core._dispatch_only = capture_dispatch
    try:
        result = backend.equilibrate(
            temperature_C=temperature_K - 273.15,
            composition_kg=composition_kg,
            fO2_log=oxygen["intrinsic_fO2_log"],
            pressure_bar=PRESSURE_BAR,
            po2_request=Po2Request(
                mode=PO2_COMMANDED,
                po2_bar=oxygen["transport_pO2_bar"],
            ),
        )
    except Exception as exc:
        return {"outcome": _typed_exception(exc)}
    finally:
        del core._dispatch_only
    snapshot = _snapshot(result)
    diagnostics = getattr(result, "diagnostics", {}) or {}
    internal_provenance = diagnostics.get("internal_analytical_provenance", {})
    reservoir = backend._core.melt.oxygen_reservoir
    snapshot["oxygen_channel_observation"] = {
        "requested_intrinsic_fO2_log": oxygen["intrinsic_fO2_log"],
        "requested_transport_pO2_bar": oxygen["transport_pO2_bar"],
        "evaluated_intrinsic_fO2_log": _normalize(
            reservoir.melt_intrinsic_fO2_log
        ),
        "evaluated_transport_pO2_bar": _normalize(
            reservoir.headspace_transport_pO2_bar
        ),
        "oxygen_condition_source": _normalize(
            internal_provenance.get("oxygen_condition_source", "typed:not_reported")
        ),
    }
    snapshot["vapor_pressure_intent_dispatch"] = {
        "count": len(vapor_pressure_dispatches),
        "outcome": (
            "dispatched" if vapor_pressure_dispatches
            else "typed:dispatch_not_reached"
        ),
    }
    return snapshot


def _capture_cleaned_melt_ag_refusal(
    composition_kg: Mapping[str, float],
    *,
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
        _internal_analytical_vapor_pressure_adapter,
        _new_internal_analytical_core,
    )

    try:
        result = _internal_analytical_vapor_pressure_adapter(
            core=_new_internal_analytical_core(),
            temperature_C=temperature_K - 273.15,
            pressure_bar=PRESSURE_BAR,
            composition_kg=composition_kg,
            composition_mol=None,
            fO2_log=oxygen["intrinsic_fO2_log"],
            po2_request=Po2Request(
                mode=PO2_COMMANDED,
                po2_bar=oxygen["transport_pO2_bar"],
            ),
        )
    except Exception as exc:
        return {"outcome": _typed_exception(exc)}
    return _snapshot(result)


def _battery_oxide_composition(
    feedstock: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, Any]]:
    from simulator.chemistry.melt_activity import MELT_OXIDE_CATIONS_PER_FORMULA
    from simulator.diagnostic_helpers.binary_pot_battery import (
        composition_kg_and_mol,
    )

    composition_wt_pct = feedstock.get("composition_wt_pct", {})
    if not isinstance(composition_wt_pct, Mapping):
        raise TypeError("feedstock composition_wt_pct must be a mapping")

    selected_wt_pct: dict[str, float] = {}
    excluded_feedstock_keys: list[dict[str, Any]] = []
    for oxide, raw_wt_pct in sorted(
        composition_wt_pct.items(), key=lambda item: str(item[0])
    ):
        key = str(oxide)
        wt_pct = float(raw_wt_pct)
        if key not in MELT_OXIDE_CATIONS_PER_FORMULA:
            excluded_feedstock_keys.append(
                {
                    "key": key,
                    "wt_pct": wt_pct,
                    "reason": (
                        "not in MELT_OXIDE_CATIONS_PER_FORMULA; excluded from "
                        "the oxide-only analytical melt input"
                    ),
                }
            )
        elif wt_pct <= 0.0:
            excluded_feedstock_keys.append(
                {
                    "key": key,
                    "wt_pct": wt_pct,
                    "reason": "non-positive wt%; excluded from the analytical melt input",
                }
            )
        else:
            selected_wt_pct[key] = wt_pct

    batch_kg, batch_mol = composition_kg_and_mol(selected_wt_pct)
    scale = FEEDSTOCK_MASS_KG
    composition_kg = {key: value * scale for key, value in batch_kg.items()}
    composition_mol = {key: value * scale for key, value in batch_mol.items()}
    selection = {
        "source": "data/feedstocks.yaml composition_wt_pct",
        "selection_rule": (
            "pass only positive keys in MELT_OXIDE_CATIONS_PER_FORMULA; "
            "all excluded source keys and reasons are listed here"
        ),
        "source_feedstock_keys": sorted(str(key) for key in composition_wt_pct),
        "selected_feedstock_keys": sorted(selected_wt_pct),
        "selected_composition_wt_pct": _normalize(selected_wt_pct),
        "excluded_feedstock_keys": excluded_feedstock_keys,
        "conversion_owner": (
            "simulator.diagnostic_helpers.binary_pot_battery.composition_kg_and_mol"
        ),
        "owner_batch_mass_kg": 1.0,
        "scaled_to_feedstock_mass_kg": scale,
        "composition_kg": _normalize(composition_kg),
        "composition_mol": _normalize(composition_mol),
    }
    return composition_kg, selection


def _capture_oxide_activity_bridge_case(
    *,
    feedstock_key: str,
    composition_wt_pct: Mapping[str, float],
    temperature_K: float,
    oxygen: Mapping[str, float],
    vapor_pressure_data: Any,
) -> dict[str, Any]:
    from engines.alphamelts.domain import DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    from simulator.chemistry.melt_activity import (
        _activity_corrected_pressure_Pa,
        _table_pressure_Pa,
        predict_oxide_activity_vapour,
    )

    result = predict_oxide_activity_vapour(
        "Fe",
        composition_wt_pct,
        temperature_K,
        oxygen["transport_pO2_bar"],
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    helpers: dict[str, Any]
    if result.refusal_reason is not None or result.pressure_Pa is None:
        not_called = f"typed:not_called:{result.refusal_reason}"
        helpers = {
            "activity_corrected": {"outcome": not_called},
            "table": {"outcome": not_called},
        }
    else:
        assert result.species_key is not None and result.activity is not None
        helper_args = (
            result.species_key,
            temperature_K,
            oxygen["transport_pO2_bar"],
            result.activity,
            vapor_pressure_data,
        )
        helpers = {}
        for name, helper in (
            ("activity_corrected", _activity_corrected_pressure_Pa),
            ("table", _table_pressure_Pa),
        ):
            try:
                pressure, band = helper(*helper_args)
            except Exception as exc:
                helpers[name] = {"outcome": _typed_exception(exc)}
            else:
                helpers[name] = {
                    "pressure_Pa": pressure,
                    "temperature_band_K": band,
                }

    return {
        "input": {
            **_input_record(
                feedstock_key,
                temperature_K,
                oxygen,
                {},
            ),
            "composition_wt_pct": _normalize(composition_wt_pct),
            "species": "Fe",
            "original_reason": "silicate_window",
        },
        "result": _normalize(result),
        "pressure_helpers": helpers,
    }


def _capture_oxide_activity_bridge_refusals() -> dict[str, Any]:
    from engines.alphamelts.domain import DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    from simulator.chemistry.melt_activity import predict_oxide_activity_vapour

    cases = {
        "no_temperature": ("Fe", {"FeO": 100.0}, 0.0, 1.0e-6),
        "no_usable_composition": ("Fe", {}, 2000.0, 1.0e-6),
        "no_vapour_pressure_row": (
            "Sr",
            {"SrO": 40.0, "Al2O3": 60.0},
            2000.0,
            1.0e-6,
        ),
        "missing_pO2": ("Fe", {"FeO": 100.0}, 2000.0, None),
        "non_numeric_pO2": ("Fe", {"FeO": 100.0}, 2000.0, 0.0),
    }
    observations: dict[str, Any] = {}
    for name, (species, composition, temperature_K, pO2_bar) in cases.items():
        result = predict_oxide_activity_vapour(
            species,
            composition,
            temperature_K,
            pO2_bar,
            original_reason="forbidden_species",
            certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
        )
        observations[name] = {
            "input": {
                "species": species,
                "composition_wt_pct": composition,
                "temperature_K": temperature_K,
                "pO2_bar": pO2_bar,
            },
            "typed_reason": result.refusal_reason or "typed:admitted",
            "result": _normalize(result),
        }
    return observations


def _capture_bridge_reason_cases() -> dict[str, Any]:
    from simulator.chemistry.melt_activity import (
        oxide_activity_vapour_bridge_reason,
    )

    guard_prefix = (
        "oxygen_balance_no_admitted_bracket: no admitted starting cell in "
        "log10(pO2/bar) range [-30, 0]; last_admitted_pO2_bar=none; "
        "starting-cell guard refusals: "
    )
    mixed_detail = (
        guard_prefix + "gate_refused_in_adapter: forbidden_species: 20, "
        "engine_crash: subprocess_died: 11"
    )
    forbidden_detail = (
        guard_prefix + "gate_refused_in_adapter: forbidden_species: 31"
    )
    binary_crash_detail = (
        guard_prefix + "engine_crash: subprocess_cao_sio2_binary_crash: 31"
    )
    subprocess_died_detail = guard_prefix + "engine_crash: subprocess_died: 31"
    cases = {
        "admit_silicate_window": {
            "refusal_reason": "gate_refused_in_adapter",
            "engine_reason": "silicate_window",
            "detail": None,
        },
        "admit_forbidden_species": {
            "refusal_reason": "gate_refused_in_adapter",
            "engine_reason": "forbidden_species",
            "detail": None,
        },
        "admit_binary_crash": {
            "refusal_reason": "engine_crash",
            "engine_reason": "subprocess_cao_sio2_binary_crash",
            "detail": None,
        },
        "admit_silicate_window_from_bracket": {
            "refusal_reason": (
                "oxygen_balance_no_admitted_bracket:silicate_window_refusal"
            ),
            "engine_reason": None,
            "detail": None,
        },
        "admit_guarded_forbidden_species": {
            "refusal_reason": "oxygen_balance_no_admitted_bracket",
            "engine_reason": None,
            "detail": forbidden_detail,
        },
        "admit_guarded_binary_crash": {
            "refusal_reason": (
                "oxygen_balance_no_admitted_bracket:engine_domain_crash"
            ),
            "engine_reason": None,
            "detail": binary_crash_detail,
        },
        "refuse_unrecognized_engine_reason": {
            "refusal_reason": "engine_crash",
            "engine_reason": "subprocess_died",
            "detail": None,
        },
        "refuse_mixed_starting_cells": {
            "refusal_reason": "oxygen_balance_no_admitted_bracket",
            "engine_reason": None,
            "detail": mixed_detail,
        },
        "refuse_unrecognized_guard_reason": {
            "refusal_reason": (
                "oxygen_balance_no_admitted_bracket:engine_domain_crash"
            ),
            "engine_reason": None,
            "detail": subprocess_died_detail,
        },
        "refuse_unrecognized_reason": {
            "refusal_reason": "gate_refused_in_adapter",
            "engine_reason": "major_oxide_sum",
            "detail": None,
        },
    }
    observations: dict[str, Any] = {}
    for name, inputs in cases.items():
        reason = oxide_activity_vapour_bridge_reason(**inputs)
        observations[name] = {
            "input": inputs,
            "admitted": reason is not None,
            "typed_reason": reason or "typed:no_bridge_admission",
        }
    return observations


def _capture_battery_scorer_bridge_rows() -> dict[str, Any]:
    from simulator.battery.enums import Engine
    from simulator.battery.score import (
        _bench_for_score,
        load_score_context,
        predict_with_engine,
    )
    import simulator.melt_backend.alphamelts as alphamelts

    context = load_score_context(
        REPO_ROOT,
        sources=(
            "shornikov-2020-cao-tio2-melts",
            "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement",
        ),
    )
    launch_attempts: list[None] = []
    original_launch = alphamelts._run_alphamelts_subprocess

    def block_launch(*_args: Any, **_kwargs: Any) -> Any:
        launch_attempts.append(None)
        raise AssertionError("MELTS launched during bridge baseline capture")

    alphamelts._run_alphamelts_subprocess = block_launch
    rows: dict[str, Any] = {}
    try:
        for observation_id in BRIDGE_SCORER_OBSERVATION_IDS:
            matches = [
                row
                for row in context.observations.values()
                if row.observation_id == observation_id
            ]
            if len(matches) != 1:
                raise AssertionError(
                    f"expected one scorer observation for {observation_id!r}, "
                    f"got {len(matches)}"
                )
            row = matches[0]
            experiment = context.experiments[row.experiment_id]
            prediction = predict_with_engine(
                Engine.ALPHAMELTS,
                row,
                experiment=experiment,
                bench=_bench_for_score(experiment, context.benches),
            )
            call_evidence = str(prediction.execution.call_evidence or "")
            if not call_evidence.startswith("oxide_activity_vapour_bridge:"):
                raise AssertionError(
                    f"battery scorer missed the bridge for {observation_id!r}: "
                    f"{call_evidence}"
                )
            rows[observation_id] = _normalize(vars(prediction))
    finally:
        alphamelts._run_alphamelts_subprocess = original_launch

    if launch_attempts:
        raise AssertionError("battery scorer attempted to launch MELTS")
    return {
        "melts_launch_attempt_count": len(launch_attempts),
        "rows": rows,
    }


def _case_id(feedstock_key: str, label: str) -> str:
    return f"{feedstock_key}|{label}"


def _activity_inventory_sample(
    snapshot: Any,
    species_id: str,
    parent_moles: float,
) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        return {
            "parent_oxide_mol": parent_moles,
            "outcome": "typed:activity_inventory_path_not_reported",
        }
    if "outcome" in snapshot:
        return {
            "parent_oxide_mol": parent_moles,
            "outcome": snapshot["outcome"],
        }
    pressures = snapshot.get("pressures_Pa", {})
    activities = snapshot.get("activities", {})
    omissions = snapshot.get("omissions", {})
    pressure = pressures.get(species_id) if isinstance(pressures, Mapping) else None
    if pressure is None:
        omission = omissions.get(species_id) if isinstance(omissions, Mapping) else None
        pressure = (
            f"omitted:{json.dumps(_normalize(omission), sort_keys=True)}"
            if omission is not None
            else "omitted:no_pressure_record"
        )
    activity = activities.get(species_id) if isinstance(activities, Mapping) else None
    return {
        "parent_oxide_mol": parent_moles,
        "activity": activity if activity is not None else "typed:activity_not_reported",
        "pressure_Pa": pressure,
    }


def _effective_activity_exponent(samples: Sequence[Mapping[str, Any]]) -> float | str:
    if len(samples) != 2:
        return "typed:insufficient_numeric_pair"
    first, second = samples
    numeric_fields = ("activity", "pressure_Pa")
    if any(
        not isinstance(sample.get(field), (float, int))
        or isinstance(sample.get(field), bool)
        or sample[field] <= 0.0
        for sample in samples
        for field in numeric_fields
    ):
        return "typed:insufficient_numeric_pair"
    if first["activity"] == second["activity"]:
        return "typed:unchanged_activity_pair"
    return math.log(second["pressure_Pa"] / first["pressure_Pa"]) / math.log(
        second["activity"] / first["activity"]
    )


def _capture_fallback_inventory_sample(
    sim: Any,
    composition_mol: Mapping[str, float],
    *,
    temperature_K: float,
) -> dict[str, Any]:
    from simulator.state import MOLAR_MASS

    ledger = sim.atom_ledger
    original_project = ledger.project_account_mol
    old_composition_kg = dict(sim.melt.composition_kg)
    old_total_mass_kg = sim.melt.total_mass_kg
    composition_kg = {
        oxide: float(moles) * float(MOLAR_MASS[oxide]) / 1000.0
        for oxide, moles in composition_mol.items()
        if oxide in MOLAR_MASS and float(moles) > 0.0
    }

    def project_inventory_composition(account: str) -> dict[str, float]:
        if account == "process.cleaned_melt":
            return dict(composition_mol)
        return original_project(account)

    ledger.project_account_mol = project_inventory_composition
    sim.melt.composition_kg = composition_kg
    sim.melt.update_total_mass()
    try:
        captured = _capture_fallback_via_simulator_refresh(
            sim,
            temperature_K=temperature_K,
            oxygen=STANDARD_OXYGEN,
        )
        return captured.get("fallback", {"outcome": captured.get("entrypoint_outcome")})
    finally:
        del ledger.project_account_mol
        sim.melt.composition_kg = old_composition_kg
        sim.melt.total_mass_kg = old_total_mass_kg


def _provider_hot_train_gate(catalog: Any, species_id: str) -> dict[str, Any]:
    from simulator.vapour_rail.catalog import HotTrainInapplicable

    try:
        catalog.assert_hot_train_applicable(
            species_id,
            process_phase="hot_train",
        )
    except HotTrainInapplicable as exc:
        return {
            "outcome": "refused",
            "type": type(exc).__name__,
            "refusal_code": exc.refusal_code,
            "detail": exc.refusal_detail,
        }
    return {"outcome": "allowed"}


def _collect_activity_exponent_inventory(
    vapor_pressure_data: Any,
    feedstocks_data: Mapping[str, Any],
    setpoints_data: Mapping[str, Any],
) -> list[dict[str, Any]]:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    catalog_payload = getattr(vapor_pressure_data, "catalog_payload", None)
    if not isinstance(catalog_payload, Mapping):
        raise RuntimeError("schema-v2 vapor-pressure catalog payload is unavailable")
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    catalog = provider._vapour_rail_catalog
    fallback_sim, _ = _build_baseline_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    fallback_sim.backend = None
    records: list[dict[str, Any]] = []

    for family_id, family in sorted(catalog_payload["families"].items()):
        species_rows = family["physical_properties"]["species"]
        for species_id, row in sorted(species_rows.items()):
            raw_exponent = row.get("oxide_activity_exponent")
            if raw_exponent is None or float(raw_exponent) == 1.0:
                continue
            exponent = float(raw_exponent)
            parent_oxide = str(row.get("parent_oxide") or "")
            if not parent_oxide:
                legacy_row = (
                    provider._vapor_pressure_data.get("oxide_vapors", {}).get(species_id)
                    or provider._vapor_pressure_data.get("metals", {}).get(species_id)
                    or {}
                )
                parent_oxide = str(legacy_row.get("parent_oxide") or "")
            if not parent_oxide:
                raise RuntimeError(f"{species_id}: declared exponent has no parent oxide")

            first_moles = max(
                float(ACTIVITY_INVENTORY_BASE_MOL.get(parent_oxide, 0.0)),
                0.05,
            )
            second_moles = first_moles / 2.0
            path_samples: dict[str, list[dict[str, Any]]] = {
                "fallback": [],
                "provider": [],
            }
            for parent_moles in (first_moles, second_moles):
                composition = dict(ACTIVITY_INVENTORY_BASE_MOL)
                composition[parent_oxide] = parent_moles
                provider_result = _capture_provider(
                    provider,
                    account_mol=composition,
                    species_formula_registry=fallback_sim.species_formula_registry,
                    temperature_K=ACTIVITY_INVENTORY_TEMPERATURE_K,
                    oxygen=STANDARD_OXYGEN,
                )
                path_samples["provider"].append(
                    _activity_inventory_sample(provider_result, species_id, parent_moles)
                )
                fallback_result = _capture_fallback_inventory_sample(
                    fallback_sim,
                    composition,
                    temperature_K=ACTIVITY_INVENTORY_TEMPERATURE_K,
                )
                path_samples["fallback"].append(
                    _activity_inventory_sample(fallback_result, species_id, parent_moles)
                )

            records.append(
                {
                    "row_id": species_id,
                    "family_id": family_id,
                    "parent_oxide": parent_oxide,
                    "declared_activity_exponent": exponent,
                    "paths": {
                        "fallback": {
                            "samples": path_samples["fallback"],
                            "effective_exponent": _effective_activity_exponent(
                                path_samples["fallback"]
                            ),
                        },
                        "provider": {
                            "samples": path_samples["provider"],
                            "effective_exponent": _effective_activity_exponent(
                                path_samples["provider"]
                            ),
                        },
                    },
                    "provider_hot_train_gate": _provider_hot_train_gate(
                        catalog,
                        species_id,
                    ),
                    "temperature_K": ACTIVITY_INVENTORY_TEMPERATURE_K,
                }
            )
    return records


def _species_observation(snapshot: Mapping[str, Any], species_id: str) -> dict[str, Any]:
    pressures = snapshot.get("pressures_Pa", {})
    activities = snapshot.get("activities", {})
    sources = snapshot.get("sources", {})
    numerator_provenance = snapshot.get(
        "vapor_pressure_numerator_provenance_sha256_by_species", {}
    )
    activity_provenance = snapshot.get("activity_provenance_sha256_by_species", {})
    pressure = pressures.get(species_id)
    if pressure is None:
        pressure = f"omitted:{json.dumps(snapshot.get('omissions', {}).get(species_id, 'no_pressure_record'), sort_keys=True)}"
    return {
        "pressure_Pa": pressure,
        "activity": activities.get(species_id, "typed:activity_not_reported"),
        "source": sources.get(species_id, "typed:source_not_reported"),
        "vapor_pressure_numerator_provenance": numerator_provenance.get(
            species_id,
            "typed:vapor_pressure_numerator_provenance_not_reported",
        ),
        "activity_provenance": activity_provenance.get(
            species_id,
            "typed:activity_provenance_not_reported",
        ),
    }


def _pressure_maps_differ(left: Any, right: Any) -> bool | str:
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return "typed:one_path_has_no_numeric_pressure_map"
    if set(left) != set(right):
        return True
    return any(left[key] != right[key] for key in left)


def _openimcc_identity() -> dict[str, Any]:
    try:
        distribution_version = importlib.metadata.version("openimcc")
    except importlib.metadata.PackageNotFoundError:
        distribution_version = "typed:distribution_not_installed"

    try:
        from simulator.diagnostic_helpers.binary_pot_battery import (
            _OpenImccBatteryBackend,
        )

        backend_identity = _OpenImccBatteryBackend("openimcc")._identity
    except Exception as exc:  # Capture optional-package absence as a typed result.
        backend_identity = f"typed:{type(exc).__name__}"
    return {
        "distribution_version": distribution_version,
        "battery_bridge_identity": _normalize(backend_identity),
    }


def _generation_revision() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError:
        return "typed:git_revision_unavailable"
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return "typed:git_revision_unavailable"


def _baseline_generation_revision() -> str:
    """Keep the existing baseline's source revision stable during extension."""

    try:
        payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _generation_revision()
    generation = payload.get("generation")
    revision = generation.get("revision") if isinstance(generation, Mapping) else None
    if payload.get("green_sha") == GREEN_SHA and isinstance(revision, str):
        return revision
    return _generation_revision()


def _repeated_blob_counts(payload: Any, field_name: str) -> dict[str, int]:
    counts: dict[str, int] = {}

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                if key == field_name and isinstance(item, Mapping):
                    encoded = _canonical_json(item)
                    if len(encoded.encode("utf-8")) > 1024:
                        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                        counts[digest] = counts.get(digest, 0) + 1
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)

    visit(payload)
    return counts


def _replace_repeated_blobs(
    payload: Any,
    *,
    field_name: str,
    counts: Mapping[str, int],
    blob_table: dict[str, Any],
) -> Any:
    if isinstance(payload, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in sorted(payload.items(), key=lambda pair: str(pair[0])):
            value = _replace_repeated_blobs(
                item,
                field_name=field_name,
                counts=counts,
                blob_table=blob_table,
            )
            if key == field_name and isinstance(value, Mapping):
                encoded = _canonical_json(value)
                if len(encoded.encode("utf-8")) > 1024:
                    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                    if counts.get(digest, 0) > 1:
                        blob_table[digest] = _normalize(value)
                        value = {"sha256_ref": digest}
            normalized[str(key)] = value
        return normalized
    if isinstance(payload, (list, tuple)):
        return [
            _replace_repeated_blobs(
                item,
                field_name=field_name,
                counts=counts,
                blob_table=blob_table,
            )
            for item in payload
        ]
    return _normalize(payload)


def _deduplicate_diagnostic_blobs(payload: Mapping[str, Any]) -> dict[str, Any]:
    blob_table: dict[str, Any] = {}
    result: Any = payload
    for field_name in (
        "composition_projection_classification",
        "high_t_melt_activity",
    ):
        counts = _repeated_blob_counts(result, field_name)
        result = _replace_repeated_blobs(
            result,
            field_name=field_name,
            counts=counts,
            blob_table=blob_table,
        )
    if blob_table:
        result["deduplicated_diagnostics"] = {
            digest: blob_table[digest] for digest in sorted(blob_table)
        }
    return result


def collect_baselines() -> dict[str, Any]:
    """Run each real path independently and return JSON-compatible records."""
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.ellingham_graph import (
        _load_default_vapor_pressure_data,
    )
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _InternalAnalyticalBatteryBackend,
    )

    vapor_pressure_data = _load_yaml("vapor_pressures.yaml")
    feedstocks_data = _load_yaml("feedstocks.yaml")
    setpoints_data = _load_yaml("setpoints.yaml")
    fallback_cases: dict[str, Any] = {}
    provider_cases: dict[str, Any] = {}
    battery_cases: dict[str, Any] = {}
    oxide_activity_bridge_grid: dict[str, Any] = {}
    compositions: dict[str, Any] = {}
    battery_compositions: dict[str, dict[str, float]] = {}
    battery_backends: dict[str, Any] = {}
    matrix_case_ids: dict[str, dict[str, str]] = {}

    for feedstock_key in FEEDSTOCKS:
        sim, additives_kg = _build_baseline_sim(
            feedstock_key,
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
        )
        # The absent-backend branch enters the real internal-analytical fallback.
        sim.backend = None
        account_mol = dict(
            sim.atom_ledger.mol_by_account().get("process.cleaned_melt", {})
        )
        account_kg = dict(
            sim.atom_ledger.kg_by_account().get("process.cleaned_melt", {})
        )
        compositions[feedstock_key] = {
            "process.cleaned_melt_mol": _normalize(account_mol),
            "process.cleaned_melt_kg": _normalize(account_kg),
        }
        compositions[feedstock_key]["feedstock_additives_kg"] = _normalize(
            additives_kg
        )
        battery_composition_kg, battery_composition_selection = (
            _battery_oxide_composition(feedstocks_data[feedstock_key])
        )
        battery_compositions[feedstock_key] = battery_composition_kg
        compositions[feedstock_key]["battery_oxide_selection"] = (
            battery_composition_selection
        )
        provider = BuiltinVaporPressureProvider(vapor_pressure_data)
        battery_backend = _InternalAnalyticalBatteryBackend()
        battery_backends[feedstock_key] = battery_backend
        matrix_case_ids[feedstock_key] = {}

        for label, temperature_K in TEMPERATURE_CASES_K:
            case_id = _case_id(feedstock_key, label)
            matrix_case_ids[feedstock_key][label] = case_id
            case_input = _input_record(
                feedstock_key,
                temperature_K,
                STANDARD_OXYGEN,
                additives_kg,
            )
            fallback_cases[case_id] = {
                "input": case_input,
                **_capture_fallback_via_simulator_refresh(
                    sim,
                    temperature_K=temperature_K,
                    oxygen=STANDARD_OXYGEN,
                ),
            }
            provider_cases[case_id] = {
                "input": case_input,
                "result": _capture_provider(
                    provider,
                    account_mol=account_mol,
                    species_formula_registry=sim.species_formula_registry,
                    temperature_K=temperature_K,
                    oxygen=STANDARD_OXYGEN,
                ),
            }
            battery_cases[case_id] = {
                "input": {
                    **case_input,
                    "battery_composition_source": (
                        "data/feedstocks.yaml composition_wt_pct; see the "
                        "explicit oxide-only selection in inputs.compositions"
                    ),
                    "battery_composition_kg": _normalize(
                        battery_composition_kg
                    ),
                },
                "result": _capture_battery_point(
                    battery_backend,
                    composition_kg=battery_composition_kg,
                    temperature_K=temperature_K,
                    oxygen=STANDARD_OXYGEN,
                ),
            }
    split_case_id = _case_id("lunar_mare_low_ti", "split_oxygen_1600C")
    mare_sim, mare_additives_kg = _build_baseline_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    mare_sim.backend = None
    mare_account_mol = dict(
        mare_sim.atom_ledger.mol_by_account().get("process.cleaned_melt", {})
    )
    mare_battery_composition_kg = battery_compositions["lunar_mare_low_ti"]
    split_input = _input_record(
        "lunar_mare_low_ti",
        1873.15,
        SPLIT_OXYGEN,
        mare_additives_kg,
    )
    fallback_cases[split_case_id] = {
        "input": split_input,
        **_capture_fallback_via_simulator_refresh(
            mare_sim,
            temperature_K=1873.15,
            oxygen=SPLIT_OXYGEN,
        ),
    }
    provider_cases[split_case_id] = {
        "input": split_input,
        "result": _capture_provider(
            BuiltinVaporPressureProvider(vapor_pressure_data),
            account_mol=mare_account_mol,
            species_formula_registry=mare_sim.species_formula_registry,
            temperature_K=1873.15,
            oxygen=SPLIT_OXYGEN,
        ),
    }
    battery_cases[split_case_id] = {
        "input": {
            **split_input,
            "battery_composition_source": (
                "data/feedstocks.yaml composition_wt_pct; see the "
                "explicit oxide-only selection in inputs.compositions"
            ),
            "battery_composition_kg": _normalize(
                mare_battery_composition_kg
            ),
        },
        "result": _capture_battery_point(
            battery_backends["lunar_mare_low_ti"],
            composition_kg=mare_battery_composition_kg,
            temperature_K=1873.15,
            oxygen=SPLIT_OXYGEN,
        ),
    }
    fe_omitted_oxygen_observation = _capture_fe_omitted_oxygen_observation(
        BuiltinVaporPressureProvider(vapor_pressure_data),
        mare_sim.species_formula_registry,
    )
    cleaned_melt_ag_refusal = {
        "label": "cleaned-melt inventory with trace Ag refused by the battery adapter",
        "feedstock_key": "lunar_mare_low_ti",
        "temperature_K": 1873.15,
        "composition_kg": _normalize(
            mare_sim.atom_ledger.kg_by_account().get("process.cleaned_melt", {})
        ),
        "result": _capture_cleaned_melt_ag_refusal(
            mare_sim.atom_ledger.kg_by_account().get("process.cleaned_melt", {}),
            temperature_K=1873.15,
            oxygen=STANDARD_OXYGEN,
        ),
    }
    pseudo_case_id = matrix_case_ids["lunar_mare_low_ti"]["pseudo_fit_1600C"]
    catalog_payload = getattr(vapor_pressure_data, "catalog_payload", {})
    fit_target = None
    if isinstance(catalog_payload, Mapping):
        for family in catalog_payload.get("families", {}).values():
            row = family.get("physical_properties", {}).get("species", {}).get("Fe")
            if row is not None:
                fit_target = row.get("pressure_models", [{}])[0].get("fit_target")
                break
    pseudo_fit_observation = {
        "case_id": pseudo_case_id,
        "species": "Fe",
        "fit_target": fit_target or "typed:fit_target_not_found",
        "fallback": _species_observation(
            fallback_cases[pseudo_case_id]["fallback"], "Fe"
        ),
        "provider": _species_observation(
            provider_cases[pseudo_case_id]["result"], "Fe"
        ),
    }

    hot_case_id = matrix_case_ids["lunar_mare_low_ti"]["hot_pass_low"]
    hot_case = fallback_cases[hot_case_id]
    furnace_pressures = hot_case["fallback"].get("pressures_Pa", {})
    leaderboard = hot_case["simulator_refresh"]
    leaderboard_pressures = (
        leaderboard.get("pressures_Pa", {})
        if isinstance(leaderboard, Mapping)
        else {}
    )
    divergence = _pressure_maps_differ(furnace_pressures, leaderboard_pressures)
    if isinstance(divergence, bool):
        comparison = "different" if divergence else "same"
    else:
        comparison = divergence
    refresh_diagnostic = hot_case.get("refresh_diagnostic", {})
    hot_provider_result = provider_cases[hot_case_id]["result"]
    openimcc_identity = _openimcc_identity()
    openimcc_outcome = {
        "installed_identity": openimcc_identity,
        "furnace_default_selection": hot_case["fallback"].get(
            "high_t_melt_activity", "typed:high_t_melt_activity_not_reported"
        ),
        "simulator_refresh_selection": refresh_diagnostic.get(
            "high_t_melt_activity", "typed:high_t_melt_activity_not_reported"
        ),
        "provider_dispatch_selection": hot_provider_result.get(
            "high_t_melt_activity", "typed:high_t_melt_activity_not_reported"
        ),
    }
    activity_exponent_inventory = _collect_activity_exponent_inventory(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    bridge_vapor_pressure_data = _load_default_vapor_pressure_data()
    for feedstock_key in FEEDSTOCKS:
        composition_wt_pct = compositions[feedstock_key][
            "battery_oxide_selection"
        ]["selected_composition_wt_pct"]
        for label, temperature_K in TEMPERATURE_CASES_K:
            case_id = _case_id(feedstock_key, label)
            oxide_activity_bridge_grid[case_id] = (
                _capture_oxide_activity_bridge_case(
                    feedstock_key=feedstock_key,
                    composition_wt_pct=composition_wt_pct,
                    temperature_K=temperature_K,
                    oxygen=STANDARD_OXYGEN,
                    vapor_pressure_data=bridge_vapor_pressure_data,
                )
            )
    oxide_activity_bridge_grid[split_case_id] = (
        _capture_oxide_activity_bridge_case(
            feedstock_key="lunar_mare_low_ti",
            composition_wt_pct=compositions["lunar_mare_low_ti"][
                "battery_oxide_selection"
            ]["selected_composition_wt_pct"],
            temperature_K=1873.15,
            oxygen=SPLIT_OXYGEN,
            vapor_pressure_data=bridge_vapor_pressure_data,
        )
    )
    oxide_activity_bridge = {
        "grid_cases": oxide_activity_bridge_grid,
        "refusal_cases": _capture_oxide_activity_bridge_refusals(),
        "bridge_reason_cases": _capture_bridge_reason_cases(),
        "battery_scorer_rows": _capture_battery_scorer_bridge_rows(),
    }
    evaporation_flux_consumer = _capture_evaporation_flux_consumer(
        mare_sim,
        temperature_K=1873.15,
        oxygen=STANDARD_OXYGEN,
    )

    return _deduplicate_diagnostic_blobs({
        "green_sha": GREEN_SHA,
        "generation": {
            "revision": _baseline_generation_revision(),
            "openimcc_identity": openimcc_identity,
        },
        "float_comparison": {
            "relative_tolerance": 1e-12,
            "absolute_pressure_floor_Pa": ABSOLUTE_PRESSURE_FLOOR_PA,
            "absolute_non_pressure_floor": 1e-15,
        },
        "provenance_representation": (
            "separate sha256 digests per species for each provenance surface present"
        ),
        "warning_representation": "complete warning strings; duplicates retained",
        "inputs": {
            "feedstocks": list(FEEDSTOCKS),
            "feedstock_mass_kg": FEEDSTOCK_MASS_KG,
            "temperature_cases_K": [
                {"label": label, "temperature_K": temperature_K}
                for label, temperature_K in TEMPERATURE_CASES_K
            ],
            "pressure_bar": PRESSURE_BAR,
            "standard_oxygen": STANDARD_OXYGEN,
            "split_oxygen": SPLIT_OXYGEN,
            "split_oxygen_case_id": split_case_id,
            "feedstock_additives_kg": {
                key: value.get("feedstock_additives_kg", {})
                for key, value in compositions.items()
            },
            "compositions": compositions,
            "activity_exponent_inventory": {
                "temperature_K": ACTIVITY_INVENTORY_TEMPERATURE_K,
                "base_composition_mol": ACTIVITY_INVENTORY_BASE_MOL,
                "changed_parent_oxide_amount": "first amount and one half of first amount",
            },
            "high_t_activity_control": "not supplied; production default selection",
        },
        "fallback_cases": fallback_cases,
        "provider_cases": provider_cases,
        "battery_cases": battery_cases,
        "oxide_activity_vapour_bridge": oxide_activity_bridge,
        "evaporation_flux_consumer": evaporation_flux_consumer,
        "battery_cleaned_melt_ag_refusal": cleaned_melt_ag_refusal,
        "fe_omitted_oxygen_observation": fe_omitted_oxygen_observation,
        "activity_exponent_inventory": activity_exponent_inventory,
        "pseudo_fit_observation": pseudo_fit_observation,
        "above_1950K_divergence": {
            "input": hot_case["input"],
            "furnace_default": _species_map_snapshot(hot_case["fallback"]),
            "leaderboard_path": _species_map_snapshot(leaderboard),
            "comparison": comparison,
            "openimcc_outcome": openimcc_outcome,
        },
    })


def _species_map_snapshot(snapshot: Any) -> Any:
    if isinstance(snapshot, Mapping):
        return {
            "status": snapshot.get("status", snapshot.get("outcome", "unknown")),
            "pressures_Pa": snapshot.get("pressures_Pa", "typed:pressure_map_not_reported"),
            "sources": snapshot.get("sources", {}),
            "source_authority_level_by_species": snapshot.get(
                "source_authority_level_by_species", {}
            ),
            "vapor_pressure_numerator_provenance_sha256_by_species": snapshot.get(
                "vapor_pressure_numerator_provenance_sha256_by_species", {}
            ),
            "activity_provenance_sha256_by_species": snapshot.get(
                "activity_provenance_sha256_by_species", {}
            ),
            "warnings": snapshot.get("warnings", []),
            "notice_flags": snapshot.get("notice_flags", {}),
        }
    return {"outcome": "typed:pressure_snapshot_not_reported"}


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _reproducible_payload() -> dict[str, Any]:
    outputs: list[str] = []
    for seed in ("101", "202"):
        environment = dict(os.environ)
        environment["PYTHONHASHSEED"] = seed
        output = subprocess.check_output(
            [sys.executable, str(Path(__file__).resolve()), "--stdout"],
            cwd=REPO_ROOT,
            env=environment,
            text=True,
        )
        outputs.append(output)
    if outputs[0] != outputs[1]:
        raise RuntimeError(
            "openvapour baselines differ across PYTHONHASHSEED=101 and 202"
        )
    return json.loads(outputs[0])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=FIXTURE_PATH)
    parser.add_argument("--stdout", action="store_true")
    parser.add_argument("--check-reproducibility", action="store_true")
    args = parser.parse_args()

    if args.stdout:
        print(_json_text(collect_baselines()), end="")
        return 0
    payload = _reproducible_payload() if args.check_reproducibility else collect_baselines()
    args.output.write_text(_json_text(payload), encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
