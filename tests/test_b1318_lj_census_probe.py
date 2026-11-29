from __future__ import annotations

import copy
import warnings
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import yaml

import simulator.condensation as condensation
from engines.builtin.evaporation_flux import (
    _series_resistance_evaporation_flux_kg_m2_s,
)
from simulator.evaporation import EvaporationMixin, _evaporation_vapor_row
from tests.chemistry.conftest import _build_sim


def _resolution(parameters: Mapping[str, object] | None) -> tuple[str, ...]:
    row = parameters if isinstance(parameters, Mapping) else {}
    return tuple(
        str(row.get(key) if row.get(key) is not None else "-")
        for key in (
            "method",
            "sigma_angstrom",
            "epsilon_over_k_K",
            "molar_mass_g_mol",
            "flag",
        )
    )


def test_b1318_lj_after_removal_matches_both_production_callers(monkeypatch):
    """Census every vapor row via the live classifier and provider flux helper."""
    data = Path(__file__).resolve().parents[1] / "data"

    def load(name: str):
        return yaml.safe_load((data / name).read_text())

    sim = _build_sim(
        "lunar_mare_low_ti",
        load("vapor_pressures.yaml"),
        load("feedstocks.yaml"),
        load("setpoints.yaml"),
    )
    rows: dict[str, dict[str, object]] = {}
    for section in ("metals", "oxide_vapors"):
        members = sim.vapor_pressures.get(section, {}) or {}
        assert isinstance(members, Mapping)
        for species in members:
            row = _evaporation_vapor_row(sim.vapor_pressures, str(species))
            assert isinstance(row, Mapping), species
            rows[str(species)] = dict(row)
    assert rows

    calls: dict[str, dict[str, dict[str, object]]] = {
        "classifier": {},
        "provider": {},
    }
    caller = {"name": "classifier"}
    resolve = condensation._resolve_lennard_jones_parameters

    def record_resolution(species):
        result = resolve(species)
        calls[caller["name"]][str(species)] = copy.deepcopy(result)
        return result

    monkeypatch.setattr(
        condensation, "_resolve_lennard_jones_parameters", record_resolution
    )
    pressures = {species: 1.0 for species in rows}
    overlay = {
        "batch_channel_states": {species: "eligible" for species in rows}
    }
    unavailable = EvaporationMixin._classify_hour_vapour_availability(
        sim,
        SimpleNamespace(),
        pressures,
        overlay,
        {},
        requested_species_ids=tuple(sorted(rows)),
    )
    state = sim._vapour_batch_hour_availability
    assert isinstance(state, Mapping)
    parameters = state["lennard_jones_parameters_by_species"]
    eligibility = state["transport_eligibility_by_species"]
    hkl = set(state["hkl_upper_bound_transport_species"])

    caller["name"] = "provider"
    for species in sorted(rows):
        if eligibility.get(species) != "chapman_enskog":
            continue
        row = rows[species]
        molar_mass_g_mol = float(row["molar_mass_g_mol"])
        result = _series_resistance_evaporation_flux_kg_m2_s(
            species=species,
            P_eq_pa=100.0,
            P_bulk_pa=0.0,
            T_surface_K=1873.15,
            molar_mass_kg_mol=molar_mass_g_mol / 1000.0,
            alpha_i=1.0,
            knudsen_number=0.001,
            overhead_pressure_pa=10_000.0,
            carrier_gas="N2",
            gas_resistance_enabled=True,
        )
        assert result.d_ab_m2_s > 0.0, species

    assert all(
        result.get("method") in {"tabulated", "legacy_code_proxy"}
        for result in calls["classifier"].values()
    )
    assert calls["provider"] == {
        species: calls["classifier"][species]
        for species in calls["provider"]
    }
    assert set(calls["provider"]) == {
        species
        for species, disposition in eligibility.items()
        if disposition == "chapman_enskog"
    }

    for species, result in calls["classifier"].items():
        if condensation._LENNARD_JONES_PROVENANCE.get(species, {}).get(
            "status"
        ) == "sourced":
            expected = condensation._LENNARD_JONES_PARAMS[species]
        elif species in condensation._EVAPORATION_LJ_PROXY_MOLAR_MASSES:
            expected = (
                *condensation._LENNARD_JONES_PARAMS["SiO"][:2],
                condensation._EVAPORATION_LJ_PROXY_MOLAR_MASSES[species],
            )
        else:
            expected = condensation._LENNARD_JONES_PARAMS[species]
        assert (
            result["sigma_angstrom"],
            result["epsilon_over_k_K"],
            result["molar_mass_g_mol"],
        ) == expected, species

    table = [
        "species | classifier: method, sigma, epsilon/k, mass, flag"
        " | provider: method, sigma, epsilon/k, mass, flag"
    ]
    for species in sorted(rows):
        result = calls["classifier"].get(species)
        if result is None:
            if species in hkl:
                classifier_text = ("HKL upper-bound bypass", "-", "-", "-", "-")
            elif species in unavailable:
                classifier_text = (
                    f"unavailable:{unavailable[species]}", "-", "-", "-", "-"
                )
            else:
                classifier_text = (
                    f"bypass:{eligibility.get(species, 'unclassified')}",
                    "-", "-", "-", "-",
                )
        else:
            classifier_text = _resolution(result)
        provider = calls["provider"].get(species)
        provider_text = (
            _resolution(provider)
            if provider is not None
            else ("not dispatched", "-", "-", "-", "-")
        )
        table.append(f"{species} | {classifier_text} | {provider_text}")

    assert set(rows) == set(sim.vapor_pressures.get("metals", {})) | set(
        sim.vapor_pressures.get("oxide_vapors", {})
    )
    assert set(parameters) == set(calls["classifier"])
    warnings.warn("\n".join(table), RuntimeWarning, stacklevel=1)
