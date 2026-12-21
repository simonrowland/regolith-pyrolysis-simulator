from __future__ import annotations

import math
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

import pytest

from simulator.accounting.formulas import parse_formula
from simulator.battery.oxygen_balance import (
    _OXYGEN_GAS_ALPHA,
    _OXYGEN_GAS_ALPHA_SOURCE,
    _VacuumOxygenChannel,
    _solve_vacuum_oxygen_balance,
)
from simulator.physical_constants import GAS_CONSTANT


ROOT = Path(__file__).resolve().parents[2]
COMMON_UNITY_SOURCE = (
    "Hashimoto assumed_unity_ratio_not_measured_alpha; "
    "declared common-unity sensitivity"
)
PA_PER_BAR = 100_000.0


def _hashimoto_start() -> tuple[float, float, dict[str, float]]:
    import yaml

    source = yaml.safe_load(
        (ROOT / "data/literature/extracts/kems-015-hashimoto-1983.yaml").read_text()
    )
    run = next(
        experiment
        for experiment in source["experiments"]
        if experiment["experiment_id"] == "hashimoto-1983-run-18b6-1"
    )
    temperature_K = float(run["conditions"]["temperature_K"]["state"]["value"])
    pressure_pa = float(
        run["pressure_environment"]["total_pressure_Pa"]["state"]["value"]["point"]
    )
    printed_mass_kg = float(
        run["sample"]["mass_kg"]["state"]["value"]["point"]
    )
    oxide_wt_pct = run["sample"]["printed_composition"]["state"]["value"]
    composition_kg = {
        oxide: float(wt_pct) * printed_mass_kg / 100.0
        for oxide, wt_pct in oxide_wt_pct.items()
    }
    return temperature_K, pressure_pa / PA_PER_BAR, composition_kg


def _runtime_catalog_rows() -> dict[str, dict[str, object]]:
    import yaml

    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    document = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    legacy = vapor_pressure_legacy_view(document)
    rows: dict[str, dict[str, object]] = {}
    for group in legacy.values():
        if not isinstance(group, dict):
            continue
        for species, row in group.items():
            if isinstance(row, dict) and row.get("formula"):
                rows[str(species)] = row
    return rows


def _species_metadata(
    formula_text: str, parent_oxide: str | None, *, alpha: float
) -> _VacuumOxygenChannel:
    gas_formula = parse_formula(formula_text)
    oxygen_atoms = float(gas_formula.elements.get("O", 0.0))
    metal_atoms = math.fsum(
        float(count)
        for element, count in gas_formula.elements.items()
        if element != "O"
    )
    if parent_oxide:
        parent_formula = parse_formula(parent_oxide)
        parent_metals = math.fsum(
            float(count)
            for element, count in parent_formula.elements.items()
            if element != "O"
        )
        parent_oxygen_demand = (
            oxygen_atoms
            if parent_metals == 0.0
            else metal_atoms
            * float(parent_formula.elements.get("O", 0.0))
            / parent_metals
        )
    else:
        parent_oxygen_demand = 0.0
    pO2_exponent = (oxygen_atoms - parent_oxygen_demand) / 2.0
    return _VacuumOxygenChannel(
        species="",
        molar_mass_kg_per_mol=gas_formula.molar_mass_kg_per_mol(),
        oxygen_atoms=oxygen_atoms,
        parent_oxygen_demand=parent_oxygen_demand,
        pO2_exponent=pO2_exponent,
        alpha=alpha,
        alpha_source=COMMON_UNITY_SOURCE,
    )


def _alpha_source_for_catalog_row(
    species: str, row: dict[str, object]
) -> str:
    alpha = row.get("evaporation_alpha")
    source = alpha.get("source") if isinstance(alpha, dict) else None
    if source:
        return f"{COMMON_UNITY_SOURCE}; runtime catalog {species}: {source}"
    return f"{COMMON_UNITY_SOURCE}; runtime catalog {species}: no alpha row"


def _catalog_match(
    rows: dict[str, dict[str, object]], formula: str, parent_oxide: str
) -> tuple[str, dict[str, object]] | None:
    matches = [
        (species, row)
        for species, row in rows.items()
        if row.get("formula") == formula and row.get("parent_oxide") == parent_oxide
    ]
    if not matches:
        return None
    active = [
        item for item in matches if item[1].get("flux_dormant") is not True
    ]
    return (active or matches)[0]


@lru_cache(maxsize=1)
def _engine_models():
    """Build each engine's own melt-pressure model at Hashimoto's start."""

    pytest.importorskip("openimcc")
    from openimcc import evaluate_gas, load_gas_datapack
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
        _InternalAnalyticalBatteryBackend,
        _openimcc_gas_channels_and_omission_notices,
    )
    from simulator.melt_backend import openimcc_bridge

    temperature_K, total_pressure_bar, composition_kg = _hashimoto_start()
    catalog_rows = _runtime_catalog_rows()
    gas_pack = load_gas_datapack()
    openimcc_state = openimcc_bridge.evaluate(
        temperature_K=temperature_K,
        composition_kg=composition_kg,
        allow_extrapolation=True,
        allow_out_of_envelope=True,
    )
    openimcc_channels, _ = _openimcc_gas_channels_and_omission_notices(
        openimcc_state.parent_oxides, gas_pack
    )
    openimcc_channel_rows: list[_VacuumOxygenChannel] = []
    for species, (parent, _gas_molecules, _oxygen_molecules) in openimcc_channels:
        if species in {"O", "O2"}:
            is_active = True
            alpha_source = _OXYGEN_GAS_ALPHA_SOURCE
        else:
            if parent and float(
                openimcc_state.parent_oxide_activities.get(parent, 0.0) or 0.0
            ) <= 0.0:
                continue
            match = _catalog_match(catalog_rows, species, parent)
            assert match is not None, f"runtime catalog has no {species}/{parent} channel"
            catalog_name, row = match
            is_active = row.get("flux_dormant") is not True
            alpha_source = _alpha_source_for_catalog_row(catalog_name, row)
        channel = _species_metadata(
            species, parent or None, alpha=_OXYGEN_GAS_ALPHA
        )
        openimcc_channel_rows.append(
            replace(
                channel,
                species=species,
                alpha_source=alpha_source,
                active=is_active,
            )
        )

    def openimcc_pressure_model(log10_pO2_bar: float) -> dict[str, float]:
        pressures = evaluate_gas(
            openimcc_state.parent_oxide_activities,
            temperature_K,
            10.0**log10_pO2_bar,
            gas_pack,
            parent_oxides=openimcc_state.parent_oxides,
            allow_extrapolation=True,
        )
        return {str(species): float(value) * PA_PER_BAR for species, value in pressures.items()}

    ia_backend = _InternalAnalyticalBatteryBackend()
    ia_probe = ia_backend.equilibrate(
        temperature_C=temperature_K - 273.15,
        composition_kg=composition_kg,
        fO2_log=-5.0,
        pressure_bar=total_pressure_bar,
        po2_request=Po2Request(mode=PO2_COMMANDED, po2_bar=1.0e-5),
    )
    assert ia_probe.status == "ok"
    ia_channel_rows: list[_VacuumOxygenChannel] = []
    for species in sorted(ia_probe.vapor_pressures_Pa):
        match = catalog_rows.get(species)
        assert match is not None, f"runtime catalog has no internal channel {species!r}"
        formula = str(match["formula"])
        parent = str(match.get("parent_oxide") or "")
        channel = _species_metadata(
            formula, parent or None, alpha=_OXYGEN_GAS_ALPHA
        )
        ia_channel_rows.append(
            replace(
                channel,
                species=species,
                alpha_source=_alpha_source_for_catalog_row(species, match),
                active=match.get("flux_dormant") is not True,
            )
        )

    # The internal-analytical melt kernel has no O/O2 entries in its
    # vapor-pressure table. O2 is the surface fugacity itself; atomic O follows
    # the shared gas-phase O2(g) <=> 2 O(g) thermochemical relation. This uses
    # only the oxygen coproduct law, never OpenIMCC's solved pO2 for IA.
    oxygen_at_1_bar = evaluate_gas(
        openimcc_state.parent_oxide_activities,
        temperature_K,
        1.0,
        gas_pack,
        parent_oxides=openimcc_state.parent_oxides,
        allow_extrapolation=True,
    )
    oxygen_pressure_factor_bar = float(oxygen_at_1_bar["O"])
    for species, exponent in (("O", 0.5), ("O2", 1.0)):
        channel = _species_metadata(
            species, None, alpha=_OXYGEN_GAS_ALPHA
        )
        ia_channel_rows.append(
            replace(
                channel,
                species=species,
                pO2_exponent=exponent,
                alpha_source=_OXYGEN_GAS_ALPHA_SOURCE,
            )
        )

    @lru_cache(maxsize=256)
    def ia_pressure_model(log10_pO2_bar: float) -> dict[str, float]:
        pO2_bar = 10.0**log10_pO2_bar
        result = ia_backend.equilibrate(
            temperature_C=temperature_K - 273.15,
            composition_kg=composition_kg,
            fO2_log=log10_pO2_bar,
            pressure_bar=total_pressure_bar,
            po2_request=Po2Request(mode=PO2_COMMANDED, po2_bar=pO2_bar),
        )
        if result.status != "ok":
            raise AssertionError(f"internal-analytical pressure model refused: {result.status}")
        pressures = {
            species: float(result.vapor_pressures_Pa.get(species, 0.0))
            for species in (channel.species for channel in ia_channel_rows)
            if species not in {"O", "O2"}
        }
        pressures["O"] = (
            PA_PER_BAR * oxygen_pressure_factor_bar * math.sqrt(pO2_bar)
        )
        pressures["O2"] = PA_PER_BAR * pO2_bar
        return pressures

    return {
        "openimcc": (openimcc_pressure_model, tuple(openimcc_channel_rows)),
        "internal-analytical": (ia_pressure_model, tuple(ia_channel_rows)),
    }


def _with_parent_alpha(
    channels: tuple[_VacuumOxygenChannel, ...], alpha: float
) -> tuple[_VacuumOxygenChannel, ...]:
    return tuple(
        replace(
            channel,
            alpha=alpha if channel.parent_oxygen_demand > 0.0 else 1.0,
            alpha_source=(
                f"{COMMON_UNITY_SOURCE}; parent-bearing channels alpha={alpha}"
                if channel.parent_oxygen_demand > 0.0
                else channel.alpha_source
            ),
        )
        for channel in channels
    )


def _relative_residual_at(
    pressure_model,
    channels: tuple[_VacuumOxygenChannel, ...],
    temperature_K: float,
    pO2_bar: float,
) -> float:
    pressures = pressure_model(math.log10(pO2_bar))
    oxygen_flux = 0.0
    parent_flux = 0.0
    for channel in channels:
        if not channel.active or channel.alpha == 0.0:
            continue
        molar_flux = channel.alpha * pressures[channel.species] / math.sqrt(
            2.0 * math.pi * GAS_CONSTANT * temperature_K
            * channel.molar_mass_kg_per_mol
        )
        oxygen_flux += channel.oxygen_atoms * molar_flux
        parent_flux += channel.parent_oxygen_demand * molar_flux
    return abs(oxygen_flux - parent_flux) / max(oxygen_flux, parent_flux, 1.0e-300)


def _boundary_test_channels() -> tuple[_VacuumOxygenChannel, ...]:
    source = "bracket-boundary test"
    return (
        _VacuumOxygenChannel(
            species="O2",
            molar_mass_kg_per_mol=1.0,
            oxygen_atoms=2.0,
            parent_oxygen_demand=0.0,
            pO2_exponent=1.0,
            alpha=1.0,
            alpha_source=source,
        ),
        _VacuumOxygenChannel(
            species="Fe",
            molar_mass_kg_per_mol=1.0,
            oxygen_atoms=0.0,
            parent_oxygen_demand=1.0,
            pO2_exponent=-0.5,
            alpha=1.0,
            alpha_source=source,
        ),
    )


def _boundary_test_pressure_model(root_logp: float):
    def pressure_model(logp: float) -> dict[str, float]:
        displacement = logp - root_logp
        return {
            "O2": 10.0**displacement,
            "Fe": 2.0 * 10.0 ** (-0.5 * displacement),
        }

    return pressure_model


def test_vacuum_oxygen_balance_marks_a_root_on_the_lower_bracket() -> None:
    result = _solve_vacuum_oxygen_balance(
        _boundary_test_pressure_model(-20.0),
        _boundary_test_channels(),
        temperature_K=1500.0,
        bracket_log10_pO2_bar=(-20.0, -5.0),
    )

    assert result.bracket_boundary == "lower"


def test_vacuum_oxygen_balance_holds_lower_bracket_when_root_is_below_it() -> None:
    result = _solve_vacuum_oxygen_balance(
        _boundary_test_pressure_model(-40.0),
        _boundary_test_channels(),
        temperature_K=1500.0,
        bracket_log10_pO2_bar=(-30.0, 0.0),
    )

    assert result.bracket_boundary == "lower"
    assert result.pO2_bar == pytest.approx(1.0e-30)


def test_vacuum_oxygen_balance_refuses_root_above_bracket() -> None:
    with pytest.raises(ValueError, match="no root in the declared pO2 bracket"):
        _solve_vacuum_oxygen_balance(
            _boundary_test_pressure_model(10.0),
            _boundary_test_channels(),
            temperature_K=1500.0,
            bracket_log10_pO2_bar=(-30.0, 0.0),
        )


def test_vacuum_oxygen_balance_accepts_clamped_lower_pressure_model() -> None:
    unclamped = _boundary_test_pressure_model(-30.0)

    def clamped(logp: float) -> dict[str, float]:
        return unclamped(max(-30.0, logp))

    result = _solve_vacuum_oxygen_balance(
        clamped,
        _boundary_test_channels(),
        temperature_K=1500.0,
        bracket_log10_pO2_bar=(-30.0, 0.0),
    )

    assert result.bracket_boundary == "lower"
    assert result.pO2_bar == pytest.approx(1.0e-30)


def test_vacuum_oxygen_balance_accepts_clamped_root_near_lower_bracket() -> None:
    unclamped = _boundary_test_pressure_model(-29.95)

    def clamped(logp: float) -> dict[str, float]:
        return unclamped(max(-30.0, logp))

    result = _solve_vacuum_oxygen_balance(
        clamped,
        _boundary_test_channels(),
        temperature_K=1500.0,
        bracket_log10_pO2_bar=(-30.0, 0.0),
    )

    assert result.bracket_boundary is None
    assert result.pO2_bar == pytest.approx(10.0**-29.95, rel=1.0e-10)


def test_vacuum_oxygen_balance_leaves_an_interior_root_unmarked() -> None:
    result = _solve_vacuum_oxygen_balance(
        _boundary_test_pressure_model(-12.5),
        _boundary_test_channels(),
        temperature_K=1500.0,
        bracket_log10_pO2_bar=(-20.0, -5.0),
    )

    assert result.bracket_boundary is None


def test_hashimoto_vacuum_oxygen_balance_is_engine_specific_and_alpha_weighted() -> None:
    temperature_K, _total_pressure_bar, _composition_kg = _hashimoto_start()
    models = _engine_models()
    solved: dict[str, dict[float, object]] = {}

    for engine, (pressure_model, catalog_channels) in models.items():
        solved[engine] = {}
        for parent_alpha in (1.0, 0.25):
            channels = _with_parent_alpha(catalog_channels, parent_alpha)
            result = _solve_vacuum_oxygen_balance(
                pressure_model,
                channels,
                temperature_K=temperature_K,
            )
            assert result.relative_residual < 1.0e-9
            assert set(result.alpha_sources) == {
                channel.species
                for channel in channels
                if channel.active and channel.alpha > 0.0
            }
            assert result.alpha_sources["O"] == _OXYGEN_GAS_ALPHA_SOURCE
            assert result.alpha_sources["O2"] == _OXYGEN_GAS_ALPHA_SOURCE
            dormant_species = (
                "FeO" if engine == "openimcc" else "FeO_association_gas"
            )
            assert dormant_species not in result.alpha_sources
            solved[engine][parent_alpha] = result

        unity = solved[engine][1.0]
        quarter = solved[engine][0.25]
        assert not math.isclose(unity.pO2_bar, quarter.pO2_bar, rel_tol=1.0e-3)
        assert _relative_residual_at(
            pressure_model,
            _with_parent_alpha(catalog_channels, 0.25),
            temperature_K,
            unity.pO2_bar,
        ) > 1.0e-3

        uniformly_halved = tuple(
            replace(
                channel,
                alpha=channel.alpha * 0.5,
                alpha_source="common factor cancellation check",
            )
            for channel in _with_parent_alpha(catalog_channels, 1.0)
        )
        common_factor_result = _solve_vacuum_oxygen_balance(
            pressure_model,
            uniformly_halved,
            temperature_K=temperature_K,
        )
        assert common_factor_result.pO2_bar == pytest.approx(
            unity.pO2_bar, rel=1.0e-9
        )

    # openimcc 4fe8eaf refit the CaO(l) continuation used by this Hashimoto
    # probe; at 30c51c8 the alpha=1 and 0.25 results are 0.8286161505495706 Pa
    # and 0.3003449996328013 Pa, respectively.
    # The two engines still use their own melt channel pressures for both arms.
    assert solved["openimcc"][1.0].pO2_bar.hex() == "0x1.160995d98f6e4p-17"
    assert (
        solved["openimcc"][1.0].pO2_bar * PA_PER_BAR
    ).hex() == "0x1.a8406047187bap-1"
    assert solved["openimcc"][0.25].pO2_bar * PA_PER_BAR == pytest.approx(
        0.3003449996328013, rel=2.0e-5
    )
    assert solved["internal-analytical"][1.0].pO2_bar * PA_PER_BAR == pytest.approx(
        1.025329, rel=2.0e-5
    )
    assert solved["internal-analytical"][0.25].pO2_bar * PA_PER_BAR == pytest.approx(
        0.374487, rel=2.0e-5
    )

    # Replacing either engine's root by the other's does not close that engine's
    # channel balance, which catches the old IA adapter's borrowed-root pattern.
    ia_unity = solved["internal-analytical"][1.0]
    imcc_unity = solved["openimcc"][1.0]
    ia_model, ia_channels = models["internal-analytical"]
    imcc_model, imcc_channels = models["openimcc"]
    assert _relative_residual_at(
        ia_model, _with_parent_alpha(ia_channels, 1.0), temperature_K, imcc_unity.pO2_bar
    ) > 1.0e-3
    assert _relative_residual_at(
        imcc_model, _with_parent_alpha(imcc_channels, 1.0), temperature_K, ia_unity.pO2_bar
    ) > 1.0e-3


def _residue_catalog_alpha(species: str) -> tuple[float, str]:
    row = _runtime_catalog_rows()[species]
    alpha_row = row["evaporation_alpha"]
    assert isinstance(alpha_row, dict)
    return float(alpha_row["value"]), str(alpha_row["source"])


def _residue_channels(*, fe_alpha: float | None = None):
    from simulator.battery.oxygen_balance import _OXYGEN_GAS_ALPHA_SOURCE
    from simulator.battery.residue import ResidueChannel

    catalog_fe_alpha, fe_source = _residue_catalog_alpha("Fe")
    catalog_mg_alpha, mg_source = _residue_catalog_alpha("Mg")
    return (
        ResidueChannel(
            "Fe", "Fe", "FeO",
            catalog_fe_alpha if fe_alpha is None else fe_alpha,
            fe_source,
        ),
        ResidueChannel("Mg", "Mg", "MgO", catalog_mg_alpha, mg_source),
        ResidueChannel("O2", "O2", None, 1.0, _OXYGEN_GAS_ALPHA_SOURCE),
    )


def _residue_pressure_model(inventory: dict[str, float], log10_pO2_bar: float):
    pO2_bar = 10.0**log10_pO2_bar
    pO2_root = math.sqrt(pO2_bar)
    return {
        "Fe": 1.0e-3 * inventory.get("FeO", 0.0) / pO2_root,
        "Mg": 1.0e-3 * inventory.get("MgO", 0.0) / pO2_root,
        "O2": 1.0e5 * pO2_bar,
    }


def _assert_residue_atoms_close(
    starting: dict[str, float], residue: dict[str, float], evaporated: dict[str, float]
) -> None:
    def atom_totals(inventory: dict[str, float]) -> dict[str, float]:
        totals: dict[str, float] = {}
        for species, amount in inventory.items():
            formula = parse_formula(species)
            for element, count in formula.elements.items():
                totals[element] = totals.get(element, 0.0) + amount * float(count)
        return totals

    start_atoms = atom_totals(starting)
    end_atoms = atom_totals({**residue, **evaporated})
    for element in set(start_atoms) | set(end_atoms):
        assert start_atoms.get(element, 0.0) == pytest.approx(
            end_atoms.get(element, 0.0), rel=5.0e-12, abs=1.0e-15
        )


def _single_feo_trajectory(monkeypatch, requested_mol_s: float, duration_s: float):
    import simulator.battery.residue as residue
    from simulator.battery.residue import ResidueChannel

    molar_mass_kg_mol = parse_formula("Fe").molar_mass_kg_per_mol()
    # Premise: the provider boundary accepts kg/s while this analytic pin is mol/s.
    # Algebra: mass rate = molar rate * molar mass. Units: mol/s * kg/mol = kg/s.
    # Limiting case: zero molar rate produces zero mass rate.
    requested_mass_kg_s = requested_mol_s * molar_mass_kg_mol
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda *_args, **_kwargs: {"Fe": requested_mass_kg_s},
    )
    return residue.integrate_residue_inventory(
        {"FeO": 1.0},
        (ResidueChannel("Fe", "Fe", "FeO", 1.0, COMMON_UNITY_SOURCE),),
        lambda *_args: {"Fe": 1.0},
        temperature_K=2073.15,
        duration_s=duration_s,
        area_evolution_m2=(1.0e-4,),
        buffered_fO2_log=-5.0,
    )


@pytest.mark.parametrize(
    ("requested_mol_s", "duration_s"),
    ((0.02, 20.0), (5.0e-10, 20.0)),
    ids=("finite-exponential", "small-loss-linear-limit"),
)
def test_residue_trajectory_matches_single_species_analytic_limit(
    monkeypatch, requested_mol_s: float, duration_s: float
) -> None:
    result = _single_feo_trajectory(monkeypatch, requested_mol_s, duration_s)

    # Premise: one constant-temperature interval uses the constant requested molar rate.
    # Algebra: N_f/N0 = exp(-r*dt/N0). Units: (mol/s)*s/mol = dimensionless.
    # Limiting case: r→0 gives fraction 1; for small r*dt/N0 it is 1-r*dt/N0.
    expected_retained_fraction = math.exp(-requested_mol_s * duration_s)
    point = result.trajectory[-1]
    assert len(result.trajectory) == 1
    assert point.elapsed_s == pytest.approx(duration_s)
    assert point.temperature_K == pytest.approx(2073.15)
    assert point.residue_mol["FeO"] == pytest.approx(expected_retained_fraction)
    if requested_mol_s * duration_s < 1.0e-6:
        assert point.residue_mol["FeO"] == pytest.approx(
            1.0 - requested_mol_s * duration_s, abs=1.0e-15
        )


def test_endpoint_only_integrator_mutation_is_caught_by_trajectory_contract(
    monkeypatch,
) -> None:
    """The scorer, not this test's own assert, reports a stripped trajectory."""
    from decimal import Decimal
    from types import SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.battery import score
    from simulator.battery.enums import (
        Engine,
        EvidenceClass,
        ExecutionState,
        Phase,
        Quantity,
    )
    from simulator.battery.identity import Identity
    from simulator.battery.records import Species
    from simulator.battery.residue import (
        ResidueChannel,
        _hashimoto_integrate_geometry,
    )

    from . import factories as F

    molar_mass_kg_mol = parse_formula("Fe").molar_mass_kg_per_mol()
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda *_args, **_kwargs: {"Fe": 0.02 * molar_mass_kg_mol},
    )
    geometry_kwargs = dict(
        initial_inventory_mol={"FeO": 1.0},
        channels=(ResidueChannel("Fe", "Fe", "FeO", 1.0, COMMON_UNITY_SOURCE),),
        pressure_model=lambda *_args: {"Fe": 1.0},
        temperature_K=2073.15,
        duration_s=20.0,
        steps=1,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
        buffered_fO2_log=-5.0,
    )
    intact = _hashimoto_integrate_geometry(**geometry_kwargs)
    assert intact.trajectory

    source = score._HASHIMOTO_SOURCE_ID
    experiment_id = f"{source}::experiment::endpoint-only"
    experiment = F.tabulation_experiment(experiment_id=experiment_id)
    reference = F.observation(
        f"{source}::residue::endpoint-only",
        experiment_id,
        Identity(
            Quantity.RESIDUE_COMPONENT_COMPOSITION,
            Species("FeO", Phase.L),
        ),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=source,
    )
    context = score.ScoreContext(
        works={},
        experiments={experiment_id: experiment},
        observations={reference.observation_id: reference},
        hostname="test",
    )
    point = intact.trajectory[-1]

    def cohort(_experiments, _catalog, **_kwargs):
        trajectory = cohort.trajectory
        row = dict(
            experiment_id=experiment_id,
            primary_geometry_policy_id="sphere_constant",
            primary_oxide_wt_pct={"FeO": 100.0},
            geometry_oxide_wt_pct={"sphere_constant": {"FeO": 100.0}},
            sensitivity_band_wt_pct={"FeO": (0.0, 100.0)},
            trajectory=trajectory,
            provenance={
                "duration_s": point.elapsed_s,
                "temperature_K": point.temperature_K,
                "integration": {},
            },
        )
        return (
            SimpleNamespace(alpha_arm="alpha_common_unity_sensitivity", **row),
            SimpleNamespace(alpha_arm="alpha_runtime_catalog", **row),
        )

    cohort.trajectory = intact.trajectory
    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", cohort)

    def score_row():
        return score._hashimoto_residue_prediction(
            context,
            reference,
            Engine.INTERNAL_ANALYTICAL,
            {},
            test_experiment_ids=frozenset({experiment_id}),
        )

    produced = score_row()
    assert produced.execution.state is ExecutionState.PRODUCED, produced.refusal_detail
    assert produced.refusal_detail["scored_trajectory_point"]["elapsed_s"] == (
        pytest.approx(point.elapsed_s)
    )

    original_integrator = residue.integrate_residue_inventory

    def endpoint_only(*args, **kwargs):
        return replace(original_integrator(*args, **kwargs), trajectory=())

    monkeypatch.setattr(residue, "integrate_residue_inventory", endpoint_only)
    stripped = _hashimoto_integrate_geometry(**geometry_kwargs)
    cohort.trajectory = stripped.trajectory
    caught = score_row()
    assert caught.execution.state is ExecutionState.PRODUCED, caught.refusal_detail
    assert caught.refusal_detail["trajectory_status"] == {
        "state": "missing",
        "reason": "residue_trajectory_missing",
        "scope": "intermediate_points_only",
    }
    assert "scored_trajectory_point" not in caught.refusal_detail


def test_hashimoto_geometry_accumulates_buffer_oxygen_across_steps(
    monkeypatch,
) -> None:
    import simulator.battery.residue as residue
    from simulator.battery.residue import ResidueChannel, _hashimoto_integrate_geometry

    molar_mass_kg_mol = parse_formula("Fe").molar_mass_kg_per_mol()
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda *_args, **_kwargs: {"Fe": 0.02 * molar_mass_kg_mol},
    )
    result = _hashimoto_integrate_geometry(
        {"FeO": 1.0},
        (ResidueChannel("Fe", "Fe", "FeO", 1.0, COMMON_UNITY_SOURCE),),
        lambda *_args: {"Fe": 1.0},
        temperature_K=2073.15,
        duration_s=20.0,
        steps=2,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
        buffered_fO2_log=-5.0,
    )

    assert len(result.trajectory) == 2
    first, second = result.trajectory
    # Constant Fe flux from FeO leaves oxygen in the reservoir. Two steps
    # sum; the second point is not the inner step alone.
    assert first.buffer_oxygen_exchange_mol < 0.0
    assert second.buffer_oxygen_exchange_mol == pytest.approx(
        2.0 * first.buffer_oxygen_exchange_mol, rel=0.05
    )
    assert result.atom_closure["O"] == pytest.approx(0.0, abs=1.0e-12)
    assert result.atom_closure["Fe"] == pytest.approx(0.0, abs=1.0e-12)


def test_residue_two_channel_hkl_and_parent_stoichiometric_anchors() -> None:
    from simulator.battery.residue import _formula_terms, integrate_residue_inventory

    temperature_K = 2073.0
    duration_s = 100.0
    area_m2 = 1.0e-4
    starting = {"FeO": 1.0e-3}
    channels = (_residue_channels()[0], _residue_channels()[2])

    def pressure_model(_inventory: dict[str, float], log10_pO2_bar: float):
        pO2_bar = 10.0**log10_pO2_bar
        return {"Fe": 1.0e-3 / math.sqrt(pO2_bar), "O2": 1.0e5 * pO2_bar}

    result = integrate_residue_inventory(
        starting,
        channels,
        pressure_model,
        temperature_K=temperature_K,
        duration_s=duration_s,
        area_evolution_m2=(area_m2,),
    )
    alpha, _source = _residue_catalog_alpha("Fe")
    fe_molar_mass = parse_formula("Fe").molar_mass_kg_per_mol()
    root_bar = result.pO2_bar_by_step[0]
    assert root_bar is not None
    p_fe_pa = 1.0e-3 / math.sqrt(root_bar)
    # External Safarian–Engh Hertz–Knudsen–Langmuir form, converted to mol/s.
    requested_fe_mol_s = alpha * p_fe_pa / math.sqrt(
        2.0 * math.pi * fe_molar_mass * GAS_CONSTANT * temperature_K
    ) * area_m2
    expected_fe_mol = starting["FeO"] * -math.expm1(
        -requested_fe_mol_s * duration_s / starting["FeO"]
    )
    assert result.evaporated_mol["Fe"] == pytest.approx(expected_fe_mol, rel=1.0e-10)
    # FeO -> Fe + 1/2 O2: one parent oxide molecule is debited per Fe atom.
    assert result.residue_mol["FeO"] == pytest.approx(
        starting["FeO"] - expected_fe_mol, rel=1.0e-12
    )
    assert result.evaporated_mol["O2"] == pytest.approx(expected_fe_mol / 2.0, rel=1.0e-12)
    initial_mass_kg = starting["FeO"] * _formula_terms("FeO")[1]
    final_residue_mass_kg = math.fsum(
        amount * _formula_terms(oxide)[1]
        for oxide, amount in result.residue_mol.items()
    )
    evaporated_mass_kg = math.fsum(
        amount * _formula_terms(gas)[1]
        for gas, amount in result.evaporated_mol.items()
    )
    assert final_residue_mass_kg + evaporated_mass_kg == pytest.approx(
        initial_mass_kg, rel=1.0e-12, abs=1.0e-18
    )
    _assert_residue_atoms_close(
        starting, dict(result.residue_mol), dict(result.evaporated_mol)
    )


def test_residue_integrator_accepts_a_bound_pressure_callback() -> None:
    from simulator.battery.residue import integrate_residue_inventory

    class PressureProvider:
        def pressures(self, _inventory, log10_pO2_bar):
            pO2_bar = 10.0**log10_pO2_bar
            return {"Fe": 1.0e-3 / math.sqrt(pO2_bar), "O2": 1.0e5 * pO2_bar}

    result = integrate_residue_inventory(
        {"FeO": 1.0e-3},
        (_residue_channels()[0], _residue_channels()[2]),
        PressureProvider().pressures,
        temperature_K=2073.0,
        duration_s=100.0,
        area_evolution_m2=(1.0e-4,),
    )

    assert result.evaporated_mol["Fe"] > 0.0


def test_openimcc_residue_integrator_filters_omitted_non_target_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    class ImccNonconvergenceError(Exception):
        pass

    openimcc_package = ModuleType("openimcc")
    openimcc_package.__path__ = []
    monkeypatch.setitem(sys.modules, "openimcc", openimcc_package)
    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=ImccNonconvergenceError),
    )
    state = SimpleNamespace(
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        parent_oxide_activities={"FeO": 0.2, "MgO": 0.3},
        parent_oxides=("FeO", "MgO"),
        notices=("OpenIMCC fixture omitted Mg gas",),
    )
    monkeypatch.setattr(
        residue, "_cached_isolated_openimcc_state", lambda *_args, **_kwargs: state
    )
    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        lambda *_args, **_kwargs: {"Fe": 1.0e-6, "O2": 1.0e-5},
    )
    pressure_model = residue._make_residue_pressure_model(
        "openimcc",
        [
            ("Fe", ("FeO", 1.0, 0.5)),
            ("Mg", ("MgO", 1.0, 0.5)),
            ("O2", (None, 1.0, 0.0)),
        ],
        object(),
        temperature_K=2073.0,
        total_pressure_Pa=0.0,
        engine_metadata={},
        engine_flags=set(),
        missing_channels_reason="unused",
        caller="residue oxygen-balance test",
    )
    result = residue.integrate_residue_inventory(
        {"FeO": 1.0e-3, "MgO": 1.0e-3},
        (
            residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            residue.ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
            residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        ),
        pressure_model,
        temperature_K=2073.0,
        duration_s=60.0,
        area_evolution_m2=(1.0e-4,),
        buffered_fO2_log=-10.0,
    )

    assert pressure_model.engine_available_channels == {"Fe", "O2"}
    assert "Mg" not in result.evaporated_mol
    omission = pressure_model.engine_omission_notices[0]
    assert "Mg" in omission.reason
    assert "LOWER BOUND" in omission.reason
    assert "OpenIMCC fixture omitted Mg gas" in omission.reason


def test_openimcc_residue_integrator_refuses_all_channels_omitted_at_opening() -> None:
    import simulator.battery.residue as residue

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def pressure_model(_inventory, _logp):
        return {}

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = None
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omitted all opening channels"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    with pytest.raises(residue.ResidueInventoryRefusal) as refused:
        residue.integrate_residue_inventory(
            {"FeO": 1.0},
            channels,
            pressure_model,
            temperature_K=2000.0,
            duration_s=60.0,
            area_evolution_m2=(1.0e-4,),
            buffered_fO2_log=-10.0,
        )

    assert refused.value.reason == "engine_omitted_all_channels"
    assert "Fe" in refused.value.detail and "O2" in refused.value.detail


def test_openimcc_residue_integrator_keeps_completed_steps_after_channel_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    class ImccNonconvergenceError(Exception):
        pass

    openimcc_package = ModuleType("openimcc")
    openimcc_package.__path__ = []
    monkeypatch.setitem(sys.modules, "openimcc", openimcc_package)
    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=ImccNonconvergenceError),
    )
    state = SimpleNamespace(
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        parent_oxide_activities={"FeO": 0.2, "MgO": 0.3},
        parent_oxides=("FeO", "MgO"),
        notices=("OpenIMCC fixture omitted Mg gas after the opening probe",),
    )
    evaluation_count = 0

    def evaluate_gas(*_args, **_kwargs):
        nonlocal evaluation_count
        evaluation_count += 1
        pressures = {"Fe": 1.0e-8, "Mg": 1.0e-8, "O2": 1.0e-8}
        if evaluation_count > 1:
            pressures.pop("Mg")
        return pressures

    monkeypatch.setattr(
        residue, "_cached_isolated_openimcc_state", lambda *_args, **_kwargs: state
    )
    monkeypatch.setattr(openimcc_bridge, "evaluate_gas", evaluate_gas)
    pressure_model = residue._make_residue_pressure_model(
        "openimcc",
        [
            ("Fe", ("FeO", 1.0, 0.5)),
            ("Mg", ("MgO", 1.0, 0.5)),
            ("O2", (None, 1.0, -1.0)),
        ],
        object(),
        temperature_K=2073.0,
        total_pressure_Pa=0.0,
        engine_metadata={},
        engine_flags=set(),
        missing_channels_reason="unused",
        caller="dynamic residue oxygen-balance test",
    )

    result = residue.integrate_residue_inventory(
        {"FeO": 1.0e-3, "MgO": 1.0e-3},
        (
            residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            residue.ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
            residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        ),
        pressure_model,
        temperature_K=2073.0,
        duration_s=0.02,
        area_evolution_m2=(1.0e-4, 1.0e-4),
        buffered_fO2_log=-10.0,
    )

    assert evaluation_count >= 2
    assert result.evaporated_mol["Mg"] > 0.0
    assert 0.0 < result.residue_mol["MgO"] < 1.0e-3
    assert pressure_model.engine_available_channels == {"Fe", "O2"}
    omission_start = pressure_model.engine_omitted_first_by_channel["Mg"]
    assert omission_start == {"step": 2, "time_s": pytest.approx(0.01)}
    omission = next(
        notice
        for notice in pressure_model.engine_omission_notices
        if "Mg" in notice.reason
    )
    assert "LOWER BOUND" in omission.reason
    assert "after the opening probe" in omission.reason
    assert "step 2" in omission.reason
    assert "t = 0.01 s" in omission.reason
    refusal = residue._residue_engine_omitted_target_refusal(
        "MgO",
        pressure_model.engine_omitted_channels_by_parent,
        engine_notices=(omission.reason,),
    )
    assert refusal is not None
    assert refusal.reason == "engine_omitted_channel:MgO"


def test_hashimoto_geometry_keeps_completed_channel_flux_after_omission() -> None:
    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.records import Notice
    import simulator.battery.residue as residue
    from simulator.battery.residue import _hashimoto_integrate_geometry

    initial = {"FeO": 1.0e-3, "MgO": 1.0e-3}
    notice = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="OpenIMCC omitted Mg; total mass loss / O-balance is a LOWER BOUND",
        origin="engine:openimcc",
    )

    def pressure_model(inventory, logp):
        p_o2 = 10.0**logp
        pressures = {
            "Fe": 1.0e-8 / math.sqrt(p_o2),
            "O2": 1.0e5 * p_o2,
        }
        if inventory.get("MgO") == initial["MgO"]:
            pressures["Mg"] = 1.0e-8 / math.sqrt(p_o2)
        else:
            pressure_model.engine_omitted_channels.add("Mg")
            pressure_model.engine_omitted_channels_by_parent["MgO"].add("Mg")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"MgO": set()}
    pressure_model.engine_notice_texts = {"fixture omitted Mg after step one"}
    pressure_model.engine_omission_notices = [notice]

    result = _hashimoto_integrate_geometry(
        initial,
        (
            residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            residue.ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
            residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        ),
        pressure_model,
        temperature_K=2073.0,
        duration_s=0.02,
        steps=2,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
    )

    assert result.evaporated_mol["Mg"] > 0.0
    assert 0.0 < result.inventory_mol["MgO"] < initial["MgO"]
    assert pressure_model.engine_omitted_first_by_channel["Mg"] == {
        "step": 2,
        "time_s": pytest.approx(0.01),
    }
    assert "step 2" in pressure_model.engine_omission_notices[0].reason
    assert "t = 0.01 s" in pressure_model.engine_omission_notices[0].reason


def test_hashimoto_oxygen_channel_omission_truncates_after_committed_flux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O", "O", None, 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def make_pressure_model(*, omit_oxygen_after_opening: bool):
        def pressure_model(_inventory, logp):
            if (
                omit_oxygen_after_opening
                and pressure_model._residue_step_context["step"] > 1
            ):
                return {"Fe": 1.0e-8 * 10.0 ** (-logp / 2.0)}
            return {
                "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
                "O": 1.0e-8 * 10.0 ** (logp / 2.0),
                "O2": 1.0e-8 * 10.0**logp,
            }

        pressure_model.engine = "openimcc"
        pressure_model.engine_available_channels = None
        pressure_model.engine_omitted_channels = set()
        pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
        pressure_model.engine_omitted_first_by_channel = {}
        pressure_model.engine_notice_texts = {"fixture drops O and O2"}
        pressure_model.engine_omission_notices = []
        pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()
        return pressure_model

    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda terms, *_args, **kwargs: (
            {"Fe": 1.0e-15}
            if kwargs.get("include_below_threshold") is True
            and any(term.source.species == "Fe" for term in terms)
            else {}
        ),
    )
    pressure_model = make_pressure_model(omit_oxygen_after_opening=True)
    result = residue._hashimoto_integrate_geometry(
        {"FeO": 1.0e-3},
        channels,
        pressure_model,
        temperature_K=2073.0,
        duration_s=0.02,
        steps=2,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
    )

    assert result.evaporated_mol["Fe"] > 0.0
    assert result.inventory_mol["FeO"] < 1.0e-3
    assert pressure_model.engine_omitted_channels_by_parent["FeO"] == set()
    assert pressure_model.engine_omitted_channels == {"O", "O2"}
    assert pressure_model.engine_omitted_first_by_channel["O"] == {
        "step": 2,
        "time_s": pytest.approx(0.01),
    }
    reason = residue._openimcc_residue_omission_reason(
        tuple(pressure_model.engine_omitted_channels),
        tuple(pressure_model.engine_notice_texts),
        pressure_model.engine_omitted_first_by_channel,
        truncation_reason=(
            pressure_model._residue_omission_trajectory.truncation_reason
        ),
    )
    assert "LOWER BOUND" in reason
    assert "residue_trajectory_truncated_oxygen_channels_missing" in reason
    assert "step 2" in reason
    assert "trajectory truncated because residue_trajectory_truncated_oxygen_channels_missing" in reason
    refusal = residue._residue_trajectory_truncation_target_refusal(
        "FeO",
        residue._residue_trajectory_truncation_record(
            pressure_model._residue_omission_trajectory
        ),
    )
    assert refusal is not None
    assert refusal.reason == "residue_trajectory_truncated_oxygen_channels_missing"
    assert "step 2" in refusal.detail

    def missing_at_opening(_inventory, logp):
        return {"Fe": 1.0e-8 * 10.0 ** (-logp / 2.0)}

    missing_at_opening.engine = "openimcc"
    missing_at_opening.engine_available_channels = None
    missing_at_opening.engine_omitted_channels = set()
    missing_at_opening.engine_omitted_channels_by_parent = {"FeO": set()}
    missing_at_opening.engine_omitted_first_by_channel = {}
    missing_at_opening.engine_notice_texts = {"fixture starts without oxygen channels"}
    missing_at_opening.engine_omission_notices = []
    with pytest.raises(residue.ResidueInventoryRefusal) as opening_refusal:
        residue.integrate_residue_inventory(
            {"FeO": 1.0e-3},
            channels,
            missing_at_opening,
            temperature_K=2073.0,
            duration_s=0.02,
            area_evolution_m2=(1.0e-4,),
        )
    assert opening_refusal.value.reason == "residue_oxygen_channels_missing"


def test_residue_integrator_refuses_root_above_bracket_without_floor_evaporation() -> None:
    from simulator.battery.residue import ResidueInventoryRefusal, integrate_residue_inventory

    starting = {"FeO": 1.0e-3}
    fe_channel, _, oxygen_channel = _residue_channels()
    fe_molar_mass = parse_formula("Fe").molar_mass_kg_per_mol()
    oxygen_scale = fe_channel.alpha / (
        oxygen_channel.alpha * math.sqrt(fe_molar_mass)
    )

    def pressure_model(inventory: dict[str, float], logp: float):
        displacement = logp - 10.0
        return {
            "Fe": 2.0 * inventory.get("FeO", 0.0) / starting["FeO"]
            * 10.0 ** (-0.5 * displacement),
            "O2": oxygen_scale * 10.0**displacement,
        }

    with pytest.raises(ResidueInventoryRefusal) as refused:
        integrate_residue_inventory(
            starting,
            (fe_channel, oxygen_channel),
            pressure_model,
            temperature_K=2073.0,
            duration_s=30.0,
            area_evolution_m2=(1.0e-18,),
        )

    assert refused.value.reason == "residue_oxygen_balance_failed"
    assert "no root in the declared pO2 bracket" in refused.value.detail


def test_residue_integrator_retains_floor_steps_and_time_fraction() -> None:
    import simulator.battery.residue as residue

    def pressure_model(inventory: dict[str, float], log10_pO2_bar: float):
        pO2_bar = 10.0**log10_pO2_bar
        return {
            "Fe": 1.0e-3 * inventory.get("FeO", 0.0) / math.sqrt(pO2_bar),
            "O2": 1.0e50 * pO2_bar,
        }

    result = residue.integrate_residue_inventory(
        {"FeO": 1.0e-3},
        (_residue_channels()[0], _residue_channels()[2]),
        pressure_model,
        temperature_K=2073.0,
        duration_s=90.0,
        area_evolution_m2=(1.0e-4, 1.0e-4, 1.0e-4),
    )

    assert result.pO2_balance_bracket_boundary_by_step == ("lower", None, None)
    assert result.pO2_balance_floor_steps == 1
    assert result.pO2_balance_floor_first_step == 1
    assert result.pO2_balance_floor_time_fraction == pytest.approx(1.0 / 3.0)
    assert result.pO2_balance_floor_time_s == pytest.approx(30.0)
    assert result.pO2_balance_floor_pO2_bar == pytest.approx(1.0e-30)


def test_buffered_residue_keeps_printed_fo2_and_accounts_reservoir_exchange() -> None:
    from simulator.battery.residue import ResidueChannel, integrate_residue_inventory

    requested_logp = -3.25
    seen_logp: list[float] = []
    starting = {"FeO": 1.0e-3}
    fe_alpha, alpha_source = _residue_catalog_alpha("Fe")
    result = integrate_residue_inventory(
        starting,
        (ResidueChannel("Fe", "Fe", "FeO", fe_alpha, alpha_source),),
        lambda _inventory, logp: seen_logp.append(logp) or {"Fe": 1.0e-3},
        temperature_K=1773.15,
        duration_s=60.0,
        area_evolution_m2=(1.0e-4, 1.0e-4),
        buffered_fO2_log=requested_logp,
    )

    assert seen_logp == [requested_logp, requested_logp]
    assert result.pO2_bar_by_step == (10.0**requested_logp,) * 2
    assert result.residue_mol["FeO"] < starting["FeO"]
    assert result.buffer_oxygen_exchange_mol < 0.0
    assert result.atom_closure_mol["O"] == pytest.approx(0.0, abs=1.0e-15)
    assert result.atom_closure_mol["Fe"] == pytest.approx(0.0, abs=1.0e-15)


@pytest.mark.parametrize(
    ("alpha", "zero_parent_pressure"),
    ((0.0, False), (0.2, True)),
)
def test_residue_zero_alpha_or_zero_pressure_is_no_change(
    alpha: float, zero_parent_pressure: bool
) -> None:
    from simulator.battery.residue import integrate_residue_inventory

    channels = list(_residue_channels())
    channels[0] = replace(channels[0], alpha=alpha)
    if alpha == 0.0:
        channels[1] = replace(channels[1], alpha=0.0)
        channels[2] = replace(channels[2], alpha=0.0)
    starting = {"FeO": 0.01, "MgO": 0.01}

    def pressure_model(inventory: dict[str, float], log10_pO2_bar: float):
        pressures = _residue_pressure_model(inventory, log10_pO2_bar)
        if zero_parent_pressure:
            pressures["Fe"] = 0.0
            pressures["Mg"] = 0.0
        return pressures

    result = integrate_residue_inventory(
        starting,
        tuple(channels),
        pressure_model,
        temperature_K=2073.0,
        duration_s=60.0,
        area_evolution_m2=(0.01, 0.01),
    )
    assert result.residue_mol == starting
    assert all(amount == 0.0 for amount in result.evaporated_mol.values())
    _assert_residue_atoms_close(
        starting, dict(result.residue_mol), dict(result.evaporated_mol)
    )


@pytest.mark.parametrize("positive_parent", (False, True))
def test_openimcc_zero_alpha_parent_is_present_but_not_sent_to_flux(
    positive_parent: bool,
) -> None:
    import simulator.battery.residue as residue

    fe, mg, oxygen = _residue_channels(fe_alpha=0.0)
    channels = (fe, mg, oxygen) if positive_parent else (fe, oxygen)
    starting = {"FeO": 0.01, **({"MgO": 0.01} if positive_parent else {})}

    def pressure_model(inventory, log10_pO2_bar):
        pressures = _residue_pressure_model(inventory, log10_pO2_bar)
        return {channel.species: pressures[channel.species] for channel in channels}

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = None
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {
        "FeO": set(), "MgO": set()
    }
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = set()
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    result = residue.integrate_residue_inventory(
        starting,
        channels,
        pressure_model,
        temperature_K=2073.0,
        duration_s=60.0,
        area_evolution_m2=(0.01,),
    )

    assert result.residue_mol["FeO"] == starting["FeO"]
    assert result.evaporated_mol.get("Fe", 0.0) == 0.0
    if positive_parent:
        assert result.residue_mol["MgO"] < starting["MgO"]
        assert result.evaporated_mol["Mg"] > 0.0
    else:
        assert result.residue_mol == starting
        assert not result.evaporated_mol


def test_residue_finite_step_oxygen_tracks_actual_parent_depletion_and_re_solves() -> None:
    from simulator.battery.residue import integrate_residue_inventory

    starting = {"FeO": 1.0, "MgO": 1.0}
    channels = _residue_channels()
    sampled_compositions: list[dict[str, float]] = []

    def pressure_model(inventory: dict[str, float], log10_pO2_bar: float):
        if not sampled_compositions or sampled_compositions[-1] != inventory:
            sampled_compositions.append(dict(inventory))
        return _residue_pressure_model(inventory, log10_pO2_bar)

    result = integrate_residue_inventory(
        starting,
        channels,
        pressure_model,
        temperature_K=2073.0,
        duration_s=200.0,
        area_evolution_m2=(1.0, 1.0),
    )
    assert len(result.pO2_bar_by_step) == 2
    assert result.pO2_bar_by_step[0] != pytest.approx(result.pO2_bar_by_step[1], rel=1.0e-6)
    assert len(sampled_compositions) == 2
    for pO2_bar, composition in zip(result.pO2_bar_by_step, sampled_compositions, strict=True):
        assert pO2_bar is not None
        pressures = _residue_pressure_model(composition, math.log10(pO2_bar))
        channels_for_root = (
            replace(
                _species_metadata("Fe", "FeO", alpha=channels[0].alpha),
                species="Fe",
            ),
            replace(
                _species_metadata("Mg", "MgO", alpha=channels[1].alpha),
                species="Mg",
            ),
            replace(_species_metadata("O2", None, alpha=1.0), species="O2"),
        )
        root_residual = _relative_residual_at(
            lambda _logp, pressures=pressures: pressures,
            channels_for_root,
            2073.0,
            pO2_bar,
        )
        assert root_residual < 1.0e-9

    oxygen_from_parent_debits = (
        starting["FeO"] - result.residue_mol["FeO"]
        + starting["MgO"] - result.residue_mol["MgO"]
    )
    assert result.evaporated_mol["O2"] == pytest.approx(
        oxygen_from_parent_debits / 2.0, rel=1.0e-12
    )
    _assert_residue_atoms_close(
        starting, dict(result.residue_mol), dict(result.evaporated_mol)
    )


def test_residue_missing_area_evolution_is_typed_absence() -> None:
    from simulator.battery.residue import (
        ResidueInventoryRefusal,
        integrate_residue_inventory,
    )

    with pytest.raises(ResidueInventoryRefusal) as refusal:
        integrate_residue_inventory(
            {"FeO": 1.0},
            (_residue_channels()[0], _residue_channels()[2]),
            lambda _inventory, _logp: {},
            temperature_K=2073.0,
            duration_s=1.0,
        )
    assert refusal.value.reason == "melt_surface_area_evolution_missing"


@pytest.mark.parametrize("engine", ("IA", "openimcc"))
def test_hashimoto_exhaustion_is_removed_before_either_engine_and_atom_closes(
    engine: str,
) -> None:
    from simulator.battery.residue import _hashimoto_integrate_geometry

    # This is the ~6.84e-10 mole-fraction FeO that previously reached IMCC-SF04.
    starting = {"FeO": 6.84e-10, "MgO": 1.0}
    observed_compositions: list[dict[str, float]] = []

    def engine_pressure(inventory: dict[str, float], log10_pO2_bar: float):
        observed_compositions.append(dict(inventory))
        return _residue_pressure_model(inventory, log10_pO2_bar)

    # IA and OpenIMCC both enter the same engine-neutral integration policy.
    assert engine in {"IA", "openimcc"}
    values, _pO2, exhausted, refusal, atom_closure, _floor = _hashimoto_integrate_geometry(
        starting,
        _residue_channels(),
        engine_pressure,
        temperature_K=2073.0,
        duration_s=1.0,
        steps=1,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
    )

    assert refusal is None
    assert values["FeO"] == 0.0
    assert observed_compositions
    assert all("FeO" not in composition for composition in observed_compositions)
    assert len(exhausted) == 1
    assert exhausted[0]["reason"] == "component_exhausted"
    assert exhausted[0]["component"] == "FeO"
    assert exhausted[0]["remaining_moles"] == pytest.approx(6.84e-10)
    assert exhausted[0]["step"] == 1
    assert max(abs(value) for value in atom_closure.values()) < 1.0e-15


@pytest.mark.parametrize("engine", ("IA", "openimcc"))
def test_hashimoto_nonconvergence_is_partial_per_run_and_cohort_continues(
    engine: str,
) -> None:
    from simulator.battery.residue import (
        ResidueEngineNonconvergence,
        _hashimoto_integrate_geometry,
    )

    starting = {"FeO": 1.0, "MgO": 1.0}
    calls = 0

    def failed_engine(_inventory: dict[str, float], _log10_pO2_bar: float):
        nonlocal calls
        calls += 1
        raise ResidueEngineNonconvergence(engine, "injected nonconvergence")

    per_run_results = []
    per_run_results.append(
        _hashimoto_integrate_geometry(
            starting,
            _residue_channels(),
            failed_engine,
            temperature_K=2073.0,
            duration_s=2.0,
            steps=1,
            geometry_policy_id="sphere_constant",
            initial_area_m2=1.0e-4,
        )
    )
    assert calls == 2  # coarse interval, then the single half-step retry
    assert len(per_run_results[0]) == 5
    refusal = per_run_results[0][3]
    assert refusal is not None
    assert isinstance(refusal, ResidueEngineNonconvergence)
    assert refusal.reason == "engine_nonconvergence"
    assert refusal.engine == engine
    assert refusal.composition_mol == starting
    assert refusal.step == 1
    assert refusal.time_reached_s == 0.0
    assert "halving" in str(refusal.retry)

    # A refusal from one physical run is data for that run; it does not escape
    # the shared geometry runner or prevent the next run from completing.
    per_run_results.append(
        _hashimoto_integrate_geometry(
            starting,
            _residue_channels(),
            _residue_pressure_model,
            temperature_K=2073.0,
            duration_s=0.01,
            steps=1,
            geometry_policy_id="sphere_constant",
            initial_area_m2=1.0e-6,
        )
    )
    assert len(per_run_results) == 2
    assert per_run_results[1][3] is None
