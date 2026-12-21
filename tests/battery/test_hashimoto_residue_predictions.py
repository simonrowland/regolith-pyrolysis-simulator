from __future__ import annotations

import copy
import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest
import yaml

from simulator.battery.residue import (
    _HASHIMOTO_GEOMETRIES,
    _HASHIMOTO_PRIMARY_ALPHA_ARM,
    _HASHIMOTO_PRIMARY_GEOMETRY,
    _hashimoto_primary_policy,
    _predict_hashimoto_residue_cohort,
)


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "data/literature/extracts/kems-015-hashimoto-1983.yaml"
STORE = ROOT / "data/literature/extracts-v2/kems-015-hashimoto-1983.yaml"
PRIMARY_TABLE3_PREFIX = "::hashimoto_1983_table3_residue_composition_series::"
OXIDES = ("FeO", "MgO", "SiO2", "CaO", "Al2O3")

def _non_numeric_projection(value):
    """Keep identity bytes. Numeric leaves collapse so a float change is not the pin."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return "#"
    if isinstance(value, dict):
        return {
            str(key): _non_numeric_projection(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_non_numeric_projection(item) for item in value]
    if hasattr(value, "__dict__"):
        return _non_numeric_projection(vars(value))
    return type(value).__name__


def _hashimoto_non_numeric_digest(predictions) -> str:
    """Digest the full prediction tuple with numeric leaves removed.

    The pre-trajectory digest 39dbae46857781ccb897002b186aac7241fa99672b9a6583a7b327590073c17e
    hashed every byte, including floats and the trajectory added afterwards.
    This binds the identity bytes (channel key, sources, trajectory shape)
    without pinning a stale numeric fingerprint.
    """
    records = []
    for prediction in predictions:
        record = copy.deepcopy(vars(prediction))
        integration = record.get("provenance", {}).get("integration")
        if isinstance(integration, dict):
            integration.pop("process_cpu_seconds", None)
            integration.pop("process_cpu_seconds_by_geometry", None)
        records.append(_non_numeric_projection(record))
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _no_pO2_balance_floor() -> dict[str, float | int | None]:
    return {
        "steps_at_floor": 0,
        "first_step": None,
        "fraction_of_time_at_floor": 0.0,
        "time_at_floor_s": 0.0,
        "pO2_bar": None,
    }


def _hashimoto_prediction_tuple_digest(
    predictions, *, include_below_threshold_disclosure: bool = True
) -> str:
    records = []
    for prediction in predictions:
        record = copy.deepcopy(vars(prediction))
        # Project onto the pre-trajectory tuple pinned below. The trajectory
        # and schedule disclosures have separate assertions on the full rows.
        record.pop("trajectory")
        provenance = record["provenance"]
        provenance.pop("trajectory_point_count")
        provenance.pop("schedule_source")
        provenance["assumption_flags"].pop("schedule_held_at_printed_target_temperature")
        provenance["assumption_flags"].pop("unprinted_sample_throw_transient_omitted")
        if not include_below_threshold_disclosure:
            provenance.pop("below_threshold_flux_notices_by_geometry", None)
            provenance["notices"] = tuple(
                notice
                for notice in provenance.get("notices", ())
                if notice.get("origin")
                != "provider:builtin_hkl:below_threshold_flux_excluded"
            )
            integration = provenance["integration"]
            integration["refinement_notices"] = tuple(
                notice
                for notice in integration.get("refinement_notices", ())
                if notice.get("origin")
                != "provider:builtin_hkl:below_threshold_flux_excluded"
            )
        integration = record["provenance"]["integration"]
        integration.pop("process_cpu_seconds", None)
        integration.pop("process_cpu_seconds_by_geometry", None)
        records.append(record)
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


pytestmark = pytest.mark.usefixtures("_close_openimcc_worker_between_tests")


def _hanging_openimcc_engine(**_kwargs):
    import threading

    threading.Event().wait(30)


def _first_openimcc_engine(**_kwargs):
    return "first evaluator"


def _second_openimcc_engine(**_kwargs):
    return "second evaluator"


def _slow_starting_openimcc_worker(connection, evaluate):
    import time

    time.sleep(0.2)
    from simulator.battery.residue import _openimcc_evaluation_worker

    _openimcc_evaluation_worker(connection, evaluate)


def _fake_openimcc_bridge_result(**_kwargs):
    from simulator.melt_backend.openimcc_bridge import OpenImccBridgeResult
    from simulator.melt_backend.imcc_adapter_labels import ImccAdapterLabels

    return OpenImccBridgeResult(
        parent_oxide_activities={"SiO2": 0.75, "MgO": 0.25},
        parent_oxides=("SiO2", "MgO"),
        flags=("fixture-flag",),
        notices=("fixture-notice",),
        acid_sink_ratio=0.125,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        envelope_status="in_domain",
        extrapolated=False,
        labels=ImccAdapterLabels(
            identity={"model_id": "fixture-model"},
            coverage={"SiO2": "covered"},
            trust="internal-analytical",
            envelope_status="in_domain",
            flags=("fixture-flag",),
            notices=("fixture-notice",),
            acid_sink_ratio=0.125,
        ),
        coverage={"SiO2": "covered"},
        activity_coefficients={
            "Si": {
                "value": Decimal("1.25"),
                "coefficient_basis": "single_cation",
                "standard_state": {"convention": "raoultian_pure_endmember"},
            }
        },
        parent_oxide_x_star_ratios={"SiO2": 0.875},
    )


def test_openimcc_bridge_result_round_trips_through_isolated_worker():
    from simulator.battery.residue import _evaluate_openimcc_isolated

    direct = _fake_openimcc_bridge_result()
    isolated = _evaluate_openimcc_isolated(
        _fake_openimcc_bridge_result, timeout_s=10.0
    )

    assert isolated == direct
    assert set(isolated.to_transport()) == {
        "parent_oxide_activities",
        "parent_oxides",
        "flags",
        "notices",
        "acid_sink_ratio",
        "pack_model_id",
        "pack_version",
        "pack_digest",
        "openimcc_version",
        "envelope_status",
        "extrapolated",
        "labels",
        "coverage",
        "activity_coefficients",
        "parent_oxide_x_star_ratios",
    }
    assert isinstance(isolated.parent_oxide_activities, MappingProxyType)
    assert isinstance(isolated.coverage, MappingProxyType)
    assert isinstance(isolated.activity_coefficients, MappingProxyType)
    assert isinstance(isolated.parent_oxide_x_star_ratios, MappingProxyType)


def test_real_openimcc_bridge_result_round_trips_when_available():
    pytest.importorskip("openimcc")
    from simulator.battery.residue import _evaluate_openimcc_isolated
    from simulator.melt_backend import openimcc_bridge

    kwargs = {
        "composition_mol": {"SiO2": 1.0, "MgO": 1.0},
        "temperature_K": 1800.0,
        "allow_extrapolation": True,
        "allow_out_of_envelope": True,
    }
    direct = openimcc_bridge.evaluate(**kwargs)
    isolated = _evaluate_openimcc_isolated(
        openimcc_bridge.evaluate, timeout_s=30.0, **kwargs
    )

    assert isolated == direct


def test_isolated_openimcc_worker_still_times_out():
    from simulator.battery.residue import _evaluate_openimcc_isolated

    with pytest.raises(TimeoutError, match="timed out"):
        _evaluate_openimcc_isolated(_hanging_openimcc_engine, timeout_s=0.05)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_isolated_openimcc_worker_startup_is_outside_call_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    monkeypatch.setattr(
        residue, "_openimcc_evaluation_worker", _slow_starting_openimcc_worker
    )
    first = residue._evaluate_openimcc_isolated(
        _first_openimcc_engine, timeout_s=0.05
    )
    process = residue._OPENIMCC_EVALUATION_WORKER[0]
    second = residue._evaluate_openimcc_isolated(
        _first_openimcc_engine, timeout_s=0.05
    )

    assert first == second == "first evaluator"
    assert residue._OPENIMCC_EVALUATION_WORKER[0] is process


def test_isolated_openimcc_worker_restarts_for_a_different_evaluator() -> None:
    from simulator.battery.residue import _evaluate_openimcc_isolated

    assert _evaluate_openimcc_isolated(
        _first_openimcc_engine, timeout_s=5.0
    ) == "first evaluator"
    assert _evaluate_openimcc_isolated(
        _second_openimcc_engine, timeout_s=5.0
    ) == "second evaluator"


def test_isolated_openimcc_worker_start_failure_is_typed_and_recoverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import multiprocessing

    import simulator.battery.residue as residue

    spawn_context = multiprocessing.get_context("spawn")
    connections = []
    started_pids = []
    stopped_before_close = []

    class ContextProxy:
        def Pipe(self, **kwargs):
            pair = spawn_context.Pipe(**kwargs)
            connections.extend(pair)
            return pair

        def Process(self, **kwargs):
            process = spawn_context.Process(**kwargs)
            if not stopped_before_close:
                class ProcessProxy:
                    def __init__(self, delegate):
                        self._delegate = delegate

                    def __getattr__(self, name):
                        return getattr(self._delegate, name)

                    def start(self):
                        self._delegate.start()
                        started_pids.append(self._delegate.pid)
                        raise OSError(24, "forced descriptor exhaustion")

                    def close(self):
                        stopped_before_close.append(
                            not self._delegate.is_alive()
                        )
                        self._delegate.close()

                return ProcessProxy(process)
            return process

    monkeypatch.setattr(
        residue.multiprocessing, "get_context", lambda _method: ContextProxy()
    )

    with pytest.raises(residue.ResidueEngineTransportError) as exc_info:
        residue._evaluate_openimcc_isolated(_first_openimcc_engine, timeout_s=5.0)

    assert exc_info.value.reason == "engine_transport_error:openimcc"
    assert len(connections) == 2
    assert all(connection.closed for connection in connections)
    assert len(started_pids) == 1
    assert started_pids[0] is not None
    assert stopped_before_close == [True]
    assert residue._OPENIMCC_EVALUATION_WORKER is None

    assert residue._evaluate_openimcc_isolated(
        _first_openimcc_engine, timeout_s=5.0
    ) == "first evaluator"


def _source_data():
    source = yaml.safe_load(SOURCE.read_text())
    store = yaml.safe_load(STORE.read_text())
    measured_rows = [
        observation
        for observation in store["observations"]
        if PRIMARY_TABLE3_PREFIX in observation["observation_id"]
        and observation["value"].get("kind") == "point"
    ]
    experiment_ids = sorted(
        {
            observation["experiment_id"].split("::experiment::")[-1]
            for observation in measured_rows
        }
    )
    experiments_by_id = {
        experiment["experiment_id"]: experiment
        for experiment in source["experiments"]
    }
    experiments = [experiments_by_id[experiment_id] for experiment_id in experiment_ids]
    geometry_record = next(
        item
        for item in source["metadata"]
        if item["observation_id"] == "hashimoto_1983_fe_fcmas_free_evap_geometry_quoted"
    )
    return (
        experiments,
        measured_rows,
        geometry_record["values"]["starting_preform_mm"],
    )


# PROVISIONAL CPU budget from the historical pre-fixture gate14 cohort cost:
# 665 CPU s on Mac-Studio-256-3 (s3, loaded). The checked-in gate14 JUnit is
# fixture-era (291.403 call CPU s / 354.982 wall s) and excludes that setup
# cost, so it is not comparable. Fresh samples: 0; spread unavailable. Three
# whole-file cpu_budget(1) probes returned no receipt within 75 min. The cap
# is ceil(665 * 1.5) = 998 CPU s. CPU sizes the budget; wall/CPU remains a
# tripwire once an uncensored full-cohort run is available.
@pytest.mark.nightly
@pytest.mark.cpu_budget(998)
@pytest.mark.xdist_group("hashimoto_real_cohort")
def test_hashimoto_openimcc_primary_numeric_output_is_pinned() -> None:
    pytest.importorskip("openimcc")
    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    cohort = _predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
        engine="openimcc",
    )
    predictions = copy.deepcopy(cohort)
    primary = next(
        row for row in predictions if row.alpha_arm == _HASHIMOTO_PRIMARY_ALPHA_ARM
    )

    assert primary.experiment_id == "hashimoto-1983-run-17c3-2"
    assert primary.primary_geometry_policy_id == "sphere_shrinking"
    assert primary.trajectory
    assert primary.trajectory[-1].elapsed_s == pytest.approx(
        primary.provenance["duration_s"]
    )
    assert primary.trajectory[-1].temperature_K == pytest.approx(
        primary.provenance["temperature_K"]
    )
    for previous, current in zip(
        primary.trajectory, primary.trajectory[1:], strict=False
    ):
        for species, amount in previous.evaporated_mol.items():
            assert current.evaporated_mol[species] >= amount
    assert {
        oxide: value.hex()
        for oxide, value in primary.primary_oxide_wt_pct.items()
    } == {
        "SiO2": "0x1.5f0cdac992197p+5",
        "Al2O3": "0x1.1b3cb0566fbffp+2",
        "FeO": "0x1.10ec3b5604051p+4",
        "MgO": "0x1.f179bb173dc7fp+4",
        "CaO": "0x1.c5893f4ff0809p+1",
    }
    printed_values = {
        row["identity"]["species"]["formula"]: float(row["value"]["point"])
        for row in _measured_rows
        if row["experiment_id"].endswith(
            "::experiment::" + primary.experiment_id
        )
    }
    residuals = {
        oxide: primary.primary_oxide_wt_pct[oxide] - printed_values[oxide]
        for oxide in OXIDES
    }
    # Premise: compare the predicted composition with the independent Table 3 point.
    # Algebra: residual = predicted wt% - printed wt%. Units: wt%-points.
    # Limiting case: an exact printed-value reproduction has residual zero.
    # No oxide-composition sigma is printed there (n.a. is analysis count).
    assert residuals == pytest.approx(
        {
            "SiO2": 4.791276678820704,
            "Al2O3": 0.8555791515452065,
            "FeO": -10.86232622528187,
            "MgO": 4.772219439302877,
            "CaO": 0.4532509556130793,
        },
        abs=1e-12,
    )
    from dataclasses import replace

    for row in predictions:
        assert row.provenance["source_id"] == "kems-015-hashimoto-1983"
        assert row.trajectory
        channels = row.provenance["alpha_by_channel"]
        assert channels
        for item in channels:
            assert isinstance(item["channel"], str) and item["channel"]
            assert isinstance(item["alpha_source"], str) and item["alpha_source"]
    identity_digest = _hashimoto_non_numeric_digest(predictions)
    assert len(identity_digest) == 64
    renamed = copy.deepcopy(predictions)
    for row in renamed:
        moved = []
        for item in row.provenance["alpha_by_channel"]:
            record = dict(item)
            record["species"] = record.pop("channel")
            moved.append(record)
        row.provenance["alpha_by_channel"] = tuple(moved)
    assert _hashimoto_non_numeric_digest(renamed) != identity_digest
    stripped = tuple(replace(row, trajectory=()) for row in predictions)
    assert _hashimoto_non_numeric_digest(stripped) != identity_digest
    from simulator.battery.enums import NoticeKind

    lower_bound_notices = [
        notice
        for row in predictions
        if row.experiment_id == primary.experiment_id
        for notices in row.provenance.get(
            "below_threshold_flux_notices_by_geometry", {}
        ).values()
        for notice in notices
    ]
    assert lower_bound_notices
    for notice in lower_bound_notices:
        assert notice["kind"] == NoticeKind.INPUT_OMITTED.value
        assert notice["origin"] == (
            "provider:builtin_hkl:below_threshold_flux_excluded"
        )
        reason = notice["reason"]
        assert reason.startswith("below_threshold_flux_excluded; provider rates")
        assert "reported total mass loss is a LOWER BOUND" in reason
        disclosure = json.loads(
            reason.split("by species=", 1)[1].split(
                "; reported total mass loss is a LOWER BOUND", 1
            )[0]
        )
        assert disclosure
        assert all(
            item["integrated_parent_mass_bound_kg"] > 0.0
            and item["records"]
            and all(record["rate_kg_hr"] > 0.0 for record in item["records"])
            for item in disclosure.values()
        )

    # b1389-round8 item 6 and the exclude-and-disclose steer add only the
    # below_threshold_flux_excluded provenance notice to this hashed tuple.
    # The numeric oxide pins remain unchanged and passed above: FeO
    # 0x1.10ec3b5604051p+4, MgO 0x1.f179bb173dc7fp+4,
    # CaO 0x1.c5893f4ff0809p+1, SiO2 0x1.5f0cdac992197p+5,
    # Al2O3 0x1.1b3cb0566fbffp+2.
    assert _hashimoto_prediction_tuple_digest(predictions) == (
        "0c71e95530e0c41d54de1edce16c37ade4d1cf902f6aea65933b2687ae5ac948"
    )
    assert _hashimoto_prediction_tuple_digest(
        predictions, include_below_threshold_disclosure=False
    ) == "39dbae46857781ccb897002b186aac7241fa99672b9a6583a7b327590073c17e"


def test_hashimoto_residue_requires_24_distinct_physical_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    import simulator.battery.residue as residue

    def reject_engine_import(name, *args, **kwargs):
        if name == "openimcc" or name.startswith("openimcc."):
            raise AssertionError("invalid cohort reached the engine import")
        return original_import(name, *args, **kwargs)

    original_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", reject_engine_import)
    with pytest.raises(residue.ResidueInventoryRefusal) as exc_info:
        residue._predict_hashimoto_residue_cohort(
            ({"experiment_id": "hashimoto-single-run"},),
            {},
            preform_dimensions_mm={},
        )

    assert exc_info.value.reason == "hashimoto_cohort_invalid"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_hashimoto_cohort_has_complete_vectors_bands_and_value_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(
        openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core"
    )
    from openimcc import load_gas_datapack

    # Keep the 24-vector provenance/arm mapping test fast; real refined physics
    # for one vector is covered by the activity-refresh test below.
    def integrate_at_steps(
        inventory,
        _channels,
        _pressure_model,
        *,
        temperature_K,
        duration_s,
        steps,
        geometry_policy_id,
        initial_area_m2,
    ):
        values = residue._hashimoto_project_oxide_wt_pct(inventory)
        shift = 0.8 / steps
        values["FeO"] += shift
        values["MgO"] -= shift
        return (
            values,
            (0.1,),
            (),
            None,
            {"Fe": 0.0, "O": 0.0},
            _no_pO2_balance_floor(),
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate_at_steps)
    experiments, measured_rows, preform_dimensions_mm = _source_data()
    assert len(experiments) == 24
    assert len(measured_rows) == 120
    assert all(
        sum(row["experiment_id"].endswith(experiment["experiment_id"]) for row in measured_rows)
        == 5
        for experiment in experiments
    )
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    predictions = _predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
    )

    assert len(predictions) == 48
    primary = [row for row in predictions if row.alpha_arm == _HASHIMOTO_PRIMARY_ALPHA_ARM]
    runtime = [row for row in predictions if row.alpha_arm == "alpha_runtime_catalog"]
    assert len(primary) == len(runtime) == 24
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _OpenImccBatteryBackend,
    )

    residue_identity = primary[0].provenance["engine_binding_identity"]
    expected_pack = openimcc_bridge._load_pack("published-core")
    expected_package_identity = openimcc_bridge.engine_binding_identity(
        expected_pack, load_gas_datapack()
    )
    assert residue_identity["melt_binding_digest"] == (
        expected_package_identity["melt_binding_digest"]
    )
    assert set(residue_identity) == {
        "engine_binding_digest",
        "melt_binding_digest",
        "condensate_table_digest",
        "gas_table_digest",
    }
    assert all(
        row.provenance["engine_binding_identity"] == residue_identity
        for row in predictions
    )
    assert not {
        "gas_table_sha256",
        "condensate_table_sha256",
    } & set(primary[0].provenance["pack_digest"])
    binary_backend = _OpenImccBatteryBackend("openimcc")
    assert binary_backend._identity["engine_binding_identity"] == residue_identity
    assert sum(len(row.primary_oxide_wt_pct) for row in primary) == 120
    assert all(tuple(row.geometry_oxide_wt_pct) == _HASHIMOTO_GEOMETRIES for row in predictions)

    required_provenance = {
        "experiment_id",
        "source_id",
        "run_locator",
        "temperature_K",
        "duration_s",
        "sample_mass_kg",
        "starting_composition_wt_pct",
        "starting_preform_mm",
        "sample_surface_area_status",
        "primary_geometry_policy_id",
        "geometry_primary_argument",
        "geometry_policies",
        "geometry_policy_id",
        "area_m2_initial",
        "area_evolution",
        "density_kg_m3",
        "density_source",
        "alpha_arm",
        "alpha_source",
        "author_alpha_assumption",
        "alpha_by_channel",
        "runtime_catalog_omissions",
        "oxygen_model",
        "oxygen_boundary",
        "total_pressure_Pa",
        "surface_pO2_bar_range_by_geometry",
        "surface_pO2_balance_floor",
        "surface_pO2_balance_floor_by_geometry",
        "engine_floor_inversion_diagnostics",
        "liquid_rows_used",
        "d060_pending",
        "datapack_version",
        "pack_digest",
        "integration",
        "component_exhausted_by_geometry",
        "atom_closure_mol_by_geometry",
        "geometry_refusal_by_geometry",
        "run_refusal",
        "prediction_status",
        "assumption_flags",
    }
    for prediction in predictions:
        assert set(prediction.primary_oxide_wt_pct) == set(OXIDES)
        assert set(prediction.sensitivity_band_wt_pct) == set(OXIDES)
        assert prediction.primary_geometry_policy_id == _HASHIMOTO_PRIMARY_GEOMETRY
        assert prediction.primary_oxide_wt_pct == prediction.geometry_oxide_wt_pct[
            _HASHIMOTO_PRIMARY_GEOMETRY
        ]
        provenance = prediction.provenance
        assert required_provenance <= set(provenance)
        assert provenance["source_id"] == "kems-015-hashimoto-1983"
        assert provenance["sample_mass_kg"] == pytest.approx(1.0e-4)
        assert provenance["starting_preform_mm"] == preform_dimensions_mm
        assert provenance["sample_surface_area_status"] == "not_tabulated"
        assert provenance["primary_geometry_policy_id"] == _HASHIMOTO_PRIMARY_GEOMETRY
        assert "without using residue observations" in provenance["geometry_primary_argument"]
        assert provenance["density_kg_m3"] == 2700.0
        assert provenance["density_source"]
        assert provenance["d060_pending"] is True
        assert "code_revision" not in provenance
        integration = provenance["integration"]
        assert integration["refinement_status"] == "converged"
        assert set(integration["refinement_status_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert set(integration["steps_tried_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert set(integration["max_difference_wt_pct_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert "process_cpu_seconds_by_geometry" not in integration
        assert "process_cpu_seconds" not in integration
        assert all(
            steps and steps[-1] == integration["accepted_steps_by_geometry"][geometry]
            and steps[-1] <= 256
            for geometry, steps in integration["steps_tried_by_geometry"].items()
        )
        assert all(
            len(steps) >= 2
            and len(integration["max_difference_wt_pct_by_geometry"][geometry])
            == len(steps) - 1
            for geometry, steps in integration["steps_tried_by_geometry"].items()
        )
        assert provenance["notices"] == integration["refinement_notices"]
        assert "sqrt(binary64 epsilon)" in provenance["integration"][
            "component_exhaustion_rule"
        ]
        assert "16 ULPs" in provenance["integration"]["component_exhaustion_rule"]
        assert provenance["integration"]["component_exhaustion_floor_mol"] > 0.0
        assert "two half steps" in provenance["integration"][
            "engine_nonconvergence_retry"
        ]
        assert set(provenance["component_exhausted_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert set(provenance["atom_closure_mol_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert set(provenance["geometry_refusal_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        expected_run_refusal = provenance["geometry_refusal_by_geometry"][
            _HASHIMOTO_PRIMARY_GEOMETRY
        ] or next(
            (
                refusal
                for refusal in provenance["geometry_refusal_by_geometry"].values()
                if refusal
            ),
            None,
        )
        assert provenance["run_refusal"] == expected_run_refusal
        any_refusal = any(provenance["geometry_refusal_by_geometry"].values())
        assert provenance["prediction_status"] == (
            "partial_diagnostic" if any_refusal else "complete"
        )
        for geometry in _HASHIMOTO_GEOMETRIES:
            assert max(
                abs(value)
                for value in provenance["atom_closure_mol_by_geometry"][geometry].values()
            ) < 1.0e-12
        assert provenance["oxygen_model"].startswith("R1a engine-consistent")
        assert provenance["oxygen_boundary"] == "unbuffered vacuum; fO2 control none"
        assert set(provenance["surface_pO2_balance_floor_by_geometry"]) == set(
            _HASHIMOTO_GEOMETRIES
        )
        assert provenance["surface_pO2_balance_floor"] == {
            "steps_at_floor": 0,
            "first_step": None,
            "fraction_of_time_at_floor": 0.0,
            "time_at_floor_s": 0.0,
            "pO2_bar": None,
        }
        assert set(provenance["geometry_policies"]) == set(_HASHIMOTO_GEOMETRIES)
        flags = provenance["assumption_flags"]
        assert flags["area_assumed_sphere_constant"] is True
        assert flags["area_assumed_sphere_shrinking"] is True
        assert flags["area_assumed_disk_4mm_constant"] is True
        assert flags["density_fallback_2700_kg_m3"] is True
        assert flags["oxygen_unbuffered_vacuum"] is True
        assert flags["feo_melt_redox_stack2_pending"] is True
        assert flags["d060_pending"] is True
        for oxide in OXIDES:
            geometry_values = [
                prediction.geometry_oxide_wt_pct[geometry][oxide]
                for geometry in _HASHIMOTO_GEOMETRIES
            ]
            assert prediction.sensitivity_band_wt_pct[oxide] == pytest.approx(
                (min(geometry_values), max(geometry_values))
            )
        liquid_rows = provenance["liquid_rows_used"]
        assert {row["channel"] for row in liquid_rows} >= {"Fe", "Mg", "SiO", "Ca", "Al", "O", "O2"}
        assert all("openimcc_gas_row" in row and "gas_source" in row for row in liquid_rows)
        assert all("liquid_row" in row for row in liquid_rows)

    common_by_run = {row.experiment_id: row for row in primary}
    runtime_by_run = {row.experiment_id: row for row in runtime}
    assert set(common_by_run) == set(runtime_by_run)
    assert all(
        common_by_run[run_id].provenance["assumption_flags"][
            "alpha_assumed_unity_ratio_not_measured_alpha"
        ]
        for run_id in common_by_run
    )
    common_fe_alpha = next(
        record
        for record in common_by_run[next(iter(common_by_run))].provenance[
            "alpha_by_channel"
        ]
        if record["channel"] == "Fe"
    )
    assert common_fe_alpha["alpha_value"] == 1.0
    assert common_fe_alpha["alpha_assumed"] is True
    assert "declared alpha=1 sensitivity" in common_fe_alpha["alpha_source"]
    assert all(
        not runtime_by_run[run_id].provenance["assumption_flags"][
            "alpha_assumed_unity_ratio_not_measured_alpha"
        ]
        and runtime_by_run[run_id].provenance["assumption_flags"][
            "alpha_assumed_runtime_catalog_system_mismatch"
        ]
        for run_id in common_by_run
    )
    fe_runtime_alpha = next(
        record["alpha_value"]
        for record in runtime_by_run[next(iter(runtime_by_run))].provenance["alpha_by_channel"]
        if record["channel"] == "Fe"
    )
    assert math.isclose(fe_runtime_alpha, 0.02, rel_tol=1.0e-12)


def test_hashimoto_serializes_omission_from_a_nonprimary_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue

    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    experiment = experiments[0]
    experiment_id = str(experiment["experiment_id"])
    nonprimary_geometry = next(
        geometry for geometry in _HASHIMOTO_GEOMETRIES
        if geometry != _HASHIMOTO_PRIMARY_GEOMETRY
    )

    def integrate_with_sensitivity_omission(
        inventory, _channels, pressure_model, *, geometry_policy_id, **_kwargs
    ):
        if geometry_policy_id == nonprimary_geometry:
            from simulator.battery.enums import NoticeKind, Quantity
            from simulator.battery.records import Notice

            trajectory = pressure_model._residue_omission_trajectory
            trajectory.omitted_channels.add("Mg")
            trajectory.omitted_channels_by_parent["MgO"].add("Mg")
            trajectory.first_by_channel["Mg"] = {"step": 2}
            trajectory.engine_notice_texts.add("nonprimary geometry omitted Mg")
            trajectory.below_threshold_flux_omission_notices.append(
                Notice(
                    kind=NoticeKind.INPUT_OMITTED,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason=(
                        "below_threshold_flux_excluded; species=Mg; rate_kg_hr=8.5e-14; "
                        "integrated_parent_mass_bound_kg=1e-16; "
                        "total mass loss is a LOWER BOUND"
                    ),
                    origin="provider:builtin_hkl:below_threshold_flux_excluded",
                )
            )
        return (
            residue._hashimoto_project_oxide_wt_pct(inventory),
            (),
            (),
            None,
            {},
            _no_pO2_balance_floor(),
        )

    monkeypatch.setattr(
        residue, "_hashimoto_integrate_geometry", integrate_with_sensitivity_omission
    )
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    predictions = residue._predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
        engine="internal-analytical",
        selected_experiment_ids=frozenset({experiment_id}),
        _allow_partial_cohort_for_test=True,
    )
    primary = next(
        row for row in predictions
        if row.alpha_arm == _HASHIMOTO_PRIMARY_ALPHA_ARM
    )

    assert primary.provenance[
        "engine_omitted_channels_by_parent_by_geometry"
    ][nonprimary_geometry] == {"MgO": ("Mg",)}
    assert primary.provenance[
        "engine_omitted_channels_by_parent_by_geometry"
    ][_HASHIMOTO_PRIMARY_GEOMETRY] == {}
    assert primary.provenance[
        "engine_omitted_first_by_channel_by_geometry"
    ][nonprimary_geometry]["Mg"] == {"step": 2}
    assert "nonprimary geometry omitted Mg" in primary.provenance[
        "engine_notice_texts_by_geometry"
    ][nonprimary_geometry]
    assert "below_threshold_flux_notices_by_geometry" in primary.provenance
    assert primary.provenance["below_threshold_flux_notices_by_geometry"][
        nonprimary_geometry
    ][0]["reason"].startswith("below_threshold_flux_excluded; species=Mg")


def test_hashimoto_without_melt_pack_identity_has_no_sf04_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue

    def integrate_at_steps(inventory, _channels, _pressure_model, *, steps, **_kwargs):
        values = residue._hashimoto_project_oxide_wt_pct(inventory)
        shift = 0.8 / steps
        values["FeO"] += shift
        values["MgO"] -= shift
        return (
            values,
            (0.1,),
            (),
            None,
            {"Fe": 0.0, "O": 0.0},
            _no_pO2_balance_floor(),
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate_at_steps)
    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    predictions = _predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
        engine="internal-analytical",
    )

    provenance = predictions[0].provenance
    assert provenance["datapack_version"] is None
    assert provenance["openimcc_model_id"] is None


def test_hashimoto_internal_probe_diagnostic_does_not_survive_channel_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from simulator.diagnostic_helpers import binary_pot_battery
    import simulator.battery.residue as residue

    detail = {
        "reason": "melt_dissociation_pO2_floor_inverted_through_mass_action",
        "pO2_bar_used": 0.25,
        "certified_band": {"pO2_bar": [0.1, 1.0]},
    }
    diagnostic_calls = []

    def report_floor_diagnostic(**kwargs):
        diagnostic_calls.append(kwargs)
        return SimpleNamespace(
            vapor_pressures_Pa={},
            diagnostics={
                "vapor_pressure_diagnostic": {
                    "pO2_floor_inversion_notices_by_species": {"Mg": detail}
                }
            },
        )

    monkeypatch.setattr(
        binary_pot_battery, "_new_internal_analytical_core", lambda: object()
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "_internal_analytical_vapor_pressure_adapter",
        report_floor_diagnostic,
    )
    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())

    with pytest.raises(residue.ResidueInventoryRefusal) as exc_info:
        residue._predict_hashimoto_residue_cohort(
            experiments,
            catalog,
            preform_dimensions_mm=preform_dimensions_mm,
            engine="internal-analytical",
        )

    assert exc_info.value.reason == "hashimoto_internal_analytical_channels_missing"
    assert diagnostic_calls
    assert all(call["include_diagnostic_shadows"] is False for call in diagnostic_calls)
    refusal_detail = json.loads(exc_info.value.detail)
    assert refusal_detail["engine_floor_inversion_diagnostics"] == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_hashimoto_refinement_rechecks_activities_for_changed_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge
    from openimcc import load_gas_datapack
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view
    from simulator.evaporation import _load_evaporation_alpha_by_species

    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    legacy_catalog = vapor_pressure_legacy_view(catalog)
    catalog_rows = residue._residue_catalog_rows(legacy_catalog)
    alpha_specs = _load_evaporation_alpha_by_species(legacy_catalog)
    activity_compositions: list[tuple[tuple[str, float], ...]] = []
    original_evaluate = openimcc_bridge._evaluate_uncached

    def track_activities(*, composition_mol, **kwargs):
        activity_compositions.append(tuple(sorted(composition_mol.items())))
        return original_evaluate(composition_mol=composition_mol, **kwargs)

    monkeypatch.setattr(
        residue,
        "_evaluate_openimcc_isolated",
        lambda evaluate, *, timeout_s, **kwargs: evaluate(**kwargs),
    )
    monkeypatch.setattr(openimcc_bridge, "_evaluate_uncached", track_activities)
    gas_pack = load_gas_datapack()
    for experiment in experiments[:2]:
        setup = residue._hashimoto_run_setup(
            experiment,
            gas_pack=gas_pack,
            catalog_rows=catalog_rows,
            alpha_specs=alpha_specs,
            preform_dimensions_mm=preform_dimensions_mm,
            engine="openimcc",
            engine_metadata={},
            reference_printed_wt_pct=(
                experiments[0]["sample"]["printed_composition"]["state"]["value"]
            ),
        )
        residue._hashimoto_integrate_geometry(
            setup.initial_inventory_mol,
            setup.common_channels,
            setup.pressure_model_factory(
                residue._ResidueOmissionTrajectory()
            ),
            temperature_K=setup.temperature_K,
            duration_s=setup.duration_s,
            steps=setup.steps,
            geometry_policy_id=_HASHIMOTO_PRIMARY_GEOMETRY,
            initial_area_m2=setup.geometry_areas[_HASHIMOTO_PRIMARY_GEOMETRY],
        )
    assert len(set(activity_compositions)) > 1


def test_hashimoto_refinement_flags_the_finest_run_at_the_step_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import copy
    import simulator.battery.residue as residue

    def never_converges(
        inventory,
        _channels,
        _pressure_model,
        *,
        temperature_K,
        duration_s,
        steps,
        geometry_policy_id,
        initial_area_m2,
    ):
        values = residue._hashimoto_project_oxide_wt_pct(inventory)
        shift = steps / 1000.0
        values["FeO"] += shift
        values["MgO"] -= shift
        return (
            values,
            (0.1,),
            (),
            None,
            {"Fe": 0.0, "O": 0.0},
            _no_pO2_balance_floor(),
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", never_converges)
    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    capped_experiments = copy.deepcopy(experiments)
    for experiment in capped_experiments:
        experiment["thermal_schedule"]["total_duration_s"]["state"]["value"][
            "point"
        ] = "12000"
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())

    predictions = residue._predict_hashimoto_residue_cohort(
        capped_experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
    )

    assert len(predictions) == 48
    for prediction in predictions:
        integration = prediction.provenance["integration"]
        assert set(integration["refinement_status_by_geometry"].values()) == {
            "unconverged_at_cap"
        }
        assert set(integration["accepted_steps_by_geometry"].values()) == {256}
        assert all(
            steps[-1] == 256 and max(steps) <= 256
            for steps in integration["steps_tried_by_geometry"].values()
        )
        assert all(
            notice["reason"] == "residue_time_refinement_unconverged"
            for notice in prediction.provenance["notices"]
        )
        assert len(prediction.provenance["notices"]) == len(_HASHIMOTO_GEOMETRIES)
        assert {
            notice["geometry_policy_id"]
            for notice in prediction.provenance["notices"]
        } == set(_HASHIMOTO_GEOMETRIES)
        assert prediction.provenance["prediction_status"] == "complete"


def test_hashimoto_engine_refusal_flags_one_run_and_keeps_cohort_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue

    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    failures_remaining = 6

    def pressure_step(
        inventory,
        _channels,
        _pressure_model,
        *,
        temperature_K,
        duration_s,
        area_evolution_m2,
    ):
        nonlocal failures_remaining
        if failures_remaining:
            failures_remaining -= 1
            raise residue.ResidueEngineNonconvergence(
                "openimcc", "injected per-run engine nonconvergence"
            )
        return residue.ResidueInventoryResult(
            residue_mol=dict(inventory),
            evaporated_mol={},
            pO2_bar_by_step=(None,),
            pO2_balance_bracket_boundary_by_step=(None,),
            pO2_balance_floor_steps=0,
            pO2_balance_floor_first_step=None,
            pO2_balance_floor_time_fraction=0.0,
            pO2_balance_floor_time_s=0.0,
            pO2_balance_floor_pO2_bar=None,
            atom_closure_mol={},
        )

    monkeypatch.setattr(residue, "integrate_residue_inventory", pressure_step)
    predictions = residue._predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
    )

    assert len(predictions) == 48
    assert failures_remaining == 0
    partial = [
        prediction
        for prediction in predictions
        if prediction.provenance["prediction_status"] == "partial_diagnostic"
    ]
    assert len(partial) == 1
    refusal = partial[0].provenance["run_refusal"]
    assert refusal["reason"] == "engine_nonconvergence"
    assert refusal["geometry_policy_id"] == _HASHIMOTO_PRIMARY_GEOMETRY
    assert refusal["composition_mol"]
    assert refusal["step"] == 1
    assert refusal["time_reached_s"] == 0.0
    assert sum(
        len(prediction.primary_oxide_wt_pct)
        for prediction in predictions
        if prediction.alpha_arm == _HASHIMOTO_PRIMARY_ALPHA_ARM
    ) == 120
    assert all(
        prediction.provenance["prediction_status"] == "complete"
        for prediction in predictions
        if prediction is not partial[0]
    )


def test_hashimoto_primary_policy_cannot_choose_the_arm_closest_to_residues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_read_text = Path.read_text

    def block_measured_rows(path: Path, *args, **kwargs):
        if "extracts-v2/kems-015-hashimoto-1983.yaml" in str(path):
            raise AssertionError("primary policy attempted to read measured residues")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", block_measured_rows)
    # This adversarial ordering represents a closest-to-data mutation that would
    # prefer catalog/disk. R2's declared choice is fixed before observations load.
    closest_to_data = ("alpha_runtime_catalog", "disk_4mm_constant")
    assert closest_to_data != _hashimoto_primary_policy()
    assert _hashimoto_primary_policy() == (
        _HASHIMOTO_PRIMARY_ALPHA_ARM,
        _HASHIMOTO_PRIMARY_GEOMETRY,
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_hashimoto_openimcc_timeout_is_typed_and_cohort_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.melt_backend import openimcc_bridge

    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    monkeypatch.setitem(binary_pot_battery._ENGINE_OUTER_TIMEOUT_S, "openimcc", 0.02)

    monkeypatch.setattr(
        openimcc_bridge, "_evaluate_uncached", _hanging_openimcc_engine
    )

    def integrate_with_engine_call(
        inventory,
        _channels,
        pressure_model,
        *,
        temperature_K,
        duration_s,
        steps,
        geometry_policy_id,
        initial_area_m2,
    ):
        try:
            pressure_model(inventory, -9.0)
        except residue.ResidueEngineNonconvergence as exc:
            refusal = exc
        else:
            refusal = None
        return (
            residue._hashimoto_project_oxide_wt_pct(inventory),
            (),
            (),
            refusal,
            {},
            _no_pO2_balance_floor(),
        )

    monkeypatch.setattr(
        residue, "_hashimoto_integrate_geometry", integrate_with_engine_call
    )
    predictions = residue._predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
    )

    assert {row.alpha_arm for row in predictions} == {
        "alpha_common_unity_sensitivity",
        "alpha_runtime_catalog",
    }
    assert all(
        row.provenance["run_refusal"]["reason"]
        == "engine_timeout:openimcc:hashimoto_residue_cohort"
        for row in predictions
    )
    assert all(
        "Hashimoto residue cohort OpenIMCC timeout" in row.provenance["run_refusal"]["message"]
        for row in predictions
    )


@pytest.mark.engine_cache_off
def test_hashimoto_refinement_pass_keeps_its_own_opening_channel_flux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    from types import SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.melt_backend import openimcc_bridge

    experiments, _measured_rows, preform_dimensions_mm = _source_data()
    experiment = experiments[0]
    experiment_id = str(experiment["experiment_id"])
    original_channels = binary_pot_battery._openimcc_gas_channels_and_omission_notices
    selected_species: dict[str, str] = {}

    def mg_and_oxygen_channels(parent_oxides, datapack, gas_result=None):
        available, _notices = original_channels(
            parent_oxides, datapack, gas_result=gas_result
        )
        metal = next(row for row in available if row[1][0] == "MgO")
        oxygen = next(row for row in available if str(row[0]) == "O2")
        selected_species["Mg"] = str(metal[0])
        return [metal, oxygen], ()

    monkeypatch.setattr(
        binary_pot_battery,
        "_openimcc_gas_channels_and_omission_notices",
        mg_and_oxygen_channels,
    )
    oxides = experiment["sample"]["printed_composition"]["state"]["value"]
    state = SimpleNamespace(
        parent_oxide_activities={str(oxide): 0.2 for oxide in oxides},
        parent_oxides=tuple(str(oxide) for oxide in oxides),
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        notices=("fixture OpenIMCC omission notice",),
    )
    initial_engine_composition = None
    current_engine_composition = None

    def cached_state(composition, *_args, **_kwargs):
        nonlocal initial_engine_composition, current_engine_composition
        current_engine_composition = tuple(
            sorted((str(oxide), float(amount)) for oxide, amount in composition.items())
        )
        if initial_engine_composition is None:
            initial_engine_composition = current_engine_composition
        return state

    def evaluate_gas(*_args, **_kwargs):
        pressures = {selected_species["Mg"]: 1.0e-6, "O2": 1.0e-6}
        if current_engine_composition != initial_engine_composition:
            pressures.pop(selected_species["Mg"])
        return pressures

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", cached_state)
    monkeypatch.setattr(openimcc_bridge, "evaluate_gas", evaluate_gas)
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda terms, *_args, **_kwargs: {
            term.source.species: 1.0e-8
            for term in terms
            if term.source.parent_oxide is not None
        },
    )
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())

    predictions = residue._predict_hashimoto_residue_cohort(
        experiments,
        catalog,
        preform_dimensions_mm=preform_dimensions_mm,
        selected_experiment_ids=frozenset({experiment_id}),
        _allow_partial_cohort_for_test=True,
    )
    primary = next(
        prediction
        for prediction in predictions
        if prediction.alpha_arm == _HASHIMOTO_PRIMARY_ALPHA_ARM
    )
    primary_refinement = primary.provenance["integration"][
        "steps_tried_by_geometry"
    ][_HASHIMOTO_PRIMARY_GEOMETRY]

    assert len(primary_refinement) > 1
    assert primary.primary_inventory_mol["MgO"] < primary.initial_inventory_mol["MgO"]
    assert "Mg" in primary.provenance["engine_omitted_channels_by_parent"]["MgO"]
    assert primary.provenance["engine_omitted_first_by_channel_by_geometry"][
        _HASHIMOTO_PRIMARY_GEOMETRY
    ]["Mg"]["step"] > 1
