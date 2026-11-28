from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import scripts.grid_pregrind as grid_pregrind
import scripts.grid_pregrind_writer as grid_pregrind_writer
import simulator.melt_backend.vaporock as vaporock_module
from tests._plugins.time_isolation import patch_module_time
from scripts.grid_pregrind import (
    DEFAULT_FEEDSTOCKS,
    build_grid_points,
    composition_wt_pct_to_mol,
    expand_composition_axes,
    generate_simplex_grid,
    kress91_partitioned_composition_mol,
    load_feedstock_box,
    melts_composition_wt_pct,
    point_inputs,
    temperature_grid,
)
from scripts.grid_pregrind_writer import (
    CACHE_V2_SCHEMA_VERSION,
    COMPONENT_FIELDS,
    FINDER_INPUT_FIELDS,
    GridCacheWriter,
    cache_v2_identity_manifest,
    cache_v2_key_hash,
    cache_v2_key_hash_from_grid_row,
    canonical_input_vector,
    expedited_key,
)
from simulator.engine_pool import EngineWorkerTimeout
from simulator.config import ENGINE_MODEL_UNAVAILABLE
from scripts.grind_harvest import harvest_snapshot
from simulator.melt_backend.thermoengine import ThermoEngineBackend
from simulator.fe_redox import Kress91InvalidControls as _ORIGINAL_KRESS91_INVALID_CONTROLS
from simulator.melt_backend.vaporock import VapoRockBackend as _ORIGINAL_VAPOROCK_BACKEND


def test_feedstock_simplex_grid_sums_deduplicates_and_respects_bounds():
    bounds = load_feedstock_box(DEFAULT_FEEDSTOCKS)
    points = generate_simplex_grid(bounds)

    assert points
    keys = {
        tuple(point.get(oxide, 0.0) for oxide in bounds)
        for point in points
    }
    assert len(keys) == len(points)
    for point in points:
        assert math.isclose(sum(point.values()), 100.0, abs_tol=1e-12)
        for oxide, (lower, upper) in bounds.items():
            value = point.get(oxide, 0.0)
            assert lower <= value <= upper
            assert math.isclose(value / 10.0, round(value / 10.0), abs_tol=1e-12)

    expanded, spec = expand_composition_axes(DEFAULT_FEEDSTOCKS, points)
    assert expanded
    assert len(spec["cr2o3_levels_wt_pct"]) in {2, 3}
    for point in expanded:
        assert len(point) == 14
        assert math.isclose(sum(point.values()), 100.0, abs_tol=1e-12)


def test_grid_seed_is_deterministic_and_temperature_band_is_dense():
    compositions = [
        {"SiO2": 50.0, "FeO": 25.0, "MgO": 25.0},
        {"SiO2": 45.0, "FeO": 30.0, "MgO": 25.0},
    ]
    temperatures = temperature_grid()

    assert len(temperatures) == 27
    assert 1125.0 in temperatures
    assert 1425.0 not in temperatures
    total_a, first = build_grid_points(
        compositions, temperatures, [-9.0, -8.0], seed=178, limit=20
    )
    total_b, second = build_grid_points(
        compositions, temperatures, [-9.0, -8.0], seed=178, limit=20
    )
    _total_c, third = build_grid_points(
        compositions, temperatures, [-9.0, -8.0], seed=179, limit=20
    )
    assert total_a == total_b == len(compositions) * len(temperatures) * 2
    assert first == second
    assert first != third
    assert {point.pressure_bar for point in first} == {1.0}


def test_backend_selector_defaults_to_subprocess_and_accepts_thermoengine():
    default_args = grid_pregrind.parser().parse_args([])
    thermoengine_args = grid_pregrind.parser().parse_args(
        [
            "--backend",
            "thermoengine",
            "--thermoengine-equilibrate-timeout-s",
            "91",
            "--thermoengine-health-timeout-s",
            "31",
        ]
    )

    assert default_args.backend == "subprocess"
    assert default_args.engine_epoch == 3
    from engines.alphamelts.thermoengine import THERMOENGINE_HEALTH_TIMEOUT_S
    assert (
        default_args.thermoengine_health_timeout_s
        == THERMOENGINE_HEALTH_TIMEOUT_S
    )
    assert grid_pregrind.backend_config(default_args)["mode"] == "subprocess"
    assert grid_pregrind.backend_config(default_args)[
        "vapor_transport_pO2_bar"
    ] == pytest.approx(1.0e-9)
    explicit_subprocess_args = grid_pregrind.parser().parse_args(
        ["--backend", "subprocess"]
    )
    point = grid_pregrind.GridPoint(
        ordinal=0,
        temperature_C=1400.0,
        intended_fO2_log=-9.0,
        pressure_bar=1.0,
        composition_wt_pct={"SiO2": 50.0, "FeO": 25.0, "MgO": 25.0},
    )
    assert grid_pregrind.point_inputs(
        point, default_args
    ) == grid_pregrind.point_inputs(point, explicit_subprocess_args)
    assert thermoengine_args.backend == "thermoengine"
    subprocess_config = grid_pregrind.backend_config(default_args)
    subprocess_config.pop("vapor_transport_pO2_bar")
    assert grid_pregrind.backend_config(thermoengine_args) == {
        **subprocess_config,
        "grid_backend_name": "thermoengine",
        "mode": "thermoengine",
        "thermoengine_equilibrate_timeout_s": 91.0,
        "thermoengine_health_timeout_s": 31.0,
    }
    thermoengine_inputs = grid_pregrind.point_inputs(point, thermoengine_args)
    assert thermoengine_inputs["subprocess_run_mode"] == "isothermal"
    assert thermoengine_inputs["fO2_log"] == point.intended_fO2_log
    assert 0.0 < thermoengine_inputs["kress91_fixed_ferric_fraction"] < 1.0
    assert thermoengine_inputs["composition_mol"]["FeO"] > 0.0
    assert thermoengine_inputs["composition_mol"]["Fe2O3"] > 0.0

    assert not hasattr(grid_pregrind, "_ThermoEngineSpawnContext")
    assert grid_pregrind.EngineWorkerPool.__module__ == (
        "simulator.engine_pool"
    )


def test_grid_point_refuses_undeclared_non_melts_component() -> None:
    point = grid_pregrind.GridPoint(
        ordinal=0,
        temperature_C=1500.0,
        intended_fO2_log=-8.0,
        pressure_bar=1.0,
        composition_wt_pct={"SiO2": 99.0, "CaF2": 1.0},
    )
    args = grid_pregrind.parser().parse_args(["--backend", "thermoengine"])

    with pytest.raises(ValueError, match="CaF2"):
        grid_pregrind.alphamelts_queue_domain_reason(point)
    with pytest.raises(ValueError, match="CaF2"):
        grid_pregrind.point_inputs(point, args)


def test_measured_ferric_split_is_zeroed_for_melts_and_kept_in_mole_inventory():
    composition = {"SiO2": 70.0, "FeO": 20.0, "Fe2O3": 10.0}
    point = grid_pregrind.GridPoint(
        ordinal=0,
        temperature_C=1500.0,
        intended_fO2_log=-8.0,
        pressure_bar=1.0,
        composition_wt_pct=composition,
    )

    melts = melts_composition_wt_pct(point)
    moles = composition_wt_pct_to_mol(composition, batch_mass_kg=100.0)
    from simulator.core import MOLAR_MASS

    assert melts["FeO"] == pytest.approx(
        grid_pregrind.feot_equivalent_wt_pct(composition)
    )
    assert melts["Fe2O3"] == 0.0
    assert moles["FeO"] == pytest.approx(
        20.0 / float(MOLAR_MASS["FeO"]) * 1000.0
    )
    assert moles["Fe2O3"] == pytest.approx(
        10.0 / float(MOLAR_MASS["Fe2O3"]) * 1000.0
    )


def test_kress_partition_preserves_iron_and_moves_target_into_composition():
    composition = {
        "SiO2": 50.0,
        "TiO2": 1.5,
        "Al2O3": 15.0,
        "FeO": 10.0,
        "Fe2O3": 0.0,
        "MgO": 7.0,
        "CaO": 11.0,
        "Na2O": 3.0,
        "K2O": 0.3,
    }
    baseline = composition_wt_pct_to_mol(composition)
    reducing = kress91_partitioned_composition_mol(
        composition, temperature_C=1400.0, intended_fO2_log=-12.0
    )
    oxidizing = kress91_partitioned_composition_mol(
        composition, temperature_C=1400.0, intended_fO2_log=-5.0
    )
    total_fe = baseline["FeO"] + 2.0 * baseline["Fe2O3"]
    for partitioned in (reducing, oxidizing):
        assert math.isclose(
            partitioned["FeO"] + 2.0 * partitioned["Fe2O3"],
            total_fe,
            rel_tol=0.0,
            abs_tol=1.0e-12,
        )
    assert oxidizing["Fe2O3"] > reducing["Fe2O3"] > 0.0
    assert oxidizing["FeO"] < reducing["FeO"]


def test_thermoengine_fixed_ferric_grind_prep_solves_mare_matrix_when_installed():
    backend = ThermoEngineBackend()
    try:
        available = backend.initialize(
            {
                "thermoengine_equilibrate_timeout_s": 90.0,
                "thermoengine_health_timeout_s": 30.0,
            }
        )
    except ImportError as exc:
        pytest.skip(f"ThermoEngine transport unavailable: {exc}")
    if not available:
        pytest.skip("ThermoEngine transport unavailable")

    feedstocks = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "data" / "feedstocks.yaml")
        .read_text(encoding="utf-8")
    )
    args = grid_pregrind.parser().parse_args(["--backend", "thermoengine"])
    try:
        for feedstock_id in (
            "lunar_mare_low_ti",
            "lunar_mare_high_ti",
            "lunar_highland",
            "lunar_mare_lms1",
        ):
            composition = feedstocks[feedstock_id]["composition_wt_pct"]
            excluded_species = grid_pregrind.declared_trace_components(
                feedstocks[feedstock_id]
            )
            for temperature_C in (1500.0, 1600.0, 1700.0):
                point = grid_pregrind.GridPoint(
                    ordinal=0,
                    temperature_C=temperature_C,
                    intended_fO2_log=-8.0,
                    pressure_bar=1.0,
                    composition_wt_pct=composition,
                    melts_excluded_species=excluded_species,
                    melts_exclusion_basis="feedstock.trace_elements",
                )
                inputs = point_inputs(point, args)
                result = backend.equilibrate(
                    temperature_C=temperature_C,
                    composition_kg=None,
                    fO2_log=None,
                    pressure_bar=1.0,
                    composition_mol=inputs["composition_mol"],
                    composition_mol_by_account=inputs[
                        "composition_mol_by_account"
                    ],
                    species_formula_registry=None,
                )

                assert inputs["composition_mol"]["FeO"] > 0.0
                assert inputs["composition_mol"]["Fe2O3"] > 0.0
                assert result.status == "ok", (
                    feedstock_id,
                    temperature_C,
                    result.diagnostics,
                    inputs["composition_mol"],
                )
                assert math.isfinite(result.fO2_log)
                assert result.ledger_transition is None
                assert result.chem_potentials
                assert result.phase_affinities
    finally:
        backend.close()


def test_iron_free_points_retain_engine_fo2_constraint_axis_before_sharding():
    composition = {"SiO2": 50.0, "MgO": 25.0, "CaO": 25.0}
    total, points = build_grid_points(
        [composition], [1200.0, 1300.0], [-12.0, -9.0, -5.0], seed=178
    )

    assert total == len(points) == 6
    assert {point.intended_fO2_log for point in points} == {-12.0, -9.0, -5.0}
    assert {point.ordinal % 3 for point in points} == {0, 1, 2}


def test_intended_fo2_is_serialized_and_partitioned_couple_keys_the_point():
    composition = {"SiO2": 50.0, "FeO": 25.0, "MgO": 25.0}
    _total, points = build_grid_points(
        [composition], [1400.0], [-12.0, -5.0], seed=178
    )
    args = SimpleNamespace(
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    vectors = [point_inputs(point, args) for point in points]

    assert {item["pressure_bar"] for item in vectors} == {1.0}
    assert {item["fO2_log"] for item in vectors} == {-12.0, -5.0}
    assert {item["subprocess_run_mode"] for item in vectors} == {"isothermal"}
    assert vectors[0]["composition_mol"] != vectors[1]["composition_mol"]
    assert expedited_key(vectors[0]) != expedited_key(vectors[1])
    assert "intended_fO2_log" not in canonical_input_vector(vectors[0])


def test_epoch3_fo2_materialization_yields_eight_absolute_keys(tmp_path):
    composition = {
        "SiO2": 45.0,
        "Al2O3": 15.0,
        "FeO": 10.0,
        "Fe2O3": 5.0,
        "MgO": 10.0,
        "CaO": 10.0,
        "Na2O": 5.0,
        "TiO2": 0.0,
        "Cr2O3": 0.0,
        "MnO": 0.0,
        "NiO": 0.0,
        "CoO": 0.0,
        "K2O": 0.0,
        "P2O5": 0.0,
    }
    levels = tuple(float(value) for value in range(-12, -4))
    _total, points = build_grid_points(
        [composition], [1400.0], levels, seed=178
    )
    args = SimpleNamespace(
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    database = tmp_path / "epoch3-slice.db"
    with GridCacheWriter(database, engine_epoch=3) as writer:
        batch_id = writer.ensure_batch(
            label="epoch3-verification-slice",
            kind="fixed",
            seed=178,
            params={"engine_fO2_constraint": "absolute"},
        )
        for point in points:
            assert writer.materialize_key(
                point_inputs(point, args),
                batch_id=batch_id,
                shuffle_rank=point.ordinal,
                shard=0,
                intended_fO2_log=point.intended_fO2_log,
            )
        rows = writer.connection.execute(
            "SELECT canonical_vector, intended_fO2_log, expedited_key FROM grid_keys "
            "ORDER BY intended_fO2_log"
        ).fetchall()

    persisted = [json.loads(row[0])["fO2_log"] for row in rows]
    intended = [row[1] for row in rows]
    assert persisted == intended == list(levels)
    assert len({row[2] for row in rows}) == 8


def test_adjusted_kress_partition_and_row_provenance_stay_coupled(
    monkeypatch,
    tmp_path,
):
    from simulator import fe_redox

    composition = {
        "SiO2": 50.0,
        "TiO2": 0.0,
        "Al2O3": 0.0,
        "Fe2O3": 0.0,
        "Cr2O3": 0.0,
        "FeO": 25.0,
        "MnO": 0.0,
        "MgO": 25.0,
        "NiO": 0.0,
        "CoO": 0.0,
        "CaO": 0.0,
        "Na2O": 0.0,
        "K2O": 0.0,
        "P2O5": 0.0,
    }
    point = grid_pregrind.GridPoint(
        ordinal=0,
        temperature_C=1100.0,
        intended_fO2_log=-9.0,
        pressure_bar=1.0,
        composition_wt_pct=composition,
    )
    args = SimpleNamespace(
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    applied_temperatures_K: list[float] = []
    original_split = fe_redox.kress91_split

    def capture_split(*args, **kwargs):
        applied_temperatures_K.append(float(kwargs["T_K"]))
        return original_split(*args, **kwargs)

    monkeypatch.setattr(fe_redox, "kress91_split", capture_split)

    inputs = point_inputs(point, args)
    provenance = inputs["kress91_partition_provenance"]

    assert inputs["temperature_C"] == 1100.0
    assert provenance["requested_temperature_C"] == inputs["temperature_C"]
    assert provenance["applied_temperature_C"] == 1200.0
    assert provenance["action_reason"] == "adjusted_to_liquid_authority_gate"
    assert applied_temperatures_K == [
        pytest.approx(provenance["applied_temperature_C"] + 273.15)
    ]
    assert inputs["composition_mol"] != composition_wt_pct_to_mol(composition)
    with GridCacheWriter(tmp_path / "grid.db") as writer:
        batch_id = writer.ensure_batch(
            label="kress-provenance",
            kind="fixed",
            seed=178,
            params={"test": True},
        )
        assert writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=point.intended_fO2_log,
        )
        # A pre-t299 populated row already has the legacy provenance JSON but
        # lacks the dedicated fixed-ferric scalar columns. Re-materialization
        # must backfill those columns without treating unchanged provenance as
        # drift.
        writer.connection.execute(
            "UPDATE grid_keys SET kress91_fixed_ferric_fraction = NULL, "
            "kress91_fixed_ferric_fraction_repr = NULL"
        )
        assert not writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=point.intended_fO2_log,
        )
        writer.connection.execute(
            "UPDATE grid_keys SET kress91_partition_provenance_json = NULL, "
            "kress91_fixed_ferric_fraction = NULL, "
            "kress91_fixed_ferric_fraction_repr = NULL"
        )
        assert not writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=point.intended_fO2_log,
        )
        pending = writer.pending_rows(batch_id=batch_id)

    assert pending[0]["inputs"]["kress91_partition_provenance"] == provenance
    assert pending[0]["inputs"]["kress91_fixed_ferric_fraction"] == pytest.approx(
        inputs["kress91_fixed_ferric_fraction"]
    )
    assert pending[0]["inputs"]["composition_mol"] == inputs["composition_mol"]


def _inputs(temperature_C: float) -> dict:
    composition = {
        "SiO2": 10.0,
        "TiO2": 0.0,
        "Al2O3": 0.0,
        "Fe2O3": 1.0,
        "Cr2O3": 0.0,
        "FeO": 5.0,
        "MnO": 0.0,
        "MgO": 0.0,
        "NiO": 0.0,
        "CoO": 0.0,
        "CaO": 1.0,
        "Na2O": 0.0,
        "K2O": 0.0,
        "P2O5": 0.0,
    }
    values = {
        "temperature_C": temperature_C,
        "kress91_fixed_ferric_fraction": 2.0 / 7.0,
        "kress91_partition_provenance": (
            grid_pregrind.kress91_partition_authority_record(
                temperature_C=temperature_C
            )
        ),
        "composition_kg": None,
        "fO2_log": -9.0,
        "commanded_pO2_bar": 1.0e-9,
        "vapor_transport_pO2_bar": 1.0e-9,
        "vapor_pressure_provider_selection": "activity-antoine",
        "pressure_bar": 1.0,
        "composition_mol": composition,
        "composition_mol_by_account": {"process.cleaned_melt": composition},
        "species_formula_registry": None,
        "mode": "subprocess",
        "subprocess_run_mode": "isothermal",
        "redox_buffer": None,
        "fO2_offset": None,
        "Fe3Fet_Liq": None,
        "model": "MELTSv1.0.2",
        "timeout_s": 20.0,
        "require_petthermotools": False,
        "thermoengine_health_timeout_s": 8.0,
    }
    values.update({name: None for name in FINDER_INPUT_FIELDS})
    return values


def _output(status: str = "ok") -> dict:
    return {
        "status": status,
        "status_kind": "success" if status == "ok" else "refusal",
        "refusal_reason": None if status == "ok" else "test_refusal",
        "raw_payload": json.dumps({"stdout": "native output\n"}),
        "raw_payload_format": "alphamelts-subprocess-capture-v1",
        "timing_s": 1.2345678901234567,
        "engine_version": "alphaMELTS test",
        "engine_mode": "subprocess",
        "engine_model": "MELTSv1.0.2",
        "run_mode": "isothermal",
        "applied_timeout_s": 20.0,
        "native_input": {"SiO2": 66.66666666666667},
        "generic": {
            "temperature_C": 1200.1234567890123,
            "requested_temperature_C": 1200.0,
            "pressure_bar": 1.0,
            "phases_present": ["liquid"],
            "phase_masses_kg": {"liquid": 0.1},
            "phase_species_mol": {
                "olivine0": {"(Mg0.8Fe0.2)2SiO4": 0.25},
                "olivine1": {"(Mg0.6Fe0.4)2SiO4": 0.35},
            },
            "phase_species_kg": {
                "olivine0": {"(Mg0.8Fe0.2)2SiO4": 0.04},
                "olivine1": {"(Mg0.6Fe0.4)2SiO4": 0.06},
            },
            "phase_instances": [
                {
                    "instance_id": "olivine0",
                    "phase": "olivine",
                    "solver_basis_mass_kg": 0.04,
                    "physical_mass_kg": 0.04,
                    "formula_or_endmember_token": "(Mg0.8Fe0.2)2SiO4",
                    "composition_wt_pct": {"SiO2": 40.0, "FeO": 10.0},
                    "reference_basis": "alphamelts_solver_phase_amount",
                },
                {
                    "instance_id": "olivine1",
                    "phase": "olivine",
                    "solver_basis_mass_kg": 0.06,
                    "physical_mass_kg": 0.06,
                    "formula_or_endmember_token": "(Mg0.6Fe0.4)2SiO4",
                    "composition_wt_pct": {"SiO2": 35.0, "FeO": 30.0},
                    "reference_basis": "alphamelts_solver_phase_amount",
                }
            ],
            "phase_compositions": {},
            "liquid_fraction": 1.0,
            "phase_assemblage_available": True,
            "liquid_composition_wt_pct": {"SiO2": 66.66666666666667},
            "liquid_viscosity_Pa_s": 2.5,
            "liquid_density_kg_m3": 2650.0,
            "system_enthalpy": -1059377.10,
            "system_entropy": 268.91,
            "system_volume": 34.56e-6,
            "system_heat_capacity_Cp": 143.47,
            "system_dVdP": -183.54,
            "system_dVdT": 2897.97,
            "system_fO2_delta_QFM": -4.229,
            "system_solid_density_rhos": None,
            "system_phi": 1.0,
            "system_chisqr": None,
            "phase_thermo": {
                "liquid": {
                    "enthalpy_J": -1059377.10,
                    "volume_m3": 34.56e-6,
                    "density_kg_m3": 2893.824,
                    "reference_mass_kg": 0.1,
                    "reference_basis": "alphamelts_solver_phase_amount",
                }
            },
            "chem_potentials": None,
            "phase_affinities": None,
            "solid_composition_wt_pct": {},
            "bulk_composition_wt_pct": {"SiO2": 49.3753},
            "vapor_pressures_Pa": {"SiO": 12.5},
            "vapor_pressures_source": {
                "SiO": "builtin_authoritative:test"
            },
            "activity_coefficients": {},
            "fO2_log": -9.0,
            "warnings": [],
            "ledger_transition": None,
            "status": status,
            "sulfur_saturation": None,
            "liquidus_T_C": None,
            "diagnostics": {},
        },
        "alphamelts": {
            "backend_status": status,
            "backend_warnings": [],
            "engine_version": "alphaMELTS test",
            "mode": "subprocess",
            "fO2_log": -9.0,
            "intrinsic_fO2_log": -9.0,
        },
        "finder": {},
        "host": "test-host",
    }


def test_subprocess_crash_is_failure_not_refusal():
    assert grid_pregrind._status_kind(
        "out_of_domain", "subprocess_died"
    ) == "failure"
    assert grid_pregrind._status_kind(
        "out_of_domain", "no_convergence"
    ) == "refusal"


def test_stale_explicit_fo2_key_is_typed_refusal_before_engine(monkeypatch):
    class NoCallBackend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **_kwargs):
            pytest.fail("stale key reached engine")

    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", NoCallBackend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", SimpleNamespace())
    inputs = {**_inputs(1400.0), "intended_fO2_log": -8.0}

    _key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "refusal"
    assert output["refusal_reason"] == "stale_explicit_fo2_key"
    raw = json.loads(output["raw_payload"])
    assert raw["engine_invoked"] is False
    assert raw["preflight_refusal"]["persisted_fO2_log"] == -9.0
    assert raw["preflight_refusal"]["intended_fO2_log"] == -8.0


@pytest.mark.parametrize("oxide", ["CaO", "FeO", "Fe2O3"])
def test_grind_zero_component_boundary_refuses_before_engine(oxide, monkeypatch):
    class NoCallBackend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **_kwargs):
            pytest.fail("zero-component GRIND cell reached engine")

    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", NoCallBackend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", SimpleNamespace())
    inputs = {**_inputs(1400.0), "intended_fO2_log": -9.0}
    inputs["composition_mol"] = dict(inputs["composition_mol"])
    inputs["composition_mol"][oxide] = 0.0

    _key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "refusal"
    assert output["refusal_reason"] == "zero_component_boundary"
    raw = json.loads(output["raw_payload"])
    assert raw["engine_invoked"] is False
    assert raw["preflight_refusal"]["zero_boundary_components"] == [oxide]
    assert raw["preflight_refusal"]["boundary_predicate"] == "component_mol == 0.0"


def test_grind_missing_boundary_component_refuses_before_engine(monkeypatch):
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", SimpleNamespace())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", SimpleNamespace())
    inputs = {**_inputs(1400.0), "intended_fO2_log": -9.0}
    inputs["composition_mol"] = dict(inputs["composition_mol"])
    del inputs["composition_mol"]["Fe2O3"]

    _key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "refusal"
    assert output["refusal_reason"] == "zero_component_boundary"
    raw = json.loads(output["raw_payload"])
    assert raw["preflight_refusal"]["zero_boundary_components"] == ["Fe2O3"]


def test_grind_positive_subthreshold_component_is_not_refused(monkeypatch):
    inputs = {**_inputs(1400.0), "intended_fO2_log": -9.0}
    inputs["composition_mol"] = dict(inputs["composition_mol"])
    inputs["composition_mol"]["Fe2O3"] = 1.0e-300

    class CalledBackend:
        _mode = "subprocess"
        _model = "MELTSv1.0.2"
        _timeout_s = 5.0
        _equilibrate_subprocess = staticmethod(lambda *_args, **_kwargs: None)

        def equilibrate(self, **_kwargs):
            raise RuntimeError("positive boundary reached backend")

    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", CalledBackend())
    monkeypatch.setattr(
        grid_pregrind,
        "_WORKER_MODULE",
        SimpleNamespace(
            _run_alphamelts_subprocess=(
                lambda *_args, **_kwargs: None
            )
        ),
    )

    _key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "failure"
    assert "positive boundary reached backend" in output["raw_payload"]


def test_worker_failure_output_records_positive_wall_time(monkeypatch):
    patch_module_time(
        monkeypatch, grid_pregrind, monotonic=lambda: 15.25
    )

    output = grid_pregrind._worker_failure_output(
        RuntimeError("synthetic failure"),
        started=10.0,
        captures=[],
        native_input=None,
    )

    assert output["status_kind"] == "failure"
    assert output["timing_s"] == pytest.approx(5.25)
    assert output["failure_reason_code"] == "exception_runtimeerror"
    assert output["failure_message"] == "synthetic failure"

    parent_fallback = grid_pregrind._worker_failure_output(
        RuntimeError("worker transport failure"),
        started=10.0,
        captures=[],
        native_input=None,
        backend_name="thermoengine",
    )
    assert parent_fallback["engine_mode"] == "thermoengine"
    assert parent_fallback["alphamelts"] == {}
    assert (
        parent_fallback["raw_payload_format"]
        == grid_pregrind.THERMOENGINE_RAW_PAYLOAD_FORMAT
    )

    long_message = "x" * (grid_pregrind.FAILURE_MESSAGE_MAX_LENGTH + 20)
    bounded = grid_pregrind._worker_failure_output(
        RuntimeError(long_message),
        started=10.0,
        captures=[],
        native_input=None,
        backend_name="thermoengine",
    )
    assert len(bounded["failure_message"]) == grid_pregrind.FAILURE_MESSAGE_MAX_LENGTH
    assert json.loads(bounded["raw_payload"])["exception"]["message"] == long_message


def test_worker_failure_with_backend_and_missing_subprocess_module_checks_model(
    tmp_path, monkeypatch
):
    class Backend:
        _model = "MELTSv1.0.2"

    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "subprocess")
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", Backend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_INIT_ERROR", "module unavailable")
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_worker_initialize", lambda *_args: None)

    inputs = {
        **_inputs(1200.0),
        "model": "pMELTS",
        "intended_fO2_log": -9.0,
    }
    _key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "failure"
    assert output["engine_model"] == "MELTSv1.0.2"
    database = tmp_path / "backend-module-missing.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            {key: value for key, value in inputs.items() if key != "intended_fO2_log"},
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        with pytest.raises(ValueError):
            writer.write_result(key_id, output)


def test_worker_model_resolution_rejects_unavailable_collision_and_propagates(
    monkeypatch,
):
    class Backend:
        _model = grid_pregrind.ENGINE_MODEL_UNAVAILABLE

    with pytest.raises(ValueError):
        grid_pregrind._resolved_worker_engine_model(Backend(), "thermoengine")

    class DefaultBackend:
        _model = "MELTSv1.0.2"

    monkeypatch.setattr(
        grid_pregrind,
        "resolve_grid_engine_model",
        lambda _model, _backend: (_ for _ in ()).throw(
            ValueError("resolver failed")
        ),
    )
    with pytest.raises(ValueError, match="resolver failed"):
        grid_pregrind._resolved_worker_engine_model(DefaultBackend(), "subprocess")


def test_thermoengine_grind_uses_fixed_ferric_intrinsic_open_loop(monkeypatch):
    calls = []
    result = SimpleNamespace(**dict(_output()["generic"]))

    class Backend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **kwargs):
            calls.append(kwargs)
            return result

    inputs = {
        **_inputs(1600.0),
        "mode": "thermoengine",
        "subprocess_run_mode": None,
        "intended_fO2_log": -8.0,
        "fO2_log": -8.0,
    }
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "thermoengine")
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", Backend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")

    _grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert calls[0]["fO2_log"] is None
    assert calls[0]["composition_mol"]["FeO"] > 0.0
    assert calls[0]["composition_mol"]["Fe2O3"] > 0.0
    constraint = json.loads(output["raw_payload"])["fO2_constraint"]
    assert constraint == {
        "adapter_fO2_log_argument": None,
        "fixed_ferric_fraction": pytest.approx(2.0 / 7.0),
        "intended_fO2_log": -8.0,
        "path": "Kress91FixedFerricIntrinsic",
        "solved_fO2_log": result.fO2_log,
    }


def test_run_point_applies_stored_timeout_and_captures_subprocess_budget(monkeypatch):
    result = SimpleNamespace(**dict(_output()["generic"]))

    class FakeBackend:
        _mode = "subprocess"
        _model = "MELTSv1.0.2"
        _timeout_s = 5.0

        def _equilibrate_subprocess(
            self,
            temperature_C,
            composition_wt_pct,
            fO2_log,
            pressure_bar,
            warnings=None,
            *,
            total_input_kg=None,
            diagnostics=None,
            run_mode,
        ):
            del (
                temperature_C,
                composition_wt_pct,
                fO2_log,
                pressure_bar,
                warnings,
                total_input_kg,
                diagnostics,
                run_mode,
            )
            module._run_alphamelts_subprocess(
                ["fake-alphamelts"],
                input="fixture",
                timeout=self._timeout_s,
            )
            return result

        def equilibrate(self, **kwargs):
            return self._equilibrate_subprocess(
                kwargs["temperature_C"],
                kwargs["composition_mol"],
                kwargs["fO2_log"],
                kwargs["pressure_bar"],
                total_input_kg=(
                    sum(float(v) for v in kwargs["composition_kg"].values())
                    if kwargs.get("composition_kg")
                    else 100.0
                ),
                diagnostics={},
                run_mode=kwargs["subprocess_run_mode"],
            )

    module = SimpleNamespace(
        _run_alphamelts_subprocess=lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        )
    )
    backend = FakeBackend()
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", backend)
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", module)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")

    grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(
            grid_key_id=7,
            shuffle_rank=0,
            inputs={**_inputs(1200.0), "intended_fO2_log": -9.0},
        )
    )

    capture = json.loads(output["raw_payload"])["captures"][0]
    assert grid_key_id == 7
    assert backend._timeout_s == pytest.approx(20.0)
    assert capture["timeout"] == pytest.approx(20.0)
    assert output["applied_timeout_s"] == pytest.approx(20.0)
    assert output["run_mode"] == "isothermal"


def test_run_point_forwards_gas_only_fo2_and_still_captures_timeout(monkeypatch):
    """gas_only_fo2_log is forwarded only when the adapter set it.

    The timeout test above uses the non-gas-only signature. This one is
    the other arm: the keyword reaches the callee and the subprocess
    budget is still captured.
    """
    result = SimpleNamespace(**dict(_output()["generic"]))
    received: dict[str, object] = {}

    class FakeBackend:
        _mode = "subprocess"
        _model = "MELTSv1.0.2"
        _timeout_s = 5.0

        def _equilibrate_subprocess(
            self,
            temperature_C,
            composition_wt_pct,
            fO2_log,
            pressure_bar,
            warnings=None,
            *,
            total_input_kg=None,
            diagnostics=None,
            run_mode,
            gas_only_fo2_log=None,
        ):
            del (
                temperature_C,
                composition_wt_pct,
                fO2_log,
                pressure_bar,
                warnings,
                total_input_kg,
                diagnostics,
                run_mode,
            )
            received["gas_only_fo2_log"] = gas_only_fo2_log
            module._run_alphamelts_subprocess(
                ["fake-alphamelts"],
                input="fixture",
                timeout=self._timeout_s,
            )
            return result

        def equilibrate(self, **kwargs):
            return self._equilibrate_subprocess(
                kwargs["temperature_C"],
                kwargs["composition_mol"],
                kwargs["fO2_log"],
                kwargs["pressure_bar"],
                total_input_kg=100.0,
                diagnostics={},
                run_mode=kwargs["subprocess_run_mode"],
                gas_only_fo2_log=-9.0,
            )

    module = SimpleNamespace(
        _run_alphamelts_subprocess=lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        )
    )
    backend = FakeBackend()
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", backend)
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", module)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")

    _grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(
            grid_key_id=7,
            shuffle_rank=0,
            inputs={**_inputs(1200.0), "intended_fO2_log": -9.0},
        )
    )

    capture = json.loads(output["raw_payload"])["captures"][0]
    assert received["gas_only_fo2_log"] == pytest.approx(-9.0)
    assert capture["timeout"] == pytest.approx(20.0)
    assert output["native_input"]["fO2_constraint"] == {"path": None, "offset": None}


def test_run_point_real_alphamelts_adapter_omits_default_redox_mode(
    monkeypatch,
):
    import simulator.melt_backend.alphamelts as alphamelts_module
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.melt_backend.base import EquilibriumResult

    backend = AlphaMELTSBackend(model_name="MELTSv1.0.2")
    backend._mode = "subprocess"
    backend._binary_path = Path("fake-alphamelts")
    backend._vaporock_available = False
    result = EquilibriumResult(
        temperature_C=1200.0,
        pressure_bar=1.0,
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 100.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={"SiO2": 60.0, "FeO": 30.0, "CaO": 10.0},
        activity_coefficients={"SiO2": 0.5},
    )
    launches = []

    def fake_run(args, **kwargs):
        launches.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        alphamelts_module, "_run_alphamelts_subprocess", fake_run
    )
    monkeypatch.setattr(
        AlphaMELTSBackend,
        "_parse_single_point_stdout",
        lambda _self, _output, **_kwargs: result,
    )
    monkeypatch.setattr(
        AlphaMELTSBackend,
        "_builtin_vapor_projection_for_subprocess",
        lambda _self, _eq: ({}, {}, {}),
    )
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", backend)
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", alphamelts_module)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "subprocess")
    monkeypatch.setattr(
        grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine"
    )

    grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(
            grid_key_id=7,
            shuffle_rank=0,
            inputs={**_inputs(1200.0), "intended_fO2_log": -9.0},
        )
    )

    assert grid_key_id == 7
    assert output["status"] == "ok", output["failure_message"]
    assert len(launches) == 1
    assert json.loads(output["raw_payload"])["engine_invoked"] is True


def test_thermoengine_failure_reinitializes_before_next_point(monkeypatch):
    result = SimpleNamespace(**dict(_output()["generic"]))

    class FailingBackend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **_kwargs):
            raise RuntimeError("forced ThermoEngine failure")

    class ReinitializedBackend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **_kwargs):
            return result

    reinitializations = []

    def fake_initialize(config, assumed_queued_run_mode=None):
        reinitializations.append((dict(config), assumed_queued_run_mode))
        monkeypatch.setattr(
            grid_pregrind, "_WORKER_BACKEND", ReinitializedBackend()
        )
        monkeypatch.setattr(
            grid_pregrind, "_WORKER_ENGINE_VERSION", "reinitialized-engine"
        )

    inputs = {
        **_inputs(1400.0),
        "mode": "thermoengine",
        "subprocess_run_mode": None,
        "intended_fO2_log": -9.0,
    }
    job = grid_pregrind.WorkerJob(grid_key_id=7, shuffle_rank=0, inputs=inputs)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "thermoengine")
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", FailingBackend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_CONFIG", {"grid_backend_name": "thermoengine"})
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_worker_initialize", fake_initialize)

    _grid_key_id, failed = grid_pregrind._run_point(job)
    _grid_key_id, recovered = grid_pregrind._run_point(job)

    assert failed["status_kind"] == "failure"
    assert reinitializations == [({"grid_backend_name": "thermoengine"}, None)]
    assert recovered["status_kind"] == "success"
    assert recovered["engine_version"] == "reinitialized-engine"


def test_thermoengine_post_run_failure_reports_model_and_is_refused(
    tmp_path, monkeypatch
):
    class Backend:
        _model = "MELTSv1.0.2"

        def equilibrate(self, **_kwargs):
            return SimpleNamespace(
                **{
                    **_output()["generic"],
                    "ledger_transition": object(),
                }
            )

    inputs = {
        **_inputs(1400.0),
        "model": "pMELTS",
        "mode": "thermoengine",
        "intended_fO2_log": -9.0,
    }
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "thermoengine")
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", Backend())
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_worker_initialize", lambda *_args: None)

    grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "failure", output
    assert output["engine_model"] == "MELTSv1.0.2"
    database = tmp_path / "thermoengine-post-run-failure.db"
    with GridCacheWriter(database, backend_name="thermoengine") as writer:
        batch_id = writer.ensure_batch(
            label="thermoengine", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            {key: value for key, value in inputs.items() if key != "intended_fO2_log"},
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        queued_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert grid_key_id == 7
        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(queued_key_id, output)


def test_subprocess_post_run_read_failure_reports_model_and_is_refused(
    tmp_path, monkeypatch
):
    result = SimpleNamespace(**dict(_output()["generic"]))
    workdir = tmp_path / "native"
    workdir.mkdir()

    class Backend:
        _mode = "subprocess"
        _model = "MELTSv1.0.2"
        _timeout_s = 5.0

        def _equilibrate_subprocess(self, *args, **kwargs):
            del args, kwargs
            module._run_alphamelts_subprocess(
                ["fake-alphamelts"], cwd=str(workdir), timeout=self._timeout_s
            )
            return result

        def equilibrate(self, **kwargs):
            return self._equilibrate_subprocess(
                kwargs["temperature_C"],
                kwargs["composition_mol"],
                kwargs["fO2_log"],
                kwargs["pressure_bar"],
                total_input_kg=100.0,
                diagnostics={},
                run_mode=kwargs["subprocess_run_mode"],
            )

    def complete_native(*_args, **kwargs):
        (Path(kwargs["cwd"]) / "Phase_main_tbl.txt").write_text("completed\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    module = SimpleNamespace(_run_alphamelts_subprocess=complete_native)
    original_read_text = Path.read_text

    def fail_output_read(path, *args, **kwargs):
        if path.name == "Phase_main_tbl.txt":
            raise OSError("post-run output read failed")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_output_read)
    backend = Backend()
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", backend)
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", module)
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")

    inputs = {
        **_inputs(1200.0),
        "model": "pMELTS",
        "intended_fO2_log": -9.0,
    }
    grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    assert output["status_kind"] == "failure", output
    assert output["engine_model"] == "MELTSv1.0.2"
    assert "post-run output read failed" in output["failure_message"]
    database = tmp_path / "subprocess-post-run-failure.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            {key: value for key, value in inputs.items() if key != "intended_fO2_log"},
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        queued_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert grid_key_id == 7
        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(queued_key_id, output)


@pytest.mark.parametrize(
    ("backend_name", "fails"),
    [
        ("subprocess", False),
        ("subprocess", True),
        ("thermoengine", False),
        ("thermoengine", True),
    ],
    ids=(
        "subprocess-success",
        "subprocess-worker-failure",
        "thermoengine-success",
        "thermoengine-worker-failure",
    ),
)
def test_blank_config_model_is_resolved_for_success_and_worker_failure(
    tmp_path, monkeypatch, backend_name, fails
):
    result = SimpleNamespace(**dict(_output()["generic"]))

    class BlankModelBackend:
        _mode = backend_name
        _model = ""
        _timeout_s = 5.0

        def _equilibrate_subprocess(self, *args, **kwargs):
            del args, kwargs
            return result

        def equilibrate(self, **kwargs):
            if fails:
                raise RuntimeError("blank-config worker failure")
            if backend_name == "thermoengine":
                return result
            return self._equilibrate_subprocess(
                kwargs["temperature_C"],
                kwargs["composition_mol"],
                kwargs["fO2_log"],
                kwargs["pressure_bar"],
                total_input_kg=100.0,
                diagnostics={},
                run_mode=kwargs["subprocess_run_mode"],
            )

    module = SimpleNamespace(
        _run_alphamelts_subprocess=lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        )
    )
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", backend_name)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", BlankModelBackend())
    monkeypatch.setattr(
        grid_pregrind,
        "_WORKER_MODULE",
        module if backend_name == "subprocess" else None,
    )
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_worker_initialize", lambda *_args: None)
    inputs = {
        **_inputs(1200.0),
        "mode": backend_name,
        "subprocess_run_mode": "isothermal",
        "intended_fO2_log": -9.0,
    }

    _grid_key_id, output = grid_pregrind._run_point(
        grid_pregrind.WorkerJob(7, 0, inputs)
    )

    database = tmp_path / f"blank-{backend_name}-model-{fails}.db"
    with GridCacheWriter(database, backend_name=backend_name) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            {
                key: value
                for key, value in inputs.items()
                if key != "intended_fO2_log"
            },
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, output)
        row = writer.connection.execute(
            "SELECT engine_model, status_kind FROM alphamelts_outputs_versioned"
        ).fetchone()

    assert row["engine_model"] == "MELTSv1.0.2"
    assert row["status_kind"] == ("failure" if fails else "success")


@pytest.mark.parametrize("timeout_s", [None, 0.0, -1.0, math.nan])
def test_queued_job_timeout_must_be_positive_and_finite(timeout_s):
    inputs = _inputs(1200.0)
    inputs["timeout_s"] = timeout_s

    with pytest.raises(ValueError, match="timeout_s"):
        grid_pregrind._job_runtime_settings(
            grid_pregrind.WorkerJob(
                grid_key_id=7,
                shuffle_rank=0,
                inputs=inputs,
            )
        )


@pytest.mark.parametrize("existing_only", [False, True])
def test_existing_grid_database_keeps_legacy_outputs_untouched(
    tmp_path,
    existing_only,
):
    database = tmp_path / "legacy-grid.db"
    inputs = _inputs(1200.0)
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="legacy-grid", kind="fixed", seed=1, params={}
        )
        writer.materialize_key(
            inputs, batch_id=batch_id, shuffle_rank=0, shard=0
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        writer.write_result(grid_key_id, _output())

    connection = sqlite3.connect(database)
    connection.execute(
        "DROP INDEX idx_alphamelts_outputs_versioned_failure_reason"
    )
    for column in (
        "kress91_fixed_ferric_fraction",
        "kress91_fixed_ferric_fraction_repr",
        "subprocess_run_mode",
    ):
        connection.execute(f'ALTER TABLE grid_keys DROP COLUMN "{column}"')
    connection.execute(
        "UPDATE metadata SET value = '72' "
        "WHERE key = 'schema_output_field_count'"
    )
    legacy_sql_before = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' "
        "AND name = 'alphamelts_outputs'"
    ).fetchone()[0]
    legacy_rows_before = connection.execute(
        "SELECT * FROM alphamelts_outputs ORDER BY id"
    ).fetchall()
    connection.commit()
    connection.close()

    with GridCacheWriter(database, existing_only=existing_only) as writer:
        grid_columns = {
            row[1] for row in writer.connection.execute('PRAGMA table_info("grid_keys")')
        }
        output_columns = {
            row[1]
            for row in writer.connection.execute(
                'PRAGMA table_info("alphamelts_outputs_versioned")'
            )
        }
        output_field_count = writer.connection.execute(
            "SELECT value FROM metadata WHERE key = 'schema_output_field_count'"
        ).fetchone()[0]
        legacy_sql_after = writer.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' "
            "AND name = 'alphamelts_outputs'"
        ).fetchone()[0]
        legacy_rows_after = writer.connection.execute(
            "SELECT * FROM alphamelts_outputs ORDER BY id"
        ).fetchall()
        failure_index = writer.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_alphamelts_outputs_versioned_failure_reason'"
        ).fetchone()

    assert "subprocess_run_mode" in grid_columns
    assert {"kress91_fixed_ferric_fraction", "kress91_fixed_ferric_fraction_repr"} <= grid_columns
    assert {
        "producer_chemistry_versions_json",
        "failure_reason_code",
        "failure_message",
        "generic_requested_temperature_C",
        "generic_requested_temperature_C_repr",
        "generic_liquid_density_kg_m3",
        "generic_liquid_density_kg_m3_repr",
        "generic_system_enthalpy",
        "generic_system_enthalpy_repr",
        "generic_phase_thermo_json",
        "generic_chem_potentials_json",
        "generic_phase_affinities_json",
        "generic_phase_instances_json",
        "generic_solid_composition_wt_pct_json",
        "generic_bulk_composition_wt_pct_json",
        "te_liquid_activities_json",
        "te_system_dVdP_m3_bar",
        "te_system_dVdP_m3_bar_repr",
        "te_system_dVdT_m3_K",
        "te_system_dVdT_m3_K_repr",
        "te_solver_status",
        "te_solver_converged",
        "te_solver_iterations",
        "te_solver_iterations_available",
        "te_fO2_solve_count",
        "te_phase_universe_size",
        "run_mode",
        "applied_timeout_s",
        "applied_timeout_s_repr",
    } <= output_columns
    assert output_field_count == "85"
    assert legacy_sql_after == legacy_sql_before
    assert legacy_rows_after == legacy_rows_before
    assert failure_index is not None


def test_versioned_output_table_is_additive_and_idempotent(tmp_path):
    database = tmp_path / "legacy-output-identity.db"
    inputs = _inputs(1200.0)
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="legacy-output-identity", kind="fixed", seed=1, params={}
        )
        writer.materialize_key(inputs, batch_id=batch_id, shuffle_rank=0, shard=0)
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        legacy_values = writer._output_values(_output())
        legacy_values.update(
            {
                "grid_key_id": grid_key_id,
                "expedited_key": writer.connection.execute(
                    "SELECT expedited_key FROM grid_keys WHERE id = ?",
                    (grid_key_id,),
                ).fetchone()[0],
                "engine_epoch": 1,
                "producer_chemistry_versions_json": None,
            }
        )
        writer._insert_or_ignore("alphamelts_outputs", legacy_values)
        writer.connection.execute("DROP TABLE alphamelts_outputs_versioned")
        legacy_sql = writer.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' "
            "AND name = 'alphamelts_outputs'"
        ).fetchone()[0]
        legacy_rows = writer.connection.execute(
            "SELECT * FROM alphamelts_outputs ORDER BY id"
        ).fetchall()

    versioned_schemas = []
    for _ in range(2):
        with GridCacheWriter(database, existing_only=True) as writer:
            assert writer.connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = 'alphamelts_outputs'"
            ).fetchone()[0] == legacy_sql
            assert writer.connection.execute(
                "SELECT * FROM alphamelts_outputs ORDER BY id"
            ).fetchall() == legacy_rows
            versioned_schemas.append(
                writer.connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'alphamelts_outputs_versioned'"
                ).fetchone()[0]
            )
            indexes = []
            for index in writer.connection.execute(
                'PRAGMA index_list("alphamelts_outputs_versioned")'
            ):
                if int(index[2]):
                    indexes.append(
                        tuple(
                            str(column[2])
                            for column in writer.connection.execute(
                                f'PRAGMA index_info("{index[1]}")'
                            )
                        )
                    )
            assert (
                "expedited_key",
                "engine_epoch",
                "producer_chemistry_versions_json",
            ) in indexes
    assert versioned_schemas[0] == versioned_schemas[1]


def test_harvest_refuses_legacy_only_archive_without_rewriting_rows(tmp_path):
    from scripts.grid_pregrind_writer import SCHEMA_VARIANT

    source = tmp_path / "legacy-only-archive.db"
    accumulator = tmp_path / "accumulator.db"
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_variant", SCHEMA_VARIANT),
                ("database_id", "legacy-archive-001"),
            ),
        )
        connection.execute(
            "CREATE TABLE alphamelts_outputs ("
            "id INTEGER PRIMARY KEY, expedited_key TEXT NOT NULL, "
            "engine_epoch INTEGER NOT NULL, engine_mode TEXT NOT NULL, "
            "raw_payload TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO alphamelts_outputs VALUES (?, ?, ?, ?, ?)",
            (11, "historical-request", 1, "subprocess", '{"liquidus": 1234}'),
        )
        original_schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='alphamelts_outputs'"
        ).fetchone()[0]
        original_row = connection.execute(
            "SELECT * FROM alphamelts_outputs"
        ).fetchone()

    with pytest.raises(
        ValueError,
        match="producer_chemistry_version_unstamped: source has only legacy",
    ):
        harvest_snapshot(source, accumulator, source_host="studio-1")

    assert not accumulator.exists()
    with sqlite3.connect(source) as connection:
        assert connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='alphamelts_outputs'"
        ).fetchone()[0] == original_schema
        assert connection.execute(
            "SELECT * FROM alphamelts_outputs"
        ).fetchone() == original_row
        assert "producer_chemistry_versions_json" not in {
            row[1]
            for row in connection.execute(
                'PRAGMA table_info("alphamelts_outputs")'
            )
        }


def test_writer_stamps_the_actual_vapor_fallback_producer(tmp_path, monkeypatch):
    from simulator import engine_cache

    database = tmp_path / "actual-vapor-producer.db"
    inputs = _inputs(1200.0)
    inputs["vapor_pressure_provider_selection"] = "vaporock"
    output = _output()
    output["generic"]["vapor_pressures_source"] = {
        "SiO": "antoine_fallback_from_vaporock:equation"
    }
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="actual-vapor-producer", kind="fixed", seed=1, params={}
        )
        writer.materialize_key(inputs, batch_id=batch_id, shuffle_rank=0, shard=0)
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, output)
        first_stamp = writer.connection.execute(
            "SELECT producer_chemistry_versions_json "
            "FROM alphamelts_outputs_versioned"
        ).fetchone()[0]
        assert json.loads(first_stamp) == engine_cache.chemistry_versions(
            ("alphamelts", "internal-analytical")
        )

        old_version = engine_cache.ENGINE_CHEMISTRY_VERSION[
            "internal-analytical"
        ]
        monkeypatch.setitem(
            engine_cache.ENGINE_CHEMISTRY_VERSION,
            "internal-analytical",
            old_version + 1,
        )
        assert writer.queue_counts(batch_id=batch_id)["done"] == 0
        assert writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"] == grid_key_id
        assert writer.write_result(grid_key_id, output)
        rows = writer.connection.execute(
            "SELECT producer_chemistry_versions_json "
            "FROM alphamelts_outputs_versioned ORDER BY id"
        ).fetchall()

    assert len(rows) == 2
    assert json.loads(rows[-1][0])["internal-analytical"] == old_version + 1


def test_drain_and_queue_counts_are_scoped_to_the_output_epoch(tmp_path):
    database = tmp_path / "output-epoch.db"
    inputs = _inputs(1200.0)
    with GridCacheWriter(database, engine_epoch=1, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="output-epoch", kind="fixed", seed=1, params={}
        )
        writer.materialize_key(inputs, batch_id=batch_id, shuffle_rank=0, shard=0)
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, _output())

    with GridCacheWriter(
        database,
        engine_epoch=2,
        existing_only=True,
        backend_name="subprocess",
    ) as writer:
        assert writer.queue_counts(batch_id=batch_id) == {
            "total": 1,
            "done": 0,
            "remaining": 1,
        }
        pending = writer.pending_rows(batch_id=batch_id)
        assert [row["grid_key_id"] for row in pending] == [grid_key_id]
        assert writer.write_result(grid_key_id, _output())
        assert writer.queue_counts(batch_id=batch_id) == {
            "total": 1,
            "done": 1,
            "remaining": 0,
        }
        assert writer.pending_rows(batch_id=batch_id) == []


def test_cache_v2_immutable_metadata_written_checked_and_refuses_drift(tmp_path):
    database = tmp_path / "cache-v2-metadata.db"
    with GridCacheWriter(database) as writer:
        metadata = dict(
            writer.connection.execute(
                "SELECT key, value FROM metadata WHERE key LIKE 'cache_v2_%' "
                "OR key = 'corpus_version'"
            )
        )

    manifest = cache_v2_identity_manifest()
    assert metadata["cache_v2_schema_version"] == CACHE_V2_SCHEMA_VERSION
    assert json.loads(metadata["cache_v2_identity_manifest"]) == manifest
    assert manifest["identity"] == {
        "namespace": "engine_name/result_shape (routed before hashing)",
        "fields": ["quantized_inputs"],
        "optimizer_identity_included": False,
    }
    assert "corpus_version" not in metadata
    assert "corpus_version" not in manifest
    quantized_fields = [item["field"] for item in manifest["quantized_inputs"]]
    assert quantized_fields[:14] == [
        f"component_{component}_mol"
        for component in COMPONENT_FIELDS
    ]
    assert quantized_fields[14] == "submitted_amount_mol"
    assert "timeout_s" not in quantized_fields
    assert len(manifest["outputs"]) == 84
    output_specs = {item["field"]: item for item in manifest["outputs"]}
    assert output_specs["thermoengine.system_dVdP_m3_bar"]["units"] == "m3/bar"
    assert output_specs["thermoengine.system_dVdT_m3_K"]["units"] == "m3/K"
    assert output_specs["thermoengine.liquid_activities"]["reference_basis"] == (
        "ThermoEngine solved liquid endmember activity"
    )
    assert {
        item["field"] for item in manifest["outputs"]
    } == {
        *(f"generic.{field}" for field in grid_pregrind_writer.GENERIC_OUTPUT_FIELDS),
        *(
            f"thermoengine.{field}"
            for field in grid_pregrind_writer.THERMOENGINE_OUTPUT_FIELDS
        ),
        *(
            f"alphamelts.{field}"
            for field in grid_pregrind_writer.ALPHAMELTS_DIAGNOSTIC_OUTPUT_FIELDS
        ),
        *(f"finder.{field}" for field in grid_pregrind_writer.FINDER_OUTPUT_FIELDS),
    }
    output_specs = {item["field"]: item for item in manifest["outputs"]}
    assert output_specs["generic.system_dVdP"]["units"] == (
        "AlphaMELTS System_main dVdP*10^6 as printed"
    )
    assert output_specs["generic.system_dVdT"]["units"] == (
        "AlphaMELTS System_main dVdT*10^6 as printed"
    )
    assert manifest["flags"]["clamp_extrapolation_bits"]
    for dictionary in manifest["dictionaries"].values():
        assert dictionary["values"]
        assert len(dictionary["sha256"]) == 64
        encoded = json.dumps(
            dictionary["values"],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        assert dictionary["sha256"] == hashlib.sha256(encoded).hexdigest()
        assert dictionary["unknown_value_policy"] == "refuse"
    assert manifest["dictionaries"]["regime"]["values"] == [
        item.value for item in grid_pregrind_writer.MeltRegime
    ]
    assert manifest["dictionaries"]["evidence_class"]["values"] == [
        item.value for item in grid_pregrind_writer.EvidenceClass
    ]
    assert manifest["dictionaries"]["backend"]["values"] == [
        item.value for item in grid_pregrind_writer.CacheV2GridBackend
    ]
    assert manifest["dictionaries"]["tier"]["values"] == [
        item.value for item in grid_pregrind_writer.CacheV2ConfidenceTier
    ]
    assert manifest["dictionaries"]["notice"]["values"] == [
        item.value for item in grid_pregrind_writer.CacheV2Notice
    ]
    assert {
        "H2O",
        "CO2",
        "CO",
        "CH4",
        "NH3",
        "HCN",
        "SO2",
        "H2S",
    } <= set(manifest["dictionaries"]["species"]["values"])

    with GridCacheWriter(database, existing_only=True):
        pass
    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE metadata SET value = 'drifted' "
        "WHERE key = 'cache_v2_identity_manifest'"
    )
    connection.commit()
    connection.close()
    for existing_only in (False, True):
        with pytest.raises(
            ValueError,
            match="cache_v2 immutable metadata mismatch",
        ):
            GridCacheWriter(database, existing_only=existing_only)


def test_corpus_version_change_cannot_invalidate_engine_database(
    tmp_path,
    monkeypatch,
):
    database = tmp_path / "corpus-neutral-engine.db"
    inputs = _inputs(1200.0)
    key = expedited_key(inputs)
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="corpus-neutral", kind="fixed", seed=1, params={"points": 1}
        )
        writer.materialize_key(
            inputs, batch_id=batch_id, shuffle_rank=0, shard=0
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, _output())

    monkeypatch.setattr(
        grid_pregrind_writer,
        "_load_corpus_version",
        lambda: "optimizer-corpus-changed",
    )
    for existing_only in (False, True):
        with GridCacheWriter(
            database,
            existing_only=existing_only,
            backend_name="subprocess",
        ) as writer:
            assert writer.existing_keys([key]) == {key}


def test_cache_v2_key_hash_round_trips_stored_typed_inputs(tmp_path):
    database = tmp_path / "cache-v2-key-hash.db"
    inputs = _inputs(1200.0)
    with GridCacheWriter(database) as writer:
        writer.seed_id_block(0)
        batch_id = writer.ensure_batch(
            label="cache-v2-key-hash",
            kind="fixed",
            seed=178,
            params={"full_grid_points": 1, "shard_count": 3},
        )
        assert writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
        )
        row = writer.connection.execute("SELECT * FROM grid_keys").fetchone()
        assert row is not None
        assert row["key_hash"] == cache_v2_key_hash(inputs)
        assert row["key_hash"] == cache_v2_key_hash_from_grid_row(row)


@pytest.mark.parametrize(
    "namespace, field, value, reason",
    [
        (
            "generic",
            "activity_coefficients",
            {"unknown_species": 1.0},
            "cache_v2_unknown_species",
        ),
        (
            "generic",
            "phase_species_mol",
            {"olivine0": {"undeclared_formula_token": 1.0}},
            "cache_v2_unknown_species",
        ),
        (
            "generic",
            "phase_species_mol",
            {"olivine0": {"(Mg0.6Fe0.4)2SiO4": 1.0}},
            "cache_v2_unknown_species",
        ),
        (
            "generic",
            "phase_species_mol",
            {"unknown0": {"(Mg0.8Fe0.2)2SiO4": 1.0}},
            "cache_v2_unknown_species",
        ),
        (
            "thermoengine",
            "liquid_activities",
            {"future_bogus_endmember": 1.0},
            "cache_v2_unknown_thermoengine_liquid_endmember",
        ),
        (
            "alphamelts",
            "phase_masses_kg",
            {"future bogus phase": 1.0},
            "cache_v2_unknown_phase",
        ),
        (
            "alphamelts",
            "activity_coefficients",
            {"future bogus species": 1.0},
            "cache_v2_unknown_species",
        ),
        (
            "output",
            "engine_mode",
            "future bogus backend",
            "cache_v2_unknown_backend",
        ),
    ],
)
def test_cache_v2_unknown_dictionary_values_are_contained(
    tmp_path, namespace, field, value, reason
):
    output = _output()
    if namespace == "output":
        output[field] = value
    else:
        output.setdefault(namespace, {})[field] = value
    with GridCacheWriter(tmp_path / f"unknown-{field}.db") as writer:
        values = writer._output_values(output)
    assert values["status"] == "error"
    assert values["status_kind"] == "failure"
    assert values["failure_reason_code"] == reason
    assert reason in values["refusal_reason"]
    assert len(values["failure_message"]) <= 512
    assert json.loads(values["generic_phases_present_json"] or "[]") == []
    assert json.loads(values["te_liquid_activities_json"] or "{}") == {}


def test_cache_v2_h2o_species_and_liquid_endmember_write_successfully(tmp_path):
    output = _output()
    output["generic"]["phase_species_mol"]["olivine0"]["H2O"] = 0.125
    output["generic"]["phase_species_kg"]["olivine0"]["H2O"] = 0.00225
    output["generic"]["vapor_pressures_Pa"]["H2O"] = 2.0
    output["generic"]["vapor_pressures_source"]["H2O"] = "thermoengine:test"
    output["generic"]["activity_coefficients"]["H2O"] = 0.8
    output["thermoengine"] = {"liquid_activities": {"H2O": 0.7}}

    with GridCacheWriter(
        tmp_path / "h2o-speciation.db", backend_name="subprocess"
    ) as writer:
        writer.seed_id_block(0)
        batch_id = writer.ensure_batch(
            label="h2o-speciation",
            kind="fixed",
            seed=335,
            params={"full_grid_points": 1, "shard_count": 3},
        )
        assert writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, output)
        row = writer.connection.execute(
            "SELECT * FROM alphamelts_outputs_versioned"
        ).fetchone()

    assert row["status"] == "ok"
    assert json.loads(row["generic_phase_species_mol_json"])["olivine0"][
        "H2O"
    ] == pytest.approx(0.125)
    assert json.loads(row["generic_vapor_pressures_Pa_json"])["H2O"] == 2.0
    assert json.loads(row["te_liquid_activities_json"])["H2O"] == 0.7


def test_cache_v2_thermoengine_phase_dictionary_covers_grounded_vocabulary(
    tmp_path,
):
    native_labels = {
        native
        for _canonical, native in (
            grid_pregrind_writer.CACHE_V2_THERMOENGINE_PHASE_LABELS
        )
    }
    canonical_labels = {
        canonical
        for canonical, _native in (
            grid_pregrind_writer.CACHE_V2_THERMOENGINE_PHASE_LABELS
        )
    }

    assert len(native_labels) == len(canonical_labels) == 54
    assert "Solid Alloy" in native_labels
    assert "solid alloy" in canonical_labels
    assert "alloy-solid" in grid_pregrind_writer.CACHE_V2_PHASE_DICTIONARY
    assert "ortho-oxide" in (
        grid_pregrind_writer.CACHE_V2_SUBPROCESS_PHASE_DICTIONARY
    )
    assert "alkali-feldspar" in (
        grid_pregrind_writer.CACHE_V2_SUBPROCESS_PHASE_DICTIONARY
    )
    assert "ortho-oxide" in grid_pregrind_writer.CACHE_V2_PHASE_DICTIONARY
    assert "alkali-feldspar" in grid_pregrind_writer.CACHE_V2_PHASE_DICTIONARY
    assert canonical_labels <= set(grid_pregrind_writer.CACHE_V2_PHASE_DICTIONARY)
    assert "alphaMELTS 2.3.1 MELTSv1.0.2 Phase_main_tbl.txt" in (
        cache_v2_identity_manifest()["dictionary_sources"]["phase"]
    )
    assert "ThermoEngine MELTSv1.0.2 MELTSmodel.get_phase_names()" in (
        cache_v2_identity_manifest()["dictionary_sources"]["phase"]
    )

    output = _output()
    output["generic"]["phases_present"] = ["solid alloy"]
    output["generic"]["phase_masses_kg"] = {"solid alloy": 0.1}
    with GridCacheWriter(tmp_path / "solid-alloy.db") as writer:
        values = writer._output_values(output)
    assert json.loads(values["generic_phases_present_json"]) == ["solid alloy"]


def test_concurrent_partial_creator_is_refused_before_schema_mutation(tmp_path):
    database = tmp_path / "cache-v2-concurrent-create.db"
    creator = sqlite3.connect(database)
    creator.execute("BEGIN IMMEDIATE")
    creator.execute("CREATE TABLE replacement_marker(value TEXT)")
    errors = []

    def open_writer():
        try:
            GridCacheWriter(database)
        except Exception as exc:  # captured for assertion in the main thread
            errors.append(exc)

    thread = threading.Thread(target=open_writer)
    thread.start()
    time.sleep(0.05)
    creator.commit()
    creator.close()
    thread.join(timeout=5.0)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert "missing tables" in str(errors[0])
    connection = sqlite3.connect(database)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    connection.close()
    assert tables == {"replacement_marker"}


def test_legacy_grid_without_cache_v2_metadata_remains_readable(tmp_path):
    database = tmp_path / "legacy-no-cache-v2-metadata.db"
    with GridCacheWriter(database):
        pass
    connection = sqlite3.connect(database)
    connection.execute(
        "DELETE FROM metadata WHERE key LIKE 'cache_v2_%' "
        "OR key = 'corpus_version'"
    )
    connection.commit()
    connection.close()

    with GridCacheWriter(database, existing_only=True) as writer:
        assert writer.counts()["total"] == 0


def test_legacy_cache_v2_descriptive_manifest_remains_readable(tmp_path):
    database = tmp_path / "legacy-descriptive-manifest.db"
    with GridCacheWriter(database):
        pass

    legacy_manifest = cache_v2_identity_manifest()
    legacy_manifest["dictionaries"]["species"]["values"] = legacy_manifest[
        "dictionaries"
    ]["species"]["values"][:29]
    legacy_manifest["dictionaries"]["phase"]["values"].remove("alloy-solid")
    legacy_manifest["dictionaries"]["evidence_class"]["values"].append("unknown")
    for dictionary in legacy_manifest["dictionaries"].values():
        encoded = json.dumps(
            dictionary["values"],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        dictionary["sha256"] = hashlib.sha256(encoded).hexdigest()
    legacy_manifest["dictionary_sources"]["species"] = "legacy observed union"
    legacy_manifest["dictionary_policy"]["unknown_species"] = "refuse"
    manifest_json = grid_pregrind_writer.canonical_json(legacy_manifest)

    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE metadata SET value = ? WHERE key = 'cache_v2_identity_manifest'",
        (manifest_json,),
    )
    connection.execute(
        "UPDATE metadata SET value = ? "
        "WHERE key = 'cache_v2_identity_manifest_sha256'",
        (hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),),
    )
    connection.commit()
    connection.close()

    with GridCacheWriter(database, existing_only=True) as writer:
        assert writer.counts()["total"] == 0
        metadata = dict(
            writer.connection.execute(
                "SELECT key, value FROM metadata WHERE key LIKE 'cache_v2_%'"
            )
        )
        current_manifest = grid_pregrind_writer.canonical_json(
            cache_v2_identity_manifest()
        )
        assert metadata["cache_v2_identity_manifest"] == current_manifest
        assert metadata["cache_v2_identity_manifest_sha256"] == hashlib.sha256(
            current_manifest.encode("utf-8")
        ).hexdigest()


def _prepared_drain_database(
    database,
    temperatures=(1200.0,),
    *,
    model="MELTSv1.0.2",
    mode="subprocess",
    backend_name=None,
):
    with GridCacheWriter(database, backend_name=backend_name) as writer:
        writer.seed_id_block(0)
        batch_id = writer.ensure_batch(
            label="fixed-v2",
            kind="fixed",
            seed=178,
            params={
                "full_grid_points": len(temperatures),
                "shard_count": 3,
                "kress91_partition": {
                    "implementation": "fixture:kress91_split",
                    "version": "fixture-v1",
                },
            },
        )
        for shuffle_rank, temperature_C in enumerate(temperatures):
            inputs = {**_inputs(temperature_C), "model": model, "mode": mode}
            assert writer.materialize_key(
                inputs,
                batch_id=batch_id,
                shuffle_rank=shuffle_rank,
                shard=0,
                intended_fO2_log=-9.0,
            )


class _ImmediateResult:
    def __init__(self, value):
        self.value = value

    def done(self):
        return True

    def result(self):
        return self.value


class _ImmediatePool:
    def __init__(self, size, worker_factory):
        self.processes = size
        self.worker_factory = worker_factory
        self.submissions = 0

    def submit(self, job, *, timeout_s):
        del timeout_s
        self.submissions += 1
        return _ImmediateResult(grid_pregrind._run_point(job))

    def close(self, **_kwargs):
        pass


class _ImmediateContext:
    def __init__(self):
        self.pool = None

    def EngineWorkerPool(self, _worker_factory, *, size):
        self.pool = _ImmediatePool(size, _worker_factory)
        return self.pool


def _drain_once_with_fake_native(database, *, model, monkeypatch):
    context = _ImmediateContext()
    calls = []

    class FakeNativeBackend:
        def equilibrate(self, queued_inputs):
            calls.append(dict(queued_inputs))
            output = _output()
            output["engine_model"] = model
            return output

    fake_native = FakeNativeBackend()

    def fake_run_point(job):
        return job.grid_key_id, fake_native.equilibrate(job.inputs)

    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)
    monkeypatch.setattr(grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool)
    monkeypatch.setattr(grid_pregrind, "_run_point", fake_run_point)
    args = SimpleNamespace(
        backend="subprocess",
        workers=1,
        heartbeat_s=60.0,
        limit=None,
        status_json=database.with_suffix(".status.json"),
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )
    with GridCacheWriter(
        database, existing_only=True, backend_name="subprocess"
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        result = grid_pregrind.run_cycle(
            args,
            writer,
            batch_id=batch_id,
            grid_total=1,
            shard=0,
        )
        row = writer.connection.execute(
            "SELECT g.model, g.expedited_key, o.engine_model, o.status "
            "FROM grid_keys g JOIN alphamelts_outputs_versioned o "
            "ON o.expedited_key = g.expedited_key"
        ).fetchone()
    return result, row, calls


def test_drain_refuses_when_queued_model_differs_from_drain_model(
    tmp_path, monkeypatch
):
    database = tmp_path / "queued-pmelts-drained-default.db"
    _prepared_drain_database(database, model="pMELTS")
    native_calls = []
    monkeypatch.setattr(
        grid_pregrind,
        "probe_engine",
        lambda _config: pytest.fail("mismatched queue reached engine probe"),
    )
    monkeypatch.setattr(
        grid_pregrind,
        "EngineWorkerPool",
        lambda *_args, **_kwargs: pytest.fail("mismatched queue started workers"),
    )
    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "_run_point",
        lambda job: (native_calls.append(job.inputs) or (job.grid_key_id, _output())),
    )

    with pytest.raises(SystemExit, match="queued grid model differs"):
        grid_pregrind.main(["--drain-only", "--db", str(database)])

    assert native_calls == []
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("backend_name", "queued_model"),
    [
        ("subprocess", ""),
        ("subprocess", " MELTSv1.0.2 "),
        ("thermoengine", ""),
    ],
    ids=("subprocess-blank", "subprocess-padded", "thermoengine-blank"),
)
def test_resolved_queued_model_drains_and_stores_through_run_cycle(
    tmp_path, monkeypatch, backend_name, queued_model
):
    database = tmp_path / f"resolved-{backend_name}-{repr(queued_model)}.db"
    _prepared_drain_database(
        database,
        model=queued_model,
        mode=backend_name,
        backend_name=backend_name,
    )
    context = _ImmediateContext()
    result = SimpleNamespace(
        **{
            **_output()["generic"],
            "status": "ok",
            "diagnostics": {},
            "warnings": [],
            "ledger_transition": None,
            "fO2_log": -9.0,
        }
    )

    class ControlledBackend:
        _mode = backend_name
        _model = ""
        _timeout_s = 5.0

        def _equilibrate_subprocess(self, *args, **kwargs):
            del args, kwargs
            module._run_alphamelts_subprocess(
                ["fake-alphamelts"], cwd=str(native_dir), timeout=self._timeout_s
            )
            return result

        def equilibrate(self, **kwargs):
            if backend_name == "thermoengine":
                return result
            return self._equilibrate_subprocess(
                kwargs["temperature_C"],
                kwargs["composition_mol"],
                kwargs["fO2_log"],
                kwargs["pressure_bar"],
                total_input_kg=100.0,
                diagnostics={},
                run_mode=kwargs["subprocess_run_mode"],
            )

    native_dir = tmp_path / "native"
    native_dir.mkdir()

    def complete_native(*_args, **kwargs):
        (Path(kwargs["cwd"]) / "Phase_main_tbl.txt").write_text("completed\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    module = SimpleNamespace(_run_alphamelts_subprocess=complete_native)
    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)
    monkeypatch.setattr(grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", backend_name)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", ControlledBackend())
    monkeypatch.setattr(
        grid_pregrind, "_WORKER_MODULE", module if backend_name == "subprocess" else None
    )
    monkeypatch.setattr(grid_pregrind, "_WORKER_ENGINE_VERSION", "fixture-engine")
    monkeypatch.setattr(grid_pregrind, "_WORKER_ALLOW_ZERO_COMPONENT_BOUNDARY", True)
    monkeypatch.setattr(grid_pregrind, "_worker_initialize", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind, "_generic_result", lambda *_args: _output()["generic"]
    )
    monkeypatch.setattr(grid_pregrind, "_alpha_result", lambda *_args: {})
    monkeypatch.setattr(grid_pregrind, "_thermoengine_generic_result", lambda _result: _output()["generic"])
    monkeypatch.setattr(grid_pregrind, "_thermoengine_result", lambda _result: {})
    args = SimpleNamespace(
        backend=backend_name,
        workers=1,
        heartbeat_s=60.0,
        limit=None,
        status_json=database.with_suffix(".status.json"),
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=True,
    )

    with GridCacheWriter(
        database, existing_only=True, backend_name=backend_name
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        outcome = grid_pregrind.run_cycle(
            args, writer, batch_id=batch_id, grid_total=1, shard=0
        )
        row = writer.connection.execute(
            "SELECT g.model, g.expedited_key, o.engine_model, o.status "
            "FROM grid_keys g JOIN alphamelts_outputs_versioned o "
            "ON o.expedited_key = g.expedited_key"
        ).fetchone()

    assert outcome["inserted"] == 1
    assert row["model"] == queued_model
    assert row["engine_model"] == "MELTSv1.0.2"
    assert row["status"] == "ok"
    with GridCacheWriter(database, existing_only=True, backend_name=backend_name) as writer:
        assert writer.pending_rows(batch_id=batch_id) == []


def test_run_cycle_rechecks_each_claimed_job_before_submission(tmp_path, monkeypatch):
    database = tmp_path / "late-mismatched-queue-row.db"
    _prepared_drain_database(database, model="pMELTS")
    context = _ImmediateContext()
    monkeypatch.setattr(grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool)
    monkeypatch.setattr(
        grid_pregrind,
        "_run_point",
        lambda _job: pytest.fail("mismatched queued job reached the backend"),
    )
    args = SimpleNamespace(
        backend="subprocess",
        workers=1,
        heartbeat_s=60.0,
        limit=None,
        status_json=database.with_suffix(".status.json"),
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )
    with GridCacheWriter(
        database, existing_only=True, backend_name="subprocess"
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        with pytest.raises(ValueError, match="queued grid model differs"):
            grid_pregrind.run_cycle(
                args,
                writer,
                batch_id=batch_id,
                grid_total=1,
                shard=0,
            )
        assert context.pool is None
        assert writer.connection.execute(
            "SELECT COUNT(*) FROM grid_key_claims"
        ).fetchone()[0] == 0
        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_drain_with_same_model_persists_result_normally(tmp_path, monkeypatch):
    database = tmp_path / "queued-default-drained-default.db"
    _prepared_drain_database(database)

    result, row, calls = _drain_once_with_fake_native(
        database, model="MELTSv1.0.2", monkeypatch=monkeypatch
    )

    assert result["success"] == 1
    assert calls[0]["model"] == "MELTSv1.0.2"
    assert (row["model"], row["engine_model"], row["status"]) == (
        "MELTSv1.0.2",
        "MELTSv1.0.2",
        "ok",
    )


def test_pmelts_drain_refuses_at_adapter_resolver_before_native_call(
    tmp_path, monkeypatch
):
    database = tmp_path / "queued-pmelts-drained-pmelts.db"
    _prepared_drain_database(database, model="pMELTS")
    resolver_calls = []
    native_calls = []
    resolver = grid_pregrind.resolve_grid_engine_model

    def record_resolver(model, backend_name):
        resolver_calls.append(model)
        return resolver(model, backend_name)

    monkeypatch.setattr(
        grid_pregrind, "resolve_grid_engine_model", record_resolver
    )
    monkeypatch.setattr(
        grid_pregrind,
        "probe_engine",
        lambda _config: pytest.fail("unverified model reached engine probe"),
    )
    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "_run_point",
        lambda *_args: native_calls.append(True),
    )

    with pytest.raises(SystemExit, match="has no verified ALPHAMELTS_CALC_MODE mapping"):
        grid_pregrind.main(
            ["--drain-only", "--db", str(database), "--model", "pMELTS"]
        )

    assert resolver_calls == ["pMELTS"]
    assert native_calls == []
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0] == 0


def test_write_result_refuses_model_mismatch(tmp_path):
    database = tmp_path / "write-model-mismatch.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["engine_model"] = "pMELTS"

        with pytest.raises(ValueError, match="grid result model differs from queued key"):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


@pytest.mark.parametrize("backend_name", ["subprocess", "thermoengine"])
@pytest.mark.parametrize("queued_model", ["MELTSv1.0.2", ""])
@pytest.mark.parametrize("reported_model", [None, "", " \t "])
@pytest.mark.parametrize("status_kind", ["success", "refusal", "failure"])
def test_write_result_refuses_blank_reported_model_for_every_status(
    tmp_path, backend_name, queued_model, reported_model, status_kind
):
    database = tmp_path / (
        f"blank-reported-{backend_name}-{queued_model!r}-"
        f"{reported_model!r}-{status_kind}.db"
    )
    with GridCacheWriter(database, backend_name=backend_name) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        inputs = {
            **_inputs(1200.0),
            "mode": backend_name,
            "model": queued_model,
        }
        writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["engine_mode"] = backend_name
        output["engine_model"] = reported_model
        output["status_kind"] = status_kind
        output["status"] = {
            "success": "ok",
            "refusal": "out_of_domain",
            "failure": "failed",
        }[status_kind]

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0
        assert writer.queue_counts(batch_id=batch_id) == {
            "total": 1,
            "done": 0,
            "remaining": 1,
        }


@pytest.mark.parametrize("status_kind", ["success", "refusal"])
def test_write_result_refuses_unavailable_model_for_nonfailure_even_if_queued(
    tmp_path, status_kind
):
    database = tmp_path / f"write-unavailable-{status_kind}.db"
    queued = {**_inputs(1200.0), "model": grid_pregrind.ENGINE_MODEL_UNAVAILABLE}
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            queued,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["status_kind"] = status_kind
        output["status"] = "out_of_domain" if status_kind == "refusal" else "ok"
        output["engine_model"] = grid_pregrind.ENGINE_MODEL_UNAVAILABLE

        with pytest.raises(ValueError, match="grid result model differs from queued key"):
            writer.write_result(key_id, output)
        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_refuses_refusal_with_unavailable_model_under_default_key(
    tmp_path,
):
    database = tmp_path / "write-refusal-unavailable-default.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["status_kind"] = "refusal"
        output["status"] = "out_of_domain"
        output["engine_model"] = grid_pregrind.ENGINE_MODEL_UNAVAILABLE

        with pytest.raises(ValueError, match="grid result model differs from queued key"):
            writer.write_result(key_id, output)
        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_refuses_backend_failure_model_mismatch(tmp_path):
    database = tmp_path / "write-backend-failure-model-mismatch.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output("error")
        output["status_kind"] = "failure"
        output["engine_model"] = "pMELTS"
        raw_payload = json.loads(output["raw_payload"])
        raw_payload["engine_invoked"] = True
        output["raw_payload"] = json.dumps(raw_payload)

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


@pytest.mark.parametrize(
    "engine_invoked",
    ["missing", None, 0, "", [], True],
    ids=("missing", "null", "zero", "empty-string", "empty-list", "true"),
)
def test_write_result_refuses_wrong_model_failure_regardless_of_engine_invoked(
    tmp_path, engine_invoked
):
    database = tmp_path / "write-failure-engine-invoked-matrix.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output("error")
        output["status_kind"] = "failure"
        output["engine_model"] = "pMELTS"
        raw_payload = {"format": "test"}
        if engine_invoked != "missing":
            raw_payload["engine_invoked"] = engine_invoked
        output["raw_payload"] = json.dumps(raw_payload)

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_model_check_does_not_parse_malformed_raw_payload(tmp_path):
    database = tmp_path / "write-malformed-raw-payload.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output("error")
        output["status_kind"] = "failure"
        output["engine_model"] = "pMELTS"
        output["raw_payload"] = "not-json"

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_cache_v2_contained_failure_still_checks_original_model(tmp_path):
    database = tmp_path / "contained-failure-model-mismatch.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["engine_model"] = "pMELTS"
        output["generic"]["phase_masses_kg"]["future bogus phase"] = 0.1

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_refuses_ok_without_backend_model(tmp_path):
    database = tmp_path / "write-ok-without-model.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        failure = grid_pregrind._worker_failure_output(
            RuntimeError("worker died before producing a model result"),
            started=grid_pregrind.time.monotonic(),
            captures=[],
            native_input=None,
            backend_name="subprocess",
        )
        failure["status"] = "ok"
        failure["status_kind"] = "success"

        with pytest.raises(
            ValueError, match="grid result model differs from queued key"
        ):
            writer.write_result(grid_key_id, failure)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_refuses_failure_record_with_ok_status(tmp_path):
    database = tmp_path / "write-failure-with-ok-status.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        failure = grid_pregrind._worker_failure_output(
            RuntimeError("worker died before producing a model result"),
            started=grid_pregrind.time.monotonic(),
            captures=[],
            native_input=None,
            backend_name="subprocess",
        )
        failure["status"] = "ok"

        with pytest.raises(
            ValueError, match="grid failure result cannot have status='ok'"
        ):
            writer.write_result(grid_key_id, failure)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_write_result_refuses_transport_mismatch(tmp_path):
    database = tmp_path / "write-transport-mismatch.db"
    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        with pytest.raises(
            ValueError, match="queued grid transport differs from drain configuration"
        ):
            writer._validate_drain_configuration(
                backend_name="thermoengine",
                model="MELTSv1.0.2",
                shard=0,
                rank_limit=None,
            )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        output = _output()
        output["engine_mode"] = "thermoengine"

        with pytest.raises(
            ValueError, match="grid result transport differs from queued key"
        ):
            writer.write_result(grid_key_id, output)

        assert writer.connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 0


def test_thermoengine_drain_accepts_queued_nondefault_model(tmp_path, monkeypatch):
    database = tmp_path / "queued-pmelts-thermoengine.db"
    _prepared_drain_database(
        database,
        model="pMELTS",
        mode="thermoengine",
        backend_name="thermoengine",
    )
    context = _ImmediateContext()
    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "probe_engine",
        lambda _config: {
            "available": True,
            "engine_version": "fixture-engine",
            "mode": "thermoengine",
        },
    )
    monkeypatch.setattr(grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool)

    def fake_run_point(job):
        output = _output()
        output["engine_mode"] = "thermoengine"
        output["engine_model"] = "pMELTS"
        output["raw_payload_format"] = grid_pregrind.THERMOENGINE_RAW_PAYLOAD_FORMAT
        return job.grid_key_id, output

    monkeypatch.setattr(grid_pregrind, "_run_point", fake_run_point)
    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)

    assert grid_pregrind.main(
        [
            "--drain-only",
            "--db",
            str(database),
            "--backend",
            "thermoengine",
            "--model",
            "pMELTS",
        ]
    ) == 0

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT engine_mode, engine_model, status FROM alphamelts_outputs_versioned"
        ).fetchone()
    assert row == ("thermoengine", "pMELTS", "ok")


def test_unknown_phase_is_per_point_failure_and_pool_continues(
    tmp_path, monkeypatch
):
    database = tmp_path / "unknown-phase-contained.db"
    status = tmp_path / "status.json"
    _prepared_drain_database(database, temperatures=(1200.0, 1250.0, 1300.0))
    context = _ImmediateContext()

    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)
    monkeypatch.setattr(
        grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool
    )

    def fake_run_point(job):
        output = _output()
        if job.shuffle_rank == 0:
            output["generic"]["phases_present"] = ["future bogus phase"]
            output["generic"]["phase_masses_kg"] = {"future bogus phase": 0.1}
        return job.grid_key_id, output

    monkeypatch.setattr(grid_pregrind, "_run_point", fake_run_point)
    args = SimpleNamespace(
        backend="subprocess",
        workers=2,
        heartbeat_s=60.0,
        limit=None,
        status_json=status,
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )

    with GridCacheWriter(database, existing_only=True) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        result = grid_pregrind.run_cycle(
            args,
            writer,
            batch_id=batch_id,
            grid_total=3,
            shard=0,
        )
        rows = writer.connection.execute(
            "SELECT status, status_kind, failure_reason_code, failure_message, "
            "generic_phases_present_json FROM alphamelts_outputs_versioned "
            "ORDER BY grid_key_id"
        ).fetchall()

    assert context.pool.submissions == 3
    assert result == {
        "existing": 0,
        "completed": 3,
        "inserted": 3,
        "success": 2,
        "refusal": 0,
        "failure": 1,
    }
    assert rows[0]["status"] == "error"
    assert rows[0]["status_kind"] == "failure"
    assert rows[0]["failure_reason_code"] == "cache_v2_unknown_phase"
    assert "future bogus phase" in rows[0]["failure_message"]
    assert len(rows[0]["failure_message"]) <= 512
    assert json.loads(rows[0]["generic_phases_present_json"] or "[]") == []
    assert [row["status"] for row in rows[1:]] == ["ok", "ok"]


@pytest.mark.parametrize(
    "kind, failure_reason_code",
    [
        ("species", "cache_v2_unknown_species"),
        ("species_activity", "cache_v2_unknown_species"),
        ("phase_affinity", "cache_v2_unknown_phase"),
        ("alphamelts_phase", "cache_v2_unknown_phase"),
        ("alphamelts_species", "cache_v2_unknown_species"),
        ("backend", "cache_v2_unknown_backend"),
        ("backend_and_phase", "cache_v2_unknown_backend"),
        (
            "thermoengine_liquid_endmember",
            "cache_v2_unknown_thermoengine_liquid_endmember",
        ),
    ],
)
def test_unknown_nonphase_dictionary_is_per_point_failure_and_pool_continues(
    tmp_path, monkeypatch, kind, failure_reason_code
):
    database = tmp_path / f"unknown-{kind}-contained.db"
    status = tmp_path / f"status-{kind}.json"
    _prepared_drain_database(database, temperatures=(1200.0, 1250.0, 1300.0))
    context = _ImmediateContext()

    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)
    monkeypatch.setattr(
        grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool
    )

    def fake_run_point(job):
        output = _output()
        if job.shuffle_rank == 0:
            if kind == "species":
                output["generic"]["vapor_pressures_Pa"] = {
                    "future bogus species": 1.0
                }
                output["generic"]["vapor_pressures_source"] = {
                    "future bogus species": "future:test"
                }
            elif kind == "species_activity":
                output["generic"]["activity_coefficients"] = {
                    "future bogus activity": 1.0
                }
            elif kind == "phase_affinity":
                output["generic"]["phase_affinities"] = {
                    "future bogus phase": {"affinity_J": 1.0}
                }
            elif kind == "alphamelts_phase":
                output["alphamelts"]["phase_masses_kg"] = {
                    "future bogus phase": 1.0
                }
            elif kind == "alphamelts_species":
                output["alphamelts"]["activity_coefficients"] = {
                    "future bogus species": 1.0
                }
            elif kind == "backend":
                output["engine_mode"] = "future bogus backend"
            elif kind == "backend_and_phase":
                output["engine_mode"] = "future bogus backend"
                output["generic"]["phases_present"] = ["future bogus phase"]
            else:
                output["thermoengine"] = {
                    "liquid_activities": {"future bogus endmember": 1.0}
                }
        return job.grid_key_id, output

    monkeypatch.setattr(grid_pregrind, "_run_point", fake_run_point)
    args = SimpleNamespace(
        backend="subprocess",
        workers=2,
        heartbeat_s=60.0,
        limit=None,
        status_json=status,
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )

    with GridCacheWriter(
        database, existing_only=True, backend_name="subprocess"
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        result = grid_pregrind.run_cycle(
            args,
            writer,
            batch_id=batch_id,
            grid_total=3,
            shard=0,
        )
        rows = writer.connection.execute(
            "SELECT status, engine_mode, failure_reason_code, failure_message, "
            "generic_phases_present_json, te_liquid_activities_json "
            "FROM alphamelts_outputs_versioned ORDER BY grid_key_id"
        ).fetchall()

    assert context.pool.submissions == 3
    assert result == {
        "existing": 0,
        "completed": 3,
        "inserted": 3,
        "success": 2,
        "refusal": 0,
        "failure": 1,
    }
    assert rows[0]["status"] == "error"
    assert rows[0]["failure_reason_code"] == failure_reason_code
    assert rows[0]["engine_mode"] == "subprocess"
    assert "future bogus" in rows[0]["failure_message"]
    assert len(rows[0]["failure_message"]) <= 512
    assert json.loads(rows[0]["generic_phases_present_json"] or "[]") == []
    assert json.loads(rows[0]["te_liquid_activities_json"] or "{}") == {}
    assert [row["status"] for row in rows[1:]] == ["ok", "ok"]


def test_drain_only_uses_prepared_queue_without_importing_fe_redox(
    tmp_path, monkeypatch
):
    database = tmp_path / "prepared.db"
    status = tmp_path / "status.json"
    _prepared_drain_database(database)
    context = _ImmediateContext()
    monkeypatch.delitem(sys.modules, "simulator.fe_redox")

    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "probe_engine",
        lambda _config: {
            "available": True,
            "engine_version": "fixture-engine",
            "mode": "subprocess",
        },
    )
    monkeypatch.setattr(
        grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool
    )

    def fake_run_point(job):
        assert "simulator.fe_redox" not in sys.modules
        assert job.inputs["timeout_s"] == pytest.approx(20.0)
        return job.grid_key_id, _output()

    monkeypatch.setattr(grid_pregrind, "_run_point", fake_run_point)
    monkeypatch.setattr(
        grid_pregrind,
        "kress91_partition_parameters",
        lambda: pytest.fail("drain-only imported or recomputed Kress91 metadata"),
    )
    monkeypatch.setattr(
        grid_pregrind,
        "build_grid_points",
        lambda *_args, **_kwargs: pytest.fail("drain-only generated a grid"),
    )
    monkeypatch.setattr(
        GridCacheWriter,
        "ensure_batch",
        lambda *_args, **_kwargs: pytest.fail("drain-only upserted a batch"),
    )
    monkeypatch.setattr(
        GridCacheWriter,
        "materialize_key",
        lambda *_args, **_kwargs: pytest.fail("drain-only materialized a key"),
    )

    assert (
        grid_pregrind.main(
            [
                "--drain-only",
                "--db",
                str(database),
                "--status-json",
                str(status),
                "--workers",
                "2",
                "--timeout-s",
                "5",
                "--limit",
                "6",
                "--shard",
                "0",
            ]
        )
        == 0
    )
    assert "simulator.fe_redox" not in sys.modules
    assert context.pool.processes == 2
    worker = context.pool.worker_factory(0)
    assert worker._bootstrap_args[0]["timeout_s"] == pytest.approx(5.0)
    assert context.pool.submissions == 1

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM grid_keys").fetchone()[0] == 1
        assert (
            connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0]
            == 1
        )
        run_mode, applied_timeout_s = connection.execute(
            "SELECT run_mode, applied_timeout_s FROM alphamelts_outputs_versioned"
        ).fetchone()
        metadata = json.loads(
            connection.execute(
                "SELECT value FROM metadata WHERE key = 'last_drain_run'"
            ).fetchone()[0]
        )
    assert metadata["workers"] == 2
    assert run_mode == "isothermal"
    assert applied_timeout_s == pytest.approx(20.0)
    assert metadata["engine_probe"]["engine_version"] == "fixture-engine"
    assert metadata["batch_params_refs"][0]["params_source"] == "batches.params_json"
    assert metadata["batch_params_refs"][0]["kress91_partition"]["version"] == "fixture-v1"


def test_drain_only_refuses_database_without_materialized_queue(tmp_path, monkeypatch):
    database = tmp_path / "empty.db"
    with GridCacheWriter(database):
        pass
    monkeypatch.delitem(sys.modules, "simulator.fe_redox")
    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "probe_engine",
        lambda _config: pytest.fail("empty drain queue reached the engine probe"),
    )

    with pytest.raises(
        SystemExit,
        match="DRAIN-ONLY REFUSED: database has no materialized queue",
    ):
        grid_pregrind.main(["--drain-only", "--db", str(database)])
    assert "simulator.fe_redox" not in sys.modules


def test_existing_prepared_database_requires_explicit_drain_only(tmp_path, monkeypatch):
    database = tmp_path / "prepared.db"
    _prepared_drain_database(database)
    monkeypatch.delitem(sys.modules, "simulator.fe_redox")
    monkeypatch.setattr(grid_pregrind.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        grid_pregrind,
        "load_feedstock_box",
        lambda *_args, **_kwargs: pytest.fail("guard allowed grid regeneration"),
    )

    with pytest.raises(SystemExit, match="use --drain-only"):
        grid_pregrind.main(["--db", str(database)])
    assert "simulator.fe_redox" not in sys.modules


def test_writer_round_trip_and_resume_skip(tmp_path):
    database = tmp_path / "grind.db"
    inputs = _inputs(1200.1234567890123)
    key = expedited_key(inputs)

    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        assert writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, _output())
        writer.commit()
        assert writer.existing_keys([key]) == {key}
        assert not writer.write_result(grid_key_id, _output())
        writer.commit()
        assert writer.pending_rows(batch_id=batch_id) == []

        row = writer.connection.execute(
            "SELECT h.temperature_C, h.temperature_C_repr, "
            "h.intended_fO2_log, h.intended_fO2_log_repr, "
            "o.timing_s, o.timing_s_repr, o.raw_payload, "
            "o.generic_liquid_composition_wt_pct_json, "
            "o.generic_requested_temperature_C, "
            "o.generic_liquid_viscosity_Pa_s, "
            "o.generic_liquid_density_kg_m3, o.generic_fO2_log, "
            "o.generic_system_enthalpy, o.generic_system_enthalpy_repr, "
            "o.generic_phase_thermo_json, "
            "o.generic_chem_potentials_json, "
            "o.generic_phase_affinities_json, "
            "o.generic_phase_instances_json, "
            "o.generic_bulk_composition_wt_pct_json, "
            "o.te_liquid_activities_json, o.te_solver_status, "
            "o.alpha_intrinsic_fO2_log "
            "FROM grid_keys h JOIN alphamelts_outputs_versioned o ON o.grid_key_id = h.id"
        ).fetchone()
        assert row["temperature_C"] == inputs["temperature_C"]
        assert float(row["temperature_C_repr"]) == inputs["temperature_C"]
        assert row["intended_fO2_log"] == -9.0
        assert row["intended_fO2_log_repr"] == "-9.0"
        assert row["timing_s"] == _output()["timing_s"]
        assert float(row["timing_s_repr"]) == _output()["timing_s"]
        assert json.loads(row["raw_payload"])["stdout"] == "native output\n"
        assert json.loads(row["generic_liquid_composition_wt_pct_json"])[
            "SiO2"
        ] == 66.66666666666667
        assert row["generic_requested_temperature_C"] == 1200.0
        assert row["generic_liquid_viscosity_Pa_s"] == 2.5
        assert row["generic_liquid_density_kg_m3"] == 2650.0
        assert row["generic_fO2_log"] == -9.0
        assert row["generic_system_enthalpy"] == -1059377.10
        assert row["generic_system_enthalpy_repr"] == "-1059377.1"
        assert json.loads(row["generic_phase_thermo_json"])["liquid"][
            "density_kg_m3"
        ] == 2893.824
        assert row["generic_chem_potentials_json"] is None
        assert row["generic_phase_affinities_json"] is None
        phase_instances = json.loads(row["generic_phase_instances_json"])
        assert phase_instances == _output()["generic"]["phase_instances"]
        assert json.loads(row["generic_bulk_composition_wt_pct_json"])[
            "SiO2"
        ] == 49.3753
        assert row["te_liquid_activities_json"] is None
        assert row["te_solver_status"] is None
        assert row["alpha_intrinsic_fO2_log"] == -9.0
        assert writer.counts() == {
            "success": 1,
            "refusal": 0,
            "failure": 0,
            "total": 1,
        }


def test_grid_output_version_bump_requeues_and_preserves_stale_row(
    tmp_path, monkeypatch
):
    from simulator import engine_cache

    database = tmp_path / "chemistry-version.db"
    inputs = _inputs(1200.0)
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="chemistry-version", kind="fixed", seed=1, params={}
        )
        writer.materialize_key(
            inputs, batch_id=batch_id, shuffle_rank=0, shard=0
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, _output())
        existing = writer.connection.execute(
            "SELECT id, producer_chemistry_versions_json "
            "FROM alphamelts_outputs_versioned"
        ).fetchone()
        assert json.loads(existing["producer_chemistry_versions_json"]) == (
            engine_cache.chemistry_versions(
                ("alphamelts", "internal-analytical")
            )
        )

        old_version = engine_cache.ENGINE_CHEMISTRY_VERSION["alphamelts"]
        monkeypatch.setitem(
            engine_cache.ENGINE_CHEMISTRY_VERSION,
            "alphamelts",
            old_version + 1,
        )
        assert writer.queue_counts(batch_id=batch_id) == {
            "total": 1,
            "done": 0,
            "remaining": 1,
        }
        pending = writer.pending_rows(batch_id=batch_id)
        assert [row["grid_key_id"] for row in pending] == [grid_key_id]
        assert writer.write_result(grid_key_id, _output())
        after_backend_bump = writer.connection.execute(
            "SELECT id, producer_chemistry_versions_json "
            "FROM alphamelts_outputs_versioned ORDER BY id"
        ).fetchall()
        assert len(after_backend_bump) == 2
        assert int(after_backend_bump[0]["id"]) == int(existing["id"])
        assert after_backend_bump[0]["producer_chemistry_versions_json"] == (
            existing["producer_chemistry_versions_json"]
        )
        assert int(after_backend_bump[1]["id"]) != int(existing["id"])
        assert json.loads(after_backend_bump[1]["producer_chemistry_versions_json"]) == (
            engine_cache.chemistry_versions(
                ("alphamelts", "internal-analytical")
            )
        )

        old_vapor_version = engine_cache.ENGINE_CHEMISTRY_VERSION[
            "internal-analytical"
        ]
        monkeypatch.setitem(
            engine_cache.ENGINE_CHEMISTRY_VERSION,
            "internal-analytical",
            old_vapor_version + 1,
        )
        assert writer.queue_counts(batch_id=batch_id)["done"] == 0
        pending = writer.pending_rows(batch_id=batch_id)
        assert [row["grid_key_id"] for row in pending] == [grid_key_id]
        assert writer.write_result(grid_key_id, _output())
        after_provider_bump = writer.connection.execute(
            "SELECT producer_chemistry_versions_json FROM alphamelts_outputs_versioned "
            "ORDER BY id"
        ).fetchall()
        assert len(after_provider_bump) == 3
        assert json.loads(after_provider_bump[-1]["producer_chemistry_versions_json"]) == (
            engine_cache.chemistry_versions(
                ("alphamelts", "internal-analytical")
            )
        )


def test_harvest_copy_and_fingerprint_include_producer_chemistry_versions(
    monkeypatch,
):
    from scripts.grind_harvest import (
        _copyable_output_columns,
        _row_fingerprint,
        _scientific_payload_columns,
    )
    from scripts.grid_pregrind_writer import _producer_chemistry_versions_json
    from simulator import engine_cache

    columns = (
        "id",
        "source_host",
        "source_row_id",
        "expedited_key",
        "engine_epoch",
        "producer_chemistry_versions_json",
    )
    copyable = _copyable_output_columns(columns)
    payload = _scientific_payload_columns(columns)
    assert "producer_chemistry_versions_json" in copyable
    assert "producer_chemistry_versions_json" in payload

    old_stamp = _producer_chemistry_versions_json(
        "subprocess", "activity-antoine"
    )
    old_version = engine_cache.ENGINE_CHEMISTRY_VERSION["alphamelts"]
    monkeypatch.setitem(
        engine_cache.ENGINE_CHEMISTRY_VERSION, "alphamelts", old_version + 1
    )
    current_stamp = _producer_chemistry_versions_json(
        "subprocess", "activity-antoine"
    )
    old = {
        "expedited_key": "same-request",
        "engine_epoch": 1,
        "producer_chemistry_versions_json": old_stamp,
    }
    current = {
        **old,
        "producer_chemistry_versions_json": current_stamp,
    }
    assert _row_fingerprint(old, payload) != _row_fingerprint(current, payload)


def test_writer_populates_thermoengine_only_json_without_scalar_padding(tmp_path):
    database = tmp_path / "thermoengine-extras.db"
    output = _output()
    output["engine_mode"] = "thermoengine"
    output["generic"]["chem_potentials"] = {
        "liquid": {
            "basis": "chemical_potential",
            "units": "J/mol",
            "source_basis": "chemical_potential_J_mol",
            "components": {"SiO2": -1234567.8901234567},
        }
    }
    output["generic"]["phase_affinities"] = {
        "quartz": {
            "affinity_J": 321.125,
            "state": "undersaturated",
            "phase_scope": "not_in_equilibrium_assemblage",
            "composition_formula": "SiO2",
        }
    }
    output["generic"]["phase_thermo"]["liquid"].update(
        {"dVdP_m3_bar": -1.25e-10, "dVdT_m3_K": 2.5e-9}
    )
    output["thermoengine"] = {
        "liquid_activities": {"SiO2": 0.73},
        "system_dVdP_m3_bar": -1.25e-10,
        "system_dVdT_m3_K": 2.5e-9,
        "solver_status": "success, Optimal residual norm.",
        "solver_converged": True,
        "solver_iterations": None,
        "solver_iterations_available": False,
        "fO2_solve_count": 1,
        "phase_universe_size": 42,
    }

    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="thermoengine", kind="fixed", seed=178, params={"test": True}
        )
        inputs = {**_inputs(1400.0), "mode": "thermoengine"}
        assert writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, output)
        row = writer.connection.execute(
            "SELECT generic_chem_potentials_json, "
            "generic_phase_affinities_json, generic_phase_thermo_json, "
            "te_liquid_activities_json, te_system_dVdP_m3_bar, "
            "te_system_dVdT_m3_K, te_solver_status, "
            "te_solver_converged, te_solver_iterations, "
            "te_solver_iterations_available, te_fO2_solve_count, "
            "te_phase_universe_size, failure_reason_code, "
            "failure_message FROM alphamelts_outputs_versioned"
        ).fetchone()
        sample = writer.sample_row()
        columns = {
            item[1]
            for item in writer.connection.execute(
                'PRAGMA table_info("alphamelts_outputs_versioned")'
            )
        }

    assert json.loads(row["generic_chem_potentials_json"]) == {
        "liquid": {
            "basis": "chemical_potential",
            "units": "J/mol",
            "source_basis": "chemical_potential_J_mol",
            "components": {"SiO2": -1234567.8901234567},
        }
    }
    assert json.loads(row["generic_phase_affinities_json"]) == {
        "quartz": {
            "affinity_J": 321.125,
            "state": "undersaturated",
            "phase_scope": "not_in_equilibrium_assemblage",
            "composition_formula": "SiO2",
        }
    }
    assert json.loads(row["generic_phase_thermo_json"])["liquid"] == (
        output["generic"]["phase_thermo"]["liquid"]
    )
    assert json.loads(row["te_liquid_activities_json"]) == {"SiO2": 0.73}
    assert row["te_system_dVdP_m3_bar"] == -1.25e-10
    assert row["te_system_dVdT_m3_K"] == 2.5e-9
    assert row["te_solver_status"] == "success, Optimal residual norm."
    assert row["te_solver_converged"] == 1
    assert row["te_solver_iterations"] is None
    assert row["te_solver_iterations_available"] == 0
    assert row["te_fO2_solve_count"] == 1
    assert row["te_phase_universe_size"] == 42
    assert row["failure_reason_code"] is None
    assert row["failure_message"] is None
    assert sample["intended_fO2_log"] == -9.0
    assert sample["kress91_fixed_ferric_fraction"] == pytest.approx(2.0 / 7.0)
    assert sample["adapter_fO2_log_argument"] is None
    assert sample["solved_fO2_log"] == output["generic"]["fO2_log"]
    assert not any(
        name.startswith("generic_chem_potential_")
        or name.startswith("generic_phase_affinity_")
        for name in columns
    )


def test_writer_surfaces_bounded_failure_diagnostics(tmp_path):
    database = tmp_path / "thermoengine-failure.db"
    message = "ThermoEngine returned a non-finite fO2 echo " + "x" * 600
    output = grid_pregrind._worker_failure_output(
        RuntimeError(message),
        started=grid_pregrind.time.monotonic(),
        captures=[],
        native_input=None,
        backend_name="thermoengine",
    )
    with GridCacheWriter(database, backend_name="thermoengine") as writer:
        batch_id = writer.ensure_batch(
            label="thermoengine-failure",
            kind="fixed",
            seed=178,
            params={"test": True},
        )
        assert writer.materialize_key(
            {**_inputs(1400.0), "mode": "thermoengine"},
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, output)
        row = writer.connection.execute(
            "SELECT failure_reason_code, failure_message, raw_payload "
            "FROM alphamelts_outputs_versioned"
        ).fetchone()
        histogram = writer.selected_result_histogram([grid_key_id])

    assert row["failure_reason_code"] == "thermoengine_nonfinite_fo2_echo"
    assert len(row["failure_message"]) == grid_pregrind.FAILURE_MESSAGE_MAX_LENGTH
    assert json.loads(row["raw_payload"])["exception"]["message"] == message
    assert histogram["failure_reason_code"] == {
        "thermoengine_nonfinite_fo2_echo": 1
    }


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (RuntimeError("worker process died"), "error"),
        (RuntimeError("worker initialization failed"), "error"),
        (
            EngineWorkerTimeout(
                "grid engine slot 0", 25.0, phase="request"
            ),
            "error",
        ),
    ],
    ids=("dead-worker", "parent-initialization-failure", "worker-timeout"),
)
def test_parent_worker_failure_future_is_persisted(
    tmp_path, monkeypatch, exc, expected_status
):
    database = tmp_path / f"{expected_status}-worker-failure.db"
    _prepared_drain_database(database)
    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)

    class FailedFuturePool:
        def __init__(self, size, _worker_factory):
            self.processes = size

        def submit(self, _job, *, timeout_s):
            del timeout_s
            future = Future()
            future.set_exception(exc)
            return future

        def close(self, **_kwargs):
            pass

    monkeypatch.setattr(
        grid_pregrind,
        "EngineWorkerPool",
        lambda worker_factory, *, size: FailedFuturePool(size, worker_factory),
    )
    args = SimpleNamespace(
        backend="subprocess",
        workers=1,
        heartbeat_s=60.0,
        limit=None,
        status_json=database.with_suffix(".status.json"),
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )

    with GridCacheWriter(
        database, existing_only=True, backend_name="subprocess"
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        result = grid_pregrind.run_cycle(
            args, writer, batch_id=batch_id, grid_total=1, shard=0
        )
        row = writer.connection.execute(
            "SELECT status, status_kind, engine_model, failure_message, raw_payload "
            "FROM alphamelts_outputs_versioned"
        ).fetchone()
        remaining = writer.queue_counts(batch_id=batch_id, shard=0)["remaining"]

    assert result["completed"] == 1
    assert result["inserted"] == 1
    assert result["failure"] == 1
    assert row["status"] == expected_status
    assert row["status_kind"] == "failure"
    assert row["engine_model"] == ENGINE_MODEL_UNAVAILABLE
    assert row["failure_message"] == str(exc)
    assert json.loads(row["raw_payload"])["exception"]["message"] == str(exc)
    assert remaining == 0


def test_child_no_backend_initialization_failure_is_persisted(tmp_path, monkeypatch):
    database = tmp_path / "child-no-backend-initialization-failure.db"
    _prepared_drain_database(database)
    context = _ImmediateContext()
    monkeypatch.setattr(grid_pregrind, "_STOP_REQUESTED", False)
    monkeypatch.setattr(grid_pregrind, "EngineWorkerPool", context.EngineWorkerPool)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_MODULE", None)
    monkeypatch.setattr(grid_pregrind, "_WORKER_BACKEND_NAME", "subprocess")
    monkeypatch.setattr(
        grid_pregrind, "_WORKER_INIT_ERROR", "RuntimeError: worker initialization failed"
    )
    args = SimpleNamespace(
        backend="subprocess",
        workers=1,
        heartbeat_s=60.0,
        limit=None,
        status_json=database.with_suffix(".status.json"),
        seed=178,
        db=database,
        commit_every=10,
        assume_queued_run_mode=None,
        model="MELTSv1.0.2",
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
        thermoengine_equilibrate_timeout_s=60.0,
        allow_zero_component_boundary=False,
    )

    with GridCacheWriter(
        database, existing_only=True, backend_name="subprocess"
    ) as writer:
        batch_id = writer.connection.execute(
            "SELECT batch_id FROM batches WHERE label = 'fixed-v2'"
        ).fetchone()[0]
        result = grid_pregrind.run_cycle(
            args, writer, batch_id=batch_id, grid_total=1, shard=0
        )
        row = writer.connection.execute(
            "SELECT status, status_kind, engine_model FROM alphamelts_outputs_versioned"
        ).fetchone()
        remaining = writer.queue_counts(batch_id=batch_id, shard=0)["remaining"]

    assert result["completed"] == 1
    assert result["inserted"] == 1
    assert result["failure"] == 1
    assert row["status_kind"] == "failure"
    assert row["engine_model"] == ENGINE_MODEL_UNAVAILABLE
    assert remaining == 0


def test_writer_refuses_engine_blending_on_open_and_write(tmp_path):
    database = tmp_path / "dedicated-thermoengine.db"
    thermoengine_output = _output()
    thermoengine_output["engine_mode"] = "thermoengine"

    with GridCacheWriter(database, backend_name="thermoengine") as writer:
        batch_id = writer.ensure_batch(
            label="thermoengine", kind="fixed", seed=178, params={"test": True}
        )
        assert writer.materialize_key(
            {**_inputs(1400.0), "mode": "thermoengine"},
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        writer.commit()
        with pytest.raises(ValueError, match="namespace mismatch"):
            GridCacheWriter(
                database, engine_epoch=2, backend_name="subprocess"
            )
        with pytest.raises(ValueError, match="engine blend refused"):
            writer.write_result(grid_key_id, _output())
        assert writer.write_result(grid_key_id, thermoengine_output)
        writer.commit()

    with pytest.raises(ValueError, match="namespace mismatch"):
        GridCacheWriter(
            database,
            engine_epoch=2,
            existing_only=True,
            backend_name="subprocess",
        )


def test_incremental_harvest_tracks_source_id_and_skips_replay(tmp_path):
    source = tmp_path / "source.db"
    accumulator = tmp_path / "accumulator.db"
    with GridCacheWriter(source) as writer:
        writer.seed_id_block(0)
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1100.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
            intended_fO2_log=-9.0,
        )
        writer.materialize_key(
            _inputs(1150.0),
            batch_id=batch_id,
            shuffle_rank=3,
            shard=0,
            intended_fO2_log=-8.0,
        )
        for row in writer.pending_rows(batch_id=batch_id):
            writer.write_result(row["grid_key_id"], _output())
        writer.commit()

    first = harvest_snapshot(source, accumulator, source_host="studio-1")
    second = harvest_snapshot(source, accumulator, source_host="studio-1")

    assert first["pulled"] == first["inserted"] == 2
    assert first["accumulator_total"] == 2
    assert second["pulled"] == second["inserted"] == 0
    assert second["last_seen_after"] == first["last_seen_after"]

    with sqlite3.connect(accumulator) as connection:
        assert connection.execute(
            "SELECT last_seen_id FROM harvest_state "
            "WHERE source_host='studio-1' AND source_table='alphamelts_outputs_versioned'"
        ).fetchone()[0] == 1_000_000_001
        assert connection.execute(
            "SELECT MIN(id) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 1_000_000_000


def _write_harvest_source(path, *, shard, temperature_C, output):
    with GridCacheWriter(path) as writer:
        writer.seed_id_block(shard)
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(temperature_C),
            batch_id=batch_id,
            shuffle_rank=shard,
            shard=shard,
            intended_fO2_log=-9.0,
        )
        row = writer.pending_rows(batch_id=batch_id)[0]
        writer.write_result(row["grid_key_id"], output)
        writer.commit()


def test_harvest_keeps_version_history_and_phase_context_selects_fresh_row(
    tmp_path, monkeypatch
):
    from simulator import engine_cache
    from simulator.chemistry.phase_context import PhaseContext
    from simulator.core import MOLAR_MASS

    source = tmp_path / "fresh-version-source.db"
    accumulator = tmp_path / "version-history-accumulator.db"
    inputs = _inputs(1200.0)
    fresh_output = _output()
    fresh_output["generic"]["liquidus_T_C"] = 1200.0
    _write_harvest_source(
        source, shard=0, temperature_C=1200.0, output=fresh_output
    )
    with sqlite3.connect(source) as connection:
        connection.execute(
            "UPDATE alphamelts_outputs_versioned SET id = 1 WHERE status = 'ok'"
        )

    legacy_output = _output()
    legacy_output["generic"]["liquidus_T_C"] = 1200.0
    with GridCacheWriter(accumulator, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=1,
            intended_fO2_log=-9.0,
        )
        grid_key_id = writer.pending_rows(batch_id=batch_id)[0]["grid_key_id"]
        assert writer.write_result(grid_key_id, legacy_output)
        legacy_row = writer.connection.execute(
            "SELECT * FROM alphamelts_outputs_versioned"
        ).fetchone()
        legacy_id = int(legacy_row["id"])
        legacy_stamp = legacy_row["producer_chemistry_versions_json"]
        old_payload = (
            legacy_row["id"],
            legacy_row["raw_payload"],
            legacy_row["generic_liquidus_T_C"],
        )
        writer.connection.execute(
            "UPDATE alphamelts_outputs_versioned "
            "SET producer_chemistry_versions_json = NULL WHERE id = ?",
            (legacy_id,),
        )

        current_alphamelts_version = engine_cache.ENGINE_CHEMISTRY_VERSION[
            "alphamelts"
        ]
        with monkeypatch.context() as old_chemistry:
            old_chemistry.setitem(
                engine_cache.ENGINE_CHEMISTRY_VERSION,
                "alphamelts",
                current_alphamelts_version - 1,
            )
            stale_stamp = grid_pregrind_writer._producer_chemistry_versions_json(
                "subprocess", "activity-antoine"
            )
        assert stale_stamp != legacy_stamp

        stale_columns = tuple(
            column
            for column in grid_pregrind_writer.table_columns(
                writer.connection, "alphamelts_outputs_versioned"
            )
            if column != "id"
        )
        quoted_columns = ", ".join(f'"{column}"' for column in stale_columns)
        placeholders = ", ".join("?" for _ in stale_columns)
        stale_values = [legacy_row[column] for column in stale_columns]
        stamp_index = stale_columns.index("producer_chemistry_versions_json")
        stale_values[stamp_index] = stale_stamp
        writer.connection.execute(
            "INSERT INTO alphamelts_outputs_versioned ("
            f"{quoted_columns}) VALUES ({placeholders})",
            tuple(stale_values),
        )
        writer.commit()

    with sqlite3.connect(accumulator) as connection:
        before_harvest = connection.execute(
            "SELECT id, raw_payload, generic_liquidus_T_C, "
            "producer_chemistry_versions_json FROM alphamelts_outputs_versioned "
            "WHERE expedited_key = ? AND engine_epoch = ? ORDER BY id",
            (str(legacy_row["expedited_key"]), int(legacy_row["engine_epoch"])),
        ).fetchall()
        assert len(before_harvest) == 2
        assert [row[3] for row in before_harvest] == [None, stale_stamp]

    summary = harvest_snapshot(source, accumulator, source_host="studio-1")

    assert summary["inserted"] == 1
    assert summary["canonical_conflicts_recorded"] == 0
    with sqlite3.connect(accumulator) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id, raw_payload, generic_liquidus_T_C, "
            "producer_chemistry_versions_json FROM alphamelts_outputs_versioned "
            "WHERE expedited_key = ? AND engine_epoch = ? ORDER BY id",
            (str(legacy_row["expedited_key"]), int(legacy_row["engine_epoch"])),
        ).fetchall()
        assert connection.execute(
            "SELECT COUNT(*) FROM harvest_conflicts"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT terminal_state FROM harvest_pulled_rows "
            "WHERE source_row_id = 1"
        ).fetchone()[0] == "pulled"
    assert len(rows) == 3
    assert [row["producer_chemistry_versions_json"] for row in rows] == [
        None,
        stale_stamp,
        legacy_stamp,
    ]
    assert tuple(rows[0][name] for name in ("id", "raw_payload", "generic_liquidus_T_C")) == (
        old_payload
    )
    fresh_id = int(rows[2]["id"])

    phase_context = PhaseContext(
        1200.0,
        1.0,
        inputs["composition_mol"],
        -9.0,
        molar_masses=MOLAR_MASS,
        grind_cache_path=accumulator,
    )
    provenance = phase_context["SiO2"]["provenance"]
    assert provenance["selected_tier"] == "grind_cache_assemblage"
    assert provenance["grind_cache"]["output_id"] == fresh_id


def test_harvest_reconciles_lower_ids_from_a_later_database(tmp_path):
    high = tmp_path / "high.db"
    low = tmp_path / "low.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(high, shard=2, temperature_C=1200.0, output=_output())
    _write_harvest_source(low, shard=0, temperature_C=1100.0, output=_output())

    high_summary = harvest_snapshot(high, accumulator, source_host="studio-1")
    low_summary = harvest_snapshot(low, accumulator, source_host="studio-1")

    assert high_summary["inserted"] == 1
    assert low_summary["inserted"] == 1
    with sqlite3.connect(accumulator) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(DISTINCT source_database) FROM harvest_pulled_rows"
        ).fetchone()[0] == 2


def test_harvest_records_payload_conflict_as_distinct_terminal_state(tmp_path):
    first = tmp_path / "first.db"
    conflicting = tmp_path / "conflicting.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(first, shard=0, temperature_C=1200.0, output=_output())
    _write_harvest_source(
        conflicting,
        shard=1,
        temperature_C=1200.0,
        output=_output("refused"),
    )

    harvest_snapshot(first, accumulator, source_host="studio-1")
    conflict_summary = harvest_snapshot(
        conflicting, accumulator, source_host="studio-1"
    )

    assert conflict_summary["canonical_conflicts_recorded"] == 1
    # Conflicts must never inflate the successful-pull counter.
    assert conflict_summary["pulled"] == 0
    assert conflict_summary["inserted"] == 0
    assert conflict_summary["attempted"] == 1
    with sqlite3.connect(accumulator) as connection:
        connection.row_factory = sqlite3.Row
        conflict = connection.execute("SELECT * FROM harvest_conflicts").fetchone()
        assert conflict is not None
        assert json.loads(conflict["incoming_row_json"])["status"] == "refused"
        assert json.loads(conflict["existing_row_json"])["status"] == "ok"
        # Settled conflict advances the window (consumed) without counting as pull.
        receipt = connection.execute(
            "SELECT terminal_state FROM harvest_pulled_rows "
            "WHERE source_database=?",
            (str(conflicting.resolve()),),
        ).fetchone()
        assert receipt is not None
        assert receipt["terminal_state"] == "conflict"


def test_harvest_migrates_legacy_cursor_without_trusting_it(tmp_path):
    source = tmp_path / "source.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(source, shard=0, temperature_C=1100.0, output=_output())
    with GridCacheWriter(accumulator) as writer:
        writer.connection.execute(
            "CREATE TABLE harvest_state("
            "source_host TEXT NOT NULL, source_table TEXT NOT NULL, "
            "last_seen_id INTEGER NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(source_host, source_table))"
        )
        writer.connection.execute(
            "INSERT INTO harvest_state VALUES (?, ?, ?, ?)",
            ("studio-1", "alphamelts_outputs_versioned", 3_000_000_000, "legacy"),
        )
        writer.commit()

    summary = harvest_snapshot(source, accumulator, source_host="studio-1")

    assert summary["inserted"] == 1
    with sqlite3.connect(accumulator) as connection:
        assert connection.execute(
            "SELECT last_seen_id FROM harvest_state_legacy_v1"
        ).fetchone()[0] == 3_000_000_000


def test_harvest_database_generation_detects_same_path_replacement(tmp_path):
    source = tmp_path / "source.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(source, shard=0, temperature_C=1100.0, output=_output())
    with sqlite3.connect(source) as connection:
        first_generation = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
    harvest_snapshot(source, accumulator, source_host="studio-1")

    source.unlink()
    _write_harvest_source(source, shard=0, temperature_C=1100.0, output=_output())
    with sqlite3.connect(source) as connection:
        second_generation = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
    replacement = harvest_snapshot(source, accumulator, source_host="studio-1")

    assert second_generation != first_generation
    assert replacement["pulled"] == 1
    with sqlite3.connect(accumulator) as connection:
        assert connection.execute(
            "SELECT COUNT(DISTINCT source_generation) FROM harvest_state"
        ).fetchone()[0] == 2


def test_harvest_restored_id_reuse_re_reconciles_by_fingerprint(tmp_path):
    """Same generation + reused source id with different content must not vanish.

    Restoring an older DB copy preserves database_id; content-blind pulled-id
    receipts previously treated the reused id as done and dropped the new row.
    """
    source = tmp_path / "source.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(source, shard=0, temperature_C=1100.0, output=_output())
    with sqlite3.connect(source) as connection:
        generation = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
        original_id = connection.execute(
            "SELECT id FROM alphamelts_outputs_versioned"
        ).fetchone()[0]
        original_fp_status = connection.execute(
            "SELECT status FROM alphamelts_outputs_versioned WHERE id = ?",
            (original_id,),
        ).fetchone()[0]

    first = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert first["pulled"] == 1
    assert first["inserted"] == 1
    assert original_fp_status == "ok"

    # Simulate restore that preserves generation + raw id but rewrites payload
    # (content-blind receipts would skip; fingerprint forces re-reconcile).
    with sqlite3.connect(source) as connection:
        connection.execute(
            "UPDATE alphamelts_outputs_versioned SET status = ?, status_kind = ?, "
            "refusal_reason = ? WHERE id = ?",
            ("refused", "refusal", "restored_payload", original_id),
        )
        # Generation intentionally unchanged (restore preserves database_id).
        still = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
        assert still == generation
        connection.commit()

    second = harvest_snapshot(source, accumulator, source_host="studio-1")

    # Must not silently report pulled=0 with no conflict.
    assert second["attempted"] == 1
    assert second["pulled"] == 0
    assert second["canonical_conflicts_recorded"] == 1
    with sqlite3.connect(accumulator) as connection:
        connection.row_factory = sqlite3.Row
        conflict = connection.execute("SELECT * FROM harvest_conflicts").fetchone()
        assert conflict is not None
        assert json.loads(conflict["incoming_row_json"])["status"] == "refused"
        # First-wins accumulator retained; conflict is loud, not silent loss.
        assert connection.execute(
            "SELECT status FROM alphamelts_outputs_versioned WHERE id = ?",
            (original_id,),
        ).fetchone()[0] == "ok"
        receipt = connection.execute(
            "SELECT terminal_state FROM harvest_pulled_rows "
            "WHERE source_row_id = ?",
            (original_id,),
        ).fetchone()
        assert receipt["terminal_state"] == "conflict"


def _rewrite_source_key_preserving_ids(
    path, *, temperature_C: float, output_status: str = "ok"
) -> str:
    """Simulate a restore: keep database_id + raw ids, change canonical key."""
    with GridCacheWriter(path) as writer:
        connection = writer.connection
        generation = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
        grid = connection.execute(
            "SELECT id, batch_id, shuffle_rank, shard FROM grid_keys"
        ).fetchone()
        out_id = int(
            connection.execute("SELECT id FROM alphamelts_outputs_versioned").fetchone()[0]
        )
        values = writer._grid_key_values(
            _inputs(temperature_C),
            batch_id=int(grid["batch_id"]),
            shuffle_rank=int(grid["shuffle_rank"]),
            shard=int(grid["shard"]),
            intended_fO2_log=-9.0,
        )
        assignments = ", ".join(f'"{column}" = ?' for column in values)
        connection.execute(
            f"UPDATE grid_keys SET {assignments} WHERE id = ?",
            (*values.values(), int(grid["id"])),
        )
        connection.execute(
            "UPDATE alphamelts_outputs_versioned SET expedited_key = ?, status = ?, "
            "status_kind = ?, refusal_reason = ? WHERE id = ?",
            (
                values["expedited_key"],
                output_status,
                "success" if output_status == "ok" else "refusal",
                None if output_status == "ok" else "restored_payload",
                out_id,
            ),
        )
        still = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
        assert still == generation
        writer.commit()
        return str(values["expedited_key"])


def test_harvest_restore_reconciles_by_canonical_key_not_raw_id(tmp_path):
    """After restore (fingerprint mismatch), id identity is void.

    Reconcile purely by canonical key:
      (a) same-key same-id  → already-pulled / equivalent, no wedge
      (b) new-key reused-id → NEW row under its key, id-reuse audited
      (c) new-key new-id    → NEW row, normal pull
    No abort path may precede this reconciliation.
    """
    source = tmp_path / "source.db"
    accumulator = tmp_path / "accumulator.db"
    _write_harvest_source(source, shard=0, temperature_C=1100.0, output=_output())
    with sqlite3.connect(source) as connection:
        original_id = int(
            connection.execute("SELECT id FROM alphamelts_outputs_versioned").fetchone()[0]
        )
        original_key = connection.execute(
            "SELECT expedited_key FROM alphamelts_outputs_versioned"
        ).fetchone()[0]
        generation = connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]

    first = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert first["inserted"] == 1
    assert first["pulled"] == 1

    # (a) same-key same-id: restore rewrites payload-equivalent science at same id.
    # Fingerprint matches → nothing pending; must not abort or double-insert.
    with sqlite3.connect(source) as connection:
        connection.execute(
            "UPDATE alphamelts_outputs_versioned SET host = ? WHERE id = ?",
            ("restored-host", original_id),
        )
        assert (
            connection.execute(
                "SELECT value FROM metadata WHERE key='database_id'"
            ).fetchone()[0]
            == generation
        )
        connection.commit()
    case_a = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert case_a["attempted"] == 0
    assert case_a["inserted"] == 0
    assert case_a["pulled"] == 0
    assert case_a["canonical_conflicts_recorded"] == 0
    with sqlite3.connect(accumulator) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0]
            == 1
        )

    # (b) new-key reused-id: previously pulled id now carries a different key.
    # Must pull as a NEW row (remap local id), audit id-reuse, never abort.
    new_key_b = _rewrite_source_key_preserving_ids(source, temperature_C=1500.0)
    assert new_key_b != original_key
    with sqlite3.connect(source) as connection:
        reused_id = int(
            connection.execute("SELECT id FROM alphamelts_outputs_versioned").fetchone()[0]
        )
        assert reused_id == original_id
        assert (
            connection.execute(
                "SELECT value FROM metadata WHERE key='database_id'"
            ).fetchone()[0]
            == generation
        )

    case_b = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert case_b["attempted"] == 1
    assert case_b["inserted"] == 1
    assert case_b["pulled"] == 1
    # Id-reuse is audited in harvest_conflicts but is not a payload conflict:
    # the new science is retained, so do not inflate the failure counter.
    assert case_b["canonical_conflicts_recorded"] == 0
    with sqlite3.connect(accumulator) as connection:
        connection.row_factory = sqlite3.Row
        assert (
            connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0]
            == 2
        )
        keys = {
            row[0]
            for row in connection.execute(
                "SELECT expedited_key FROM alphamelts_outputs_versioned"
            )
        }
        assert original_key in keys
        assert new_key_b in keys
        remapped = connection.execute(
            "SELECT id, source_row_id, expedited_key FROM alphamelts_outputs_versioned "
            "WHERE expedited_key = ?",
            (new_key_b,),
        ).fetchone()
        assert remapped is not None
        assert int(remapped["source_row_id"]) == original_id
        # Local PK remapped away from the reused source id.
        assert int(remapped["id"]) != original_id
        audit = connection.execute(
            "SELECT existing_output_id, expedited_key, "
            "existing_row_json, incoming_row_json FROM harvest_conflicts "
            "WHERE source_row_id = ?",
            (original_id,),
        ).fetchone()
        assert audit is not None
        assert audit["expedited_key"] == new_key_b
        assert int(audit["existing_output_id"]) == original_id
        assert json.loads(audit["existing_row_json"])["expedited_key"] == original_key
        assert json.loads(audit["incoming_row_json"])["expedited_key"] == new_key_b
        receipt = connection.execute(
            "SELECT terminal_state, expedited_key FROM harvest_pulled_rows "
            "WHERE source_row_id = ?",
            (original_id,),
        ).fetchone()
        assert receipt["terminal_state"] == "pulled"
        assert receipt["expedited_key"] == new_key_b

    # (c) new-key new-id: restored source also gains a never-seen id+key.
    with GridCacheWriter(source) as writer:
        batch_id = int(
            writer.connection.execute("SELECT batch_id FROM batches").fetchone()[0]
        )
        writer.materialize_key(
            _inputs(1600.0),
            batch_id=batch_id,
            shuffle_rank=1,
            shard=0,
            intended_fO2_log=-9.0,
        )
        pending = [
            row
            for row in writer.pending_rows(batch_id=batch_id)
            if int(row["grid_key_id"]) != original_id
        ]
        assert len(pending) == 1
        writer.write_result(pending[0]["grid_key_id"], _output())
        new_id_c = int(pending[0]["grid_key_id"])
        new_key_c = str(pending[0]["expedited_key"])
        assert new_id_c != original_id
        assert new_key_c not in {original_key, new_key_b}
        still = writer.connection.execute(
            "SELECT value FROM metadata WHERE key='database_id'"
        ).fetchone()[0]
        assert still == generation
        writer.commit()

    case_c = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert case_c["attempted"] == 1
    assert case_c["inserted"] == 1
    assert case_c["pulled"] == 1
    assert case_c["canonical_conflicts_recorded"] == 0
    with sqlite3.connect(accumulator) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM alphamelts_outputs_versioned").fetchone()[0]
            == 3
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM alphamelts_outputs_versioned WHERE expedited_key = ?",
                (new_key_c,),
            ).fetchone()[0]
            == 1
        )
        # No wedge: a further pass is idle.
    idle = harvest_snapshot(source, accumulator, source_host="studio-1")
    assert idle["attempted"] == 0
    assert idle["inserted"] == 0
    assert idle["pulled"] == 0


def test_harvest_conflict_limit_does_not_starve_later_rows(tmp_path):
    """Settled conflicts must advance --limit so later source rows are harvested."""
    first = tmp_path / "first.db"
    multi = tmp_path / "multi.db"
    accumulator = tmp_path / "accumulator.db"

    # Canonical key K lands first (wins).
    _write_harvest_source(first, shard=0, temperature_C=1200.0, output=_output())
    harvest_snapshot(first, accumulator, source_host="studio-1")

    # Second source: low-id conflict on same key K, plus a later distinct ok row.
    with GridCacheWriter(multi) as writer:
        writer.seed_id_block(1)
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0),
            batch_id=batch_id,
            shuffle_rank=0,
            shard=1,
            intended_fO2_log=-9.0,
        )
        writer.materialize_key(
            _inputs(1300.0),
            batch_id=batch_id,
            shuffle_rank=1,
            shard=1,
            intended_fO2_log=-9.0,
        )
        pending = sorted(
            writer.pending_rows(batch_id=batch_id),
            key=lambda row: int(row["grid_key_id"]),
        )
        assert len(pending) == 2
        writer.write_result(pending[0]["grid_key_id"], _output("refused"))
        writer.write_result(pending[1]["grid_key_id"], _output())
        writer.commit()
        low_id = int(pending[0]["grid_key_id"])
        high_id = int(pending[1]["grid_key_id"])
        assert low_id < high_id

    # Three limited harvests: conflict must not permanently occupy the window.
    summaries = [
        harvest_snapshot(multi, accumulator, source_host="studio-1", limit=1)
        for _ in range(3)
    ]

    assert summaries[0]["canonical_conflicts_recorded"] == 1
    assert summaries[0]["pulled"] == 0
    assert summaries[0]["attempted"] == 1

    assert summaries[1]["inserted"] == 1
    assert summaries[1]["pulled"] == 1
    assert summaries[1]["canonical_conflicts_recorded"] == 0

    # Third pass is idle — nothing left pending.
    assert summaries[2]["attempted"] == 0
    assert summaries[2]["pulled"] == 0
    assert summaries[2]["inserted"] == 0

    with sqlite3.connect(accumulator) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM alphamelts_outputs_versioned"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM harvest_conflicts"
        ).fetchone()[0] == 1
        states = {
            row[0]
            for row in connection.execute(
                "SELECT terminal_state FROM harvest_pulled_rows "
                "WHERE source_database=?",
                (str(multi.resolve()),),
            )
        }
        assert "conflict" in states
        assert "pulled" in states


def test_expedited_key_normalizes_negative_zero_recursively():
    positive = _inputs(0.0)
    negative = _inputs(-0.0)
    negative["composition_mol"] = dict(negative["composition_mol"], TiO2=-0.0)
    negative["composition_mol_by_account"] = {
        "process.cleaned_melt": negative["composition_mol"]
    }
    assert canonical_input_vector(negative) == canonical_input_vector(positive)
    assert expedited_key(negative) == expedited_key(positive)


def test_grid_amount_is_namespace_sensitive_only_for_extensive_outputs():
    base = _inputs(1200.0)
    scaled = dict(base)
    scaled["composition_mol"] = {
        component: 2.0 * value
        for component, value in base["composition_mol"].items()
    }
    scaled["composition_mol_by_account"] = {
        "process.cleaned_melt": scaled["composition_mol"]
    }

    assert expedited_key(base) != expedited_key(scaled)
    thermo_base = {**base, "mode": "thermoengine"}
    thermo_scaled = {**scaled, "mode": "thermoengine"}
    assert expedited_key(thermo_base) == expedited_key(thermo_scaled)
    assert cache_v2_key_hash(thermo_base) == cache_v2_key_hash(thermo_scaled)


def test_grid_vapor_provider_selection_splits_engine_keys():
    fallback = {**_inputs(1200.0), "mode": "thermoengine"}
    vaporock = {
        **fallback,
        "vapor_pressure_provider_selection": "vaporock",
    }

    assert expedited_key(fallback) != expedited_key(vaporock)
    assert cache_v2_key_hash(fallback) != cache_v2_key_hash(vaporock)


def test_prepared_grid_database_is_bound_to_engine_namespace(tmp_path):
    database = tmp_path / "prepared.db"
    with GridCacheWriter(database, backend_name="subprocess") as writer:
        batch_id = writer.ensure_batch(
            label="prepared", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            _inputs(1200.0), batch_id=batch_id, shuffle_rank=0, shard=0
        )

    with pytest.raises(ValueError, match="namespace mismatch"):
        GridCacheWriter(
            database, backend_name="thermoengine", existing_only=True
        )


def test_grid_operational_timeouts_are_key_neutral():
    base = _inputs(1200.0)
    changed = {
        **base,
        "timeout_s": 999.0,
        "thermoengine_health_timeout_s": 321.0,
    }
    assert canonical_input_vector(base) == canonical_input_vector(changed)
    assert cache_v2_key_hash(base) == cache_v2_key_hash(changed)


def test_grid_commanded_and_transport_pO2_are_independent_determinants():
    base = _inputs(1200.0)
    commanded = {**base, "commanded_pO2_bar": 2.0e-9}
    transport = {**base, "vapor_transport_pO2_bar": 3.0e-9}

    assert expedited_key(commanded) != expedited_key(base)
    assert expedited_key(transport) != expedited_key(base)
    assert cache_v2_key_hash(commanded) != cache_v2_key_hash(base)
    assert cache_v2_key_hash(transport) != cache_v2_key_hash(base)


def test_numeric_expedited_key_prefix_is_a_valid_retry_selector(tmp_path):
    database = tmp_path / "grind.db"
    selected_inputs = None
    selected_key = None
    for offset in range(1000):
        candidate = _inputs(1000.0 + offset)
        key = expedited_key(candidate)
        if key[:3].isdigit():
            selected_inputs = candidate
            selected_key = key
            break
    assert selected_inputs is not None and selected_key is not None

    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.materialize_key(
            selected_inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
        )
        expected = writer.connection.execute(
            "SELECT id FROM grid_keys WHERE expedited_key = ?", (selected_key,)
        ).fetchone()[0]

        assert writer.select_grid_key_ids(selectors=[selected_key[:3]]) == [expected]


def test_numeric_retry_selector_requires_explicit_disambiguation_on_collision(tmp_path):
    database = tmp_path / "grind.db"
    selected_inputs = None
    selected_key = None
    for offset in range(10_000):
        candidate = _inputs(2000.0 + offset)
        key = expedited_key(candidate)
        if key[:3].isdigit() and not key.startswith("0"):
            selected_inputs = candidate
            selected_key = key
            break
    assert selected_inputs is not None and selected_key is not None
    prefix = selected_key[:3]
    row_id = int(prefix)
    unrelated_inputs = _inputs(999.0)
    assert not expedited_key(unrelated_inputs).startswith(prefix)

    with GridCacheWriter(database) as writer:
        batch_id = writer.ensure_batch(
            label="fixed", kind="fixed", seed=178, params={"test": True}
        )
        writer.connection.execute(
            "DELETE FROM sqlite_sequence WHERE name='grid_keys'"
        )
        writer.connection.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('grid_keys', ?)",
            (row_id - 1,),
        )
        writer.materialize_key(
            unrelated_inputs,
            batch_id=batch_id,
            shuffle_rank=0,
            shard=0,
        )
        writer.materialize_key(
            selected_inputs,
            batch_id=batch_id,
            shuffle_rank=1,
            shard=0,
        )

        assert writer.select_grid_key_ids(selectors=[prefix]) == [row_id]
        assert writer.select_grid_key_ids(selectors=[f"id:{prefix}"]) == [row_id]
        assert writer.select_grid_key_ids(selectors=[f"key:{prefix}"]) == [
            row_id + 1
        ]


def test_selected_retry_rejects_unrelated_sqlite_without_mutating_it(tmp_path):
    database = tmp_path / "unrelated.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sentinel(value TEXT)")
        connection.execute("INSERT INTO sentinel VALUES ('unchanged')")
    before = database.read_bytes()
    args = SimpleNamespace(
        db=database,
        engine_epoch=1,
        keys="1",
        retry_failed=None,
        retry_source_epoch=1,
        retry_limit=None,
    )

    with pytest.raises(ValueError, match="not a grid cache"):
        grid_pregrind.run_selected_retry(args)

    assert database.read_bytes() == before
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall() == [("sentinel",)]


def test_actual_pressure_and_explicit_iron_couple_are_expedited_key_axes():
    base = _inputs(1200.0)
    pressure = dict(base, pressure_bar=0.015)
    ferric = dict(base)
    ferric_composition = dict(base["composition_mol"])
    ferric_composition.update({"Fe2O3": 1.0, "FeO": 3.0})
    ferric["composition_mol"] = ferric_composition
    ferric["composition_mol_by_account"] = {
        "process.cleaned_melt": ferric_composition
    }

    assert expedited_key(base) != expedited_key(pressure)
    assert expedited_key(base) != expedited_key(ferric)


def test_job_runtime_settings_run_mode_sourcing(monkeypatch):
    """Pre-run-mode-era keys need the explicit drain assumption; identity is
    never backfilled, so the assumption is recorded as the source."""
    import scripts.grid_pregrind as gp

    class _Job:
        def __init__(self, inputs):
            self.inputs = inputs

    queued = _Job({"timeout_s": 20.0, "subprocess_run_mode": "isothermal"})
    legacy = _Job({"timeout_s": 20.0})

    monkeypatch.setattr(gp, "_ASSUMED_QUEUED_RUN_MODE", None)
    assert gp._job_runtime_settings(queued) == (20.0, "isothermal", "queued")
    import pytest as _pytest
    with _pytest.raises(ValueError, match="subprocess_run_mode"):
        gp._job_runtime_settings(legacy)

    monkeypatch.setattr(gp, "_ASSUMED_QUEUED_RUN_MODE", "isothermal")
    assert gp._job_runtime_settings(legacy) == (
        20.0,
        "isothermal",
        "drain_assumption",
    )
    # A queued mode always wins over the assumption.
    assert gp._job_runtime_settings(queued) == (20.0, "isothermal", "queued")


def test_observe_hook_binds_to_real_adapter_signature():
    """SC-68 guard: the grinder's observe_subprocess side-effect must accept
    every call shape the REAL adapter's _equilibrate_subprocess can make —
    fakes in this suite cannot catch signature drift, so bind explicitly."""
    import inspect
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    import scripts.grid_pregrind as gp

    adapter_sig = inspect.signature(AlphaMELTSBackend._equilibrate_subprocess)
    # Build a kwargs call using every adapter parameter (minus self).
    src = inspect.getsource(gp._run_point)
    hook_src = src[src.find("def observe_subprocess"):]
    hook_params = set(
        p.strip().split(":")[0].split("=")[0].strip().lstrip("*")
        for p in hook_src[hook_src.find("(") + 1 : hook_src.find(") ->")].split(",")
        if p.strip() and not p.strip().startswith("*")
    ) | {"total_input_kg", "diagnostics", "run_mode"}
    adapter_params = set(adapter_sig.parameters) - {"self"}
    if adapter_sig.parameters["redox_mode"].default is None:
        adapter_params.remove("redox_mode")
    missing = adapter_params - hook_params - {"comp_wt"} | (
        {"composition_wt_pct"} - hook_params if "comp_wt" in adapter_params else set()
    )
    assert not missing, (
        "adapter call shape is not accepted by the grinder hook: "
        f"{missing}"
    )


def test_grid_pregrind_cli_model_default_is_pinned():
    """Pin the offline grid CLI's --model default before it is sourced from simulator.config."""
    assert grid_pregrind.parser().parse_args([]).model == "MELTSv1.0.2"


def test_grid_pregrind_drain_only_restores_imported_class_identities():
    import simulator.fe_redox as fe_redox_module
    import simulator.melt_backend.vaporock as vaporock_module

    assert fe_redox_module.Kress91InvalidControls is _ORIGINAL_KRESS91_INVALID_CONTROLS
    assert vaporock_module.VapoRockBackend is _ORIGINAL_VAPOROCK_BACKEND


def test_cache_v2_vapor_map_requires_sources_only_for_positive_liquid():
    GridCacheWriter._validate_cache_v2_vapor_maps(
        {"liquid_fraction": 0.0}
    )
    with pytest.raises(
        ValueError,
        match="cache_v2 positive-liquid vapor map must be non-empty and sourced",
    ):
        GridCacheWriter._validate_cache_v2_vapor_maps(
            {"liquid_fraction": 1.0e-15}
        )
