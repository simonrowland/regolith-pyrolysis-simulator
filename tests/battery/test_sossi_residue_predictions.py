from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator.battery.residue import (
    _RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH,
    _SOSSI_DENSITY_SOURCE,
    _SOSSI_TRACE_PARENTS,
    _SOSSI_GEOMETRIES,
    _formula_terms,
    _sossi_geometry_areas,
    _sossi_initial_inventory,
)


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "data/literature/extracts/kems-012-sossi-2019.yaml"


def _starting_trace_ppm(source: dict) -> dict[str, float]:
    return {
        element: source["species"][element]["observations"][0]["values"][
            "starting_measured_ppm"
        ]
        for element in _SOSSI_TRACE_PARENTS
    }


def test_sossi_start_inventory_contains_table1_host_and_starting_trace() -> None:
    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    starting_trace_ppm = _starting_trace_ppm(source)
    inventory, sample_mass_kg, inventory_mass_kg = _sossi_initial_inventory(
        experiment, starting_trace_ppm
    )

    assert sample_mass_kg == 25.0e-6
    assert {
        "SiO2",
        "Al2O3",
        "MgO",
        "FeO",
        "CaO",
        "MnO",
        "TiO2",
        "Gd2O3",
        "La2O3",
        "Sc2O3",
        "V2O3",
        "Yb2O3",
        "ZrO2",
    } <= set(inventory)
    assert inventory["MnO"] > 0.0
    assert inventory["TiO2"] > 0.0
    assert inventory_mass_kg > 0.0
    major_mass_kg = math.fsum(
        inventory[oxide] * _formula_terms(oxide)[1]
        for oxide in experiment["sample"]["printed_composition"]["state"]["value"]
    )
    assert major_mass_kg / sample_mass_kg == pytest.approx(0.9975)
    assert experiment["sample"]["printed_composition"]["locator"]["table"] == "1"
    assert experiment["sample"]["printed_composition"]["state"]["value"] == {
        "SiO2": 40.6,
        "Al2O3": 10.67,
        "MgO": 15.4,
        "FeO": 16.26,
        "CaO": 16.82,
    }


def test_sossi_trace_oxide_choice_preserves_element_ppm_mass(monkeypatch) -> None:
    import simulator.battery.residue as residue

    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    starting_trace = _starting_trace_ppm(source)
    v2o3_inventory, _, v2o3_bulk_kg = residue._sossi_initial_inventory(
        experiment, starting_trace
    )
    monkeypatch.setitem(_SOSSI_TRACE_PARENTS, "V", "V2O5")
    v2o5_inventory, _, v2o5_bulk_kg = residue._sossi_initial_inventory(
        experiment, starting_trace
    )

    # Table 1 reports V=1024.6 ppm by elemental mass on a 25 mg charge basis.
    # V2O3 -> V2O5 adds one O atom per V atom, so Δm/m_charge is
    # w_V * M_O/M_V = 1024.6e-6 * 16.00/50.94. The cation inventory and
    # source-basis elemental ppm remain fixed; the added oxide oxygen changes
    # only the reconstructed bulk mass and the residue-concentration denominator.
    v_atoms_v2o3 = 2.0 * v2o3_inventory["V2O3"]
    v_atoms_v2o5 = 2.0 * v2o5_inventory["V2O5"]
    assert v_atoms_v2o3 == pytest.approx(v_atoms_v2o5, rel=1.0e-14)
    assert v_atoms_v2o3 * residue._formula_terms("V")[1] / 25.0e-6 * 1.0e6 == pytest.approx(
        starting_trace["V"], rel=1.0e-14
    )
    assert v_atoms_v2o5 * residue._formula_terms("V")[1] / 25.0e-6 * 1.0e6 == pytest.approx(
        starting_trace["V"], rel=1.0e-14
    )
    expected_relative_oxygen_mass = starting_trace["V"] * 1.0e-6 * (
        residue._formula_terms("O")[1] / residue._formula_terms("V")[1]
    )
    assert (v2o5_bulk_kg - v2o3_bulk_kg) / 25.0e-6 == pytest.approx(
        expected_relative_oxygen_mass, rel=1.0e-12
    )


def test_sossi_geometry_is_declared_from_bead_mass_without_residue_inputs() -> None:
    areas = _sossi_geometry_areas(25.0e-6)

    assert tuple(areas) == _SOSSI_GEOMETRIES
    assert all(value > 0.0 for value in areas.values())
    assert areas["pt_loop_bead_sphere_constant"] == areas[
        "pt_loop_bead_sphere_shrinking"
    ]
    radius_m = (3.0 * 25.0e-6 / (4.0 * math.pi * 2700.0)) ** (1.0 / 3.0)
    assert areas["pt_loop_bead_sphere_constant"] == pytest.approx(
        4.0 * math.pi * radius_m**2
    )
    assert areas["pt_loop_bead_disk_equivalent_volume"] != areas[
        "pt_loop_bead_sphere_constant"
    ]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sossi_prediction_provenance_pins_engine_binding_identity(monkeypatch) -> None:
    pytest.importorskip("openimcc")
    import openimcc

    from simulator.battery.enums import NoticeKind
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    def no_evaporation(inventory, *_args, **_kwargs):
        return SimpleNamespace(
            residue_mol=dict(inventory), buffer_oxygen_exchange_mol=0.0
        )

    monkeypatch.setattr(residue, "integrate_residue_inventory", no_evaporation)
    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    experiment_id = experiment["experiment_id"]
    starting_trace = _starting_trace_ppm(source)
    initial_inventory, _, _ = residue._sossi_initial_inventory(
        experiment, starting_trace
    )
    solved_mno = []
    evaluated_compositions: list[dict[str, float]] = []
    gas_activity_inputs: list[dict[str, float]] = []
    original_melt_evaluate = openimcc_bridge._evaluate_uncached
    original_gas_evaluate = openimcc.evaluate_gas

    def capture_melt_evaluate(**kwargs):
        evaluated_compositions.append(dict(kwargs["composition_mol"]))
        result = original_melt_evaluate(**kwargs)
        solved_mno.append(result.parent_oxide_activities["MnO"])
        return result

    def capture_gas_evaluate(activities, *args, **kwargs):
        gas_activity_inputs.append(dict(activities))
        return original_gas_evaluate(activities, *args, **kwargs)

    monkeypatch.setattr(
        residue,
        "_evaluate_openimcc_isolated",
        lambda evaluate, *, timeout_s, **kwargs: evaluate(**kwargs),
    )
    monkeypatch.setattr(openimcc_bridge, "_evaluate_uncached", capture_melt_evaluate)
    monkeypatch.setattr(openimcc, "evaluate_gas", capture_gas_evaluate)
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())
    prediction = residue._predict_sossi_residue_cohort(
        [experiment],
        catalog,
        starting_trace_ppm_by_experiment={experiment_id: starting_trace},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="openimcc",
    )[0]

    gas_pack = openimcc.load_gas_datapack()
    package_identity = openimcc.engine_binding_identity(
        openimcc.load_datapack(), gas_pack
    )
    expected_identity = {
        "engine_binding_digest": package_identity.digest,
        "melt_binding_digest": package_identity.melt_binding_digest,
        "condensate_table_digest": package_identity.condensate_table_digest,
        "gas_table_digest": package_identity.gas_table_digest,
    }
    assert prediction.provenance["engine_binding_identity"] == expected_identity
    omissions = prediction.provenance["gas_channel_omissions"]
    for species in ("AlSiO", "Si2O2"):
        assert any(
            row["kind"] == NoticeKind.INPUT_OMITTED.value
            and species in row["reason"] and "catalog" in row["reason"]
            for row in omissions
        )
    assert "gas_pack_digest" not in prediction.provenance
    assert "liquid_pack_digest" not in prediction.provenance
    initial_parents = set(prediction.provenance["initial_inventory_mol"])
    channel_parents = {
        row["parent_oxide"] for row in prediction.provenance["alpha_by_channel"]
    }
    not_modelled_parents = set(prediction.provenance["not_modelled_oxides"])
    assert channel_parents | not_modelled_parents == initial_parents
    assert channel_parents.isdisjoint(not_modelled_parents)
    assert evaluated_compositions
    assert evaluated_compositions[0]["MnO"] == initial_inventory["MnO"]
    assert gas_activity_inputs[0]["MnO"] == solved_mno[0]
    assert "melt_activity_extensions" not in prediction.provenance


@pytest.mark.parametrize(
    ("engine", "mn_ppm", "ti_ppm"),
    [
        ("openimcc", "0x1.4993325ae7782p+9", "0x1.032f041a64ab6p+10"),
        ("internal-analytical", "0x1.532041117695bp+9", "0x1.0339c52f9ca12p+10"),
    ],
)
def test_sossi_channel_selection_preserves_primary_ppm(engine, mn_ppm, ti_ppm, monkeypatch):
    """First run with both HKL rate buckets debited, including Ti, TiO and TiO2."""
    from simulator.battery.residue import _predict_sossi_residue_cohort

    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    run = experiment["experiment_id"]
    prediction, = _predict_sossi_residue_cohort(
        [experiment],
        yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text()),
        starting_trace_ppm_by_experiment={run: _starting_trace_ppm(source)},
        buffered_fO2_log_by_experiment={run: -10.0},
        engine=engine,
    )
    assert prediction.primary_element_ppm["Mn"].hex() == mn_ppm
    assert prediction.primary_element_ppm["Ti"].hex() == ti_ppm
    if engine == "internal-analytical":
        return

    from simulator.battery import score
    from simulator.battery.enums import Engine, NoticeKind, Quantity

    context = score.load_score_context(sources=(SOURCE.stem,))
    row = next(
        obs for obs in context.observations.values()
        if obs.experiment_id.endswith("::" + run)
        and obs.identity.species.formula == "Mn"
        and score.quantity_token(obs.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    cache = {}
    score._residue_prediction_cache_entry(
        cache, SOURCE.stem, Engine.OPENIMCC, value={run: prediction}
    )

    def check_disclosure():
        scored = score._sossi_residue_prediction(context, row, Engine.OPENIMCC, cache)
        assert scored.value is not None, scored.refusal_detail
        omitted = {
            notice.reason.split()[0] for notice in scored.notices
            if notice.kind is NoticeKind.INPUT_OMITTED
        }
        assert {"AlSiO", "Si2O2"} <= omitted
        assert omitted.isdisjoint(row["species"] for row in prediction.provenance["alpha_by_channel"])

    check_disclosure()
    monkeypatch.setattr(score, "_catalog_omission_notices", lambda *args: ())
    with pytest.raises(AssertionError):
        check_disclosure()


def _predict_sossi_ti_only_cohort(monkeypatch, *, book_missing_as_zero=False):
    openimcc = pytest.importorskip("openimcc")

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge
    from simulator.melt_backend.openimcc_bridge import OpenImccBridgeResult

    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    experiment_id = experiment["experiment_id"]
    starting_trace = _starting_trace_ppm(source)
    original_channels = battery._openimcc_gas_channels_and_omission_notices
    selected: list[str] = []

    def ti_channels(parent_oxides, datapack, gas_result=None):
        channels, omissions = original_channels(
            parent_oxides, datapack, gas_result
        )
        result = [row for row in channels if str(row[1][0]) == "TiO2"]
        assert result
        selected.extend(str(row[0]) for row in result)
        return result, omissions

    state = SimpleNamespace(
        parent_oxide_activities={"SiO2": 0.2, "FeO": 0.1, "TiO2": 0.01},
        parent_oxides=("SiO2", "FeO", "TiO2"),
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        flags=(),
        extrapolated=False,
    )
    gas_calls: list[dict[str, object]] = []

    def evaluate_gas(*_args, **kwargs):
        gas_calls.append(kwargs)
        return openimcc_bridge._GasPressures(
            {species: 1.0e-6 for species in selected}, {}, {}
        )

    def isolated(_evaluate, **_kwargs):
        return SimpleNamespace(to_hot=lambda: {"fixture": True})

    integrated_inputs = []

    def no_evaporation(inventory, *_args, **_kwargs):
        integrated_inputs.append(dict(inventory))
        return SimpleNamespace(
            residue_mol=dict(inventory), buffer_oxygen_exchange_mol=0.0
        )

    if book_missing_as_zero:
        original_project = residue._sossi_project_element_ppm

        def book_missing_as_zero_projection(inventory_mol, buffer_exchange_mol, elements):
            projected = original_project(inventory_mol, buffer_exchange_mol, elements)
            if "Mn" in elements:
                projected["Mn"] = 0.0
            return projected

        # Mutate the projection consumed by the real cohort integrator, not a
        # direct call to the function being patched.
        monkeypatch.setattr(
            residue, "_sossi_project_element_ppm", book_missing_as_zero_projection
        )

    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices", ti_channels
    )
    monkeypatch.setattr(residue, "_evaluate_openimcc_isolated", isolated)
    monkeypatch.setattr(openimcc, "evaluate_gas", evaluate_gas)
    monkeypatch.setattr(
        OpenImccBridgeResult,
        "from_hot",
        classmethod(lambda _cls, _payload: state),
    )
    monkeypatch.setattr(residue, "integrate_residue_inventory", no_evaporation)
    catalog = yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text())

    prediction = residue._predict_sossi_residue_cohort(
        [experiment],
        catalog,
        starting_trace_ppm_by_experiment={experiment_id: starting_trace},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="openimcc",
    )[0]

    return prediction, integrated_inputs, gas_calls


def _assert_missing_channel_element_ppm_pin(prediction) -> None:
    assert "Mn" in prediction.channel_missing_elements
    assert prediction.primary_element_ppm["Mn"] > 0.0
    interval = prediction.provenance["element_ppm_intervals"]["Mn"]
    assert interval["point"] == prediction.primary_element_ppm["Mn"]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sossi_ti_only_cohort_still_evaluates_gas(monkeypatch) -> None:
    prediction, integrated_inputs, gas_calls = _predict_sossi_ti_only_cohort(monkeypatch)

    assert gas_calls
    assert prediction.provenance.get("run_refusal") is None
    assert "Mn" in prediction.channel_missing_elements
    assert prediction.primary_element_ppm["Ti"] > 0.0
    assert integrated_inputs and all("MnO" in row for row in integrated_inputs)
    _assert_missing_channel_element_ppm_pin(prediction)
    missing = prediction.provenance["not_modelled"]["Mn"]
    assert missing["oxide"] == "MnO"
    assert missing["reason"] == "no_evaporation_channel_for_parent_oxide"
    assert missing["retention_default"] == "retained_at_initial_mass"
    assert missing["activity_effect"] == "second_order_response_to_unknown_retention_not_modelled"
    assert missing["initial_mass_kg"] > 0.0
    interval = prediction.provenance["element_ppm_intervals"]["Mn"]
    assert interval["point"] == prediction.primary_element_ppm["Mn"]
    assert interval["lower"] == 0.0
    assert interval["upper"] >= interval["point"]
    assert interval["width"] == interval["upper"] - interval["lower"]
    assert interval["relative_width"] == pytest.approx(
        interval["width"] / interval["point"]
    )
    assert interval["max_relative_width"] == _RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH
    assert interval["comparable"] is False


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sossi_openimcc_timeout_is_typed_and_later_runs_continue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    source = yaml.safe_load(SOURCE.read_text())
    experiments = source["experiments"][:2]
    starting_trace = _starting_trace_ppm(source)
    experiment_ids = {experiment["experiment_id"] for experiment in experiments}
    monkeypatch.setattr(
        openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core"
    )

    def timeout(*_args, **_kwargs):
        raise TimeoutError("fixture engine deadline")

    monkeypatch.setattr(residue, "_evaluate_openimcc_isolated", timeout)
    predictions = residue._predict_sossi_residue_cohort(
        experiments,
        yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text()),
        starting_trace_ppm_by_experiment={
            experiment_id: starting_trace for experiment_id in experiment_ids
        },
        buffered_fO2_log_by_experiment={experiment_id: -10.0 for experiment_id in experiment_ids},
        engine="openimcc",
    )

    assert {prediction.experiment_id for prediction in predictions} == experiment_ids
    assert all(
        prediction.provenance["run_refusal"]["reason"]
        == "engine_timeout:openimcc:sossi_residue_cohort"
        for prediction in predictions
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sossi_worker_start_failure_after_residue_scoring_worker(
    monkeypatch: pytest.MonkeyPatch,
    _close_openimcc_worker_between_tests,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(
        openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core"
    )
    monkeypatch.setattr(
        residue,
        "integrate_residue_inventory",
        lambda inventory, *_args, **_kwargs: SimpleNamespace(
            residue_mol=dict(inventory), buffer_oxygen_exchange_mol=0.0
        ),
    )
    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    starting_trace = _starting_trace_ppm(source)
    experiment_id = experiment["experiment_id"]

    residue._predict_sossi_residue_cohort(
        [experiment],
        yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text()),
        starting_trace_ppm_by_experiment={experiment_id: starting_trace},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="openimcc",
    )

    assert residue._OPENIMCC_EVALUATION_WORKER is not None
    _close_openimcc_worker_between_tests()
    _assert_sossi_worker_start_failure_recorded(monkeypatch)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sossi_worker_start_failure_is_recorded_as_transport_error(
    monkeypatch: pytest.MonkeyPatch,
    _close_openimcc_worker_between_tests,
) -> None:
    _assert_sossi_worker_start_failure_recorded(monkeypatch)


def _assert_sossi_worker_start_failure_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import multiprocessing

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    assert residue._OPENIMCC_EVALUATION_WORKER is None

    spawn_context = multiprocessing.get_context("spawn")
    connections = []

    class ContextProxy:
        def Pipe(self, **kwargs):
            pair = spawn_context.Pipe(**kwargs)
            connections.extend(pair)
            return pair

        def Process(self, **kwargs):
            process = spawn_context.Process(**kwargs)

            def fail_start():
                raise OSError(24, "forced descriptor exhaustion")

            process.start = fail_start
            return process

    monkeypatch.setattr(
        residue.multiprocessing, "get_context", lambda _method: ContextProxy()
    )
    monkeypatch.setattr(
        openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core"
    )
    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    starting_trace = _starting_trace_ppm(source)
    experiment_id = experiment["experiment_id"]

    prediction = residue._predict_sossi_residue_cohort(
        [experiment],
        yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text()),
        starting_trace_ppm_by_experiment={experiment_id: starting_trace},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="openimcc",
    )[0]

    assert prediction.provenance["run_refusal"]["reason"] == (
        "engine_transport_error:openimcc"
    )
    assert len(connections) == 2
    assert all(connection.closed for connection in connections)
    assert residue._OPENIMCC_EVALUATION_WORKER is None


def test_sossi_scorer_projects_channelled_and_missing_elements(monkeypatch) -> None:
    from dataclasses import replace
    from decimal import Decimal

    from simulator.battery.enums import (
        Engine,
        MetricOperation,
        NoticeKind,
        ResidualStatus,
    )
    from simulator.battery.score import (
        _residue_prediction_cache_entry,
        _sossi_residue_prediction,
        compile_residual,
        load_score_context,
        metric_operation_for_identity,
        point_magnitude,
    )
    import simulator.battery.score as score_module
    import simulator.battery.residue as residue

    context = load_score_context(sources=("kems-012-sossi-2019",))
    monkeypatch.setattr(
        score_module.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("residue scoring must not require git"),
    )
    rows = [
        row
        for row in context.observations.values()
        if row.source_id == "kems-012-sossi-2019"
        and row.admission.status.value == "admitted"
        and point_magnitude(row.value) is not None
        and row.identity.species.formula in {"Mn", "Gd"}
    ]
    manganese = next(row for row in rows if row.identity.species.formula == "Mn")
    gadolinium = next(
        row
        for row in rows
        if row.identity.species.formula == "Gd"
        and row.experiment_id.lower().endswith("2m-15-07-16c")
    )
    expected_run = manganese.experiment_id.rsplit("::", 1)[-1]

    def fake_cohort(experiments, *_args, **_kwargs):
        return tuple(
            SimpleNamespace(
                experiment_id=item["experiment_id"],
                primary_element_ppm={"Mn": 900.0, "Ti": 450.0, "Gd": 1060.6},
                sensitivity_band_ppm={
                    "Mn": (800.0, 1000.0),
                    "Ti": (400.0, 500.0),
                    "Gd": (1059.0, 1062.0),
                },
                channel_missing_elements=("Gd",),
                provenance={
                    "integration": {"primary": {"status": "converged"}},
                    "gas_channel_omissions": ({
                        "kind": NoticeKind.INPUT_OMITTED.value,
                        "reason": "AlSiO omitted from residue flux: no active catalog row",
                    },),
                    "code_revision": "fixture-revision",
                    "law_disclosures": [],
                    "density_kg_m3": 2700.0,
                    "density_source": _SOSSI_DENSITY_SOURCE,
                    "element_ppm_intervals": {
                        "Gd": {
                            "point": 1060.6,
                            "lower": 0.0,
                            "upper": 1062.0,
                            "width": 1062.0,
                            "relative_width": 1.0013,
                            "max_relative_width": _RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH,
                            "comparable": False,
                        }
                    },
                    "not_modelled": {
                        "Gd": {
                            "oxide": "Gd2O3",
                            "initial_mass_kg": 1.0e-12,
                            "initial_wt_pct": 0.004,
                            "initial_mol_pct": 0.0001,
                        }
                    },
                    "trace_oxide_assumptions": {
                        "Gd": {
                            "oxide": "Gd2O3",
                            "flag": "trace_oxide_valence_default",
                        }
                    },
                    "melt_activity_extensions": {
                        "MnO": {
                            "reason": "MnO is outside the IMCC-SF04 melt-activity domain",
                            "authority_level": "UNCERTIFIED",
                            "certified_band_K": None,
                        }
                    },
                },
            )
            for item in experiments
        )

    monkeypatch.setattr(residue, "_predict_sossi_residue_cohort", fake_cohort)
    cache = {}
    prediction = _sossi_residue_prediction(
        context, manganese, Engine.OPENIMCC, cache
    )
    gadolinium_prediction = _sossi_residue_prediction(
        context, gadolinium, Engine.OPENIMCC, cache
    )

    cached_cohort = _residue_prediction_cache_entry(
        cache, "kems-012-sossi-2019", Engine.OPENIMCC
    )
    assert cached_cohort is not None
    assert expected_run in cached_cohort
    assert prediction.execution.state.value == "produced"
    assert prediction.value == 900.0
    assert prediction.identity == manganese.identity
    assert prediction.version is None
    assert "code_revision" not in prediction.refusal_detail
    assert any(
        notice.kind is NoticeKind.INPUT_OMITTED and "AlSiO" in notice.reason
        for notice in prediction.notices
    )
    assert any(
        notice.reason == "bc_open_furnace_langmuir_limit_diagnostic"
        for notice in prediction.notices
    )
    assert any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.reason == "MnO is outside the IMCC-SF04 melt-activity domain"
        and "authority_level=UNCERTIFIED" in notice.band
        and "certified_band_K=none" in notice.band
        for notice in prediction.notices
    )
    assert metric_operation_for_identity(manganese.identity) is MetricOperation.DEX
    # Rendered Table 2, physical p.54, run 2M-15-07-16c, Gd column.
    assert point_magnitude(gadolinium.value) == pytest.approx(1276.0)
    assert gadolinium_prediction.execution.state.value == "produced"
    assert gadolinium_prediction.value == Decimal("1060.6")
    assert gadolinium_prediction.refusal_detail["residue_interval"]["comparable"] is False
    assert any(
        notice.reason == "sossi_trace_element_not_modelled"
        for notice in gadolinium_prediction.notices
    )
    assert any(
        notice.reason == "trace_oxide_valence_default"
        and notice.source == "Gd elemental ppm without oxide form"
        and notice.destination == "Gd2O3"
        for notice in gadolinium_prediction.notices
    )
    geometry_notice = next(
        notice
        for notice in gadolinium_prediction.notices
        if notice.reason == "pt_wire_loop_bead_geometry_assumed"
    )
    assert geometry_notice.band is not None
    assert "2700 kg/m3" in geometry_notice.band
    assert "labelled fallback" in geometry_notice.band
    assert "density not printed by Sossi" in geometry_notice.band
    assert "feeds the primary bead area" in geometry_notice.band
    side_by_side, _candidate = compile_residual(
        gadolinium,
        Engine.OPENIMCC,
        context=context,
        prediction=gadolinium_prediction,
    )
    assert side_by_side.status is ResidualStatus.NO_BAND
    assert side_by_side.numeric is not None
    assert side_by_side.numeric.decision_band is None
    measured_ppm = point_magnitude(gadolinium.value)
    assert measured_ppm is not None
    comparable_detail = dict(gadolinium_prediction.refusal_detail)
    comparable_detail["residue_interval"] = {
        "point": float(measured_ppm),
        "lower": float(measured_ppm),
        "upper": float(measured_ppm),
        "width": 0.0,
        "relative_width": 0.0,
        "comparable": True,
        "unit": "ppm",
    }
    comparable_prediction = replace(
        gadolinium_prediction,
        value=Decimal("1"),
        refusal_detail=comparable_detail,
    )
    scored_interval, _candidate = compile_residual(
        gadolinium,
        Engine.OPENIMCC,
        context=context,
        prediction=comparable_prediction,
    )
    assert scored_interval.numeric is not None
    assert scored_interval.numeric.value == Decimal("0")


def test_sossi_old_missing_element_refusal_mutation_fails_the_prediction_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import Engine, Quantity
    from simulator.battery.score import (
        load_score_context,
        point_magnitude,
        quantity_token,
    )
    import simulator.battery.score as score_module
    import simulator.battery.residue as residue

    context = load_score_context(sources=("kems-012-sossi-2019",))
    gadolinium = next(
        row
        for row in context.observations.values()
        if row.source_id == "kems-012-sossi-2019"
        and row.admission.status.value == "admitted"
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and point_magnitude(row.value) is not None
        and row.identity.species.formula == "Gd"
    )

    # Restoring the old Mn/Ti-only owner table must make the real scorer's
    # species guard refuse this row, so the produced-prediction pin must fail.
    monkeypatch.setattr(residue, "_SOSSI_TRACE_PARENTS", {"Mn": "MnO", "Ti": "TiO2"})
    mutated = score_module._sossi_residue_prediction(
        context, gadolinium, Engine.OPENIMCC, {}
    )
    assert mutated.execution.state.value == "unsupported"
    with pytest.raises(AssertionError):
        assert mutated.execution.state.value == "produced"


# engine_cache_off: exercises the same isolated OpenIMCC cohort under a local mutation.
@pytest.mark.engine_cache_off
def test_sossi_missing_channel_zero_mutation_fails_the_element_ppm_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mutated, integrated_inputs, _gas_calls = _predict_sossi_ti_only_cohort(
        monkeypatch, book_missing_as_zero=True
    )
    assert integrated_inputs and all("MnO" in row for row in integrated_inputs)
    assert "Mn" in mutated.channel_missing_elements
    assert mutated.primary_element_ppm["Mn"] == 0.0

    # This is the same element-ppm pin used by the unmutated production cohort;
    # the real _predict_sossi_residue_cohort must make it fail under zero-booking.
    with pytest.raises(AssertionError):
        _assert_missing_channel_element_ppm_pin(mutated)


def test_sossi_test_selection_reuses_normalized_disclosure_cache(monkeypatch) -> None:
    from simulator.battery.enums import Engine, ExecutionState
    from simulator.battery.score import (
        _residue_prediction_cache_key,
        _sossi_residue_prediction,
        load_score_context,
        point_magnitude,
    )
    import simulator.battery.score as score_module
    import simulator.battery.residue as residue

    context = load_score_context(sources=("kems-012-sossi-2019",))
    reference = next(
        row
        for row in context.observations.values()
        if row.source_id == "kems-012-sossi-2019"
        and row.admission.status.value == "admitted"
        and point_magnitude(row.value) is not None
        and row.identity.species.formula == "Mn"
    )
    test_ids = frozenset({reference.experiment_id})
    calls: list[tuple[str, ...]] = []

    def fake_cohort(experiments, *_args, **_kwargs):
        calls.append(tuple(item["experiment_id"] for item in experiments))
        return tuple(
            SimpleNamespace(
                experiment_id=item["experiment_id"],
                primary_element_ppm={"Mn": 900.0, "Ti": 450.0},
                sensitivity_band_ppm={"Mn": (800.0, 1000.0), "Ti": (400.0, 500.0)},
                channel_missing_elements=(),
                provenance={"law_disclosures": []},
            )
            for item in experiments
        )

    monkeypatch.setattr(residue, "_predict_sossi_residue_cohort", fake_cohort)
    monkeypatch.setattr(
        score_module.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("residue scoring must not require git"),
    )
    cache = {}
    cold = _sossi_residue_prediction(
        context,
        reference,
        Engine.OPENIMCC,
        cache,
        test_experiment_ids=test_ids,
    )
    key = _residue_prediction_cache_key(
        "kems-012-sossi-2019", Engine.OPENIMCC, test_ids
    )
    assert cold.execution.state is ExecutionState.PRODUCED, cold.refusal_detail
    cached_cohort = cache[key]
    short_id = reference.experiment_id.rsplit("::", 1)[-1]
    assert short_id in cached_cohort

    warm = _sossi_residue_prediction(
        context,
        reference,
        Engine.OPENIMCC,
        cache,
        test_experiment_ids=test_ids,
    )

    assert len(calls) == 1
    assert cache[key] is cached_cohort
    assert warm.execution.state is ExecutionState.PRODUCED, warm.refusal_detail
    assert warm == cold
    assert warm.law_disclosures == cold.law_disclosures == ()


def test_mixed_hashimoto_and_sossi_score_keep_separate_engine_cohorts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from simulator.battery.enums import Engine, Quantity, Rail
    from simulator.battery.score import (
        load_score_context,
        point_magnitude,
        quantity_token,
        score_store,
    )
    import simulator.battery.residue as residue

    hashimoto_source = "kems-015-hashimoto-1983"
    sossi_source = "kems-012-sossi-2019"
    context = load_score_context(sources=(hashimoto_source, sossi_source))

    def hashimoto_cohort(experiments, *_args, **_kwargs):
        rows = []
        for experiment in experiments:
            for alpha_arm in (
                residue._HASHIMOTO_PRIMARY_ALPHA_ARM,
                "alpha_runtime_catalog",
            ):
                rows.append(
                    SimpleNamespace(
                        experiment_id=experiment["experiment_id"],
                        alpha_arm=alpha_arm,
                        primary_geometry_policy_id=residue._HASHIMOTO_PRIMARY_GEOMETRY,
                        primary_oxide_wt_pct={
                            oxide: 1.0 for oxide in ("FeO", "MgO", "SiO2", "CaO", "Al2O3")
                        },
                        trajectory=(
                            residue.ResidueTrajectoryPoint(
                                elapsed_s=48.0,
                                temperature_K=1973.15,
                                residue_mol={
                                    oxide: 1.0
                                    for oxide in ("FeO", "MgO", "SiO2", "CaO", "Al2O3")
                                },
                                evaporated_mol={},
                                buffer_oxygen_exchange_mol=0.0,
                            ),
                        ),
                        sensitivity_band_wt_pct={
                            oxide: (0.9, 1.1)
                            for oxide in ("FeO", "MgO", "SiO2", "CaO", "Al2O3")
                        },
                        geometry_oxide_wt_pct={
                            residue._HASHIMOTO_PRIMARY_GEOMETRY: {
                                oxide: 1.0
                                for oxide in ("FeO", "MgO", "SiO2", "CaO", "Al2O3")
                            }
                        },
                        provenance={
                            "temperature_K": 1973.15,
                            "duration_s": 48.0,
                            "geometry_refusal_by_geometry": {},
                            "integration": {"refinement_status": "converged"},
                            "code_revision": "fixture-revision",
                            "law_disclosures": [],
                        },
                    )
                )
        return tuple(rows)

    def sossi_cohort(experiments, *_args, **_kwargs):
        return tuple(
            SimpleNamespace(
                experiment_id=experiment["experiment_id"],
                primary_element_ppm={"Mn": 900.0, "Ti": 450.0},
                sensitivity_band_ppm={"Mn": (800.0, 1000.0), "Ti": (400.0, 500.0)},
                channel_missing_elements=(),
                provenance={
                    "integration": {"primary": {"status": "converged"}},
                    "code_revision": "fixture-revision",
                    "law_disclosures": [],
                },
            )
            for experiment in experiments
        )

    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", hashimoto_cohort)
    monkeypatch.setattr(residue, "_predict_sossi_residue_cohort", sossi_cohort)

    residuals, candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    pinned_score = next(
        row
        for row in residuals
        if row.reference
        == "kems-012-sossi-2019::sossi_2019_mn_table2_open_furnace_residue_ppm_quoted_20260906::T=1573.15:h=9b18699febf8"
    )
    assert pinned_score.key == (
        "kems-012-sossi-2019::sossi_2019_mn_table2_open_furnace_residue_ppm_quoted_20260906::"
        "T=1573.15:h=9b18699febf8:T=1573.15::residue_component_composition::"
        "residue_composition::openimcc"
    )
    assert pinned_score.candidate == (
        "engine:openimcc:kems-012-sossi-2019::"
        "sossi_2019_mn_table2_open_furnace_residue_ppm_quoted_20260906::"
        "T=1573.15:h=9b18699febf8"
    )
    assert candidates[pinned_score.candidate].observation_id == pinned_score.candidate
    assert pinned_score.numeric is not None
    assert float(pinned_score.numeric.value).hex() == "0x1.88fea8359f38fp-4"
    hashimoto_ids = {
        row.observation_id
        for row in context.observations.values()
        if row.source_id == hashimoto_source
        and "hashimoto_1983_table3_residue_composition_series" in row.observation_id
        and row.admission.status.value == "admitted"
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and point_magnitude(row.value) is not None
    }
    sossi_ti_ids = {
        row.observation_id
        for row in context.observations.values()
        if row.source_id == sossi_source
        and row.identity.species.formula == "Ti"
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.admission.status.value == "admitted"
        and point_magnitude(row.value) is not None
    }
    numeric_references = {
        residual.reference for residual in residuals if residual.numeric is not None
    }

    assert len(hashimoto_ids) == 120
    assert len(sossi_ti_ids) == 43
    assert hashimoto_ids <= numeric_references
    assert sossi_ti_ids <= numeric_references


def _liquid_row(name: str, band: tuple[float, float], *, below_floor: bool) -> dict:
    """Provenance shape `_hashimoto_liquid_row_provenance` already stores."""

    return {
        "channel": name,
        "parent": name.split("(")[0],
        "liquid_row": {
            "row": name,
            "source": "recorded-fit",
            "T_fit_K": [band[0], band[1]],
            "extrapolated_below_floor": below_floor,
        },
    }


def test_sossi_below_liquid_floor_reaches_the_scored_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A below-floor liquid row is predicted and the scored residual carries the flag.

    MnO(l) on the gas pack is fitted from 1200 K. No Sossi extract is that cold,
    so the cohort fixture marks one run below that recorded floor.
    """

    from simulator.battery.enums import Authority, Engine, NoticeKind, Quantity, Rail
    from simulator.battery.score import load_score_context, score_store
    import simulator.battery.residue as residue

    context = load_score_context(sources=("kems-012-sossi-2019",))
    # The production selector's nearest MnO(l) interval below its floor.
    certified_band = (1200.0, 1600.0)
    below_floor_run: dict[str, str] = {}

    def fake_cohort(experiments, *_args, **_kwargs):
        below_floor_run["id"] = str(experiments[0]["experiment_id"])
        rows = []
        for experiment in experiments:
            experiment_id = str(experiment["experiment_id"])
            below = experiment_id == below_floor_run["id"]
            rows.append(
                SimpleNamespace(
                    experiment_id=experiment_id,
                    primary_element_ppm={"Mn": 900.0, "Ti": 450.0},
                    sensitivity_band_ppm={
                        "Mn": (800.0, 1000.0),
                        "Ti": (400.0, 500.0),
                    },
                    channel_missing_elements=(),
                    provenance={
                        "integration": {"primary": {"status": "converged"}},
                        "code_revision": "fixture-revision",
                        "law_disclosures": [],
                        "liquid_rows_used": (
                            _liquid_row(
                                "MnO(l)", certified_band, below_floor=below
                            ),
                            _liquid_row(
                                "TiO2(l)", (1500.0, 3000.0), below_floor=False
                            ),
                        ),
                    },
                )
            )
        return tuple(rows)

    monkeypatch.setattr(residue, "_predict_sossi_residue_cohort", fake_cohort)
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )

    def manganese(short_id: str):
        matched = []
        for residual in residuals:
            reference = context.observations.get(residual.reference)
            if reference is None:
                continue
            short = reference.experiment_id.rsplit("::", 1)[-1]
            formula = reference.identity.species.formula
            if short == short_id and formula == "Mn":
                matched.append(residual)
        assert len(matched) == 1
        return matched[0]

    flagged = manganese(below_floor_run["id"])
    assert flagged.numeric is not None
    floor_notices = [
        notice
        for notice in flagged.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.reason == "extrapolated_below_floor"
    ]
    assert len(floor_notices) == 1
    notice = floor_notices[0]
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.authority.value == "extrapolated"
    assert notice.affected_quantities == (
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
    )
    assert "MnO(l)" in (notice.band or "")
    assert "1200" in (notice.band or "")
    assert "1600" in (notice.band or "")
    assert "3000" not in (notice.band or "")

    # Pick the comparison run from runs that actually carry an Mn residual, in
    # sorted order: iterating a set of ids is hash-order dependent, and some
    # Sossi rows have the source id itself as their short experiment id.
    mn_run_ids = sorted(
        {
            reference.experiment_id.rsplit("::", 1)[-1]
            for residual in residuals
            if (reference := context.observations.get(residual.reference))
            is not None
            and reference.source_id == "kems-012-sossi-2019"
            and reference.identity.species.formula == "Mn"
        }
        - {below_floor_run["id"]}
    )
    assert mn_run_ids
    other_id = mn_run_ids[0]
    unflagged = manganese(other_id)
    assert unflagged.numeric is not None
    assert all(
        notice.reason != "extrapolated_below_floor" for notice in unflagged.notices
    )


def test_hashimoto_below_liquid_floor_reaches_the_scored_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A below-floor Hashimoto liquid row is predicted and the scored residual carries the flag.

    The fixture is the provenance residue.py writes: the boolean nested under
    assumption_flags, and the row under liquid_rows_used. It does not set the
    top-level key. FeO(l) on the gas pack is the 1000-5000 K JANAF interval.
    No Hashimoto extract is below that floor, so one run is marked below it.
    """

    from simulator.battery.enums import (
        AdmissionStatus,
        Authority,
        Engine,
        NoticeKind,
        Quantity,
        Rail,
    )
    from simulator.battery.score import load_score_context, score_store
    import simulator.battery.residue as residue

    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    # The production selector's only FeO(l) interval, and an in-band MgO(l) sibling.
    feo_band = (1000.0, 5000.0)
    mgo_band = (1800.0, 2200.0)
    below_floor_run: dict[str, str] = {}

    def liquid_record(
        channel: str,
        parent: str,
        name: str,
        source: str,
        band: tuple[float, float],
        *,
        below_floor: bool,
    ) -> dict:
        return {
            "channel": channel,
            "parent": parent,
            "liquid_row": {
                "row": name,
                "source": source,
                "T_fit_K": [band[0], band[1]],
                "extrapolated_below_floor": below_floor,
            },
        }

    def fake_cohort(experiments, _catalog, *, engine, **_kwargs):
        below_floor_run["id"] = str(experiments[0]["experiment_id"])
        rows = []
        for experiment in experiments:
            experiment_id = str(experiment["experiment_id"])
            below = experiment_id == below_floor_run["id"]
            values = {
                "FeO": 12.5,
                "MgO": 20.0,
                "SiO2": 30.0,
                "CaO": 4.0,
                "Al2O3": 5.0,
            }
            primary_provenance = {
                "experiment_id": experiment_id,
                "engine": engine,
                "temperature_K": 1973.15,
                "duration_s": 48.0,
                "integration": {"refinement_status": "converged"},
                "geometry_refusal_by_geometry": {},
                "liquid_rows_used": (
                    liquid_record(
                        "Fe",
                        "FeO",
                        "FeO(l)",
                        "JANAF",
                        feo_band,
                        below_floor=below,
                    ),
                    liquid_record(
                        "Mg",
                        "MgO",
                        "MgO(l)",
                        "Mg-009-SC-CP",
                        mgo_band,
                        below_floor=False,
                    ),
                ),
                "assumption_flags": {
                    "openimcc_liquid_row_extrapolated": below,
                },
                "law_disclosures": [],
            }
            rows.extend(
                (
                    SimpleNamespace(
                        experiment_id=experiment_id,
                        alpha_arm=residue._HASHIMOTO_PRIMARY_ALPHA_ARM,
                        primary_geometry_policy_id=residue._HASHIMOTO_PRIMARY_GEOMETRY,
                        primary_oxide_wt_pct=values,
                        trajectory=(
                            residue.ResidueTrajectoryPoint(
                                elapsed_s=48.0,
                                temperature_K=1973.15,
                                residue_mol=dict(values),
                                evaporated_mol={},
                                buffer_oxygen_exchange_mol=0.0,
                            ),
                        ),
                        sensitivity_band_wt_pct={
                            name: (value - 1.0, value + 1.0)
                            for name, value in values.items()
                        },
                        provenance=primary_provenance,
                    ),
                    SimpleNamespace(
                        experiment_id=experiment_id,
                        alpha_arm="alpha_runtime_catalog",
                        primary_geometry_policy_id=residue._HASHIMOTO_PRIMARY_GEOMETRY,
                        primary_oxide_wt_pct=values,
                        trajectory=(
                            residue.ResidueTrajectoryPoint(
                                elapsed_s=48.0,
                                temperature_K=1973.15,
                                residue_mol=dict(values),
                                evaporated_mol={},
                                buffer_oxygen_exchange_mol=0.0,
                            ),
                        ),
                        geometry_oxide_wt_pct={
                            residue._HASHIMOTO_PRIMARY_GEOMETRY: values
                        },
                        sensitivity_band_wt_pct={
                            name: (value - 1.0, value + 1.0)
                            for name, value in values.items()
                        },
                        provenance={
                            "engine": engine,
                            "alpha_arm": "alpha_runtime_catalog",
                            "law_disclosures": [],
                        },
                    ),
                )
            )
        return tuple(rows)

    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", fake_cohort)
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )

    def iron(experiment_id: str):
        matched = []
        for residual in residuals:
            reference = context.observations.get(residual.reference)
            if reference is None:
                continue
            if (
                reference.experiment_id == experiment_id
                and reference.identity.species.formula == "FeO"
                and reference.admission.status is AdmissionStatus.ADMITTED
            ):
                matched.append(residual)
        assert len(matched) == 1
        return matched[0]

    flagged = iron(below_floor_run["id"])
    assert flagged.numeric is not None
    floor_notices = [
        notice
        for notice in flagged.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.reason == "extrapolated_below_floor"
    ]
    assert len(floor_notices) == 1
    notice = floor_notices[0]
    assert notice.origin == "hashimoto-residue-addendum-a"
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.authority.value == "extrapolated"
    assert notice.affected_quantities == (
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
    )
    assert "FeO(l)" in (notice.band or "")
    assert "1000" in (notice.band or "")
    assert "5000" in (notice.band or "")
    assert "MgO" not in (notice.band or "")

    other_id = next(
        row.experiment_id
        for row in context.observations.values()
        if row.source_id == "kems-015-hashimoto-1983"
        and row.identity.species.formula == "FeO"
        and row.admission.status is AdmissionStatus.ADMITTED
        and row.experiment_id != below_floor_run["id"]
    )
    unflagged = iron(other_id)
    assert unflagged.numeric is not None
    assert all(
        notice.reason != "extrapolated_below_floor" for notice in unflagged.notices
    )


# engine_cache_off: mutate the gas response after the real OpenIMCC solve.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("missing_call", [1, 2, "residue_pressure_channels_ambiguous", "sossi_residue_mass_invalid"])
def test_sossi_openimcc_pressure_absence_is_local_to_experiment(monkeypatch, missing_call):
    from simulator.battery import score
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.melt_backend import openimcc_bridge

    context = score.load_score_context(sources=(SOURCE.stem,))
    rows = {
        row.experiment_id.rsplit("::", 1)[-1]: row
        for row in context.observations.values()
        if score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.identity.species.formula == "Ti" and row.admission.status.value == "admitted"
    }
    runs = sorted(rows)[:2]
    original = openimcc_bridge.evaluate_gas
    calls = 0

    def remove_pressure(*args, **kwargs):
        nonlocal calls
        calls += 1
        pressures = dict(original(*args, **kwargs))
        if calls == missing_call:
            del pressures["SiO"]
        return pressures

    monkeypatch.setattr(openimcc_bridge, "evaluate_gas", remove_pressure)
    engine = Engine.OPENIMCC
    if missing_call == "residue_pressure_channels_ambiguous":
        from simulator.diagnostic_helpers import binary_pot_battery as battery

        engine = Engine.INTERNAL_ANALYTICAL
        analytical = battery.internal_analytical_residue_vapor_pressure

        def collide_once(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return SimpleNamespace(vapor_pressures_Pa={"TiO2": 1e-4, "TiO2_gas": 2e-4})
            return analytical(**kwargs)

        monkeypatch.setattr(battery, "internal_analytical_residue_vapor_pressure", collide_once)
    elif missing_call == "sossi_residue_mass_invalid":
        import simulator.battery.residue as residue

        bulk = residue._inventory_bulk_and_element_masses_kg

        def invalid_mass_once(*args):
            monkeypatch.setattr(residue, "_inventory_bulk_and_element_masses_kg", bulk)
            return bulk({}, 0.0, args[2])

        monkeypatch.setattr(residue, "_inventory_bulk_and_element_masses_kg", invalid_mass_once)
    cache = {}
    first, second = [
        score._sossi_residue_prediction(
            context, rows[run], engine, cache,
            selected_experiment_ids=frozenset(runs),
        )
        for run in runs
    ]
    assert second.value is not None, second.refusal_detail
    if missing_call == 1:
        assert first.value is not None, first.refusal_detail
        assert any(
            notice.kind is NoticeKind.INPUT_OMITTED and "SiO omitted" in notice.reason
            for notice in first.notices
        )
    else:
        assert first.value is None
        assert first.refusal_detail["reason"] == ("channel_missing" if missing_call == 2 else missing_call)


def _sossi_internal_prediction(monkeypatch, response):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    source = yaml.safe_load(SOURCE.read_text())
    experiment = source["experiments"][0]
    experiment_id = experiment["experiment_id"]
    monkeypatch.setattr(
        battery, "internal_analytical_residue_vapor_pressure",
        lambda **kwargs: response,
    )
    prediction, = residue._predict_sossi_residue_cohort(
        [experiment], yaml.safe_load((ROOT / "data/vapor_pressures.yaml").read_text()),
        starting_trace_ppm_by_experiment={experiment_id: _starting_trace_ppm(source)},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="internal-analytical",
    )
    return prediction


def test_sossi_internal_catalog_id_supplies_tio2_pressure(monkeypatch):
    prediction = _sossi_internal_prediction(monkeypatch, SimpleNamespace(
        vapor_pressures_Pa={"Ti": 1.0e-8, "TiO": 1.0e-8, "TiO2_gas": 1.0e-4},
    ))
    provenance = prediction.provenance
    assert provenance["evaporated_inventory_mol"]["TiO2"] > 0
    assert "Ti" in provenance["element_ppm_intervals"]


def test_sossi_scored_ti_keeps_proven_below_threshold_pressure(monkeypatch):
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.battery.score import (
        _sossi_residue_prediction, load_score_context, quantity_token,
    )
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    context = load_score_context(sources=("kems-012-sossi-2019",))
    reference = next(
        row for row in context.observations.values()
        if quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.identity.species.formula == "Ti"
        and row.admission.status.value == "admitted"
    )
    response = SimpleNamespace(
        vapor_pressures_Pa={"TiO": 1.0e-8, "TiO2_gas": 1.0e-8, "Ti": 2.0e-17},
        diagnostics={},
    )
    monkeypatch.setattr(
        battery, "internal_analytical_residue_vapor_pressure", lambda **kwargs: response,
    )

    def predict():
        return _sossi_residue_prediction(
            context, reference, Engine.INTERNAL_ANALYTICAL, {},
            selected_experiment_ids=frozenset({reference.experiment_id.rsplit("::", 1)[-1]}),
        )

    prediction = predict()
    assert prediction.value is not None, prediction.refusal_detail
    from simulator.physical_constants import GAS_CONSTANT

    data = prediction.refusal_detail
    area = data["geometry_areas_m2"][data["geometry_policy_id"]]
    alpha = next(c["alpha_value"] for c in data["alpha_by_channel"] if c["species"] == "Ti")
    flux = alpha * 2e-17 / math.sqrt(2 * math.pi * _formula_terms("Ti")[1] * GAS_CONSTANT * data["temperature_K"])
    # Constant sphere area. Allow 1 ppm for finite parent depletion.
    expected = flux * area * data["duration_s"]
    assert expected > 0
    assert data["evaporated_inventory_mol"]["Ti"] == pytest.approx(expected, rel=1e-6, abs=0)
    assert not any(
        notice.kind is NoticeKind.INPUT_OMITTED
        and "below reporting threshold" in notice.reason
        for notice in prediction.notices
    )
