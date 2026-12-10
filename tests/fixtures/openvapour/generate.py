"""Generate the independent green baselines for the openvapour split."""

from __future__ import annotations

import argparse
import importlib.util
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

GREEN_SHA = "ea3a00eb558b244780c8a8220c0163d70b818d1b"
FIXTURE_PATH = Path(__file__).with_name("baseline.json")
FEEDSTOCK_MASS_KG = 1000.0
FEEDSTOCKS = (
    "lunar_mare_low_ti",
    "lunar_highland",
    "mars_basalt",
    "ci_carbonaceous_chondrite",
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
    "P2O5": 0.05,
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
    if isinstance(warnings, (set, frozenset)):
        warnings = sorted(warnings, key=str)
    notices_flags = {
        key: value
        for key, value in diagnostic.items()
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
    return {
        "status": _normalize(getattr(result, "status", diagnostic.get("status", "unknown"))),
        "pressures_Pa": _normalize(pressures or {}),
        "activities": _normalize(activities or {}),
        "omissions": _normalize(diagnostic.get("below_reporting_threshold_omissions", {})),
        "warnings": _normalize(sorted(list(warnings), key=str)),
        "notice_flags": _normalize(notices_flags),
        "sources": _normalize(sources or {}),
        "activity_provenance": _normalize(diagnostic.get("activity_provenance", {})),
        "provenance_by_species": _normalize(
            diagnostic.get("vapor_pressure_numerator_provenance")
            or diagnostic.get("activity_provenance", {})
        ),
    }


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
    from tests.chemistry.conftest import _build_sim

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
    high_t_activity = _normalize(getattr(sim, "_last_high_t_melt_activity", {}))
    return {
        "fallback": captured.get("fallback", {"outcome": "fallback_not_reached"}),
        "simulator_refresh": refreshed,
        "entrypoint_outcome": outcome,
        "refresh_diagnostic": diagnostic,
        "high_t_melt_activity": high_t_activity,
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
    core: Any,
    *,
    composition_kg: Mapping[str, float],
    temperature_K: float,
    oxygen: Mapping[str, float],
) -> dict[str, Any]:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
        _internal_analytical_vapor_pressure_adapter,
    )

    try:
        result = _internal_analytical_vapor_pressure_adapter(
            core=core,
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


def _case_id(feedstock_key: str, label: str) -> str:
    return f"{feedstock_key}|{label}"


def _collect_activity_exponent_inventory(vapor_pressure_data: Any) -> list[dict[str, Any]]:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    catalog_payload = getattr(vapor_pressure_data, "catalog_payload", None)
    if not isinstance(catalog_payload, Mapping):
        raise RuntimeError("schema-v2 vapor-pressure catalog payload is unavailable")
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    catalog = provider._vapour_rail_catalog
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
            samples: list[dict[str, Any]] = []
            for parent_moles in (first_moles, second_moles):
                composition = dict(ACTIVITY_INVENTORY_BASE_MOL)
                composition[parent_oxide] = parent_moles
                result = _capture_provider(
                    provider,
                    account_mol=composition,
                    species_formula_registry={},
                    temperature_K=ACTIVITY_INVENTORY_TEMPERATURE_K,
                    oxygen=STANDARD_OXYGEN,
                )
                if "outcome" in result:
                    samples.append({"outcome": result["outcome"]})
                    continue
                pressure = result["pressures_Pa"].get(species_id)
                activity = result["activities"].get(species_id)
                if pressure is None:
                    omission = result["omissions"].get(species_id)
                    pressure = (
                        f"omitted:{json.dumps(omission, sort_keys=True)}"
                        if omission is not None
                        else "omitted:no_pressure_record"
                    )
                if activity is None:
                    activity = "typed:activity_not_reported"
                samples.append(
                    {
                        "parent_oxide_mol": parent_moles,
                        "activity": activity,
                        "pressure_Pa": pressure,
                    }
                )

            first = samples[0]
            second = samples[1]
            effective_exponent: float | str
            if (
                isinstance(first.get("activity"), (float, int))
                and isinstance(second.get("activity"), (float, int))
                and isinstance(first.get("pressure_Pa"), (float, int))
                and isinstance(second.get("pressure_Pa"), (float, int))
                and first["activity"] > 0.0
                and second["activity"] > 0.0
                and first["pressure_Pa"] > 0.0
                and second["pressure_Pa"] > 0.0
                and first["activity"] != second["activity"]
            ):
                effective_exponent = math.log(
                    second["pressure_Pa"] / first["pressure_Pa"]
                ) / math.log(second["activity"] / first["activity"])
            else:
                effective_exponent = "typed:insufficient_numeric_pair"

            compiled_species = catalog.species.get(species_id) if catalog is not None else None
            compiled_evaluator = (
                None if compiled_species is None else compiled_species.evaluator
            )
            records.append(
                {
                    "row_id": species_id,
                    "family_id": family_id,
                    "parent_oxide": parent_oxide,
                    "declared_activity_exponent": exponent,
                    "evaluation_path": (
                        "compiled evaluator applies q/nu once"
                        if compiled_evaluator is not None
                        else "legacy equivalent_parent_activity(nu) then **nu (cancels to linear)"
                    ),
                    "temperature_K": ACTIVITY_INVENTORY_TEMPERATURE_K,
                    "samples": samples,
                    "effective_exponent": effective_exponent,
                }
            )
    return records


def _species_observation(snapshot: Mapping[str, Any], species_id: str) -> dict[str, Any]:
    pressures = snapshot.get("pressures_Pa", {})
    activities = snapshot.get("activities", {})
    sources = snapshot.get("sources", {})
    provenance = snapshot.get("provenance_by_species", {})
    pressure = pressures.get(species_id)
    if pressure is None:
        pressure = f"omitted:{json.dumps(snapshot.get('omissions', {}).get(species_id, 'no_pressure_record'), sort_keys=True)}"
    return {
        "pressure_Pa": pressure,
        "activity": activities.get(species_id, "typed:activity_not_reported"),
        "source": sources.get(species_id, "typed:source_not_reported"),
        "provenance": provenance.get(species_id, "typed:provenance_not_reported"),
    }


def _pressure_maps_differ(left: Any, right: Any) -> bool | str:
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return "typed:one_path_has_no_numeric_pressure_map"
    if set(left) != set(right):
        return True
    return any(left[key] != right[key] for key in left)


def _openimcc_package_status() -> str:
    try:
        return "available" if importlib.util.find_spec("openimcc") else "unavailable:module_not_found"
    except (ImportError, ModuleNotFoundError, ValueError) as exc:
        return f"unavailable:{type(exc).__name__}:{exc}"


def collect_baselines() -> dict[str, Any]:
    """Run each real path independently and return JSON-compatible records."""
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.diagnostic_helpers.binary_pot_battery import _new_internal_analytical_core
    from tests.chemistry.conftest import _load_yaml

    vapor_pressure_data = _load_yaml("vapor_pressures.yaml")
    feedstocks_data = _load_yaml("feedstocks.yaml")
    setpoints_data = _load_yaml("setpoints.yaml")
    fallback_cases: dict[str, Any] = {}
    provider_cases: dict[str, Any] = {}
    battery_cases: dict[str, Any] = {}
    compositions: dict[str, Any] = {}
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
        provider = BuiltinVaporPressureProvider(vapor_pressure_data)
        battery_core = _new_internal_analytical_core()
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
                    "oxygen_contract": "battery point adapter uses commanded pO2 for intrinsic and transport oxygen",
                },
                "result": _capture_battery_point(
                    battery_core,
                    composition_kg=account_kg,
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
    openimcc_outcome: dict[str, Any] = {
        "package_status": _openimcc_package_status(),
        "high_t_melt_activity": hot_case.get("high_t_melt_activity", {}),
        "refresh_selection_diagnostic": "typed:openimcc_selection_not_reported",
    }
    if isinstance(refresh_diagnostic, Mapping):
        selected = {
            key: value
            for key, value in refresh_diagnostic.items()
            if "openimcc" in str(key).lower() or "high_t" in str(key).lower()
        }
        if selected:
            openimcc_outcome["refresh_selection_diagnostic"] = _normalize(selected)
    if hot_case.get("entrypoint_outcome") == "exception":
        openimcc_outcome["refresh_selection_diagnostic"] = hot_case[
            "simulator_refresh"
        ].get("outcome")

    return {
        "green_sha": GREEN_SHA,
        "float_comparison": {
            "relative_tolerance": 1e-12,
            "absolute_pressure_floor_Pa": 1e-30,
            "absolute_non_pressure_floor": 1e-15,
        },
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
            "openimcc_package_status": _openimcc_package_status(),
        },
        "fallback_cases": fallback_cases,
        "provider_cases": provider_cases,
        "battery_cases": battery_cases,
        "activity_exponent_inventory": _collect_activity_exponent_inventory(
            vapor_pressure_data
        ),
        "pseudo_fit_observation": pseudo_fit_observation,
        "above_1950K_divergence": {
            "input": hot_case["input"],
            "furnace_default": _species_map_snapshot(hot_case["fallback"]),
            "leaderboard_path": _species_map_snapshot(leaderboard),
            "comparison": comparison,
            "openimcc_outcome": openimcc_outcome,
        },
    }


def _species_map_snapshot(snapshot: Any) -> Any:
    if isinstance(snapshot, Mapping):
        return {
            "status": snapshot.get("status", snapshot.get("outcome", "unknown")),
            "pressures_Pa": snapshot.get("pressures_Pa", "typed:pressure_map_not_reported"),
            "sources": snapshot.get("sources", {}),
            "provenance_by_species": snapshot.get("provenance_by_species", {}),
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
