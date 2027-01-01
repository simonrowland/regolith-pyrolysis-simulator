import copy
import hashlib
import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import app as app_module
import simulator.runner as runner_module
from web import events as web_events
from web import routes as web_routes
from simulator.backends import BackendSelectionPolicy, backend_resolution_status
from simulator.condensation import KnudsenRegimeRefusal
from simulator.accounting.queries import TERMINAL_RUMP_REFRACTORY_OXIDES
from simulator.electrolysis import (
    MREElectrolysisInvalidInput,
    MRE_INVALID_CONTROL_REFUSAL,
)
from simulator.cost_parameters import default_cost_parameters_block
from simulator.core import PyrolysisSimulator
from simulator.config import load_config_bundle
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.recipe_io import load_recipe_patch, read_recipe_metadata, write_recipe_patch
from simulator.runner import PyrolysisRun, build_per_hour_summary
from simulator.session import SimSession, drive_auto_apply
from simulator.state import CampaignPhase, DecisionPoint, DecisionType, EvaporationFlux
from web.events import (
    BackendUnavailableError,
    _clear_simulation_state,
    _completion_payload,
    _current_simulation_state,
    _emit_if_current,
    _effective_config_from_setpoints,
    _get_backend,
    _MASS_BALANCE_ERROR_BREACH_PCT,
    _replace_simulation_state,
    _start_payload,
    _sim_locks,
    _simulations,
    _tick_payload,
)
from web.run_store import RunArtifactStore
from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload

# Thread-rendezvous guards throughout this module: these bound a HANG, they do
# not assert a latency. Any test that means to claim "within N seconds" should
# use its own explicit figure and say so, rather than borrowing this one.
_RENDEZVOUS_TIMEOUT_S = 30.0


_DELETE = object()
_REPO_ROOT = Path(__file__).resolve().parents[1]
_RECIPE_DIR = _REPO_ROOT / "data" / "recipes"


def test_runtime_override_numeric_boundary_pin():
    assert web_events._coerce_runtime_campaign_overrides({
        "C4": {"hold_temp_C": "1600.125", "ramp_rate": -2, "pO2_mbar": 0,
               "stage3_product_purity": "0.999", "stage3_instantaneous_purity": 0.99},
    }) == {"C4": {"hold_temp_C": 1600.125, "ramp_rate": -2.0, "pO2_mbar": 0.0,
                  "stage3_product_purity": 0.999, "stage3_instantaneous_purity": 0.99}}


@pytest.mark.parametrize(("value", "suffix"), [
    (None, "is required"), ("", "is required"),
    (True, "must be numeric"), ("bad", "must be numeric"),
    ("nan", "must be finite"), ("inf", "must be finite"),
    (-1, "must be >= 0"),
])
def test_runtime_override_numeric_error_pin(value, suffix):
    from simulator.campaigns import CampaignManager

    # pO2 admission is the pressure owner. The web boundary surfaces that
    # text. ``suffix`` is the prose this node used before the reason code:
    # None and "" are not_numeric, and the strings "nan" and "inf" are
    # not declared scalars, so they are not_numeric rather than nonfinite.
    del suffix
    with pytest.raises(ValueError) as owner:
        CampaignManager.validate_runtime_campaign_overrides(
            {"C4": {"pO2_mbar": value}}
        )
    with pytest.raises(web_events.InputValidationError) as caught:
        web_events._coerce_runtime_campaign_overrides({"C4": {"pO2_mbar": value}})
    assert str(caught.value) == str(owner.value)


@pytest.mark.parametrize("field", ["stage3_product_purity", "stage3_instantaneous_purity"])
@pytest.mark.parametrize(
    ("value", "message"),
    [
        (0, "must be in (0, 1]"),
        (1.0000001, "must be in (0, 1]"),
        (1.5, "must be in (0, 1]"),
        (True, "must be numeric"),
        (float("nan"), "must be finite"),
        ("not-a-number", "must be numeric"),
    ],
)
def test_runtime_override_purity_refusal_is_qualified(field, value, message):
    with pytest.raises(web_events.InputValidationError) as caught:
        web_events._coerce_runtime_campaign_overrides({"C4": {field: value}})
    assert str(caught.value) == f"runtime_campaign_overrides.C4.{field} {message}"


@pytest.mark.parametrize("field", ["stage3_product_purity", "stage3_instantaneous_purity"])
@pytest.mark.parametrize("value", [0.0001, 1.0])
def test_runtime_override_purity_accepts_open_lower_and_closed_upper_end(field, value):
    assert web_events._coerce_runtime_campaign_overrides({"C4": {field: value}}) == {
        "C4": {field: value},
    }


@pytest.mark.parametrize("route", ["divert", "through", "garbage"])
def test_web_start_and_replay_stage3_route(monkeypatch, route):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)
    payload = {
        "backend": "internal-analytical", "feedstock": "lunar_mare_low_ti",
        "mass_kg": 1, "speed": 0, "track": "pyrolysis",
        "runtime_campaign_overrides": {"C2A_staged": {"stage3_route": route}},
    }
    try:
        for _ in range(2):
            client.emit("start_simulation", payload)
            statuses = [event["args"][0] for event in client.get_received()
                        if event["name"] == "simulation_status"]
            assert statuses
            if route == "garbage":
                assert statuses[-1]["status"] == "error"
                assert statuses[-1]["message"] == (
                    "runtime_campaign_overrides.C2A_staged.stage3_route "
                    "must be divert or through"
                )
                assert set(_simulations) == before
            else:
                assert statuses[-1]["status"] == "started", statuses
                sid, = set(_simulations) - before
                state, _ = _current_simulation_state(sid)
                overrides = {"C2A_staged": {"stage3_route": route}}
                assert state["recipe_inputs"]["runtime_campaign_overrides"] == overrides
                assert state["session"].simulator.campaign_mgr.overrides == overrides
                # Replay the JSON-serialized startup identity retained by the web.
                payload = json.loads(json.dumps(state["recipe_inputs"]))
                _clear_simulation_state(sid)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_product_story_bucket_omits_species_rounded_to_zero() -> None:
    bucket = web_events._product_story_bucket({"Fe": 3e-13})

    assert bucket["species_kg"] == {}
    assert bucket["class_total_kg"] == 0.0


def test_product_story_keeps_partial_flag_with_numeric_total():
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    excluded = [{
        "species": "Si",
        "account": "process.cleaned_melt",
        "reason": "missing LJ row",
        "upper_bound_kg": "unbounded",
    }]
    estimated_contributions = [{
        "species": "SiO",
        "account": "process.cleaned_melt",
        "authority": "status_bearing",
        "reason": "estimated carrier row",
    }]
    story = web_events._product_story_payload(
        sim,
        terminal_rump_by_species={},
        classification={
            "ingots_metals": {
                "status": "partial",
                "excluded": excluded,
                "estimated_contributions": estimated_contributions,
                "flag": {"status": "partial", "reason": "missing LJ row"},
            }
        },
        account_kg={},
        extracted_projection={
            "metal_ingots": {"Fe": 1.0},
            "glass": {},
            "captured_volatiles": {},
            "off_spec_condensate": {},
            "oxygen": {"O2": 0.0},
            "oxygen_partition": {"stored": 0.0, "vented": 0.0},
        },
    )
    assert story["metal_ingots"]["class_total_kg"] == 1.0
    assert story["metal_ingots"]["status"] == "partial"
    assert story["metal_ingots"]["excluded"] == excluded
    assert story["metal_ingots"]["estimated_contributions"] == (
        estimated_contributions
    )


def test_product_story_keeps_estimates_for_available_class():
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    estimated_contributions = [{
        "species": "SiO",
        "account": "process.cleaned_melt",
        "authority": "extrapolated",
        "reason": "estimated carrier row",
    }]
    story = web_events._product_story_payload(
        sim,
        terminal_rump_by_species={},
        classification={
            "ingots_metals": {
                "status": "available",
                "estimated_contributions": estimated_contributions,
            }
        },
        account_kg={},
        extracted_projection={
            "metal_ingots": {"Fe": 1.0},
            "glass": {},
            "captured_volatiles": {},
            "off_spec_condensate": {},
            "oxygen": {"O2": 0.0},
            "oxygen_partition": {"stored": 0.0, "vented": 0.0},
        },
    )

    assert story["metal_ingots"]["class_total_kg"] == 1.0
    assert story["metal_ingots"]["estimated_contributions"] == (
        estimated_contributions
    )


def test_product_story_rump_composition_keeps_partial_flag_and_exclusion():
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    excluded = [{
        "species": "Si",
        "account": "process.cleaned_melt",
        "reason": "missing LJ row",
        "upper_bound_kg": "unbounded",
    }]
    rump_species = {"Al2O3": 542.0, "SiO2": 457.0}
    story = web_events._product_story_payload(
        sim,
        terminal_rump_by_species=rump_species,
        classification={
            "refractory_ceramic_rump": {
                "status": "partial",
                "availability_flag": {
                    "status": "partial",
                    "reason": "missing LJ row",
                },
                "excluded": excluded,
                "rump_silicate_residual_kg": 457.0,
            }
        },
        account_kg={},
        extracted_projection={
            "metal_ingots": {},
            "glass": {},
            "captured_volatiles": {},
            "off_spec_condensate": {},
            "oxygen": {"O2": 0.0},
            "oxygen_partition": {"stored": 0.0, "vented": 0.0},
        },
    )

    assert story["refractory_ceramic"]["class_total_kg"] == 542.0
    assert story["refractory_ceramic"]["status"] == "partial"
    assert story["refractory_ceramic"]["excluded"] == excluded
    assert story["terminal_residue"]["silicate_residual_kg"] == 457.0
    assert story["terminal_residue"]["status"] == "partial"
    assert story["terminal_residue"]["excluded"] == excluded


def _identified_socket_client(app):
    http_client = app.test_client()
    assert http_client.get("/").status_code == 200
    client = app_module.socketio.test_client(
        app,
        flask_test_client=http_client,
    )
    original_emit = client.emit

    def emit_current_protocol(event, *args, **kwargs):
        if event in {"start_simulation", "resume_simulation"}:
            payload = args[0] if args else {}
            if isinstance(payload, dict):
                payload = {**payload, "payload_version": 4}
                args = (payload, *args[1:]) if args else (payload,)
            elif event == "resume_simulation" and not args:
                args = ({"payload_version": 4},)
        return original_emit(event, *args, **kwargs)

    client.emit = emit_current_protocol
    return client


def test_socket_start_rejects_missing_protocol_version_with_reload_message():
    app = app_module.create_app()
    http_client = app.test_client()
    assert http_client.get("/").status_code == 200
    client = app_module.socketio.test_client(app, flask_test_client=http_client)
    before = set(_simulations)
    try:
        client.emit("start_simulation", {
            "backend": "internal-analytical",
            "feedstock": "lunar_mare_low_ti",
            "mass_kg": 1000,
            "speed": 0,
        })
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "client_protocol_version_mismatch"
        assert statuses[-1]["reload_required"] is True
        assert "Reload this page" in statuses[-1]["message"]
        assert set(_simulations) == before
    finally:
        client.disconnect()


def test_socket_start_accepts_current_protocol_version(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    before = set(_simulations)
    try:
        client.emit("start_simulation", {
            "payload_version": 4,
            "backend": "internal-analytical",
            "feedstock": "lunar_mare_low_ti",
            "mass_kg": 1000,
            "speed": 0,
        })
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["status"] == "started"
        assert statuses[-1].get("error_type") is None
        assert len(set(_simulations) - before) == 1
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_socket_resume_rejects_missing_protocol_version_with_reload_message():
    app = app_module.create_app()
    http_client = app.test_client()
    assert http_client.get("/").status_code == 200
    client = app_module.socketio.test_client(app, flask_test_client=http_client)
    try:
        client.emit("resume_simulation")
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "client_protocol_version_mismatch"
        assert statuses[-1]["reload_required"] is True
        assert "Reload this page" in statuses[-1]["message"]
    finally:
        client.disconnect()


def _tag_with_id(source: str, element_id: str) -> str:
    match = re.search(
        r'<(?:input|select)\b(?=[^>]*\bid="' + re.escape(element_id) + r'")[^>]*>',
        source,
    )
    assert match is not None, element_id
    return match.group(0)


def _assert_recipe_defining_marker(source: str, element_id: str) -> None:
    assert "recipe-defining-control" in _tag_with_id(source, element_id)


def _sim_with_mass_balance_snapshot(error_pct, category=None):
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    setpoints = load_config_bundle().setpoints
    setpoints["campaigns"] = {}
    sim = PyrolysisSimulator(
        backend,
        setpoints,
        {
            "s_type": {
                "label": "S type",
                "composition_wt_pct": {
                    "SiO2": 51.5,
                    "FeO": 13.0,
                    "MgO": 34.0,
                },
                "bulk_additions": {
                    "metallic_FeNi_wt_pct": 15.0,
                },
            }
        },
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("s_type")
    snapshot = sim._make_snapshot()
    snapshot.mass_balance_error_pct = error_pct
    if category is not None:
        setattr(snapshot, "mass_balance_error_category", category)
    return sim, snapshot


def _producer_backed_redox_per_hour_summary() -> dict[str, object]:
    root = Path(__file__).resolve().parents[1]
    setpoints = yaml.safe_load((root / "data/setpoints.yaml").read_text())
    setpoints.setdefault("chemistry_kernel", {})["allow_fallback_vapor"] = True
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        setpoints,
        yaml.safe_load((root / "data/feedstocks.yaml").read_text()),
        yaml.safe_load((root / "data/vapor_pressures.yaml").read_text()),
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
    sim.start_campaign(CampaignPhase.C0)
    snapshot = sim.step()
    return build_per_hour_summary(sim, snapshot, include_fe_redox_split=True)


def _set_nested(mapping, path, value):
    target = mapping
    for key in path[:-1]:
        target = target[key]
    if value is _DELETE:
        target.pop(path[-1], None)
    else:
        target[path[-1]] = value


def _install_recipe_endpoint_state(sid: str) -> None:
    _simulations[sid] = {
        "running": False,
        "paused": False,
        "run_id": "recipe-endpoint-test",
        "recipe_inputs": {
            "feedstock": "lunar_mare_low_ti",
            "mass_kg": 1000.0,
            "track": "pyrolysis",
            "runtime_campaign_overrides": {
                "C4": {
                    "pO2_mbar": 0.2,
                    "hold_temp_C": 1600.0,
                    "max_hours": 24.0,
                    "ramp_rate": 10.0,
                }
            },
            "c4_max_temp_C": 1670.0,
            "furnace_max_T_C": 1800.0,
            "c5_enabled": False,
            "mre_target_species": "",
            "mre_max_voltage_V": 0.0,
            "additives_kg": {"Na": 0.0, "K": 0.0, "Mg": 0.0},
            "furnace_material_id": "",
        },
        "setpoints_patch": {},
        "last_recipe_capture": {
            "tick": {
                "hour": 1,
                "campaign": "C4",
                "pO2_mbar": 0.2,
                "p_total_mbar": 10.0,
                "oxygen_kg": 4.5,
                "energy_electrical_plus_evaporation_cumulative_kWh": 12.25,
                "energy_scope": "electrical_plus_known_evaporation_enthalpy",
                "furnace_heat_status": "partial",
                "mass_balance_error_pct": 0.0,
                "process_buckets_kg": {
                    "metal_alloy": {"Fe": 2.0, "Mg": 0.5},
                    "terminal_slag": {"SiO2": 10.0},
                },
            },
            "per_hour_summary": {
                "wall_deposit_cumulative_kg": {
                    "stage_1_to_stage_2": {"SiO": 0.01}
                },
            },
        },
        "last_completion_payload": {
            "oxygen_kg": 4.5,
            "energy_electrical_plus_evaporation_kWh": 12.25,
            "energy_scope": "electrical_plus_known_evaporation_enthalpy",
            "furnace_heat_status": "partial",
            "mass_balance_error_pct": 0.0,
            "terminal_rump_kg": 10.0,
            "products": {"glass": 3.0},
        },
    }
    _sim_locks[sid] = threading.Lock()


def _recipe_metadata(title: str, campaign: str = "C4") -> dict[str, object]:
    return {
        "title": title,
        "feedstock": "lunar_mare_low_ti",
        "campaign": campaign,
        "headline_recipe": {
            "feedstock": "lunar_mare_low_ti",
            "campaign": campaign,
            "temperature_ladder": [],
        },
        "headline_results": {
            "oxygen_kg": 0.0,
            "energy_kWh": 0.0,
            "wall_deposit_kg": 0.0,
        },
    }


def _force_socketio_internal_analytical(monkeypatch) -> list[tuple[object, tuple, dict]]:
    captured_tasks: list[tuple[object, tuple, dict]] = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    return captured_tasks


def test_socketio_ledger_api_is_byte_identical_read_only(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    before_sids = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        new_sids = set(_simulations) - before_sids
        assert len(new_sids) == 1
        sid = new_sids.pop()
        ledger = _simulations[sid]["session"].simulator.atom_ledger
        before = json.dumps(ledger.close_report(), sort_keys=True).encode()

        response = client.emit(
            "ledger_api",
            {"resource": "account", "account": "process.cleaned_melt"},
            callback=True,
        )

        after = json.dumps(ledger.close_report(), sort_keys=True).encode()
        assert response["account"] == "process.cleaned_melt"
        assert response["run_id"] == _simulations[sid]["run_id"]
        assert after == before
    finally:
        client.disconnect()
        for sid in set(_simulations) - before_sids:
            _clear_simulation_state(sid)


def test_recipe_save_list_load_endpoints_round_trip_without_run(
    tmp_path,
    monkeypatch,
):
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-save-sid"
    _install_recipe_endpoint_state(sid)

    try:
        response = client.post(
            "/recipes/save",
            json={"sid": sid, "title": "<img src=x onerror=alert(1)>"},
        )
        assert response.status_code == 200, response.get_json()
        saved = response.get_json()
        saved_path = tmp_path / f"{saved['name']}.yaml"
        assert saved_path.exists()

        metadata = read_recipe_metadata(saved_path)
        assert metadata["title"] == "<img src=x onerror=alert(1)>"
        assert metadata["headline_recipe"]["feedstock"] == "lunar_mare_low_ti"
        assert metadata["headline_results"]["oxygen_kg"] == pytest.approx(4.5)
        patch = load_recipe_patch(saved_path)
        assert patch["campaigns"]["C4"]["temp_range_C"] == pytest.approx(
            [1600.0, 1670.0]
        )

        output_path = tmp_path / "run.json"
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "simulator.runner",
                "--feedstock",
                "lunar_mare_low_ti",
                "--campaign",
                "C4",
                "--hours",
                "1",
                "--recipe",
                str(saved_path),
                "--allow-fallback-vapor",
                "--started-at-utc",
                "2026-05-15T00:00:00Z",
                "--kernel-commit-sha",
                "recipe-ui-test",
                "--output",
                str(output_path),
            ],
            cwd=_REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert json.loads(output_path.read_text(encoding="utf-8"))["status"] == "ok"

        def reject_run_load(*args, **kwargs):
            raise AssertionError("list must not load or run recipes")

        monkeypatch.setattr(web_routes, "load_recipe_patch", reject_run_load)
        listed = client.get("/recipes")
        assert listed.status_code == 200
        recipes = listed.get_json()
        assert recipes == [{
            "name": saved["name"],
            "title": "<img src=x onerror=alert(1)>",
            "summary": (
                "lunar_mare_low_ti | C4 | O2 4.5 kg | "
                "electrical+evap partial 12.25 kWh | wall deposit 0.01 kg"
            ),
        }]
        monkeypatch.setattr(web_routes, "load_recipe_patch", load_recipe_patch)

        load_sid = "recipe-load-sid"
        _simulations[load_sid] = {"running": False, "run_id": "load-test"}
        _sim_locks[load_sid] = threading.Lock()
        loaded = client.post(
            "/recipes/load",
            json={"sid": load_sid, "name": saved["name"]},
        )
        assert loaded.status_code == 200, loaded.get_json()
        payload = loaded.get_json()
        assert payload["applied_to_session"] is True
        assert payload["controls"]["lever_campaign"] == "C4"
        assert _simulations[load_sid]["setpoints_patch"] == patch
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_loaded_recipe_start_applies_restored_runtime_levers(
    tmp_path,
    monkeypatch,
):
    loaded_patch = {
        "campaigns": {
            "C4": {
                "temp_range_C": [1585.0, 1595.0],
                "pO2_mbar_default": 0.1,
                "p_total_mbar_default": 0.1,
            }
        }
    }
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    cost_parameters["parameters"]["solar_heat_cost_per_kWh"]["value"] = 0.07
    cost_parameters["provenance"] = {
        "source": "test optimizer winner",
        "defaults_applied": False,
    }
    write_recipe_patch(
        tmp_path / "loaded-c4.yaml",
        {"cost_parameters": cost_parameters, **loaded_patch},
        metadata=_recipe_metadata("Loaded C4", "C4"),
    )
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    socket_sids_before = set(web_events._socket_client_ids)
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    socket_sid = (set(web_events._socket_client_ids) - socket_sids_before).pop()
    loaded = app.test_client().post(
        "/recipes/load",
        json={"name": "loaded-c4", "sid": socket_sid},
    )
    assert loaded.status_code == 200, loaded.get_json()
    assert loaded.get_json()["cost_parameters"]["parameters"][
        "electricity_cost_per_kWh"
    ]["value"] == 12.0
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "c4_max_temp_C": 1670.0,
                "setpoints_patch": loaded.get_json()["setpoints_patch"],
                "runtime_campaign_overrides": {
                    "C4": {
                        "pO2_mbar": 0.2,
                        "hold_temp_C": 1600.0,
                    }
                },
                "cost_parameters": loaded.get_json()["cost_parameters"],
                "cost_parameters_recipe_name": loaded.get_json()["name"],
            },
        )
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]
        assert statuses
        assert any(s.get("status") == "started" for s in statuses)
        apply_notices = [
            s
            for s in statuses
            if s.get("notice_type") == "cost_parameters_from_submission"
        ]
        assert len(apply_notices) == 1
        assert apply_notices[0]["recipe_name"] == "loaded-c4"
        assert apply_notices[0]["message"] == (
            "Applying cost parameters from submission (recipe loaded-c4)."
        )

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        sim = state["session"].simulator
        assert state["recipe_inputs"]["runtime_campaign_overrides"] == {
            "C4": {"pO2_mbar": 0.2, "hold_temp_C": 1600.0}
        }
        assert sim.campaign_mgr.overrides["C4"] == {
            "pO2_mbar": 0.2,
            "hold_temp_C": 1600.0,
        }
        assert sim.campaign_mgr.c4_max_temp_C == pytest.approx(1595.0)
        assert sim.setpoints["campaigns"]["C4"]["temp_range_C"] == pytest.approx(
            [1585.0, 1595.0]
        )
        assert state["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 12.0
        assert state["cost_parameters"]["parameters"][
            "solar_heat_cost_per_kWh"
        ]["value"] == 0.07
    finally:
        client.disconnect()
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_load_omits_cost_parameters_when_recipe_carries_none(tmp_path):
    recipe_path = tmp_path / "legacy-no-costs.yaml"
    recipe_path.write_text(
        yaml.safe_dump(
            {
                "metadata": _recipe_metadata("Legacy no costs", "C4"),
                "campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path

    loaded = app.test_client().post(
        "/recipes/load",
        json={"name": recipe_path.stem},
    )

    assert loaded.status_code == 200, loaded.get_json()
    assert "cost_parameters" not in loaded.get_json()


def test_failed_start_does_not_consume_submission_recipe_costs(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)
    costs = default_cost_parameters_block()
    costs["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    payload = {
        "backend": "internal-analytical",
        "feedstock": "lunar_mare_low_ti",
        "mass_kg": 0,
        "speed": 0,
        "track": "pyrolysis",
        "cost_parameters": costs,
        "cost_parameters_recipe_name": "retry-prices",
    }

    try:
        client.emit("start_simulation", payload)
        failed = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert any(status.get("status") == "error" for status in failed)
        assert set(_simulations) == before

        payload["mass_kg"] = 1000
        client.emit("start_simulation", payload)
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert any(status.get("status") == "started" for status in statuses)
        notice = next(
            status
            for status in statuses
            if status.get("notice_type") == "cost_parameters_from_submission"
        )
        assert notice["recipe_name"] == "retry-prices"
        sid = (set(_simulations) - before).pop()
        assert _simulations[sid]["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 12.0
    finally:
        client.disconnect()
        for active_sid in list(set(_simulations) - before):
            _clear_simulation_state(active_sid)


def test_recipe_load_patch_does_not_mutate_active_cost_identity(
    monkeypatch,
):
    sid = "active-recipe-load-sid"
    original_costs = default_cost_parameters_block()
    emitted = []
    socketio = SimpleNamespace(
        emit=lambda event, payload, **kwargs: emitted.append((event, payload, kwargs))
    )
    monkeypatch.setattr(web_events, "_registered_socketio", socketio)
    _simulations[sid] = {
        "running": True,
        "run_id": "active-run-cost-identity",
        "cost_parameters": copy.deepcopy(original_costs),
    }
    _sim_locks[sid] = threading.Lock()

    try:
        applied = web_events.apply_loaded_recipe_patch_to_state(
            sid,
            {"campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}}},
        )

        assert applied is True
        assert _simulations[sid]["cost_parameters"] == original_costs
        assert emitted == []

        web_events.apply_loaded_recipe_patch_to_state(
            sid,
            {"campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}}},
        )
        assert _simulations[sid]["cost_parameters"] == original_costs
        assert emitted == []
    finally:
        _clear_simulation_state(sid)


def test_submission_recipe_costs_survive_control_edit_and_apply_on_submit(
    tmp_path,
    monkeypatch,
):
    """Loaded recipe prices must apply even when setpoints were edited."""
    loaded_patch = {
        "campaigns": {
            "C4": {
                "temp_range_C": [1585.0, 1595.0],
                "pO2_mbar_default": 0.1,
            }
        }
    }
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    cost_parameters["parameters"]["solar_heat_cost_per_kWh"]["value"] = 0.07
    cost_parameters["provenance"] = {
        "source": "test recipe cost identity",
        "defaults_applied": False,
    }
    write_recipe_patch(
        tmp_path / "priced-c4.yaml",
        {"cost_parameters": cost_parameters, **loaded_patch},
        metadata=_recipe_metadata("Priced C4", "C4"),
    )
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    socket_sids_before = set(web_events._socket_client_ids)
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    socket_sid = (set(web_events._socket_client_ids) - socket_sids_before).pop()
    before = set(_simulations)

    try:
        loaded = app.test_client().post(
            "/recipes/load",
            json={"name": "priced-c4", "sid": socket_sid},
        )
        assert loaded.status_code == 200, loaded.get_json()
        loaded_payload = loaded.get_json()
        assert loaded_payload["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 12.0

        # Operator edits a control → setpoints no longer match the loaded recipe.
        edited_patch = copy.deepcopy(loaded_payload["setpoints_patch"])
        edited_patch["campaigns"]["C4"]["temp_range_C"] = [1600.0, 1660.0]

        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": edited_patch,
                "cost_parameters": loaded_payload["cost_parameters"],
                "cost_parameters_recipe_name": loaded_payload["name"],
            },
        )
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]
        assert any(s.get("status") == "started" for s in statuses)
        apply_notices = [
            s
            for s in statuses
            if s.get("notice_type") == "cost_parameters_from_submission"
        ]
        assert len(apply_notices) == 1
        notice = apply_notices[0]
        assert notice["status"] == "recipe_cost_parameters_applied"
        assert notice["recipe_name"] == "priced-c4"
        assert notice["message"] == (
            "Applying cost parameters from submission (recipe priced-c4)."
        )

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        assert state["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 12.0
        assert state["cost_parameters"]["parameters"][
            "solar_heat_cost_per_kWh"
        ]["value"] == 0.07
    finally:
        client.disconnect()
        for active_sid in list(set(_simulations) - before):
            _clear_simulation_state(active_sid)


def test_submission_recipe_costs_apply_into_artifact_cost_block(
    tmp_path,
    monkeypatch,
):
    """End-to-end: client-carried recipe prices reach the artifact."""
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    cost_parameters["parameters"]["solar_heat_cost_per_kWh"]["value"] = 0.07
    write_recipe_patch(
        tmp_path / "artifact-priced.yaml",
        {
            "cost_parameters": cost_parameters,
            "campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}},
        },
        metadata=_recipe_metadata("Artifact Priced", "C4"),
    )
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    captured_payloads = []

    def capture_persist(runner_payload, _run_id, *, store):
        assert store is not None
        captured_payloads.append(copy.deepcopy(runner_payload))
        return {"execution_status": "ok"}

    monkeypatch.setattr(web_events, "persist_run_artifact", capture_persist)
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {})
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    socket_sids_before = set(web_events._socket_client_ids)
    client = _identified_socket_client(app)
    client.get_received()
    socket_sid = (set(web_events._socket_client_ids) - socket_sids_before).pop()
    before = set(_simulations)

    try:
        loaded = app.test_client().post(
            "/recipes/load",
            json={"name": "artifact-priced", "sid": socket_sid},
        )
        assert loaded.status_code == 200, loaded.get_json()
        loaded_payload = loaded.get_json()
        edited_patch = {
            "campaigns": {"C4": {"temp_range_C": [1610.0, 1670.0]}},
        }
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": edited_patch,
                "cost_parameters": loaded_payload["cost_parameters"],
                "cost_parameters_recipe_name": loaded_payload["name"],
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert any(
            s.get("notice_type") == "cost_parameters_from_submission"
            for s in statuses
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        state["session"] = SimpleNamespace(
            simulator=SimpleNamespace(_poisoned_hour=None),
            is_complete=lambda: True,
            result_document=lambda: _terminal_runner_document("ok"),
        )
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)
        assert len(captured_payloads) == 1
        captured_costs = captured_payloads[0]["cost_parameters"]["parameters"]
        assert captured_costs["electricity_cost_per_kWh"]["value"] == 12.0
        assert captured_costs["solar_heat_cost_per_kWh"]["value"] == 0.07
    finally:
        client.disconnect()
        for active_sid in list(set(_simulations) - before):
            _clear_simulation_state(active_sid)


def test_second_recipe_load_response_replaces_tab_submission_cost_identity(
    tmp_path, monkeypatch
):
    costs_a = default_cost_parameters_block()
    costs_a["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    costs_b = default_cost_parameters_block()
    costs_b["parameters"]["electricity_cost_per_kWh"]["value"] = 3.5
    write_recipe_patch(
        tmp_path / "recipe-a.yaml",
        {
            "cost_parameters": costs_a,
            "campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}},
        },
        metadata=_recipe_metadata("Recipe A", "C4"),
    )
    write_recipe_patch(
        tmp_path / "recipe-b.yaml",
        {
            "cost_parameters": costs_b,
            "campaigns": {"C4": {"temp_range_C": [1600.0, 1610.0]}},
        },
        metadata=_recipe_metadata("Recipe B", "C4"),
    )
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    socket_sids_before = set(web_events._socket_client_ids)
    client = _identified_socket_client(app)
    client.get_received()
    socket_sid = (set(web_events._socket_client_ids) - socket_sids_before).pop()
    before = set(_simulations)

    try:
        load_a = app.test_client().post(
            "/recipes/load",
            json={"name": "recipe-a", "sid": socket_sid},
        )
        assert load_a.status_code == 200, load_a.get_json()
        assert load_a.get_json()["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 12.0

        load_b = app.test_client().post(
            "/recipes/load",
            json={"name": "recipe-b", "sid": socket_sid},
        )
        assert load_b.status_code == 200, load_b.get_json()
        loaded_b = load_b.get_json()
        assert loaded_b["name"] == "recipe-b"
        assert loaded_b["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 3.5

        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                # Deliberately different setpoints than either recipe.
                "setpoints_patch": {
                    "campaigns": {"C4": {"temp_range_C": [1620.0, 1630.0]}},
                },
                "cost_parameters": loaded_b["cost_parameters"],
                "cost_parameters_recipe_name": loaded_b["name"],
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        apply_notices = [
            s
            for s in statuses
            if s.get("notice_type") == "cost_parameters_from_submission"
        ]
        assert len(apply_notices) == 1
        assert apply_notices[0]["recipe_name"] == "recipe-b"
        sid = (set(_simulations) - before).pop()
        assert _simulations[sid]["cost_parameters"]["parameters"][
            "electricity_cost_per_kWh"
        ]["value"] == 3.5
    finally:
        client.disconnect()
        for active_sid in list(set(_simulations) - before):
            _clear_simulation_state(active_sid)


def test_recipe_load_does_not_create_ambient_cross_tab_cost_identity(
    tmp_path, monkeypatch
):
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    write_recipe_patch(
        tmp_path / "clear-me.yaml",
        {
            "cost_parameters": cost_parameters,
            "campaigns": {"C4": {"temp_range_C": [1585.0, 1595.0]}},
        },
        metadata=_recipe_metadata("Clear Me", "C4"),
    )
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    socket_sids_before = set(web_events._socket_client_ids)
    client = _identified_socket_client(app)
    client.get_received()
    socket_sid = (set(web_events._socket_client_ids) - socket_sids_before).pop()
    before = set(_simulations)

    try:
        loaded = app.test_client().post(
            "/recipes/load",
            json={"name": "clear-me", "sid": socket_sid},
        )
        assert loaded.status_code == 200, loaded.get_json()

        # A different tab/socket that does not carry the response's cost block
        # cannot inherit it through shared browser identity.
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": loaded.get_json()["setpoints_patch"],
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert any(s.get("status") == "started" for s in statuses)
        assert not any(
            s.get("notice_type") == "cost_parameters_from_submission"
            for s in statuses
        )
        sid = (set(_simulations) - before).pop()
        # No payload-carried intent: no loaded-recipe cost identity on the run.
        assert "cost_parameters" not in _simulations[sid]
    finally:
        client.disconnect()
        for active_sid in list(set(_simulations) - before):
            _clear_simulation_state(active_sid)


def test_recipe_save_serializes_resolved_staged_ladder(tmp_path):
    staged_patch = load_recipe_patch(
        _RECIPE_DIR / "c2a_staged_temperature_ladder.yaml"
    )
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-staged-save-sid"
    _install_recipe_endpoint_state(sid)
    _simulations[sid]["setpoints_patch"] = {}
    _simulations[sid]["resolved_setpoints_patch"] = copy.deepcopy(staged_patch)
    _simulations[sid]["last_recipe_capture"]["tick"]["campaign"] = "C2A_staged"

    try:
        response = client.post(
            "/recipes/save",
            json={"sid": sid, "title": "Resolved Staged Ladder"},
        )
        assert response.status_code == 200, response.get_json()
        saved_path = tmp_path / f"{response.get_json()['name']}.yaml"
        saved_patch = load_recipe_patch(saved_path)
        assert saved_patch == staged_patch

        stages = saved_patch["campaigns"]["C2A_staged"]["stages"]
        assert [
            (stage.get("target_C"), stage["ramp_rate_C_per_hr"], stage["duration_h"])
            for stage in stages
        ] == [
            (1250, 600, 4),
            (1600, 175, 3),
            (None, 150, 1),
            (1150, 600, 1),
        ]
        ladder = read_recipe_metadata(saved_path)["headline_recipe"][
            "temperature_ladder"
        ]
        assert [entry["stage"] for entry in ladder] == [
            "C2A_staged.alkali_early_fe",
            "C2A_staged.sio_window",
            "C2A_staged.fe_hot_hold",
            "C2A_staged.cool_for_na_shuttle",
        ]
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_staged_recipe_save_load_start_is_identity(
    tmp_path,
    monkeypatch,
):
    staged_patch = load_recipe_patch(
        _RECIPE_DIR / "c2a_staged_temperature_ladder.yaml"
    )
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    http_client = app.test_client()
    save_sid = "recipe-staged-identity-save-sid"
    _install_recipe_endpoint_state(save_sid)
    _simulations[save_sid]["setpoints_patch"] = {}
    _simulations[save_sid]["resolved_setpoints_patch"] = copy.deepcopy(staged_patch)
    _simulations[save_sid]["last_recipe_capture"]["tick"]["campaign"] = "C2A_staged"

    socket_client = None
    try:
        saved = http_client.post(
            "/recipes/save",
            json={"sid": save_sid, "title": "Staged Identity"},
        )
        assert saved.status_code == 200, saved.get_json()
        saved_patch = load_recipe_patch(tmp_path / f"{saved.get_json()['name']}.yaml")
        loaded = http_client.post(
            "/recipes/load",
            json={"name": saved.get_json()["name"]},
        )
        assert loaded.status_code == 200, loaded.get_json()
        assert loaded.get_json()["setpoints_patch"] == saved_patch

        socket_client = _identified_socket_client(app)
        assert socket_client.is_connected()
        socket_client.get_received()
        before = set(_simulations)
        socket_client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": loaded.get_json()["setpoints_patch"],
                "runtime_campaign_overrides": {
                    "C4": {"hold_temp_C": 1600.0, "pO2_mbar": 0.2}
                },
            },
        )
        statuses = [
            event["args"][0]
            for event in socket_client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses
        assert statuses[-1]["status"] == "started"
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        assert state["recipe_inputs"]["runtime_campaign_overrides"] == {
            "C4": {"hold_temp_C": 1600.0, "pO2_mbar": 0.2}
        }
        assert state["resolved_setpoints_patch"] == saved_patch
        assert (
            state["session"]
            .simulator
            .setpoints["campaigns"]["C2A_staged"]["stages"]
            == saved_patch["campaigns"]["C2A_staged"]["stages"]
        )
    finally:
        if socket_client is not None:
            socket_client.disconnect()
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_save_fails_loud_without_last_recipe_capture(tmp_path):
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-no-capture-sid"
    _install_recipe_endpoint_state(sid)
    _simulations[sid].pop("last_recipe_capture")

    try:
        response = client.post(
            "/recipes/save",
            json={"sid": sid, "title": "No Capture Recipe"},
        )

        assert response.status_code == 400
        assert response.mimetype == "application/json"
        assert "completed or running tick" in response.get_json()["error"]
        assert list(tmp_path.glob("*.yaml")) == []
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_save_fails_loud_on_slug_collision(tmp_path):
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-collision-sid"
    _install_recipe_endpoint_state(sid)
    existing = tmp_path / "collision-test.yaml"
    original = "sentinel: do-not-overwrite\n"
    existing.write_text(original, encoding="utf-8")

    try:
        response = client.post(
            "/recipes/save",
            json={"sid": sid, "title": "Collision Test"},
        )

        assert response.status_code == 409
        assert response.mimetype == "application/json"
        assert response.get_json()["error"] == "recipe already exists: collision-test"
        assert existing.read_text(encoding="utf-8") == original
        assert sorted(path.name for path in tmp_path.glob("*.yaml")) == [
            "collision-test.yaml"
        ]
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_xss_title_is_served_as_literal_json_and_safe_slug(tmp_path):
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-xss-title-sid"
    _install_recipe_endpoint_state(sid)
    title = "<img src=x onerror=alert(1)>"

    try:
        saved_response = client.post(
            "/recipes/save",
            json={"sid": sid, "title": title},
        )
        assert saved_response.status_code == 200, saved_response.get_json()
        assert saved_response.mimetype == "application/json"
        saved = saved_response.get_json()

        assert saved["title"] == title
        assert saved["name"] == "img-src-x-onerror-alert-1"
        assert "/" not in saved["name"]
        assert "\\" not in saved["name"]
        assert ".." not in saved["name"]

        saved_path = tmp_path / f"{saved['name']}.yaml"
        assert saved_path.exists()
        assert saved_path.resolve().parent == tmp_path.resolve()
        assert read_recipe_metadata(saved_path)["title"] == title

        listed_response = client.get("/recipes")
        assert listed_response.status_code == 200
        assert listed_response.mimetype == "application/json"
        recipes = listed_response.get_json()
        assert recipes[0]["name"] == saved["name"]
        assert recipes[0]["title"] == title
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_endpoints_fail_loud_on_bad_title_and_metadata(tmp_path):
    app = app_module.create_app()
    app.config["RECIPE_LIBRARY_DIR"] = tmp_path
    client = app.test_client()
    sid = "recipe-bad-title-sid"
    _install_recipe_endpoint_state(sid)

    try:
        bad_title = client.post(
            "/recipes/save",
            json={"sid": sid, "title": " \n "},
        )
        assert bad_title.status_code == 400
        assert "title" in bad_title.get_json()["error"]

        (tmp_path / "bad.yaml").write_text(
            "metadata:\n"
            "  title: 7\n"
            "  headline_recipe: {}\n"
            "  headline_results: {}\n"
            "furnace_max_T_C: 1800\n",
            encoding="utf-8",
        )
        bad_metadata = client.get("/recipes")
        assert bad_metadata.status_code == 500
        assert "metadata.title" in bad_metadata.get_json()["error"]
    finally:
        for active_sid in list(_simulations):
            _clear_simulation_state(active_sid)


def test_recipe_ui_uses_text_content_for_loaded_titles() -> None:
    controls = (
        _REPO_ROOT / "web/static/js/simulator-controls.js"
    ).read_text(encoding="utf-8")
    assert "option.textContent" in controls
    assert "titleEl.textContent" in controls
    assert "summaryEl.textContent" in controls
    assert "innerHTML" not in controls
    assert "payload.setpoints_patch = loadedRecipePatch" in controls
    assert (
        "payload.runtime_campaign_overrides = buildRuntimeCampaignOverrides()"
        in controls
    )
    assert "clearLoadedRecipeForManualEdit" in controls


def test_loaded_recipe_dom_controls_reach_start_payload() -> None:
    controls_path = _REPO_ROOT / "web/static/js/simulator-controls.js"
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
function functionSource(name) {
    const start = source.indexOf(`function ${name}(`);
    if (start < 0) throw new Error(`missing function ${name}`);
    const open = source.indexOf('{', start);
    let depth = 0;
    for (let i = open; i < source.length; i += 1) {
        if (source[i] === '{') depth += 1;
        if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
    }
    throw new Error(`unterminated function ${name}`);
}
const elements = Object.fromEntries([
    'lever-campaign', 'lever-po2-mbar', 'lever-pn2-mbar',
    'lever-stage-temp', 'lever-stage-duration', 'lever-stage-ramp',
    'c4-max-temp', 'feedstock-select', 'batch-mass', 'engine-select',
    'furnace-material', 'add-na', 'add-k', 'add-mg', 'add-ca', 'add-c',
    'carrier-gas',
].map(id => [id, {id, value: '', dataset: {}}]));
elements['carrier-gas'].value = 'N2';
const leverFields = {
    'lever-po2-mbar': 'pO2_mbar',
    'lever-pn2-mbar': 'p_total_mbar',
    'lever-stage-temp': 'hold_temp_C',
    'lever-stage-duration': 'max_hours',
    'lever-stage-ramp': 'ramp_rate',
};
for (const [id, field] of Object.entries(leverFields)) elements[id].dataset.field = field;
const context = {
    document: {
        getElementById: id => elements[id] || null,
        querySelectorAll: selector => selector === '.recipe-lever[data-field]'
            ? Object.keys(leverFields).map(id => elements[id]) : [],
        querySelector: () => null,
    },
    updateMreFields: () => {},
    updateKnudsenIndicator: () => {},
    updateLeverWarning: () => {},
    console,
};
vm.createContext(context);
vm.runInContext([
    functionSource('selectedLeverCampaign'),
    functionSource('selectedCarrierGas'),
    functionSource('buildRuntimeCampaignOverrides'),
    functionSource('setRadioValue'),
    functionSource('applyLoadedRecipeControls'),
    functionSource('applyLoadedRecipeStartIdentity'),
    functionSource('updateCarrierGasDisplayConfig'),
    'let loadedRecipePatch = null;',
    'let loadedRecipeCostParameters = null;',
    'let loadedRecipeCostRecipeName = null;',
].join('\n'), context);
vm.runInContext(`
document.getElementById('carrier-gas').value = 'N2';
applyLoadedRecipeControls({
    lever_campaign: 'C4', pO2_mbar: 0.12, p_total_mbar: 0.12,
    stage_temp_C: 1600, stage_duration_h: 7.5, stage_ramp_C_per_h: 22,
    runtime_campaign_overrides: {C2A: {carrier_gas: 'Kr'}}
});
const carrierAfterLoad = document.getElementById('carrier-gas').value;
loadedRecipePatch = {campaigns: {C4: {temp_range_C: [1600, 1660]}}};
loadedRecipeCostParameters = {schema_version: 'optimize-costs-v1', parameters: {}};
loadedRecipeCostRecipeName = 'tab-local-prices';
const payload = {};
applyLoadedRecipeStartIdentity(payload);
const changedPayload = {};
document.getElementById('carrier-gas').value = 'N2';
applyLoadedRecipeStartIdentity(changedPayload);
console.log(JSON.stringify({
    carrierAfterLoad,
    payload,
    changedPayload,
}));
`, context);
"""
    completed = subprocess.run(
        ["node", "-", str(controls_path)],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["carrierAfterLoad"] == "Kr"
    assert result["payload"] == {
        "setpoints_patch": {"campaigns": {"C4": {"temp_range_C": [1600, 1660]}}},
        "cost_parameters": {
            "schema_version": "optimize-costs-v1",
            "parameters": {},
        },
        "cost_parameters_recipe_name": "tab-local-prices",
        "runtime_campaign_overrides": {
            "C4": {
                "pO2_mbar": 0.12,
                "p_total_mbar": 0.12,
                "hold_temp_C": 1600,
                "max_hours": 7.5,
                "ramp_rate": 22,
            },
            "C2A": {"carrier_gas": "Kr"},
            "C2A_staged": {"carrier_gas": "Kr"},
        },
    }
    assert result["changedPayload"]["setpoints_patch"] == result["payload"][
        "setpoints_patch"
    ]
    assert result["changedPayload"]["cost_parameters"] == result["payload"][
        "cost_parameters"
    ]
    assert result["changedPayload"]["cost_parameters_recipe_name"] == (
        result["payload"]["cost_parameters_recipe_name"]
    )
    assert result["changedPayload"]["runtime_campaign_overrides"]["C2A"][
        "carrier_gas"
    ] == "N2"
    assert result["changedPayload"]["runtime_campaign_overrides"][
        "C2A_staged"
    ]["carrier_gas"] == "N2"
    assert result["changedPayload"]["runtime_campaign_overrides"]["C4"] == (
        result["payload"]["runtime_campaign_overrides"]["C4"]
    )


def test_recipe_cost_intent_is_tab_local_replaceable_and_clearable() -> None:
    controls_path = _REPO_ROOT / "web/static/js/simulator-controls.js"
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
function functionSource(name) {
    const start = source.indexOf(`function ${name}(`);
    const open = source.indexOf('{', start);
    let depth = 0;
    for (let i = open; i < source.length; i += 1) {
        if (source[i] === '{') depth += 1;
        if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
    }
    throw new Error(`missing function ${name}`);
}
function tab() {
    const context = {buildRuntimeCampaignOverrides: () => ({}), status: ''};
    vm.createContext(context);
    vm.runInContext([
        functionSource('applyLoadedRecipeStartIdentity'),
        functionSource('clearLoadedRecipeForManualEdit'),
        'function setStatusText(message) { status = message; }',
        'let loadedRecipePatch = null;',
        'let loadedRecipeCostParameters = null;',
        'let loadedRecipeCostRecipeName = null;',
    ].join('\n'), context);
    return context;
}
const tabA = tab();
const tabB = tab();
vm.runInContext(`
loadedRecipeCostParameters = {schema_version: 'a', parameters: {}};
loadedRecipeCostRecipeName = 'recipe-a';
`, tabA);
const firstA = vm.runInContext('applyLoadedRecipeStartIdentity({})', tabA);
const untouchedB = vm.runInContext('applyLoadedRecipeStartIdentity({})', tabB);
vm.runInContext(`
loadedRecipeCostParameters = {schema_version: 'b', parameters: {}};
loadedRecipeCostRecipeName = 'recipe-b';
`, tabA);
const replacedA = vm.runInContext('applyLoadedRecipeStartIdentity({})', tabA);
vm.runInContext('clearLoadedRecipeForManualEdit()', tabA);
const clearedA = vm.runInContext('applyLoadedRecipeStartIdentity({})', tabA);
console.log(JSON.stringify({firstA, untouchedB, replacedA, clearedA, status: tabA.status}));
"""
    completed = subprocess.run(
        ["node", "-", str(controls_path)],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["firstA"]["cost_parameters_recipe_name"] == "recipe-a"
    assert "cost_parameters" not in result["untouchedB"]
    assert result["replacedA"]["cost_parameters_recipe_name"] == "recipe-b"
    assert "cost_parameters" not in result["clearedA"]
    assert result["status"] == "Recipe edited; loaded recipe prices cleared"


def test_recipe_ui_renders_per_hour_redox_summary_payload_keys() -> None:
    controls = (
        _REPO_ROOT / "web/static/js/simulator-controls.js"
    ).read_text(encoding="utf-8")
    simulator_template = (
        _REPO_ROOT / "web/templates/simulator.html"
    ).read_text(encoding="utf-8")

    assert "renderRedoxSummary(lastRecipeSummary)" in controls
    redox_markup = simulator_template.split('<div id="redox-card"', 1)[1].split(
        "<!-- Gas Train Status -->",
        1,
    )[0]
    assert "Melt Fe Redox Diagnostics" in redox_markup
    assert "Diagnostic ferric/ferrous speciation" in redox_markup
    assert "CERTIFIED" not in redox_markup
    for payload_key in (
        "fe_redox_split",
        "fO2_log",
        "fe3_over_sigma_fe",
        "ferric_frac",
        "ferrous_frac",
        "fe2o3_over_feo_molar",
        "native_fe_frac",
        "native_fe_saturation_event",
        "native_fe_event_status",
        "native_fe_partition",
        "source",
        "stage_3_capture",
        "Fe_kg",
        "total_kg",
        "Fe_wt_pct",
        "redox_source_breakdown",
        "net_mol_o2_equiv",
        "delta_log10_fO2",
        "ferric_divergence",
        "source_campaign",
        "source_hour",
        "source_campaign_hour",
        # M3-L3 P2: the source-label readout must distinguish applied from
        # skipped terms — rendering the TOTAL terms dict shows skipped terms
        # as if they happened. Pin the applied/skipped split + skipped tag.
        "applied_terms_mol_o2_equiv_by_label",
        "skipped_terms_mol_o2_equiv_by_label",
        " (skipped)",
    ):
        assert payload_key in controls

    assert "nativeFeEventStatus(redox.native_fe_saturation_event)" in controls
    assert "nativeFePartitionText(redox.native_fe_partition)" in controls

    expected_redox_ids = (
        "redox-fo2-log",
        "redox-ferric-frac",
        "redox-ferrous-frac",
        "redox-fe3-sigma-fe",
        "redox-fe2o3-feo-molar",
        "redox-native-fe-frac",
        "redox-native-fe-status",
        "redox-native-fe-partition",
        "redox-stage3-fe",
        "redox-stage3-total",
        "redox-stage3-fe-wt",
        "redox-source-net",
        "redox-source-delta-log10",
        "redox-divergence-status",
        "redox-source-labels",
        "redox-split-source",
        "redox-source-context",
    )
    redox_template_ids = tuple(
        element_id
        for element_id in re.findall(r'id="(redox-[^"]+)"', redox_markup)
        if element_id != "redox-card"
    )
    set_redox_ids = tuple(
        re.findall(r"setRedoxText\(\s*'([^']+)'", controls)
    )
    assert redox_template_ids == expected_redox_ids
    assert set_redox_ids == expected_redox_ids


def test_recipe_defining_controls_share_loaded_recipe_clear_marker() -> None:
    simulator_template = (
        _REPO_ROOT / "web/templates/simulator.html"
    ).read_text(encoding="utf-8")
    disclosure_template = (
        _REPO_ROOT / "web/templates/partials/disclosure.html"
    ).read_text(encoding="utf-8")

    for element_id in (
        "engine-select",
        "feedstock-select",
        "batch-mass",
        "mre-enabled",
        "mre-preset",
        "lever-campaign",
        "lever-po2-mbar",
        "lever-stage-temp",
        "lever-stage-duration",
        "lever-stage-ramp",
        "c4-max-temp",
        "furnace-material",
        "add-na",
        "add-k",
        "add-mg",
        "add-ca",
        "add-c",
    ):
        _assert_recipe_defining_marker(simulator_template, element_id)

    assert 'class="ctrl-param recipe-defining-control"' in disclosure_template
    assert 'class="campaign-ctrl recipe-defining-control"' in disclosure_template


def test_loaded_recipe_manual_edit_contract_clears_before_start_payload() -> None:
    controls = (
        _REPO_ROOT / "web/static/js/simulator-controls.js"
    ).read_text(encoding="utf-8")

    assert "e.target?.closest?.('.recipe-defining-control')" in controls
    assert "document.addEventListener('input', handleRecipeDefiningControlEdit)" in controls
    assert "handleRecipeDefiningControlEdit(e);" in controls
    assert "#additive-controls" not in controls
    assert "payload.setpoints_patch = loadedRecipePatch" in controls
    assert (
        "payload.runtime_campaign_overrides = buildRuntimeCampaignOverrides()"
        in controls
    )
    assert "c5_enabled: mrePayload.c5_enabled" in controls
    assert "mre_target_species: mrePayload.mre_target_species" in controls
    assert "mre_max_voltage_V: mrePayload.mre_max_voltage_V" in controls
    assert "if (furnaceMaterialId) payload.furnace_material_id" in controls
    for element_id in ("add-na", "add-k", "add-mg", "add-ca", "add-c"):
        assert f"document.getElementById('{element_id}').value" in controls


def test_launcher_defaults_to_localhost_and_debug_off(monkeypatch):
    call = {}

    monkeypatch.delenv("REGOLITH_HOST", raising=False)
    monkeypatch.delenv("REGOLITH_PORT", raising=False)
    monkeypatch.delenv("REGOLITH_FLASK_DEBUG", raising=False)
    monkeypatch.setattr(app_module, "create_app", lambda: object())

    def fake_run(app, **kwargs):
        call.update(kwargs)

    monkeypatch.setattr(app_module.socketio, "run", fake_run)

    app_module.main()

    assert call["host"] == "127.0.0.1"
    assert call["port"] == 3000
    assert call["debug"] is False
    assert call["allow_unsafe_werkzeug"] is True


def test_launcher_does_not_allow_unsafe_werkzeug_on_public_host(monkeypatch):
    call = {}

    monkeypatch.setenv("REGOLITH_HOST", "0.0.0.0")
    monkeypatch.delenv("REGOLITH_ALLOW_UNSAFE_WERKZEUG", raising=False)
    monkeypatch.delenv("REGOLITH_FLASK_DEBUG", raising=False)
    monkeypatch.setattr(app_module, "create_app", lambda: object())

    def fake_run(app, **kwargs):
        call.update(kwargs)

    monkeypatch.setattr(app_module.socketio, "run", fake_run)

    app_module.main()

    assert call["host"] == "0.0.0.0"
    assert call["debug"] is False
    assert call["allow_unsafe_werkzeug"] is False


def test_launcher_rejects_legacy_unsafe_env(monkeypatch):
    monkeypatch.setenv("REGOLITH_ALLOW_UNSAFE_WERKZEUG", "1")

    with pytest.raises(SystemExit, match="no longer supported"):
        app_module.main()


def test_launcher_rejects_public_debug_host(monkeypatch):
    monkeypatch.setenv("REGOLITH_HOST", "0.0.0.0")
    monkeypatch.setenv("REGOLITH_FLASK_DEBUG", "1")

    with pytest.raises(RuntimeError, match="loopback host"):
        app_module.main()


def test_launcher_rejects_invalid_port(monkeypatch):
    monkeypatch.setenv("REGOLITH_PORT", "abc")

    with pytest.raises(SystemExit, match="REGOLITH_PORT"):
        app_module.main()


def test_launcher_rejects_out_of_range_port(monkeypatch):
    monkeypatch.setenv("REGOLITH_PORT", "70000")

    with pytest.raises(SystemExit, match="1..65535"):
        app_module.main()


@pytest.mark.parametrize("host", ["[127.0.0.1", "127.0.0.1]", "[]localhost"])
def test_loopback_detection_rejects_malformed_brackets(host):
    assert app_module._is_loopback_host(host) is False


def test_loopback_detection_accepts_bracketed_ipv6_loopback():
    assert app_module._is_loopback_host("[::1]") is True


def test_alphamelts_backend_selection_fails_closed(monkeypatch):
    class UnavailableAlphaMELTS:
        def initialize(self, config):
            return False

    monkeypatch.setattr("web.events.AlphaMELTSBackend",
                        UnavailableAlphaMELTS)

    with pytest.raises(BackendUnavailableError,
                       match="AlphaMELTS unavailable"):
        _get_backend("alphamelts")


def test_web_backend_path_uses_shared_resolve_backend(monkeypatch):
    calls = []

    def fake_resolve_backend(backend_name, policy, **kwargs):
        calls.append((backend_name, policy, kwargs))
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    monkeypatch.setattr("web.events.resolve_backend", fake_resolve_backend)

    backend = _get_backend("internal-analytical")

    assert isinstance(backend, InternalAnalyticalBackend)
    assert len(calls) == 1
    assert calls[0][0] == "internal-analytical"
    assert calls[0][1] is BackendSelectionPolicy.WEB_AUTODETECT
    assert calls[0][2]["unavailable_error_cls"] is BackendUnavailableError


def test_web_start_payload_exposes_backend_status():
    expected_backend = backend_resolution_status(InternalAnalyticalBackend()).as_payload()
    payload = _start_payload(
        sim=object(),
        feedstock_key="lunar_mare_low_ti",
        mass_kg=1000.0,
        backend_requested="internal-analytical",
        backend_active="InternalAnalyticalBackend",
        backend_status="unavailable",
        backend_authoritative=False,
        backend_message="Using built-in fallback",
        backend_payload=expected_backend,
        c5_enabled=True,
        mre_target_species="SiO2",
        mre_max_voltage_V=1.45,
    )

    for key, value in expected_backend.items():
        assert payload[key] == value
    assert payload["backend_status"] == "unavailable"
    assert payload["backend_authoritative"] is False
    assert payload["c5_enabled"] is True
    assert payload["mre_target_species"] == "SiO2"
    assert payload["mre_max_voltage_V"] == pytest.approx(1.45)


def test_web_start_event_carries_mre_fields_into_session(monkeypatch):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "c5_enabled": True,
                "mre_target_species": "SiO2",
                "mre_max_voltage_V": 1.45,
                "runtime_campaign_overrides": {
                    "C4": {
                        "pO2_mbar": 0.2,
                        "hold_temp_C": 1600,
                        "max_hours": 24,
                        "ramp_rate": 10,
                    }
                },
            },
        )
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]
        assert statuses
        started = statuses[-1]
        assert started["c5_enabled"] is True
        assert started["mre_target_species"] == "SiO2"
        assert started["mre_max_voltage_V"] == pytest.approx(1.45)
        assert started["backend_status"] == "unavailable"
        assert started["backend_active"] == "InternalAnalyticalBackend"
        assert started["backend_message"] == "Using built-in fallback"
        # v0.6.0 t-172 flip: the emitted display token is now
        # internal-analytical (legacy 'stub' accepted on input only).
        assert started["backend_status_message"] == (
            "internal-analytical backend selected; "
            "no authoritative melt result available"
        )

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        sim = state["session"].simulator
        assert sim.melt.c5_enabled is True
        assert sim.melt.mre_target_species == "SiO2"
        assert sim.melt.mre_max_voltage_V == pytest.approx(1.45)
        assert sim.campaign_mgr.overrides["C4"]["pO2_mbar"] == pytest.approx(0.2)
    finally:
        client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


def test_furnace_material_catalog_endpoint_returns_enabled_only():
    app = app_module.create_app()
    response = app.test_client().get("/api/furnace-material-catalog")

    assert response.status_code == 200
    materials = response.get_json()["materials"]
    material_ids = {material["id"] for material in materials}
    assert "dense_alumina_continuous" in material_ids
    assert "fused_silica" in material_ids
    assert "sintered_regolith" in material_ids
    assert "graphite_inert" not in material_ids
    base_material_keys = {
        "id",
        "display_name",
        "max_service_T_C",
        "grounding",
        "service_rating_T_C",
        "requested_ceiling_T_C",
        "effective_applied_ceiling_T_C",
    }
    for material in materials:
        if material["grounding"].get("tier") == "proxy-sintering":
            assert set(material) == base_material_keys | {"service_rating_qualifier"}
        else:
            assert set(material) == base_material_keys

    # The catalog endpoint carries no operator request (setpoints.yaml has
    # furnace_max_T_C: null = inherit), so each row's requested ceiling is the
    # material's own service limit and the applied ceiling is that limit clamped
    # to the runtime envelope. Pinned as catalog NUMBERS read from the data file,
    # not via the resolver (review: a resolver round-trip cannot catch a wrong
    # number inside the resolver). The 1800 C this used to assert was the
    # pre-inheritance default.
    from simulator.furnace_materials import FURNACE_MAX_T_BOUNDS_C

    catalog = web_routes._load_yaml("furnace_materials.yaml")["furnace_materials"]
    envelope_max_C = float(FURNACE_MAX_T_BOUNDS_C[1])

    zirconia = next(
        material
        for material in materials
        if material["id"] == "zirconia_ysz"
    )
    zirconia_limit_C = float(catalog["zirconia_ysz"]["max_service_T_C"])
    assert zirconia_limit_C == 2200
    assert zirconia["service_rating_T_C"] == 2200
    assert zirconia["requested_ceiling_T_C"] == 2200
    assert zirconia["effective_applied_ceiling_T_C"] == min(
        2200.0, envelope_max_C
    )
    fused_silica = next(
        material
        for material in materials
        if material["id"] == "fused_silica"
    )
    assert float(catalog["fused_silica"]["max_service_T_C"]) == 1200
    assert fused_silica["service_rating_T_C"] == 1200
    assert fused_silica["requested_ceiling_T_C"] == 1200
    assert fused_silica["effective_applied_ceiling_T_C"] == 1200
    sintered_regolith = next(
        material
        for material in materials
        if material["id"] == "sintered_regolith"
    )
    assert float(catalog["sintered_regolith"]["max_service_T_C"]) == 1200
    assert sintered_regolith["max_service_T_C"] == 1200
    assert sintered_regolith["service_rating_T_C"] == 1200
    assert sintered_regolith["requested_ceiling_T_C"] == 1200
    assert sintered_regolith["effective_applied_ceiling_T_C"] == 1200
    assert sintered_regolith["grounding"]["tier"] == "proxy-sintering"
    assert sintered_regolith["grounding"]["source"] == "Warren et al. 2022 (arXiv:2205.06855)"
    assert sintered_regolith["service_rating_qualifier"] == {
        "tier": "proxy-sintering",
        "source": "Warren et al. 2022 (arXiv:2205.06855)",
        "caveat": sintered_regolith["grounding"]["caveat"],
    }
    assert "not a certified refractory hot-face" in (
        sintered_regolith["service_rating_qualifier"]["caveat"]
    )


def test_c4_operator_presets_render_from_server_setpoints(monkeypatch):
    original_load_yaml = web_routes._load_yaml
    setpoints = copy.deepcopy(original_load_yaml("setpoints.yaml"))
    c4 = setpoints["campaigns"]["C4"]
    c4["temp_range_C"] = [1500, 1715]
    c4["pO2_mbar_default"] = 0.42
    c4["p_total_mbar_default"] = 7.5
    c4["max_hold_hr"] = 12
    setpoints["furnace"]["induction_stirring"][
        "rate_acceleration_factor"
    ] = [3, 9]

    def fake_load_yaml(filename):
        if filename == "setpoints.yaml":
            return setpoints
        return original_load_yaml(filename)

    monkeypatch.setattr(web_routes, "_load_yaml", fake_load_yaml)
    app = app_module.create_app()

    client = app.test_client()
    response = client.get("/")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="lever-po2-mbar"' in html
    assert 'value="0.42"' in html
    assert 'id="c4-max-temp"' in html
    assert 'value="1715"' in html
    assert "Setpoint stir: 3-9x" in html

    disclosure = client.get("/partials/disclosure/C4")
    assert disclosure.status_code == 200
    disclosure_html = disclosure.get_data(as_text=True)
    assert 'value="1715"' in disclosure_html
    assert "Setpoint default (0.42)" in disclosure_html
    assert "Setpoint default (3-9x)" in disclosure_html
    assert 'data-field="max_hours"\n                           value="12"' in disclosure_html


def test_c4_disclosure_option_lists_are_server_sourced_byte_identical():
    app = app_module.create_app()
    client = app.test_client()

    response = client.get("/partials/disclosure/C4")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    option_tags = re.findall(r"<option[^>]*>[^<]*</option>", html)
    assert option_tags[0:6] == [
        '<option value="0.2" selected>Setpoint default (0.2)</option>',
        '<option value="0.001">Hard vacuum (0.001)</option>',
        '<option value="0.2">Low (0.2)</option>',
        '<option value="1.0">Medium (1.0)</option>',
        '<option value="5.0">High (5.0)</option>',
        '<option value="50.0">MRE backpressure (50)</option>',
    ]
    assert option_tags[6:11] == [
        '<option value="6" selected>Setpoint default (4-8x)</option>',
        '<option value="8">High (8&times;)</option>',
        '<option value="6">Medium (6&times;)</option>',
        '<option value="4">Low (4&times;)</option>',
        '<option value="1">Off (1&times;)</option>',
    ]


def test_c2a_product_targets_are_flagged_in_api_and_disclosure():
    app = app_module.create_app()
    client = app.test_client()

    response = client.get("/api/setpoints")
    assert response.status_code == 200
    products = response.get_json()["campaigns"]["C2A_continuous"]["products"]
    expected_masses = {
        "Fe": [85, 130],
        "SiO2_glass": [100, 160],
        "O2": [48, 70],
    }
    for product, mass_kg in expected_masses.items():
        assert products[product]["mass_kg"] == mass_kg
        assert products[product]["target_status"] == "unverified_design_target"
        assert products[product]["decision"] == "d-310"
        assert products[product]["reason"]

    response = client.get("/partials/disclosure/C2A_continuous")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert html.count("UNVERIFIED DESIGN TARGET (d-310)") == len(expected_masses)
    assert html.count("Run ledger reports engine-predicted yields.") == len(
        expected_masses
    )
    assert html.count("not verified against frozen-hour engine yields") == len(
        expected_masses
    )
    assert "conflicts with oxygen implied by glass chemistry." in html
    for mass_kg in expected_masses.values():
        assert f"{mass_kg} kg" in html


def test_mre_invalid_input_emits_typed_terminal_status(monkeypatch):
    sid = "test-mre-invalid-input"
    sim = SimpleNamespace(_poisoned_hour=None)
    session = SimpleNamespace(simulator=sim, is_complete=lambda: False)
    state, lock = _replace_simulation_state(sid, session, speed=0.0)
    statuses = []
    diagnostic = {
        "hour": 43,
        "campaign": "MRE_BASELINE",
        "diagnostic": {
            "reason_refused": MRE_INVALID_CONTROL_REFUSAL,
            "invalid_controls": {"voltage_V": "missing"},
        },
    }

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def emit(self, event, payload, room=None):
            if event == "simulation_status":
                statuses.append(payload)

    socket = Socket()

    def drive(*_args, **_kwargs):
        raise MREElectrolysisInvalidInput(
            MRE_INVALID_CONTROL_REFUSAL,
            diagnostic,
        )

    persisted = {}

    def persist_terminal(*_args, **kwargs):
        persisted.update(kwargs)
        state["artifact_persisted"] = True
        return {"execution_status": kwargs["status"]}

    monkeypatch.setattr(web_events, "drive_session", drive)
    monkeypatch.setattr(web_events, "_persist_terminal", persist_terminal)

    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            lock,
            "backend",
            "ok",
            True,
        )
        socket.target()

        assert sim._poisoned_hour is None
        assert statuses == [{
            "status": "refused",
            "reason": MRE_INVALID_CONTROL_REFUSAL,
            "message": MRE_INVALID_CONTROL_REFUSAL,
            "refusal_diagnostic": diagnostic,
            "backend_status": "ok",
            "backend_authoritative": True,
            "backend_message": "backend",
            "run_id": state["run_id"],
        }]
        assert persisted["status"] == "refused"
        assert persisted["reason"] == MRE_INVALID_CONTROL_REFUSAL
        assert persisted["refusal_diagnostic"] == diagnostic
    finally:
        _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (
            ("campaigns", "C4", "temp_range_C"),
            _DELETE,
            "campaigns.C4.temp_range_C",
        ),
        (
            ("campaigns", "C4", "pO2_mbar_default"),
            "bad",
            "campaigns.C4.pO2_mbar_default",
        ),
        (
            ("campaigns", "C4", "max_hold_hr"),
            _DELETE,
            "campaigns.C4.max_hold_hr",
        ),
        (
            ("furnace", "induction_stirring", "rate_acceleration_factor"),
            ["bad", 8],
            "furnace.induction_stirring.rate_acceleration_factor",
        ),
    ],
)
def test_c4_operator_presets_fail_loud_without_magic_defaults(
    path,
    value,
    message,
):
    setpoints = copy.deepcopy(web_routes._load_yaml("setpoints.yaml"))
    _set_nested(setpoints, path, value)

    with pytest.raises(ValueError, match=message):
        web_routes._c4_operator_preset_payload(setpoints)


def test_furnace_material_dropdown_hydrates_honest_labels_at_source():
    controls = (
        _REPO_ROOT / "web/static/js/simulator-controls.js"
    ).read_text()
    ticks = (_REPO_ROOT / "web/static/js/simulator-ticks.js").read_text()

    assert "furnaceMaterialOptionText(material)" in controls
    assert "proxy cap (sintering-based, uncertified)" in controls
    assert "`service ${service} C`" in controls
    assert "effective_applied_ceiling_T_C" in controls
    assert "`${material.display_name} (${material.max_service_T_C} C)`" not in controls
    assert "hydrateHonestFurnaceMaterialLabels" not in ticks
    assert "MutationObserver" not in ticks
    assert ".catch(() => {})" not in ticks


def test_live_ticks_refresh_backend_badge_without_losing_active_backend():
    socket_source = (
        _REPO_ROOT / "web/static/js/simulator-socket.js"
    ).read_text()
    tick_source = (
        _REPO_ROOT / "web/static/js/simulator-ticks.js"
    ).read_text()

    # T1-04 supersedes the partial DOM-dataset guard: tick telemetry now
    # merges through noteLiveSimulationTick's module-owned badge state.
    assert "updateBackendBadge(data);" in socket_source
    assert "updateBackendBadge(data);" not in tick_source
    assert "_backendBadgeState.active" in socket_source
    assert "badge.dataset.backendActive" not in socket_source
    assert "data.backend_status_reason" in socket_source


def test_start_payload_echoes_status_strip_lifecycle_generation():
    payload = web_events._start_payload(
        sim=object(),
        feedstock_key="lunar_mare_low_ti",
        mass_kg=1000.0,
        backend_requested="internal-analytical",
        backend_active="internal-analytical",
        backend_status="ok",
        backend_authoritative=False,
        backend_message="Internal analytical backend",
        lifecycle_generation=7,
    )

    assert payload["status"] == "started"
    assert payload["lifecycle_generation"] == 7


def test_cached_real_misconfig_over_socket_is_input_not_backend_unavailable(
    monkeypatch,
):
    """The reachable path for the cached-real config typing.

    _get_backend -> resolve_backend runs the cached-real config validators, so a
    socket start naming backend='cached-real' with no reduced_real_cache reaches
    the _get_backend catch as a CONFIG error. That catch used to hardcode
    'backend_unavailable', so a missing db_path paged as an engine outage.

    The sibling test test_socket_start_rejection_echoes_status_strip_lifecycle_generation
    covers the other side: a genuine outage there still reports backend_unavailable.
    """
    app = app_module.create_app()
    emitted = []

    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda event, payload, **kwargs: emitted.append(
            (event, payload, kwargs)
        ),
    )

    with app.app_context():
        result = web_events._registered_start_handler(
            {
                "payload_version": 4,
                "backend": "cached-real",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
            },
            sid="cached-real-misconfig-test",
            ledger_client_id="cached-real-misconfig-owner",
        )

    assert result is None
    assert emitted, "handler emitted nothing"
    payload = emitted[-1][1]
    assert payload["status"] == "error"
    assert "cached-real" in payload["message"], payload["message"]
    assert payload["error_type"] == "invalid_run_input", (
        "a missing cached-real cache config is bad input, not an engine outage; got "
        f"{payload.get('error_type')!r}"
    )
    assert "backend_status" not in payload
    assert "backend_authoritative" not in payload


def test_missing_stage0_reductant_is_input_error_not_backend_unavailable(
    monkeypatch,
):
    """The reachable instance of the same class, not a synthetic typo.

    Mars feedstocks require a Stage-0 C reductant (mandate section 3). Submitted
    without it, load_batch raises and simulator/session.py re-raises as the
    injected unavailable_error_cls. The message already tells the operator exactly
    what to do -- supply additives_kg={'C': ...} -- while the machine-readable
    error_type said 'backend_unavailable', so anything keyed on the type (an
    alerting rule, a retry policy) would treat an input mistake as an engine
    outage and retry it forever.
    """
    app = app_module.create_app()
    emitted = []

    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda event, payload, **kwargs: emitted.append(
            (event, payload, kwargs)
        ),
    )

    with app.app_context():
        result = web_events._registered_start_handler(
            {
                "payload_version": 4,
                "backend": "internal-analytical",
                "feedstock": "mars_basalt",
                "mass_kg": 1000,
            },
            sid="mars-reductant-test",
            ledger_client_id="mars-reductant-owner",
        )

    assert result is None
    assert emitted, "handler emitted nothing"
    payload = emitted[-1][1]
    assert payload["status"] == "error"
    assert "C reductant" in payload["message"], payload["message"]
    assert payload["error_type"] == "invalid_run_input", (
        "a missing required additive is bad input, not a backend outage; got "
        f"{payload.get('error_type')!r}"
    )
    assert "backend_status" not in payload
    assert "backend_authoritative" not in payload


def test_unknown_feedstock_is_typed_unknown_feedstock_not_backend_unavailable(
    monkeypatch,
):
    """A mistyped feedstock id must not accuse the compute backend.

    simulator/session.py raises the injected unavailable_error_cls for an unknown
    feedstock -- it has to, because callers (session_cli's RunnerError,
    mre_reproduction's MREReproductionError) catch that type -- so the class alone
    cannot distinguish bad input from a dead backend. It stamps
    reason_code='unknown_feedstock' and the handler classifies on that.

    Before this, a typo in a feedstock id reported error_type 'backend_unavailable',
    sending an operator (or an alerting rule) to diagnose an engine that was fine and
    had never been consulted. The same rule is already pinned on the optimizer path by
    test_unknown_feedstock_is_input_error_not_backend_unavailable.
    """
    app = app_module.create_app()
    emitted = []

    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda event, payload, **kwargs: emitted.append(
            (event, payload, kwargs)
        ),
    )

    with app.app_context():
        result = web_events._registered_start_handler(
            {
                "payload_version": 4,
                "backend": "internal-analytical",
                "feedstock": "__no_such_feedstock_for_typing_test__",
                "mass_kg": 1000,
            },
            sid="unknown-feedstock-test",
            ledger_client_id="unknown-feedstock-owner",
        )

    assert result is None
    assert emitted, "handler emitted nothing"
    payload = emitted[-1][1]
    assert emitted[-1][0] == "simulation_status"
    assert payload["status"] == "error"
    assert "unknown feedstock" in payload["message"]
    assert payload["error_type"] == "unknown_feedstock", (
        "a mistyped feedstock id must not be typed as a backend outage; got "
        f"{payload.get('error_type')!r}"
    )
    assert "backend_status" not in payload
    assert "backend_authoritative" not in payload


@pytest.mark.parametrize("failure_at", ["backend_selection", "session_start"])
def test_socket_start_rejection_echoes_status_strip_lifecycle_generation(
    monkeypatch, failure_at,
):
    app = app_module.create_app()
    emitted = []

    def unavailable(*_args):
        raise BackendUnavailableError("backend unavailable for test")

    if failure_at == "backend_selection":
        monkeypatch.setattr(web_events, "_get_backend", unavailable)
    else:
        monkeypatch.setattr(web_events.SimSession, "start", unavailable)
    monkeypatch.setattr(
        app_module.socketio,
        "emit",
        lambda event, payload, **kwargs: emitted.append(
            (event, payload, kwargs)
        ),
    )

    with app.app_context():
        result = web_events._registered_start_handler(
            {
                "payload_version": 4,
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "lifecycle_generation": 9,
            },
            sid="generation-test",
            ledger_client_id="generation-owner",
        )

    assert result is None
    assert emitted[-1][0] == "simulation_status"
    assert emitted[-1][1]["error_type"] == "backend_unavailable"
    assert emitted[-1][1]["backend_status"] == "unavailable"
    assert emitted[-1][1]["backend_authoritative"] is False
    assert emitted[-1][1]["lifecycle_generation"] == 9


def test_c4_start_payload_uses_rendered_setpoint_not_literal_1670():
    controls = (
        _REPO_ROOT / "web/static/js/simulator-controls.js"
    ).read_text()

    assert "c4_max_temp_C: selectedC4MaxTempC()" in controls
    assert "|| 1670" not in controls


def _expected_start_ceiling_C(furnace_material_id: str | None) -> float:
    """The ceiling the start path must apply, read from the same data it reads.

    Since the ceiling began inheriting from the pipe material (c5434d19,
    36da8e17), a start request that names no explicit ``furnace_max_T_C``
    resolves to the named material's own service limit, and a request that
    names no material resolves through ``setpoints.yaml``'s ``furnace_material``
    (``furnace_max_T_C: null`` there means "inherit"). The earlier 1800 C
    literal was the pre-inheritance default; asserting it again here would pin
    the retired invariant, so the expectation is derived, not written down.
    """
    # Independent of the production resolvers on purpose (review: a helper
    # that calls resolve_furnace_temperature_caps / setpoints_furnace_ceiling_C
    # is same-function parity and passes when the resolver itself is wrong, or
    # when the null-request branch quietly falls back to the retired 1800 C).
    # Read the two data files directly and apply the one documented clamp.
    from simulator.furnace_materials import FURNACE_MAX_T_BOUNDS_C

    setpoints = web_routes._load_yaml("setpoints.yaml")
    if not furnace_material_id:
        furnace_material_id = setpoints.get("furnace_material")
        assert furnace_material_id, (
            "setpoints.yaml names no furnace_material: the start path would "
            "take the historic 1800 C fallback and this test would be pinning "
            "the retired default again"
        )
        assert setpoints.get("furnace_max_T_C") is None, (
            "setpoints.yaml carries an explicit furnace_max_T_C; the no-material "
            "cases assume inheritance from furnace_material"
        )
    catalog = web_routes._load_yaml("furnace_materials.yaml")["furnace_materials"]
    service_limit_C = float(catalog[furnace_material_id]["max_service_T_C"])
    return min(service_limit_C, float(FURNACE_MAX_T_BOUNDS_C[1]))


@pytest.mark.parametrize(
    "payload_extra",
    [
        {"furnace_material_id": "dense_alumina_continuous"},
        {"furnace_material_id": "zirconia_ysz"},
        {},
        {"furnace_material_id": ""},
    ],
    ids=["alumina", "zirconia", "no-key", "empty-id"],
)
def test_web_start_event_resolves_furnace_material_cap(
    monkeypatch,
    payload_extra,
):
    expected_cap = _expected_start_ceiling_C(
        payload_extra.get("furnace_material_id")
    )
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)
    payload = {
        "backend": "internal-analytical",
        "feedstock": "lunar_mare_low_ti",
        "mass_kg": 1000,
        "speed": 0,
        "track": "pyrolysis",
    }
    payload.update(payload_extra)

    try:
        client.emit("start_simulation", payload)
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]
        assert statuses
        assert statuses[-1]["status"] == "started"

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        assert (
            state["session"].simulator.campaign_mgr.furnace_max_T_C
            == expected_cap
        )
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_web_start_event_defaults_c4_temp_from_setpoints(monkeypatch):
    original_load_yaml = web_events._load_yaml
    setpoints = copy.deepcopy(original_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C4"]["temp_range_C"] = [1500, 1715]
    captured_tasks = []

    def fake_load_yaml(filename):
        if filename == "setpoints.yaml":
            return copy.deepcopy(setpoints)
        return original_load_yaml(filename)

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr(web_events, "_load_yaml", fake_load_yaml)
    monkeypatch.setattr(web_events, "_get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)
    payload = {
        "backend": "internal-analytical",
        "feedstock": "lunar_mare_low_ti",
        "mass_kg": 1000,
        "speed": 0,
        "track": "pyrolysis",
    }

    try:
        client.emit("start_simulation", payload)
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]
        assert statuses
        assert statuses[-1]["status"] == "started"

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        sim = state["session"].simulator
        assert sim.c4_max_temp_C == pytest.approx(1715)
        assert sim.campaign_mgr.c4_max_temp_C == pytest.approx(1715)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_loaded_recipe_start_applies_patch_and_runtime_overrides(monkeypatch):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr(web_events, "_get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": {
                    "campaigns": {
                        "C4": {
                            "temp_range_C": [1600.0, 1660.0],
                            "pO2_mbar_default": 0.12,
                            "p_total_mbar_default": 0.12,
                        }
                    }
                },
                "runtime_campaign_overrides": {
                    "C4": {"max_hours": 7.5, "ramp_rate": 22.0}
                },
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["status"] == "started"

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        assert state["setpoints_patch"]["campaigns"]["C4"]["temp_range_C"] == [
            1600.0,
            1660.0,
        ]
        assert state["recipe_inputs"]["runtime_campaign_overrides"] == {
            "C4": {"max_hours": 7.5, "ramp_rate": 22.0}
        }
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("material_id", "message"),
    [
        ("graphite_inert", "not selectable"),
        ("unknown_material", "unknown furnace material"),
    ],
)
def test_web_start_event_rejects_unselectable_furnace_material_before_session(
    monkeypatch,
    material_id,
    message,
):
    backend_called = False

    def fail_if_backend_resolves(_backend_name):
        nonlocal backend_called
        backend_called = True
        raise AssertionError("backend resolution should not run")

    monkeypatch.setattr("web.events._get_backend", fail_if_backend_resolves)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "furnace_material_id": material_id,
            },
        )
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "error"
        assert message in statuses[-1]["message"]
        assert set(_simulations) == before
        assert backend_called is False
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_web_start_event_applies_furnace_material_after_recipe_patch(monkeypatch):
    monkeypatch.setattr("web.events._get_backend", lambda _backend_name: InternalAnalyticalBackend())
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "furnace_material_id": "fused_silica",
                "setpoints_patch": {"furnace_max_T_C": 1300},
            },
        )
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "started"
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        assert state is not None
        sim = state["session"].simulator
        from simulator.furnace_materials import FURNACE_MAX_T_BOUNDS_C

        assert sim.campaign_mgr.furnace_max_T_C == FURNACE_MAX_T_BOUNDS_C[0]
        assert state["recipe_inputs"]["furnace_material_id"] == "fused_silica"
        assert (
            state["recipe_inputs"]["furnace_max_T_C"]
            == FURNACE_MAX_T_BOUNDS_C[0]
        )
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_fused_silica_clamp_regression_uses_exact_material_floor():
    import inspect

    source = inspect.getsource(
        test_web_start_event_applies_furnace_material_after_recipe_patch
    )
    assert "pytest.approx(1200)" not in source
    assert source.count("== FURNACE_MAX_T_BOUNDS_C[0]") == 2


@pytest.mark.parametrize(
    ("override", "message_field"),
    [
        ({"mass_kg": "abc"}, "mass_kg"),
        ({"mass_kg": -1}, "mass_kg"),
        ({"mass_kg": "nan"}, "mass_kg"),
        ({"mass_kg": "inf"}, "mass_kg"),
        ({"speed": "abc"}, "speed"),
        ({"speed": "inf"}, "speed"),
        (
            {
                "runtime_campaign_overrides": {
                    "C2A": {"pO2_mbar": "bad", "ramp_rate": 10}
                }
            },
            "runtime_campaign_overrides.C2A.pO2_mbar",
        ),
        (
            {"runtime_campaign_overrides": {"C2A": {"pO2_mbar": -1}}},
            "runtime_campaign_overrides.C2A.pO2_mbar",
        ),
        (
            {"runtime_campaign_overrides": {"NOT_A_CAMPAIGN": {"x": 1}}},
            "unknown runtime_campaign_overrides campaign",
        ),
        (
            {"runtime_campaign_overrides": {"C2A": {"not_a_field": 1}}},
            "unknown runtime_campaign_overrides",
        ),
        ({"c4_max_temp_C": "nan"}, "c4_max_temp_C"),
        ({"c5_enabled": {"unexpected": True}}, "c5_enabled"),
        ({"c5_enabled": True, "mre_max_voltage_V": "abc"}, "mre_max_voltage_V"),
        ({"additives": {"Na": "abc"}}, "additives.Na"),
        ({"additives": {"Na": -1}}, "additives.Na"),
        ({"additives": []}, "additives"),
    ],
)
def test_web_start_event_rejects_invalid_numeric_payload_before_session(
    monkeypatch,
    override,
    message_field,
):
    backend_called = False

    def fail_if_backend_resolves(_backend_name):
        nonlocal backend_called
        backend_called = True
        raise AssertionError("backend resolution should not run")

    monkeypatch.setattr("web.events._get_backend", fail_if_backend_resolves)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)
    payload = {
        "backend": "internal-analytical",
        "feedstock": "lunar_mare_low_ti",
        "mass_kg": 1000,
        "speed": 0,
        "track": "pyrolysis",
    }
    payload.update(override)

    try:
        client.emit("start_simulation", payload)
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "error"
        assert message_field in statuses[-1]["message"]
        assert set(_simulations) == before
        assert backend_called is False
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("bad_payload", "message"),
    [
        (None, "make_decision payload must be an object"),
        ([], "make_decision payload must be an object"),
        ("bad-payload", "make_decision payload must be an object"),
        ({}, "make_decision choice is required"),
        ({"choice": "   "}, "make_decision choice is required"),
    ],
)
def test_make_decision_rejects_bad_payload(monkeypatch, bad_payload, message):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()

        client.emit("make_decision", bad_payload)
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "error"
        assert (
            message in statuses[-1]["message"]
        )
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_make_decision_rejects_choice_not_in_pending_options(monkeypatch):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        state, _ = _current_simulation_state(sid)
        session = state["session"]
        decision = DecisionPoint(
            DecisionType.PATH_AB,
            options=["A", "A_staged", "B"],
            recommendation="A_staged",
            context="choose path",
        )
        session.simulator.pending_decision = decision
        session.simulator.paused_for_decision = True

        client.emit("make_decision", {"choice": "   C2B-by-whitespace-class   "})
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "error"
        assert "is not one of" in statuses[-1]["message"]
        assert session.simulator.pending_decision is decision
        assert session.simulator.record.decisions == []
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("bad_speed", "message"),
    [
        (-1, "speed must be >= 0"),
        (1e12, "speed must be <= 3600"),
    ],
)
def test_adjust_speed_rejects_out_of_bounds_without_mutating_state(
    monkeypatch,
    bad_speed,
    message,
):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append((target, args, kwargs))
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 1.0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        state, _ = _current_simulation_state(sid)
        assert state is not None

        assert state["speed"] == pytest.approx(1.0)

        client.emit("adjust_parameter", {"param": "speed", "value": bad_speed})
        received = client.get_received()
        statuses = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_status"
        ]

        assert statuses
        assert statuses[-1]["status"] == "error"
        assert message in statuses[-1]["message"]
        assert state["speed"] == pytest.approx(1.0)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_adjust_po2_rolls_back_when_post_mutation_validation_fails(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        sid = (set(_simulations) - before).pop()
        state, _ = _current_simulation_state(sid)
        melt = state["session"].simulator.melt
        snapshot = (melt.pO2_mbar, melt.p_total_mbar, melt.atmosphere)

        def reject_pressure_state():
            raise ValueError("pressure validation failed")

        monkeypatch.setattr(melt, "validate_melt_pressures", reject_pressure_state)
        client.emit("adjust_parameter", {"param": "pO2_mbar", "value": 1.5})
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]

        assert (melt.pO2_mbar, melt.p_total_mbar, melt.atmosphere) == snapshot
        assert statuses[-1]["status"] == "error"
        assert "pressure validation failed" in statuses[-1]["message"]
        assert all(item["status"] != "parameter_adjusted" for item in statuses)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_adjust_campaign_override_rolls_back_after_validation_failure(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        sid = (set(_simulations) - before).pop()
        state, _ = _current_simulation_state(sid)
        sim = state["session"].simulator
        melt = sim.melt
        campaign_name = melt.campaign.name
        melt_snapshot = (melt.pO2_mbar, melt.p_total_mbar, melt.atmosphere)
        overrides_snapshot = copy.deepcopy(sim.campaign_mgr.overrides)

        def reject_pressure_state():
            raise ValueError("pressure validation failed")

        monkeypatch.setattr(melt, "validate_melt_pressures", reject_pressure_state)
        # 0.5 mbar is under C0's 1 mbar total, so the pressure owner
        # admits it. The monkeypatched melt check is what fails.
        client.emit(
            "adjust_parameter",
            {
                "param": "campaign_override",
                "campaign": campaign_name,
                "field": "pO2_mbar",
                "value": 0.5,
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]

        assert (melt.pO2_mbar, melt.p_total_mbar, melt.atmosphere) == melt_snapshot
        assert sim.campaign_mgr.overrides == overrides_snapshot
        assert statuses[-1]["status"] == "error"
        assert "pressure validation failed" in statuses[-1]["message"]
        assert all(item["status"] != "parameter_adjusted" for item in statuses)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def _adjustment_statuses(client) -> list[dict]:
    return [
        event["args"][0]
        for event in client.get_received()
        if event["name"] == "simulation_status"
    ]


def test_c4_po2_select_above_total_is_an_adjustment_error(monkeypatch):
    """Disclosure pO2 options 1/5/50 mbar exceed C4's 0.2 mbar total.

    The select emits campaign_override only. The socket error status is
    what simulator-socket.js writes to #status-text. parameter_adjusted
    must not be emitted, and neither pressure may move.
    """
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        sid = (set(_simulations) - before).pop()
        state, _ = _current_simulation_state(sid)
        sim = state["session"].simulator
        melt = sim.melt
        c0_pressures = (melt.pO2_mbar, melt.p_total_mbar)

        client.get_received()
        client.emit(
            "adjust_parameter",
            {
                "param": "campaign_override",
                "campaign": "C4",
                "field": "pO2_mbar",
                "value": 50.0,
            },
        )
        statuses = _adjustment_statuses(client)
        assert statuses[-1]["status"] == "error"
        assert "runtime_campaign_pO2_mbar_exceeds_total" in statuses[-1]["message"]
        assert "0.2" in statuses[-1]["message"]
        assert all(item["status"] != "parameter_adjusted" for item in statuses)
        assert (melt.pO2_mbar, melt.p_total_mbar) == c0_pressures
        assert "pO2_mbar" not in sim.campaign_mgr.overrides.get("C4", {})

        sim.start_campaign(CampaignPhase.C4)
        assert melt.campaign == CampaignPhase.C4
        assert melt.p_total_mbar == pytest.approx(0.2)
        active_pressures = (melt.pO2_mbar, melt.p_total_mbar)
        active_overrides = copy.deepcopy(sim.campaign_mgr.overrides)

        for value in (1.0, 5.0, 50.0):
            client.get_received()
            client.emit(
                "adjust_parameter",
                {
                    "param": "campaign_override",
                    "campaign": "C4",
                    "field": "pO2_mbar",
                    "value": value,
                },
            )
            statuses = _adjustment_statuses(client)
            assert statuses[-1]["status"] == "error"
            assert (
                "runtime_campaign_pO2_mbar_exceeds_total"
                in statuses[-1]["message"]
            )
            assert all(item["status"] != "parameter_adjusted" for item in statuses)
            assert (melt.pO2_mbar, melt.p_total_mbar) == active_pressures
            assert sim.campaign_mgr.overrides == active_overrides

        client.get_received()
        client.emit(
            "adjust_parameter",
            {
                "param": "campaign_override",
                "campaign": "C4",
                "field": "pO2_mbar",
                "value": 0.2,
            },
        )
        statuses = _adjustment_statuses(client)
        assert statuses[-1]["status"] == "parameter_adjusted"
        assert melt.pO2_mbar == pytest.approx(0.2)
        assert melt.p_total_mbar == pytest.approx(0.2)
        assert sim.campaign_mgr.overrides["C4"]["pO2_mbar"] == pytest.approx(0.2)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_socket_campaign_carrier_adjust_operates_and_unknown_is_non_mutating(
    monkeypatch,
):
    from simulator.runner import _carrier_pressure_observables
    from simulator.state import CampaignPhase

    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        sid = (set(_simulations) - before).pop()
        state, _ = _current_simulation_state(sid)
        sim = state["session"].simulator
        sim.start_campaign(CampaignPhase.C2A)

        client.emit(
            "adjust_parameter",
            {
                "param": "campaign_override",
                "campaign": "C2A",
                "field": "carrier_gas",
                "value": "pKr",
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["status"] == "parameter_adjusted"
        assert sim.campaign_mgr.overrides["C2A"]["carrier_gas"] == "Kr"
        assert sim.melt.background_gas_species == "Kr"

        client.emit(
            "adjust_parameter",
            {
                "param": "campaign_override",
                "campaign": "C2A",
                "field": "carrier_gas",
                "value": "pXenon",
            },
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["status"] == "error"
        assert "supported carrier gases:" in statuses[-1]["message"]
        assert sim.campaign_mgr.overrides["C2A"]["carrier_gas"] == "Kr"
        assert sim.melt.background_gas_species == "Kr"

        result = state["session"].advance()
        hourly = result.per_hour_summary
        assert result.snapshot.overhead.composition.get("Kr", 0.0) > 0.0
        assert result.snapshot.overhead.composition.get("N2", 0.0) == pytest.approx(0.0)
        assert hourly["carrier_identity"] == "Kr"
        assert hourly["p_carrier_bar"] > 0.0
        assert _carrier_pressure_observables(sim, result.snapshot)[
            "carrier_identity"
        ] == "Kr"
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"param": ""}, "unsupported parameter adjustment"),
        ({"param": "not_supported", "value": 1}, "unsupported parameter adjustment"),
        (
            {"param": "campaign_override", "campaign": "C2A", "value": 1},
            "requires campaign and field",
        ),
        (
            {"param": "campaign_override", "field": "pO2_mbar", "value": 1},
            "requires campaign and field",
        ),
    ],
)
def test_adjust_parameter_rejects_unknown_or_incomplete_noops(
    monkeypatch,
    payload,
    message,
):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        client.emit("adjust_parameter", payload)
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]

        assert statuses[-1]["status"] == "error"
        assert message in statuses[-1]["message"]
        assert all(item["status"] != "parameter_adjusted" for item in statuses)
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_replacing_simulation_state_stops_prior_run():
    sid = "test-replace"
    try:
        first, first_lock = _replace_simulation_state(
            sid, object(), speed=0.0)
        second, second_lock = _replace_simulation_state(
            sid, object(), speed=0.0)

        assert first["running"] is False
        assert second["running"] is True
        assert first["run_id"] != second["run_id"]
        assert _simulations[sid] is second
        assert _sim_locks[sid] is second_lock
        assert first_lock is not second_lock
    finally:
        _clear_simulation_state(sid)


def test_socket_run_is_fully_initialized_when_published(tmp_path, monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    store = RunArtifactStore(tmp_path / "runs")
    monkeypatch.setattr(web_events, "get_run_store", lambda: store)
    original_replace = web_events._replace_simulation_state
    published = []

    def inspect_publication(*args, **kwargs):
        state, lock = original_replace(*args, **kwargs)
        required = {
            "backend_message",
            "backend_status",
            "backend_authoritative",
            "recipe_inputs",
            "setpoints_patch",
            "resolved_setpoints_patch",
        }
        assert required <= state.keys()
        published.append(state)
        return state, lock

    monkeypatch.setattr(
        web_events,
        "_replace_simulation_state",
        inspect_publication,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    try:
        result = client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
            },
            callback=True,
        )
        assert result["status"] == "started"
        assert len(published) == 1
    finally:
        client.disconnect()


def test_http_identified_socket_binds_client_identity_before_arbitration(
    tmp_path,
    monkeypatch,
):
    _force_socketio_internal_analytical(monkeypatch)
    store = RunArtifactStore(tmp_path / "runs")
    monkeypatch.setattr(web_events, "get_run_store", lambda: store)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    payload = {
        "backend": "internal-analytical",
        "feedstock": "lunar_mare_low_ti",
        "mass_kg": 1000,
        "speed": 0,
    }
    try:
        first = client.emit("start_simulation", payload, callback=True)
        first_state = next(
            state
            for state in _simulations.values()
            if state.get("run_id") == first["run_id"]
        )
        client_id = first_state.get("ledger_client_id")
        assert isinstance(client_id, str) and client_id
        assert client_id in web_events._socket_client_ids.values()

        second = client.emit("start_simulation", payload, callback=True)
        owned = [
            state
            for state in _simulations.values()
            if state.get("ledger_client_id") == client_id
        ]
        assert len(owned) == 1
        assert owned[0]["run_id"] == second["run_id"]
        assert store.load(first["run_id"])["lifecycle"] == "cancelled"
    finally:
        client.disconnect()


def test_stale_run_id_cannot_emit_after_restart():
    sid = "test-stale-run"

    class Recorder:
        def __init__(self):
            self.emitted = []

        def emit(self, event, payload, room=None):
            self.emitted.append((event, payload, room))

    try:
        first, _ = _replace_simulation_state(sid, object(), speed=0.0)
        second, _ = _replace_simulation_state(sid, object(), speed=0.0)
        recorder = Recorder()

        state, lock = _current_simulation_state(sid, first["run_id"])
        assert state is None
        assert lock is None
        assert _emit_if_current(
            recorder, sid, first["run_id"], "simulation_tick", {"stale": True}
        ) is False
        assert recorder.emitted == []

        assert _emit_if_current(
            recorder, sid, second["run_id"], "simulation_tick", {"fresh": True}
        ) is True
        assert recorder.emitted == [
            (
                "simulation_tick",
                {"fresh": True, "run_id": second["run_id"]},
                sid,
            )
        ]
    finally:
        _clear_simulation_state(sid)


def test_restart_waits_for_current_emit_and_payload_identifies_run():
    sid = "test-emit-restart-order"
    emit_entered = threading.Event()
    release_emit = threading.Event()
    replacement_done = threading.Event()
    emitted = []

    class BlockingRecorder:
        def emit(self, event, payload, room=None):
            emitted.append((event, payload, room))
            emit_entered.set()
            assert release_emit.wait(timeout=_RENDEZVOUS_TIMEOUT_S)

    try:
        first, _ = _replace_simulation_state(sid, object(), speed=0.0)
        emitter = threading.Thread(
            target=_emit_if_current,
            args=(
                BlockingRecorder(),
                sid,
                first["run_id"],
                "simulation_tick",
                {"hour": 1},
            ),
        )
        emitter.start()
        assert emit_entered.wait(timeout=_RENDEZVOUS_TIMEOUT_S)

        def replace():
            _replace_simulation_state(sid, object(), speed=0.0)
            replacement_done.set()

        replacer = threading.Thread(target=replace)
        replacer.start()
        assert not replacement_done.wait(timeout=0.05)
        release_emit.set()
        emitter.join(timeout=_RENDEZVOUS_TIMEOUT_S)
        replacer.join(timeout=_RENDEZVOUS_TIMEOUT_S)

        assert replacement_done.is_set()
        assert emitted == [
            (
                "simulation_tick",
                {"hour": 1, "run_id": first["run_id"]},
                sid,
            )
        ]
    finally:
        release_emit.set()
        _clear_simulation_state(sid)


def test_loop_rechecks_pause_after_acquiring_run_lock(monkeypatch):
    sid = "test-pause-after-lock"
    state, _ = _replace_simulation_state(
        sid,
        SimpleNamespace(simulator=object(), is_complete=lambda: False),
        speed=0.0,
    )
    drive_calls = []

    class PauseOnEnter:
        def __enter__(self):
            state["paused"] = True

        def __exit__(self, *_args):
            return False

    class StopPausedLoop(Exception):
        pass

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def sleep(self, _seconds):
            raise StopPausedLoop

    socket = Socket()
    monkeypatch.setattr(
        web_events,
        "drive_session",
        lambda *_args, **_kwargs: drive_calls.append(True),
    )
    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            PauseOnEnter(),
            "backend",
            "ok",
            True,
        )
        with pytest.raises(StopPausedLoop):
            socket.target()
        assert drive_calls == []
    finally:
        _clear_simulation_state(sid)


def _terminal_runner_document(status: str) -> dict[str, object]:
    return {
        "schema_version": "1.4.0",
        "status": status,
        "reason": "terminal reason" if status != "ok" else "",
        "error_message": "terminal failure" if status != "ok" else "",
        "run_metadata": {
            "started_at_utc": "2026-07-15T12:00:00Z",
            "feedstock_id": "lunar_mare_low_ti",
            "mass_kg": 1000.0,
            "backend": "internal-analytical",
        },
        "per_hour_summary": [
            {"hour": 1, "campaign": "C0", "T_C": 900.0, "mass_balance_pct": 0.0}
        ],
        "final_state": {"process.cleaned_melt": {"SiO2": 2.0}},
        "final": {"wall_deposit_by_species_kg": {"SiO": 0.25}},
        "stage_purity_report": {"stage_1": {"verdict": "PURE"}},
        "vapor_pressure_source_report": {
            "vapor_pressure_backend_status": "fallback",
            "authoritative_for_requested_vapor_pressure": False,
        },
    }


@pytest.mark.parametrize(
    ("status", "reason", "refusal_diagnostic"),
    [
        pytest.param("partial", "cancelled", None, id="cancelled"),
        pytest.param(
            "refused",
            "typed_refusal",
            {"status": "refused", "reason": "test refusal"},
            id="refused",
        ),
        pytest.param(
            "partial",
            "campaign_did_not_end:C0",
            None,
            id="incomplete",
        ),
    ],
)
def test_zero_step_web_projection_omits_hour_budget_flag(
    status,
    reason,
    refusal_diagnostic,
):
    projector = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(projector._session_config(), backend=backend)

    payload = web_events._full_runner_payload(
        session,
        projector=projector,
        status=status,
        reason=reason,
        error_message="",
        refusal_diagnostic=refusal_diagnostic,
    )

    assert payload["status"] == status
    assert "run_flags" not in payload["run_metadata"]


def test_web_projection_does_not_advance_until_campaign_complete_session():
    def started_session(*, until_campaign_complete):
        projector = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=0,
            until_campaign_complete=until_campaign_complete,
            run_metadata_overrides={
                "started_at_utc": "2026-11-01T00:00:00Z",
                "kernel_commit_sha": "web-zero-step-truncated",
            },
        )
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        session = SimSession()
        session.start(projector._session_config(), backend=backend)
        session.advance()
        return projector, session

    projector, session = started_session(until_campaign_complete=True)

    sim = session.simulator
    before_steps = len(session._step_results)
    before_campaign = sim.melt.campaign
    before_record = copy.deepcopy(sim.record)
    assert not session.is_complete()

    payload = web_events._full_runner_payload(
        session,
        projector=projector,
        status="partial",
        reason="cancelled",
        error_message="",
    )

    assert len(session._step_results) == before_steps
    assert sim.melt.campaign is before_campaign
    # b-1359 / 1359-R1: pin the e26c173b0 rollup on the exported document.
    # The entire live record, including its own cost_rollup, must stay intact.
    expected_cost_rollup_sha256 = (
        "5265f73631d3db5a4bc3f63dd787ef5270336b34d0e664366fb791a93561ee51"
    )
    actual_cost_rollup_sha256 = hashlib.sha256(
        json.dumps(
            payload["run_metadata"]["cost_rollup_diagnostic"],
            sort_keys=True,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    assert actual_cost_rollup_sha256 == expected_cost_rollup_sha256

    assert json.dumps(
        sim.record.__dict__,
        sort_keys=True,
        allow_nan=True,
        default=str,
    ) == json.dumps(
        before_record.__dict__,
        sort_keys=True,
        allow_nan=True,
        default=str,
    )
    assert "run_flags" not in payload["run_metadata"]
    assert not session.is_complete()


def test_recorded_document_on_unstarted_session_passes_through_flags():
    recorded = {
        "schema_version": "runner-v1",
        "status": "ok",
        "reason": "",
        "error_message": "",
        "run_metadata": {
            "run_flags": [{"code": "legacy_notice"}],
            "campaign_stops": [{"campaign": "C4", "flags": ["recorded"]}],
        },
        "extra": {"preserved": True},
    }
    session = SimSession()
    session._set_result_document(recorded)

    payload = web_events._full_runner_payload(
        session,
        status="ok",
        reason="",
        error_message="",
    )

    assert json.dumps(payload, allow_nan=False).encode() == json.dumps(
        recorded,
        allow_nan=False,
    ).encode()


def _gate_engine_failures(value, path=""):
    """Where a payload says that a gate engine was repeated or failed."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"environment_retries", "gate_provider_refusal"}:
                reason = item.get("reason") if isinstance(item, dict) else item
                yield f"{path}/{key}: {reason}"
            elif key == "failed_providers" and isinstance(item, (list, tuple)):
                for attempt in item:
                    if isinstance(attempt, dict):
                        yield (
                            f"{path}/{key}: {attempt.get('provider')}: "
                            f"{attempt.get('reason')}"
                        )
            yield from _gate_engine_failures(item, f"{path}/{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _gate_engine_failures(item, f"{path}[{index}]")


def _payload_mismatch_report(payload, text, actual_sha256, expected_sha256, path):
    """Explain a hash mismatch: a hash alone cannot, if it does not repeat."""
    try:
        path.write_text(text, encoding="utf-8")
        saved = f"payload written to {path}"
    except OSError as exc:
        saved = f"payload not written: {exc}"
    failures = "; ".join(_gate_engine_failures(payload)) or "none"
    return (
        f"payload hash {actual_sha256}, expected {expected_sha256}; {saved}; "
        f"gate engine failures in it: {failures[:2000]}"
    )


def test_payload_mismatch_report_names_gate_failures_and_survives_a_failed_write(
    tmp_path,
):
    payload = {
        "per_hour_summary": [{
            "gate": {
                "environment_retries": {"reason": "warm_call_timeout"},
                "gate_provider_step_down": {
                    "failed_providers": [
                        {"provider": "magemin-shadow", "reason": "x" * 5000},
                        None,
                    ],
                },
            },
            "other": {"gate_provider_refusal": None},
        }],
    }
    text = json.dumps(payload)
    saved = tmp_path / "payload.json"
    report = _payload_mismatch_report(payload, text, "aaa", "bbb", saved)
    assert saved.read_text(encoding="utf-8") == text
    assert "payload hash aaa, expected bbb" in report
    assert "/per_hour_summary[0]/gate/environment_retries: warm_call_timeout" in report
    assert "failed_providers: magemin-shadow: xxx" in report
    assert len(report) < 2500
    unwritable = tmp_path / "missing" / "payload.json"
    report = _payload_mismatch_report({}, "{}", "aaa", "bbb", unwritable)
    assert "payload hash aaa, expected bbb; payload not written: " in report
    assert report.endswith("gate engine failures in it: none")


def test_ordinary_zero_hour_web_projection_matches_green_payload_bytes(tmp_path):
    refusal_by_species = {
        "Mg": {
            "hot_wall": {
                "status": "refused",
                "reason": "wall_saturation_pressure_out_of_domain",
                "output_status": "status_bearing",
                "wall_temperature_K": 1800.0,
                "wall_saturation_pressure_pa": None,
            },
        },
    }
    sticking_notice = {
        "wall_saturation_pressure_refusals_by_species": refusal_by_species,
        "wall_saturation_pressure_extrapolations_by_species": {
            "Na": {"hot_wall": {"status": "extrapolated"}},
        },
        "evaporation_transport_notices_by_species": {
            # The production writer nests each species' notice by process.
            "Fe": {
                "evaporation": {"status": "notice", "reason": "parity fixture"},
            },
        },
    }
    operator_decision = {
        "event": "operator_decision",
        "decision_type": "C0_PROCEED",
        "choice": "yes",
        "recommendation": "yes",
        "context": "web projection parity fixture",
    }

    def make_session():
        projector = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            run_metadata_overrides={
                "started_at_utc": "2026-11-01T00:00:00Z",
                "kernel_commit_sha": "web-green-path-parity",
            },
        )
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        session = SimSession()
        session.start(projector._session_config(), backend=backend)
        session.advance()

        model = session.simulator.condensation_model
        model.last_sticking_alpha_provenance_notice = copy.deepcopy(
            sticking_notice
        )
        model.last_condensation_refusals_by_species = copy.deepcopy(
            refusal_by_species
        )
        model.last_condensation_authority_by_species = {
            "Mg": {"status": "refused", "reason": "parity fixture"},
        }
        session._record_operator_decision(copy.deepcopy(operator_decision))
        return projector, session

    def project(payload_projector, session):
        return web_events._full_runner_payload(
            session,
            projector=payload_projector,
            status="partial",
            reason="cancelled",
            error_message="",
        )

    projector, session = make_session()
    actual = project(projector, session)

    assert session.operator_decisions() == [operator_decision]
    # Captured from the accepted b-1310 base e26c173b0 with this exact fixture.
    # Hashing the full canonical payload catches any sticking or shadow-trace
    # drift without comparing two calls to the candidate implementation.
    actual_text = json.dumps(actual, sort_keys=True, allow_nan=False)
    # Not hashed: the record of a gate request that was repeated after a time
    # limit. One cut-off MAGEMin call in the second request adds that record,
    # changes no value, and gave the unexplained hash 2b7e9f11 of 2026-12-31.
    # Two in a row select the floor curve, and the helper raises on that.
    actual_sha256 = hashlib.sha256(
        json.dumps(
            deterministic_gate_payload(actual), sort_keys=True, allow_nan=False
        ).encode()
    ).hexdigest()
    # t-220 changes only /per_hour_summary[0]/mass_balance_pct here:
    # 1.1368683772161604e-14 (green) -> 0.0 (ledger closure).
    # b-1307 on green b877d66d69, leaf diff of this payload against green:
    # 0 values changed, 4 empty containers removed, 738 leaves added. All
    # additions are disclosure: law disclosures (run_metadata 427,
    # per_hour_summary 81), Fe / FeO_association_gas diagnostic admission
    # notices and anchor refs, MnO_gas extrapolation notices, and the redox
    # liquid-fraction gate's certified band, authority and magemin_sourced.
    # b-1359 (1359-R1), leaf diff against 04cdd1a6 on studio-2: the export no
    # longer erases the seeded evidence. 27 leaves added, all of them the Mg
    # refusal and authority, the Na extrapolation and the Fe transport notice;
    # 4 empty containers filled; 5 counts and flags of that evidence changed
    # (n_species 0 -> 1 three times, has_refusals False -> True twice).
    # b-1338, leaf diff against green 9d0427a71a: 124 added (69 of them the
    # recorded pO2_exponent), 26 removed (the passive respeciation attempt) and
    # 4 changed, all of them labels or counts: the mean-molar-mass pipe
    # fallback is no longer engaged (5 -> 0), so the Knudsen anchors are
    # computed, and the first hour's exchange direction reads "initialized".
    expected_sha256 = (
        "8bc36d03f5b3d9dea2657a3f1b0bd06b3948c3ee8e64f6809086a0b528779167"
    )
    if actual_sha256 != expected_sha256:
        pytest.fail(_payload_mismatch_report(
            actual,
            actual_text,
            actual_sha256,
            expected_sha256,
            tmp_path / "actual_payload.json",
        ))


def test_run_loop_captures_detached_mol_ledger_at_hour_boundary(monkeypatch):
    sid = "test-hourly-ledger-capture"
    captured_payloads = []
    captured_tick_kwargs = []

    class Ledger:
        balances = {"process.cleaned_melt": {"SiO2": 1.25}}

        def mol_by_account(self):
            return self.balances

    ledger = Ledger()
    sim = SimpleNamespace(
        atom_ledger=ledger,
        _poisoned_hour=None,
        _last_backend_status="out_of_domain",
        _last_backend_diagnostics={
            "backend_status_reason": "subprocess_temperature_below_minimum",
            "authoritative_for_requested_conditions": False,
        },
    )

    class Session:
        completed = False
        simulator = sim

        def is_complete(self):
            return self.completed

        def result_document(self):
            return _terminal_runner_document("ok")

    session = Session()

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def emit(self, event, _payload, room=None):
            if event == "simulation_tick":
                ledger.balances["process.cleaned_melt"]["SiO2"] = 99.0

        def sleep(self, _seconds):
            pass

    socket = Socket()
    state, lock = _replace_simulation_state(sid, session, speed=0.0)
    state["run_store"] = object()
    step_result = SimpleNamespace(
        snapshot=object(),
        backend_error="",
        per_hour_summary={"hour": 1},
        campaign_summary=None,
        decision_event=None,
    )

    def drive_one(*_args, **_kwargs):
        session.completed = True
        return iter([step_result])

    def capture_artifact(payload, _run_id, *, store):
        captured_payloads.append(copy.deepcopy(payload))
        return {"execution_status": "ok"}

    monkeypatch.setattr(web_events, "drive_session", drive_one)
    monkeypatch.setattr(
        web_events,
        "_tick_payload",
        lambda **kwargs: captured_tick_kwargs.append(kwargs) or {},
    )
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {})
    monkeypatch.setattr(web_events, "persist_run_artifact", capture_artifact)

    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            lock,
            "backend",
            "ok",
            True,
        )
        socket.target()

        assert captured_payloads[0]["per_hour_ledger"] == {
            "1": {"process.cleaned_melt": {"SiO2": 1.25}}
        }
        assert captured_tick_kwargs[0]["backend_status"] == "out_of_domain"
        assert captured_tick_kwargs[0]["backend_status_reason"] == (
            "subprocess_temperature_below_minimum"
        )
        assert captured_tick_kwargs[0]["backend_authoritative"] is False
    finally:
        _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("terminal_path", "terminal_event"),
    [
        ("complete", "simulation_complete"),
        ("refused", "simulation_status"),
        ("failed", "simulation_status"),
        ("c6_refused", "simulation_complete"),
    ],
)
def test_terminal_state_finishes_before_terminal_emit(
    monkeypatch,
    terminal_path,
    terminal_event,
):
    sid = f"test-terminal-order-{terminal_path}"
    completion_checks = iter((False, True))
    session = SimpleNamespace(
        simulator=SimpleNamespace(_poisoned_hour=None),
        is_complete=lambda: (
            terminal_path == "complete"
            or (terminal_path == "c6_refused" and next(completion_checks, True))
        ),
    )
    state, lock = _replace_simulation_state(sid, session, speed=0.0)
    observed = []

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def emit(self, event, payload, room=None):
            if event == terminal_event:
                observed.append((state["running"], state["paused"], payload))

    socket = Socket()

    def persist_terminal(*_args, status, **_kwargs):
        state["artifact_persisted"] = True
        return {"execution_status": status}

    if terminal_path == "refused":
        def drive(*_args, **_kwargs):
            raise KnudsenRegimeRefusal({"reason": "binding refusal"})
    elif terminal_path == "failed":
        def drive(*_args, **_kwargs):
            raise RuntimeError("terminal failure")
    else:
        campaign_summary = None
        if terminal_path == "c6_refused":
            campaign_summary = {
                "c6_refusal_diagnostic": {
                    "status": "refused",
                    "diagnostic": {"reason_refused": "c6 refused"},
                }
            }

        def drive(*_args, **_kwargs):
            return iter([
                SimpleNamespace(
                    snapshot=object(),
                    backend_error="",
                    per_hour_summary={"hour": 1},
                    campaign_summary=campaign_summary,
                    decision_event=None,
                )
            ])

    monkeypatch.setattr(web_events, "_persist_terminal", persist_terminal)
    monkeypatch.setattr(web_events, "drive_session", drive)
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {})
    monkeypatch.setattr(web_events, "_tick_payload", lambda **_kwargs: {})

    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            lock,
            "backend",
            "ok",
            True,
        )
        socket.target()

        assert len(observed) == 1
        assert observed[0][:2] == (False, False)
    finally:
        _clear_simulation_state(sid)


def test_tick_snapshot_is_built_before_concurrent_mutation(monkeypatch):
    sid = "test-tick-snapshot-lock-order"
    sim = SimpleNamespace(live_pressure=1.0, atom_ledger=None)
    session = SimpleNamespace(simulator=sim, is_complete=lambda: False)
    state, _ = _replace_simulation_state(sid, session, speed=0.0)
    payload_started = threading.Event()
    mutation_attempted = threading.Event()
    mutation_done = threading.Event()
    captured_ticks = []

    class TrackingLock:
        def __init__(self):
            self._lock = threading.RLock()
            self.owner = None
            self.depth = 0

        def __enter__(self):
            if threading.current_thread().name == "tick-mutator":
                mutation_attempted.set()
            self._lock.acquire()
            self.owner = threading.get_ident()
            self.depth += 1
            return self

        def __exit__(self, *_args):
            self.depth -= 1
            if self.depth == 0:
                self.owner = None
            self._lock.release()

    run_lock = TrackingLock()
    with web_events._simulations_guard:
        web_events._sim_locks[sid] = run_lock

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

    socket = Socket()
    step = SimpleNamespace(
        snapshot=object(),
        backend_error="",
        per_hour_summary={"hour": 1},
        campaign_summary=None,
        decision_event=None,
    )
    monkeypatch.setattr(
        web_events,
        "drive_session",
        lambda *_args, **_kwargs: iter([step]),
    )

    def build_tick(**_kwargs):
        payload_started.set()
        assert mutation_attempted.wait(2)
        assert run_lock.owner == threading.get_ident()
        return {"live_pressure": sim.live_pressure}

    def emit_after_mutation(_socketio, _sid, _run_id, event, payload):
        if event == "simulation_tick":
            assert mutation_done.wait(2)
            captured_ticks.append(copy.deepcopy(payload))
            state["running"] = False
            return False
        return True

    monkeypatch.setattr(web_events, "_tick_payload", build_tick)
    monkeypatch.setattr(web_events, "_emit_if_current", emit_after_mutation)

    def mutate():
        assert payload_started.wait(2)
        with run_lock:
            sim.live_pressure = 2.0
            mutation_done.set()

    mutator = threading.Thread(target=mutate, name="tick-mutator")
    mutator.start()
    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            run_lock,
            "backend",
            "ok",
            True,
        )
        socket.target()
        mutator.join(2)

        assert mutation_done.is_set()
        assert sim.live_pressure == 2.0
        assert captured_ticks[0]["live_pressure"] == 1.0
        assert captured_ticks[0]["per_hour_summary_delta"] == {"hour": 1}
        captured_tick = state["last_recipe_capture"]["tick"]
        assert captured_tick["live_pressure"] == 1.0
        assert captured_tick["per_hour_summary_delta"] == (
            captured_ticks[0]["per_hour_summary_delta"]
        )
    finally:
        mutator.join(2)
        _clear_simulation_state(sid)


@pytest.mark.parametrize("outcome", ["ok", "refused", "failed"])
def test_terminal_outcomes_persist_full_runner_document(tmp_path, monkeypatch, outcome):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    logged = []
    monkeypatch.setattr(web_events, "_safe_log", logged.append)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)

    class Session:
        simulator = SimpleNamespace(_poisoned_hour=None)

        def is_complete(self):
            return outcome == "ok"

        def result_document(self):
            recorded_outcome = "failed" if outcome == "ok" else "ok"
            return _terminal_runner_document(recorded_outcome)

    if outcome == "ok":
        monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {"done": True})
    elif outcome == "refused":
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                KnudsenRegimeRefusal({"reason": "binding refusal"})
            ),
        )
    else:
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        state["session"] = Session()
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        store = RunArtifactStore(tmp_path / "runs")
        artifact = store.load(state["run_id"])
        assert artifact is not None
        assert artifact["execution_status"] == outcome
        assert artifact["terminal"]["final_state"] == {
            "process.cleaned_melt": {"SiO2": 2.0}
        }
        assert artifact["terminal"]["final"] == {
            "wall_deposit_by_species_kg": {"SiO": 0.25}
        }
        if outcome != "ok":
            assert artifact["failure"]["error_message"]
        assert any(
            f"observed={outcome!r}; using observed outcome" in message
            for message in logged
        )
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("submitted_patch", "expected_patch", "expected_pins"),
    [
        (None, {}, []),
        (
            {"campaigns": {"C4": {"temp_range_C": [1600.0, 1660.0]}}},
            {"campaigns": {"C4": {"temp_range_C": [1600.0, 1660.0]}}},
            ["campaigns.C4.temp_range_C"],
        ),
    ],
)
def test_real_web_session_uses_canonical_runner_projector(
    tmp_path,
    monkeypatch,
    submitted_patch,
    expected_patch,
    expected_pins,
):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)

    try:
        submission = {
            "backend": "internal-analytical",
            "feedstock": "lunar_mare_low_ti",
            "mass_kg": 1000,
            "speed": 0,
            "track": "pyrolysis",
        }
        if submitted_patch is not None:
            submission["setpoints_patch"] = submitted_patch
        client.emit(
            "start_simulation",
            submission,
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        session = state["session"]
        session.advance()
        session.is_complete = lambda: True
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        artifact = RunArtifactStore(tmp_path / "runs").load(state["run_id"])
        assert artifact is not None
        assert artifact["execution_status"] == "ok"
        assert len(artifact["timesteps"]) == 1
        assert artifact["terminal"]["final_state"]
        assert artifact["terminal"]["final"]
        run_metadata = artifact["terminal"]["run_metadata"]
        assert run_metadata["backend"] == "internal-analytical"
        assert run_metadata["cost_rollup_diagnostic"]
        assert artifact["header"]["recipe_snapshot"] == {
            "setpoints_patch": expected_patch,
            "pins": expected_pins,
            "recipe_schema_version": "recipe-schema-v1",
        }
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_real_web_session_failure_persists_non_sparse_terminal(tmp_path, monkeypatch):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("terminal boom")
            ),
        )
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        artifact = RunArtifactStore(tmp_path / "runs").load(state["run_id"])
        assert artifact is not None
        assert artifact["execution_status"] == "failed"
        assert artifact["failure"]["error_message"] == "terminal boom"
        assert artifact["terminal"]["final_state"]
        assert artifact["terminal"]["final"]
        assert artifact["terminal"]["run_metadata"]["cost_rollup_diagnostic"]
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_web_run_payload_captures_effective_config_sources(monkeypatch):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    captured_payloads = []

    def capture_persist(runner_payload, _run_id, *, store):
        assert store is not None
        captured_payloads.append(copy.deepcopy(runner_payload))
        return {"execution_status": "ok"}

    monkeypatch.setattr(web_events, "persist_run_artifact", capture_persist)
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {})
    app = app_module.create_app()
    client = _identified_socket_client(app)
    before = set(_simulations)
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 12.0
    cost_parameters["parameters"]["solar_heat_cost_per_kWh"]["value"] = 0.07

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
                "setpoints_patch": {
                    "campaigns": {"C4": {"temp_range_C": [1600.0, 1660.0]}}
                },
                "cost_parameters": cost_parameters,
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        state["session"] = SimpleNamespace(
            simulator=SimpleNamespace(_poisoned_hour=None),
            is_complete=lambda: True,
            result_document=lambda: _terminal_runner_document("ok"),
        )
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        assert len(captured_payloads) == 1
        effective_config = captured_payloads[0]["effective_config"]
        assert effective_config["campaigns.C4.temp_range_C"] == {
            "value": [1600.0, 1660.0],
            "source": "override",
        }
        assert effective_config["campaigns.C4.pO2_mbar_default"]["source"] == (
            "default"
        )
        assert "campaigns.C0.pO2_mbar" not in effective_config
        assert (
            "completion_contracts.gated_steps.C0.contracts"
            not in effective_config
        )
        assert "mass_kg" not in effective_config
        captured_costs = captured_payloads[0]["cost_parameters"]["parameters"]
        assert captured_costs["electricity_cost_per_kWh"]["value"] == 12.0
        assert captured_costs["solar_heat_cost_per_kWh"]["value"] == 0.07
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_empty_setpoint_resolution_omits_effective_config():
    payload = {}
    effective_config = _effective_config_from_setpoints({}, override_paths=set())
    if effective_config:
        payload["effective_config"] = effective_config

    assert "effective_config" not in payload


@pytest.mark.parametrize(
    "terminal_path",
    ["ok", "refused", "failed", "c6_refused", "c4_refused"],
)
def test_persist_failure_visible_on_all_terminal_paths(
    tmp_path,
    monkeypatch,
    terminal_path,
):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)

    # Boilrump: C6 refusal continues the batch, so the c6_refused path must
    # reach a later normal completion (second is_complete check) before the
    # forced persistence failure fires. C4 refusal is terminal and persists
    # on the refusal path itself.
    completion_checks = iter((False, True))
    session = SimpleNamespace(
        simulator=SimpleNamespace(
            _poisoned_hour=None,
            _last_c6_refusal_diagnostic=(
                {
                    "status": "refused",
                    "campaign": "C6",
                    "diagnostic": {"reason_refused": "c6 refused"},
                }
                if terminal_path == "c6_refused"
                else {}
            ),
        ),
        is_complete=lambda: (
            terminal_path == "ok"
            or (
                terminal_path == "c6_refused"
                and next(completion_checks, True)
            )
        ),
        result_document=lambda: _terminal_runner_document(
            "ok" if terminal_path in {"ok", "c6_refused"} else "refused"
        ),
    )
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {"done": True})
    if terminal_path == "refused":
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                KnudsenRegimeRefusal({"reason": "binding refusal"})
            ),
        )
    elif terminal_path == "failed":
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("terminal boom")
            ),
        )
    elif terminal_path in {"c6_refused", "c4_refused"}:
        refusal_key = (
            "c4_refusal_diagnostic"
            if terminal_path == "c4_refused"
            else "c6_refusal_diagnostic"
        )
        refused_reason = (
            "c4_target_window_not_acquired"
            if terminal_path == "c4_refused"
            else "c6 refused"
        )
        campaign_name = "C4" if terminal_path == "c4_refused" else "C6"
        monkeypatch.setattr(web_events, "_tick_payload", lambda **_kwargs: {})
        monkeypatch.setattr(
            web_events,
            "drive_session",
            lambda *_args, **_kwargs: iter([
                SimpleNamespace(
                    snapshot=object(),
                    backend_error="",
                    per_hour_summary={},
                    campaign_summary={
                        refusal_key: {
                            "status": "refused",
                            "campaign": campaign_name,
                            "diagnostic": {
                                "reason_refused": refused_reason,
                            },
                        }
                    },
                    decision_event=None,
                )
            ]),
        )
    monkeypatch.setattr(
        web_events,
        "persist_run_artifact",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        state["session"] = session
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        events = client.get_received()
        names = [event["name"] for event in events]
        assert "simulation_complete" not in names
        assert "simulation_persistence_failed" in names
        assert "persistence_retry" not in state
        statuses = [
            event["args"][0]
            for event in events
            if event["name"] == "simulation_status"
        ]
        assert statuses[-1]["status"] == "error"
        assert statuses[-1]["reason"] == "persistence_failed"
        if terminal_path == "c4_refused":
            # C4 is terminal: persistence failure attaches typed C4 context.
            assert statuses[-1]["original_refusal_reason"] == (
                "c4_target_window_not_acquired"
            )
            assert statuses[-1]["c4_refusal_diagnostic"]["status"] == "refused"
            assert (
                statuses[-1]["c4_refusal_diagnostic"]["diagnostic"][
                    "reason_refused"
                ]
                == "c4_target_window_not_acquired"
            )
        assert state["running"] is False
        assert state["paused"] is False
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)



def test_save_ok_completion_emit_failure_is_not_persistence_failure(
    tmp_path,
    monkeypatch,
):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)
    original_emit_if_current = web_events._emit_if_current

    def fail_completion_emit(socketio, sid, run_id, event, payload):
        if event == "simulation_complete":
            raise RuntimeError("completion transport failed")
        return original_emit_if_current(socketio, sid, run_id, event, payload)

    monkeypatch.setattr(web_events, "_emit_if_current", fail_completion_emit)
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {"done": True})

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        state["session"] = SimpleNamespace(
            simulator=SimpleNamespace(_poisoned_hour=None),
            is_complete=lambda: True,
            result_document=lambda: _terminal_runner_document("ok"),
        )
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        events = client.get_received()
        names = [event["name"] for event in events]
        statuses = [
            event["args"][0]
            for event in events
            if event["name"] == "simulation_status"
        ]
        assert "simulation_complete" not in names
        assert "simulation_persistence_failed" not in names
        assert statuses[-1]["reason"] == "completion_emit_failed"
        assert state["artifact_persisted"] is True
        assert RunArtifactStore(tmp_path / "runs").load(state["run_id"]) is not None
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_c6_campaign_refusal_continues_to_normal_completion(tmp_path, monkeypatch):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    logged = []
    monkeypatch.setattr(web_events, "_safe_log", logged.append)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    before = set(_simulations)
    original_emit_if_current = web_events._emit_if_current

    def fail_refusal_emit(socketio, sid, run_id, event, payload):
        if event == "simulation_status" and payload.get("status") == "refused":
            raise AssertionError("campaign refusal must not emit terminal status")
        return original_emit_if_current(socketio, sid, run_id, event, payload)

    monkeypatch.setattr(web_events, "_emit_if_current", fail_refusal_emit)
    monkeypatch.setattr(web_events, "_tick_payload", lambda **_kwargs: {})
    monkeypatch.setattr(
        web_events,
        "drive_session",
        lambda *_args, **_kwargs: iter([
            SimpleNamespace(
                snapshot=object(),
                backend_error="",
                per_hour_summary={},
                campaign_summary={
                    "c6_refusal_diagnostic": {
                        "status": "refused",
                        "diagnostic": {"reason_refused": "c6 refused"},
                    }
                },
                decision_event=None,
            )
        ]),
    )

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        sid = (set(_simulations) - before).pop()
        state = _simulations[sid]
        completion_checks = iter((False, True))
        state["session"] = SimpleNamespace(
            simulator=SimpleNamespace(_poisoned_hour=None),
            is_complete=lambda: next(completion_checks, True),
            result_document=lambda: _terminal_runner_document("ok"),
        )
        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        assert any(
            "C6 campaign refused; continuing configured batch sequence" in message
            for message in logged
        )
        assert state["artifact_persisted"] is True
        assert state["running"] is False
        assert state["paused"] is False
        artifact = RunArtifactStore(tmp_path / "runs").load(state["run_id"])
        assert artifact is not None
        assert artifact["execution_status"] != "refused"
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_observed_terminal_without_refusal_diagnostic_clears_recorded_value():
    recorded = _terminal_runner_document("refused")
    recorded["refusal_diagnostic"] = {"reason": "stale refusal"}
    session = SimpleNamespace(result_document=lambda: recorded)

    payload = web_events._full_runner_payload(session, status="ok")

    assert "refusal_diagnostic" not in payload


def test_reduced_terminal_payload_preserves_available_submission_provenance():
    projector = SimpleNamespace(
        setpoints_patch={},
        run_metadata_overrides={"started_at_utc": "2026-07-15T12:00:00Z"},
    )
    session = SimpleNamespace(
        _config=SimpleNamespace(
            feedstock_id="lunar_mare_low_ti",
            mass_kg=1000.0,
            backend_name="internal-analytical",
            track="pyrolysis",
        ),
        simulator=SimpleNamespace(melt=SimpleNamespace(hour=3)),
        per_hour_summaries=lambda: [],
    )

    payload = web_events._available_runner_payload(
        session,
        projector=projector,
        status="failed",
        reason="runner_projection_failed",
        error_message="projection failed",
        refusal_diagnostic=None,
    )

    assert payload["run_metadata"]["started_at_utc"] == "2026-07-15T12:00:00Z"
    assert payload["recipe_snapshot"] == {
        "setpoints_patch": {},
        "pins": [],
        "recipe_schema_version": "recipe-schema-v1",
    }


def test_reduced_terminal_payload_preserves_run_notices_after_projection_failure(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=0,
    )
    session = run._start_session()
    sim = session.simulator
    sim.backend = SimpleNamespace(backend_name="alphamelts")
    sim._register_freeze_gate_liquid_fraction_providers()
    sibling_notice = {"authority": "extrapolated", "count": 1}
    fallback_notice = {
        "kind": "high_t_melt_activity_fallback",
        "authority": "extrapolated",
        "reason": "imcc_nonconvergence",
    }
    monkeypatch.setattr(
        sim,
        "engine_commissioning_run_notice",
        lambda: sibling_notice,
    )
    monkeypatch.setattr(
        sim,
        "high_t_melt_activity_run_notice",
        lambda: fallback_notice,
    )

    def fail_projection(*_args, **_kwargs):
        raise RuntimeError("forced canonical projection failure")

    monkeypatch.setattr(run, "_build_output", fail_projection)
    captured = {}

    def capture_artifact(payload, _run_id, **_kwargs):
        captured["payload"] = copy.deepcopy(payload)
        return {"execution_status": payload["status"]}

    monkeypatch.setattr(web_events, "persist_run_artifact", capture_artifact)
    sid = "test-reduced-terminal-run-notices"
    state, _lock = _replace_simulation_state(
        sid,
        session,
        speed=0.0,
        run_store=object(),
        runner_projector=run,
    )
    try:
        artifact = web_events._persist_terminal(
            None,
            sid,
            state["run_id"],
            session,
            status="ok",
        )
        assert artifact == {"execution_status": "failed"}
        metadata = captured["payload"]["run_metadata"]
        assert "diagnostic_gate_authority_notice" not in metadata
        assert metadata["engine_commissioning_notice"] == sibling_notice
        assert metadata["high_t_melt_activity_fallback_notice"] == fallback_notice
    finally:
        _clear_simulation_state(sid)


@pytest.mark.parametrize("failure_site", ["completion", "tick", "emit"])
def test_loop_projection_and_emit_failures_stop_current_run(
    monkeypatch,
    failure_site,
):
    sid = f"test-loop-failure-{failure_site}"
    emitted = []

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def emit(self, event, payload, room=None):
            if failure_site == "emit" and event == "simulation_tick":
                self.failed_tick = True
                raise RuntimeError("tick emit failed")
            emitted.append((event, payload, room))

    socket = Socket()
    sim = SimpleNamespace(_poisoned_hour=None)
    session = SimpleNamespace(
        simulator=sim,
        is_complete=lambda: failure_site == "completion",
    )
    state, lock = _replace_simulation_state(sid, session, speed=0.0)
    step_result = SimpleNamespace(
        snapshot=object(),
        backend_error="",
        per_hour_summary={},
        campaign_summary=None,
        decision_event=None,
    )
    monkeypatch.setattr(
        web_events,
        "drive_session",
        lambda *_args, **_kwargs: iter([step_result]),
    )
    if failure_site == "completion":
        monkeypatch.setattr(
            web_events,
            "_completion_payload",
            lambda _sim: (_ for _ in ()).throw(RuntimeError("completion failed")),
        )
    elif failure_site == "tick":
        monkeypatch.setattr(
            web_events,
            "_tick_payload",
            lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("tick failed")),
        )
    else:
        monkeypatch.setattr(web_events, "_tick_payload", lambda **_kwargs: {})

    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            lock,
            "backend",
            "ok",
            True,
        )
        socket.target()
        assert state["running"] is False
        assert state["paused"] is False
        statuses = [payload for event, payload, _room in emitted if event == "simulation_status"]
        assert statuses[-1]["status"] == "error"
        assert statuses[-1]["run_id"] == state["run_id"]
    finally:
        _clear_simulation_state(sid)


def test_completion_payload_exposes_final_mass_reconciliation():
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)

    payload = _completion_payload(sim)

    assert payload["mass_in_kg"] == pytest.approx(1000.0)
    assert payload["mass_out_kg"] == pytest.approx(1000.0)
    assert payload["mass_balance_error_pct"] == pytest.approx(0.0)
    assert payload["stage0_mass_balance_delta_kg"] == pytest.approx(0.0)
    assert "residual_inventory_kg" in payload


def test_completion_payload_marks_missing_metal_product_story_unavailable(
    monkeypatch,
):
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    flag = {
        "status": "unavailable",
        "authority": "unavailable",
        "reason": "EvaporationFluxConfigurationError: Si transport missing",
    }
    monkeypatch.setattr(
        web_events,
        "classify_products",
        lambda _sim: {
            "metals_plus_O2": {
                "metals_kg": {},
                "metals_total_kg": None,
                "O2_kg": None,
                "O2_partition_kg": {"stored": None, "vented": None},
                "class_total_kg": None,
                "flag": flag,
            },
            "ingots_metals": {
                "species_kg": {},
                "class_total_kg": None,
                "flag": flag,
            },
            "oxygen": {
                "O2_kg": None,
                "partition_kg": {"stored": None, "vented": None},
                "class_total_kg": None,
                "flag": flag,
            },
            "pure_silica_glass": {
                "stage_3_capture_kg": 0.0,
                "stage_3_kg_by_species": {},
                "class_total_kg": 0.0,
            },
            "glass": {
                "species_kg": {},
                "class_total_kg": 0.0,
                "pure_silica_glass_kg": 0.0,
                "industrial_mixed_glass_kg": 0.0,
            },
            "industrial_mixed_glass": {
                "mixed_melt_residual_kg": 0.0,
                "class_total_kg": 0.0,
            },
            "captured_volatiles": {
                "kg_by_species": {},
                "class_total_kg": 0.0,
            },
            "process_inventory_spent_reductant": {
                "kg_by_species": {},
                "class_total_kg": 0.0,
            },
            "refractory_ceramic_rump": {
                "rump_kg_by_species": {},
                "rump_total_kg": 0.0,
                "rump_refractory_oxides_kg": 0.0,
                "rump_silicate_residual_kg": 0.0,
                "rump_unextracted_metals_kg": 0.0,
                "rump_other_kg": 0.0,
                "class_total_kg": 0.0,
            },
            "unclassified": {
                "kg_by_species": {},
                "total_kg": 0.0,
            }
        },
    )

    payload = _completion_payload(sim)

    assert payload["product_story"]["metal_ingots"]["class_total_kg"] is None
    assert payload["product_story"]["metal_ingots"]["flag"] == flag
    assert payload["product_story_status"] == "unavailable"


def test_live_completion_payload_propagates_composition_projected_notice(
    monkeypatch,
):
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    notice = {
        "kind": "composition_projected",
        "reason": "composition_projected",
        "authority": "extrapolated",
        "notices": [{
            "bounds_source": "kress91_liquid_calibration_floor",
            "certified_band": {
                "min_T_C": 1200.0,
                "max_T_C": 1630.0,
            },
            "floor_T_C": 1200.0,
            "temperature_band_case": "below_1200C_extrapolation",
            "temperature_band_status": (
                "extrapolation_below_calibration_floor"
            ),
        }],
    }
    monkeypatch.setattr(
        sim,
        "composition_projected_liquidus_run_notice",
        lambda: copy.deepcopy(notice),
    )
    payload = _completion_payload(sim)
    assert payload["composition_projected_liquidus_notice"] == notice

    sid = "test-live-completion-projected-notice"
    session = SimpleNamespace(
        simulator=sim,
        is_complete=lambda: True,
        result_document=lambda: _terminal_runner_document("ok"),
    )
    state, lock = _replace_simulation_state(sid, session, speed=0.0)
    emitted = []

    class Socket:
        def start_background_task(self, target):
            self.target = target
            return object()

        def emit(self, event, payload, room=None):
            if event == "simulation_complete":
                emitted.append(payload)

    monkeypatch.setattr(
        web_events,
        "_persist_terminal",
        lambda *_args, status, **_kwargs: {
            "execution_status": status,
        },
    )
    socket = Socket()
    try:
        web_events._start_background_loop(
            socket,
            sid,
            state["run_id"],
            lock,
            "backend",
            "ok",
            True,
        )
        socket.target()
        assert emitted[0]["composition_projected_liquidus_notice"] == notice
    finally:
        _clear_simulation_state(sid)


def test_completion_ceramic_panel_classifies_product_story_refractory_slice(
    monkeypatch,
):
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    terminal_rump = {
        "CaO": 25.0,
        "Al2O3": 35.0,
        "SiO2": 30.0,
        "MgO": 8.0,
        "TiO2": 2.0,
    }
    monkeypatch.setattr(
        sim,
        "_terminal_rump_by_species",
        lambda: dict(terminal_rump),
    )
    monkeypatch.setattr(
        sim,
        "_terminal_rump_by_class",
        lambda: {
            "refractory_oxides": 70.0,
            "silicate_residual": 30.0,
            "unextracted_metals": 0.0,
            "other": 0.0,
        },
    )
    monkeypatch.setattr(
        web_events,
        "_product_story_payload",
        lambda _sim, **_kwargs: {
            "refractory_ceramic": {
                "species_kg": {
                    species: round(mass, 2)
                    for species, mass in sorted(terminal_rump.items())
                    if species in TERMINAL_RUMP_REFRACTORY_OXIDES
                }
            },
            "terminal_residue": {
                "species_kg": {
                    species: round(mass, 2)
                    for species, mass in sorted(terminal_rump.items())
                    if species not in TERMINAL_RUMP_REFRACTORY_OXIDES
                }
            },
        },
    )

    payload = _completion_payload(sim)
    refractory_species = {
        species: mass
        for species, mass in terminal_rump.items()
        if species in TERMINAL_RUMP_REFRACTORY_OXIDES
    }

    assert payload["product_story"]["refractory_ceramic"]["species_kg"] == {
        species: round(mass, 2)
        for species, mass in sorted(refractory_species.items())
    }
    assert payload["product_story"]["terminal_residue"]["species_kg"] == {
        "SiO2": 30.0
    }
    assert payload["ceramic_rump_panel"]["composition_wt_pct"] == {
        "Al2O3": 50.0,
        "CaO": 35.714,
        "MgO": 11.429,
        "TiO2": 2.857,
    }
    assert (
        payload["ceramic_rump_panel"]["match"]["ceramic_id"]
        == "calcium_aluminate_refractory"
    )


def test_completion_rump_outputs_inherit_partial_exclusions(monkeypatch):
    sim, _snapshot = _sim_with_mass_balance_snapshot(0.0)
    terminal_rump = {
        "CaO": 25.0,
        "Al2O3": 35.0,
        "SiO2": 30.0,
        "MgO": 8.0,
        "TiO2": 2.0,
    }
    excluded = [{
        "species": "Si",
        "account": "process.cleaned_melt",
        "reason": "missing LJ row",
        "upper_bound_kg": "unbounded",
    }]
    estimated_contributions = [{
        "species": "SiO",
        "account": "process.cleaned_melt",
        "authority": "status_bearing",
        "reason": "estimated carrier row",
    }]
    monkeypatch.setattr(
        sim, "_terminal_rump_by_species", lambda: dict(terminal_rump)
    )
    monkeypatch.setattr(
        web_events,
        "classify_products",
        lambda _sim: {
            "refractory_ceramic_rump": {
                "status": "partial",
                "class_total_kg": 60.0,
                "availability_flag": {"status": "partial"},
                "excluded": excluded,
                "estimated_contributions": estimated_contributions,
                "rump_silicate_residual_kg": 30.0,
            }
        },
    )

    payload = _completion_payload(sim)

    for bucket in (
        payload["product_story"]["refractory_ceramic"],
        payload["product_story"]["terminal_residue"],
    ):
        assert bucket["status"] == "partial"
        assert bucket["excluded"] == excluded
    ceramic_panel = payload["ceramic_rump_panel"]
    assert ceramic_panel["product_class_status"] == "partial"
    assert ceramic_panel["availability_flag"]["status"] == "partial"
    assert ceramic_panel["excluded"] == excluded
    assert ceramic_panel["estimated_contributions"] == estimated_contributions


def test_web_payloads_preserve_full_precision_mass_balance_error(
    monkeypatch,
):
    sim, snapshot = _sim_with_mass_balance_snapshot(6.25e-12)

    monkeypatch.setattr(sim, "_make_snapshot", lambda: snapshot)

    tick_payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )
    completion_payload = _completion_payload(sim)

    assert tick_payload["mass_balance_error_pct"] == pytest.approx(6.25e-12)
    assert tick_payload["mass_balance_error_breached"] is True
    assert completion_payload["mass_balance_error_pct"] == pytest.approx(6.25e-12)
    assert completion_payload["mass_balance_error_breached"] is True


@pytest.mark.parametrize("pressure_mbar", [0.0004, 0.0])
def test_tick_payload_preserves_pressure_values(pressure_mbar):
    sim, snapshot = _sim_with_mass_balance_snapshot(0.0)
    snapshot.overhead.pressure_mbar = pressure_mbar
    sim.melt.p_total_mbar = pressure_mbar

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )
    serialized = json.loads(json.dumps({
        "pressure_mbar": payload["pressure_mbar"],
        "p_total_mbar": payload["p_total_mbar"],
    }))

    assert type(payload["pressure_mbar"]) is float
    assert payload["pressure_mbar"] == pressure_mbar
    assert type(serialized["pressure_mbar"]) is float
    assert serialized["pressure_mbar"] == pressure_mbar
    assert type(payload["p_total_mbar"]) is float
    assert payload["p_total_mbar"] == pressure_mbar
    assert type(serialized["p_total_mbar"]) is float
    assert serialized["p_total_mbar"] == pressure_mbar


def test_tick_payload_exposes_non_authoritative_backend_domain_gate():
    sim, snapshot = _sim_with_mass_balance_snapshot(0.0)

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="Using AlphaMELTSBackend",
        backend_status="out_of_domain",
        backend_status_reason="subprocess_temperature_below_minimum",
        backend_authoritative=False,
    )

    assert payload["backend_status"] == "out_of_domain"
    assert payload["backend_status_reason"] == (
        "subprocess_temperature_below_minimum"
    )
    assert payload["backend_authoritative"] is False
    assert payload["backend_fallback_active"] is False
    assert payload["backend_message"] == "Using AlphaMELTSBackend"


@pytest.mark.parametrize(
    (
        "fallback_status",
        "fallback_authoritative",
        "call_status",
        "call_diagnostics",
        "expected",
    ),
    [
        (
            "ok",
            True,
            "out_of_domain",
            {
                "backend_status_reason": (
                    "subprocess_temperature_below_minimum"
                ),
                "authoritative_for_requested_conditions": False,
            },
            (
                "out_of_domain",
                "subprocess_temperature_below_minimum",
                False,
            ),
        ),
        (
            "internal-analytical",
            False,
            "ok",
            {},
            ("ok", "", False),
        ),
        # SC-109: status ok + missing authority flag must not default true.
        (
            "ok",
            True,
            "ok",
            {},
            ("ok", "", False),
        ),
        (
            "ok",
            True,
            "ok",
            {"authoritative_for_requested_conditions": True},
            ("ok", "", True),
        ),
    ],
)
def test_per_tick_backend_resolution_never_promotes_selection_authority(
    fallback_status,
    fallback_authoritative,
    call_status,
    call_diagnostics,
    expected,
):
    sim = SimpleNamespace(
        _last_backend_status=call_status,
        _last_backend_diagnostics=call_diagnostics,
    )

    assert web_events._per_tick_backend_resolution(
        sim,
        fallback_status=fallback_status,
        fallback_authoritative=fallback_authoritative,
    ) == expected


def test_web_mass_balance_threshold_matches_kernel_abort_invariant():
    from simulator.optimize.evaluate import MASS_BALANCE_ABORT_PCT

    # Production owns three percent-domain constants plus the runner's public
    # alias.  The snapshot quantity is percent, not fraction, and the mandate
    # fixes its closure bound at 5e-12 %, so no factor-of-100 conversion applies.
    # Exact equality intentionally fails if any surface moves, even if that
    # surface remains internally self-consistent at a different boundary.
    assert runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT == 5.0e-12
    assert (
        runner_module.SIO_TSWEEP_MASS_BALANCE_LIMIT_PCT
        == runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT
    )
    assert MASS_BALANCE_ABORT_PCT == runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT
    assert (
        _MASS_BALANCE_ERROR_BREACH_PCT
        == runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT
    )


@pytest.mark.parametrize(
    ("error_pct", "expected_breached"),
    [
        (
            runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT * (1.0 - 1.0e-6),
            False,
        ),
        (runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT, False),
        (
            runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT * (1.0 + 1.0e-6),
            True,
        ),
    ],
)
def test_mass_balance_surfaces_enforce_numeric_boundary(
    error_pct,
    expected_breached,
):
    from simulator.optimize.evaluate import (
        EngineBugAbort,
        _abort_on_mass_balance_breach,
    )

    sim, snapshot = _sim_with_mass_balance_snapshot(error_pct)
    sim.campaign_mgr.last_pO2_enforcement = object()

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )

    # Production emits the snapshot's percent value and a breach flag, the
    # runner zero-normalizes only in-bound percent dust after pO2 enforcement,
    # and the optimizer aborts only out of bounds.  These checks fail if any
    # live gate moves or disappears, even when the numeric payload stays valid.
    assert payload["mass_balance_error_pct"] == error_pct
    assert payload["mass_balance_error_category"] is None
    assert payload["mass_balance_error_breached"] is expected_breached

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )
    assert summary["mass_balance_pct"] == (
        error_pct if expected_breached else 0.0
    )

    abort_args = {
        "run_execution": SimpleNamespace(snapshots=(snapshot,)),
        "patch": SimpleNamespace(),
        "candidate_id": "mass-balance-boundary-test",
        "eval_spec": SimpleNamespace(),
        "key": "mass-balance-boundary-test",
    }
    if expected_breached:
        with pytest.raises(EngineBugAbort, match="mass balance breach"):
            _abort_on_mass_balance_breach(**abort_args)
    else:
        _abort_on_mass_balance_breach(**abort_args)


def test_runner_summary_uses_named_mass_balance_limit(monkeypatch):
    original_limit = runner_module.RUNNER_MASS_BALANCE_LIMIT_PCT
    observed_pct = original_limit * 0.75
    monkeypatch.setattr(
        runner_module,
        "RUNNER_MASS_BALANCE_LIMIT_PCT",
        original_limit * 0.5,
    )
    sim, snapshot = _sim_with_mass_balance_snapshot(observed_pct)
    sim.campaign_mgr.last_pO2_enforcement = object()

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    # Production emits the nonzero percent because it exceeds the patched
    # named limit.  This fails under correct-but-different old-literal behavior,
    # proving the live comparison depends on the named owner rather than 5e-12.
    assert summary["mass_balance_pct"] == observed_pct


def test_web_mass_balance_category_breaches_with_small_numeric_error():
    sim, snapshot = _sim_with_mass_balance_snapshot(
        4.99e-12,
        category="zero_input_basis_breach",
    )

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )

    assert payload["mass_balance_error_pct"] == pytest.approx(4.99e-12)
    assert payload["mass_balance_error_category"] == "zero_input_basis_breach"
    assert payload["mass_balance_error_breached"] is True


@pytest.mark.parametrize("error_pct", [float("nan"), float("inf"), float("-inf")])
def test_web_mass_balance_non_finite_error_fails_closed(error_pct):
    sim, snapshot = _sim_with_mass_balance_snapshot(error_pct)

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )

    assert payload["mass_balance_error_pct"] is None
    assert (
        payload["mass_balance_error_category"]
        == "non_finite_mass_balance_error"
    )
    assert payload["mass_balance_error_breached"] is True
    json.dumps(payload, allow_nan=False)


def test_completion_payload_exposes_mass_balance_category_when_pct_none(
    monkeypatch,
):
    sim, snapshot = _sim_with_mass_balance_snapshot(
        None, category="zero_input_basis_breach")

    monkeypatch.setattr(sim, "_make_snapshot", lambda: snapshot)

    payload = _completion_payload(sim)

    assert payload["mass_balance_error_pct"] is None
    assert payload["mass_balance_error_category"] == "zero_input_basis_breach"
    assert payload["mass_balance_error_breached"] is True


def test_simulation_tick_exposes_live_pot_and_flue_composition(monkeypatch):
    captured_tasks = []
    drive_calls = {"count": 0}

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    def one_tick_drive(session, *args, **kwargs):
        drive_calls["count"] += 1
        if drive_calls["count"] > 1:
            return iter(())
        snapshot = session.simulator._make_snapshot()
        snapshot.hour = 1
        snapshot.evap_flux = EvaporationFlux(
            species_kg_hr={"Na": 1.25, "SiO": 0.5},
        )
        snapshot.evap_flux.update_totals()
        snapshot.melt_offgas_O2_mol_hr = 2.0
        return iter([
            SimpleNamespace(
                snapshot=snapshot,
                backend_error="",
                per_hour_summary={"hour": 1},
                campaign_summary=None,
                decision_event=None,
            )
        ])

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr("web.events.drive_session", one_tick_drive)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        received = client.get_received()
        ticks = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_tick"
        ]

        assert len(ticks) == 1
        tick = ticks[0]
        assert tick["mass_balance_error_pct"] == pytest.approx(0.0)
        assert tick["pot_composition"]["SiO2"] > 0
        assert tick["pot_composition_units"] == "kg"
        assert tick["pot_composition_wt_pct"]["SiO2"] > 0
        assert tick["flue_composition"]["Na"] == pytest.approx(1.25)
        assert tick["flue_composition"]["SiO"] == pytest.approx(0.5)
        assert tick["flue_composition"]["O2"] == pytest.approx(
            2.0 * 31.998 / 1000.0
        )
        assert tick["flue_composition_units"] == "kg/hr"
    finally:
        for sid in list(_simulations):
            _clear_simulation_state(sid)
        client.disconnect()


def test_web_failure_status_and_cleanup_survive_poison_enrichment_failure(
    monkeypatch,
    tmp_path,
):
    captured_tasks = _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        state, _ = _current_simulation_state(sid)
        assert state is not None

        class RaisingPoisonSim:
            @property
            def _poisoned_hour(self):
                raise LookupError("poison metadata unavailable")

        class HostileSession:
            simulator = RaisingPoisonSim()

            def is_complete(self):
                return False

        state["session"] = HostileSession()

        def fail_drive_session(*_args, **_kwargs):
            raise RuntimeError("primary abort")

        monkeypatch.setattr(web_events, "drive_session", fail_drive_session)

        target, args, kwargs = captured_tasks.pop()
        target(*args, **kwargs)

        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]
        assert statuses == [
            {
                "status": "error",
                "message": "primary abort",
                "backend_status": "unavailable",
                "backend_authoritative": False,
                "backend_message": "Using built-in fallback",
                "run_id": state["run_id"],
            }
        ]
        assert state["running"] is False
        assert state["paused"] is False
    finally:
        client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


def test_per_hour_summary_redox_fields_reach_socket_and_recipe_capture_live_path(
    monkeypatch,
):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    original_emit = web_events._emit_if_current

    def emit_and_stop_after_summary(socketio, sid, run_id, event, payload):
        emitted = original_emit(socketio, sid, run_id, event, payload)
        if event == "per_hour_summary":
            state, _ = _current_simulation_state(sid, run_id)
            if state is not None:
                state["running"] = False
        return emitted

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr(web_events, "_get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(web_events, "_emit_if_current", emit_and_stop_after_summary)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        received = client.get_received()
        summaries = [
            event["args"][0]
            for event in received
            if event["name"] == "per_hour_summary"
        ]
        assert len(summaries) == 1
        summary = summaries[0]
        redox = summary["fe_redox_split"]
        for key in (
            "fO2_log",
            "ferric_frac",
            "ferrous_frac",
            "fe3_over_sigma_fe",
            "fe2o3_over_feo_molar",
            "native_fe_frac",
            "native_fe_saturation_event",
            "diagnostic_only",
            "source",
        ):
            assert key in redox
        assert redox["diagnostic_only"] is True
        event = redox["native_fe_saturation_event"]
        assert event["native_fe_event"]
        assert event["native_fe_event_status"]

        stage_3 = summary["stage_3_capture"]
        for key in ("Fe_kg", "total_kg", "Fe_wt_pct"):
            assert key in stage_3

        breakdown = summary["redox_source_breakdown"]
        for key in (
            "net_mol_o2_equiv",
            "delta_log10_fO2",
            "ferric_divergence",
            "source_campaign",
            "source_hour",
            "source_campaign_hour",
        ):
            assert key in breakdown

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        capture = state["last_recipe_capture"]["per_hour_summary"]
        assert capture["fe_redox_split"]["fO2_log"] == pytest.approx(
            redox["fO2_log"]
        )
        assert capture["fe_redox_split"]["native_fe_saturation_event"] == event
        assert capture["stage_3_capture"]["Fe_wt_pct"] == pytest.approx(
            stage_3["Fe_wt_pct"]
        )
        assert capture["redox_source_breakdown"]["ferric_divergence"]["status"] == (
            breakdown["ferric_divergence"]["status"]
        )
    finally:
        client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


def test_optional_native_fe_nested_redox_payloads_reach_socket_and_recipe_capture(
    monkeypatch,
):
    captured_tasks = []
    drive_calls = {"count": 0}
    redox_summary = copy.deepcopy(_producer_backed_redox_per_hour_summary())
    redox_summary["fe_redox_split"]["native_fe_saturation_event"] = {
        "native_fe_event": "native_fe_partitioned_saturation",
        "native_fe_event_reason": "native_fe_saturation_split_applied",
        "native_fe_event_status": "ok",
    }
    redox_summary["fe_redox_split"]["native_fe_partition"] = {
        "native_fe_pool_mol": 12.5,
        "native_fe_tap_mol": 12.0,
        "native_fe_vapor_mol": 0.5,
        "native_fe_vapor_escape_fraction_of_pool": 0.04,
    }

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    def one_tick_drive(session, *args, **kwargs):
        drive_calls["count"] += 1
        if drive_calls["count"] > 1:
            return iter(())
        snapshot = session.simulator._make_snapshot()
        snapshot.hour = 1
        return iter([
            SimpleNamespace(
                snapshot=snapshot,
                backend_error="",
                per_hour_summary=copy.deepcopy(redox_summary),
                campaign_summary=None,
                decision_event=None,
            )
        ])

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr("web.events.drive_session", one_tick_drive)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        received = client.get_received()
        summaries = [
            event["args"][0]
            for event in received
            if event["name"] == "per_hour_summary"
        ]
        assert len(summaries) == 1
        redox = summaries[0]["fe_redox_split"]
        assert redox["native_fe_saturation_event"]["native_fe_event"] == (
            "native_fe_partitioned_saturation"
        )
        assert redox["native_fe_saturation_event"]["native_fe_event_status"] == "ok"
        assert redox["native_fe_partition"]["native_fe_pool_mol"] == pytest.approx(
            12.5
        )
        assert redox["native_fe_partition"]["native_fe_tap_mol"] == pytest.approx(
            12.0
        )
        assert redox["native_fe_partition"]["native_fe_vapor_mol"] == pytest.approx(
            0.5
        )

        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        state, _ = _current_simulation_state(new_sids.pop())
        capture_redox = state["last_recipe_capture"]["per_hour_summary"][
            "fe_redox_split"
        ]
        assert capture_redox["native_fe_saturation_event"] == (
            redox["native_fe_saturation_event"]
        )
        assert capture_redox["native_fe_partition"]["native_fe_vapor_mol"] == (
            pytest.approx(redox["native_fe_partition"]["native_fe_vapor_mol"])
        )
    finally:
        for sid in list(_simulations):
            _clear_simulation_state(sid)
        client.disconnect()


def test_simulation_tick_exposes_mass_balance_category_when_pct_none(
    monkeypatch,
):
    captured_tasks = []
    drive_calls = {"count": 0}

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    def one_tick_drive(session, *args, **kwargs):
        drive_calls["count"] += 1
        if drive_calls["count"] > 1:
            return iter(())
        snapshot = session.simulator._make_snapshot()
        snapshot.hour = 1
        snapshot.mass_balance_error_pct = None
        setattr(
            snapshot,
            "mass_balance_error_category",
            "zero_input_basis_breach",
        )
        return iter([
            SimpleNamespace(
                snapshot=snapshot,
                backend_error="",
                per_hour_summary={"hour": 1},
                campaign_summary=None,
                decision_event=None,
            )
        ])

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr("web.events.drive_session", one_tick_drive)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        received = client.get_received()
        ticks = [
            event["args"][0]
            for event in received
            if event["name"] == "simulation_tick"
        ]

        assert len(ticks) == 1
        tick = ticks[0]
        assert tick["mass_balance_error_pct"] is None
        assert tick["mass_balance_error_category"] == "zero_input_basis_breach"
    finally:
        for sid in list(_simulations):
            _clear_simulation_state(sid)
        client.disconnect()

def test_socketio_c4_refusal_is_terminal_before_next_decision(
    monkeypatch,
    tmp_path,
):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    def refused_c4_drive(session, *args, **kwargs):
        snapshot = session.simulator._make_snapshot()
        snapshot.hour = 1
        refusal = {
            "status": "refused",
            "reaction_family": "c4_mg_selective_pyrolysis",
            "hour": 1,
            "campaign_hour": 59,
            "campaign": "C4",
            "temperature_C": 1220.0,
            "diagnostic": {
                "reason_refused": "c4_target_window_not_acquired",
                "requested_window_C": [1580.0, 1670.0],
                "temperature_C": 1220.0,
                "elapsed_hours": 60.0,
                "acquisition_limit_hr": 60.0,
                "acquisition_limit_source": (
                    "setpoint:C4.max_target_acquisition_hr"
                ),
            },
        }
        return iter([
            SimpleNamespace(
                snapshot=snapshot,
                backend_error="",
                per_hour_summary={"hour": 1},
                campaign_summary={"c4_refusal_diagnostic": refusal},
                decision_event={"decision_type": "branch_one_two"},
            )
        ])

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr("web.events.drive_session", refused_c4_drive)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        events = client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        statuses = [
            event["args"][0]
            for event in events
            if event["name"] == "simulation_status"
        ]
        refusal = next(
            status for status in statuses if status.get("status") == "refused"
        )

        assert refusal["reason"] == "c4_target_window_not_acquired"
        assert refusal["c4_refusal_diagnostic"]["campaign"] == "C4"
        assert "decision_required" not in [event["name"] for event in events]
        artifact = RunArtifactStore(tmp_path / "runs").load(refusal["run_id"])
        assert artifact is not None
        assert artifact["execution_status"] == "refused"
        assert artifact["failure"]["reason"] == refusal["reason"]
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)

def test_socketio_continues_after_binding_c6_refusal_and_retains_diagnostic(
    monkeypatch,
    tmp_path,
):
    """Boilrump composition: C6 campaign-scoped refusal must not terminal-stop
    the Socket.IO loop. Synthetic drive yields C6 refusal then a normal tick so
    the test stays off the full lunar path wall-clock (C4 acquisition can make
    that path exceed 300 s under liquidus)."""
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def run_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        target()
        return {"captured_task": len(captured_tasks)}

    c6_refusal = {
        "status": "refused",
        "reaction_family": "c6_mg_thermite",
        "campaign": "C6",
        "diagnostic": {
            "reason_refused": "c6_hold_target_not_acquired",
        },
    }
    calls = {"n": 0}

    def continues_after_c6_drive(session, *args, **kwargs):
        calls["n"] += 1
        # Avoid real liquidus/snapshot work in this composition unit test.
        snapshot = SimpleNamespace(hour=calls["n"])
        if calls["n"] == 1:
            return iter([
                SimpleNamespace(
                    snapshot=snapshot,
                    backend_error="",
                    per_hour_summary={"hour": 1},
                    campaign_summary={
                        "campaign": "C6",
                        "c6_refusal_diagnostic": c6_refusal,
                    },
                    decision_event=None,
                )
            ])
        # Second operator step still advances after C6 refusal; then mark
        # complete so the outer Socket.IO loop exits.
        session.simulator._last_c6_refusal_diagnostic = dict(c6_refusal)
        session.is_complete = lambda: True
        return iter([
            SimpleNamespace(
                snapshot=snapshot,
                backend_error="",
                per_hour_summary={"hour": 2},
                campaign_summary={"campaign": "C7_CA_ALUMINOTHERMIC"},
                decision_event=None,
            )
        ])

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr("web.events.drive_session", continues_after_c6_drive)
    monkeypatch.setattr(web_events, "_tick_payload", lambda **_kwargs: {"hour": 0})
    monkeypatch.setattr(web_events, "_completion_payload", lambda _sim: {"done": True})
    monkeypatch.setattr(
        web_events,
        "persist_run_artifact",
        lambda *_a, **_k: {
            "execution_status": "ok",
            "run_id": "synthetic",
            "timesteps": [],
        },
    )
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        run_background_task,
    )
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")
    client = _identified_socket_client(app)
    assert client.is_connected()
    client.get_received()
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        events = client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        # Background task runs the full operator loop synchronously here.
        names = [event["name"] for event in events]
        statuses = [
            event["args"][0]
            for event in events
            if event["name"] == "simulation_status"
        ]
        # C6 refuse must not emit a terminal refused status (C4 latch does).
        assert not any(status.get("status") == "refused" for status in statuses)
        assert "campaign_complete_summary" in names
        c6_summaries = [
            event["args"][0]
            for event in events
            if event["name"] == "campaign_complete_summary"
            and event["args"][0].get("campaign") == "C6"
        ]
        assert c6_summaries
        assert c6_summaries[0]["c6_refusal_diagnostic"]["diagnostic"][
            "reason_refused"
        ] == "c6_hold_target_not_acquired"
        # Loop continued past C6 into a later campaign summary.
        assert any(
            event["name"] == "campaign_complete_summary"
            and event["args"][0].get("campaign") == "C7_CA_ALUMINOTHERMIC"
            for event in events
        )
        # Completed cleanly (ok path), not refused-terminal.
        assert any(
            event["name"] == "simulation_complete" for event in events
        ) or any(
            s.get("status") in {"ok", "error"} and s.get("reason") != "refused"
            for s in statuses
        )
        # Contrast: C4 terminal path is covered by
        # test_socketio_c4_refusal_is_terminal_before_next_decision.
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


class RaisingCleanedMeltLedger:
    def project_account_kg(self, account):
        assert account == "process.cleaned_melt"
        raise RuntimeError("cleaned melt unavailable")


def _cleaned_melt_test_sim():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    setpoints = load_config_bundle().setpoints
    setpoints["campaigns"] = {}
    sim = PyrolysisSimulator(
        backend,
        setpoints,
        {
            "s_type": {
                "label": "S type",
                "composition_wt_pct": {
                    "SiO2": 51.5,
                    "FeO": 13.0,
                    "MgO": 34.0,
                },
            },
        },
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("s_type")
    return sim, sim._make_snapshot()


@pytest.mark.parametrize("ledger", [None, RaisingCleanedMeltLedger()])
def test_tick_omits_pot_composition_when_cleaned_melt_ledger_unavailable(
    ledger,
):
    sim, snapshot = _cleaned_melt_test_sim()
    assert snapshot.inventory.melt_oxide_kg["SiO2"] > 0
    sim.atom_ledger = ledger

    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )

    assert payload["pot_composition"] == {}
    assert payload["pot_composition_wt_pct"] == {}


def test_tick_keeps_trace_species_keys_in_pot_composition(monkeypatch):
    sim, snapshot = _cleaned_melt_test_sim()
    ledger = sim.atom_ledger
    project_account_kg = ledger.project_account_kg

    def project_with_trace_species(account):
        species = project_account_kg(account)
        if account == "process.cleaned_melt":
            return {**species, "PbO": 1e-13}
        return species

    monkeypatch.setattr(ledger, "project_account_kg", project_with_trace_species)
    payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )

    assert payload["pot_composition"].get("PbO") == 0.0
    assert payload["pot_composition_wt_pct"].get("PbO") == 0.0


def test_web_pause_resume_is_result_neutral(monkeypatch, tmp_path):
    captured_tasks = []

    def force_internal_analytical_backend(_backend_name):
        backend = InternalAnalyticalBackend()
        backend.initialize({})
        return backend

    def capture_background_task(target, *args, **kwargs):
        captured_tasks.append(target)
        return {"captured_task": len(captured_tasks)}

    monkeypatch.setattr("web.events._get_backend", force_internal_analytical_backend)
    monkeypatch.setattr(
        app_module.socketio,
        "start_background_task",
        capture_background_task,
    )
    app = app_module.create_app()
    app.config["RUN_ARTIFACT_DIR"] = str(tmp_path / "runs")

    def start_web_session():
        before = set(_simulations)
        client = _identified_socket_client(app)
        assert client.is_connected()
        client.get_received()
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        client.get_received()
        new_sids = set(_simulations) - before
        assert len(new_sids) == 1
        sid = new_sids.pop()
        state, _ = _current_simulation_state(sid)
        assert state is not None
        return client, sid, state

    clients = []
    try:
        paused_client, paused_sid, paused_state = start_web_session()
        clients.append(paused_client)
        paused_client.emit("pause_simulation")
        paused_client.emit("resume_simulation")
        paused_client.get_received()
        assert paused_state["paused"] is False

        unpaused_client, unpaused_sid, unpaused_state = start_web_session()
        clients.append(unpaused_client)

        paused_results = [
            result.per_hour_summary
            for result in drive_auto_apply(paused_state["session"], 3)
        ]
        unpaused_results = [
            result.per_hour_summary
            for result in drive_auto_apply(unpaused_state["session"], 3)
        ]

        # Only one of the two runs may have had to repeat a timed-out request.
        assert deterministic_gate_payload(
            paused_results
        ) == deterministic_gate_payload(unpaused_results)
        assert (
            paused_state["session"].simulator.product_ledger()
            == unpaused_state["session"].simulator.product_ledger()
        )
    finally:
        for client in clients:
            client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    "feedstock_field, label",
    [
        ({}, "absent"),
        ({"feedstock": ""}, "empty string"),
        ({"feedstock": "   "}, "whitespace only"),
    ],
)
def test_start_without_feedstock_refuses_and_names_the_reason(
    monkeypatch, feedstock_field, label
):
    """A missing feedstock must REFUSE, and the refusal must be named.

    The server used to read data.get("feedstock", "lunar_mare_low_ti"), so a
    start naming no feedstock ran a full simulation on lunar mare and produced a
    complete product ledger attributed to a feedstock the operator never chose.
    The only guard was client-side (an alert() in simulator-controls.js that
    returns before emitting), so a browser could not reach it but any other
    caller could.

    This asserts the SPECIFIC error_type, not merely "it did not start". A test
    that accepts any failure would pass on an unrelated exception and would go
    on passing if the refusal were later replaced by a crash.
    """
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    assert client.is_connected()

    client.emit(
        "start_simulation",
        {"mass_kg": 1000, "speed": 0, "track": "pyrolysis", **feedstock_field},
    )

    payloads = [
        (message.get("args") or [{}])[0]
        for message in client.get_received()
        if message.get("name") == "simulation_status"
    ]
    error_types = {
        payload.get("error_type")
        for payload in payloads
        if isinstance(payload, dict)
    }
    assert "feedstock_required" in error_types, (
        f"start with {label} feedstock should refuse as feedstock_required; "
        f"got {payloads!r}"
    )
    statuses = {
        payload.get("status") for payload in payloads if isinstance(payload, dict)
    }
    assert "started" not in statuses, (
        f"start with {label} feedstock must not begin a run; got {payloads!r}"
    )


def test_start_with_valid_feedstock_still_starts(monkeypatch):
    """Positive control for the refusal above.

    Without this, a change that refused EVERY start would leave the refusal
    tests green while breaking the product entirely.
    """
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    client.emit(
        "start_simulation",
        {
            "backend": "internal-analytical",
            "feedstock": "lunar_mare_low_ti",
            "mass_kg": 1000,
            "speed": 0,
            "track": "pyrolysis",
        },
    )
    statuses = {
        (message.get("args") or [{}])[0].get("status")
        for message in client.get_received()
        if message.get("name") == "simulation_status"
    }
    assert "started" in statuses, f"valid feedstock should start; got {statuses!r}"


@pytest.mark.parametrize("mass_kg", [None, ""])
def test_start_with_cleared_mass_refuses_instead_of_defaulting(
    monkeypatch, mass_kg
):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": mass_kg,
                "speed": 0,
                "track": "pyrolysis",
            },
        )
        statuses = [
            (message.get("args") or [{}])[0]
            for message in client.get_received()
            if message.get("name") == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "invalid_run_input"
        assert "mass_kg" in statuses[-1]["message"]
    finally:
        client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


def test_start_with_invalid_mre_policy_is_typed_refusal(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    try:
        client.emit(
            "start_simulation",
            {
                "backend": "internal-analytical",
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 10,
                "speed": 0,
                "track": "pyrolysis",
                "c5_enabled": True,
            },
        )
        statuses = [
            (message.get("args") or [{}])[0]
            for message in client.get_received()
            if message.get("name") == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "invalid_run_input"
    finally:
        client.disconnect()
        for sid in list(_simulations):
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [
        ("pause_simulation", None),
        ("resume_simulation", None),
        ("make_decision", {"choice": "A"}),
        ("adjust_parameter", {"param": "speed", "value": 1}),
    ],
)
def test_control_event_refuses_without_active_run(event_name, payload):
    app = app_module.create_app()
    client = _identified_socket_client(app)
    try:
        if payload is None:
            client.emit(event_name)
        else:
            client.emit(event_name, payload)
        statuses = [
            (message.get("args") or [{}])[0]
            for message in client.get_received()
            if message.get("name") == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "no_active_run"
        assert event_name in statuses[-1]["message"]
    finally:
        client.disconnect()


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [
        ("make_decision", {"choice": "A"}),
        ("adjust_parameter", {"param": "speed", "value": 1}),
    ],
)
def test_control_event_refuses_retained_completed_run(event_name, payload):
    app = app_module.create_app()
    client = _identified_socket_client(app)
    sid = app_module.socketio.server.manager.sid_from_eio_sid(client.eio_sid, "/")
    _simulations[sid] = {"run_id": "finished", "running": False}
    _sim_locks[sid] = threading.RLock()
    try:
        client.get_received()
        client.emit(event_name, payload)
        statuses = [
            (message.get("args") or [{}])[0]
            for message in client.get_received()
            if message.get("name") == "simulation_status"
        ]
        assert statuses[-1]["error_type"] == "no_active_run"
        assert event_name in statuses[-1]["message"]
    finally:
        client.disconnect()
        _clear_simulation_state(sid)


def _socket_single_run_payload(target_or_recipe, **overrides):
    return {
        "single_run": {
            "target_or_recipe": target_or_recipe,
            "l2_overrides": dict(overrides),
            "name": "Socket envelope run",
            "seed": 0,
            "fidelity": "internal-analytical",
        },
    }


def test_socket_single_run_envelope_honours_nested_feedstock_and_overrides(
    monkeypatch,
):
    from simulator.state import CampaignPhase

    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            _socket_single_run_payload(
                "mars_basalt",
                mass_kg=321,
                speed=0,
                track="pyrolysis",
                additives={"C": 100.0},
                runtime_campaign_overrides={
                    "C2A": {"carrier_gas": "pKr"},
                },
            ),
        )
        events = client.get_received()
        states = [
            _simulations[sid]
            for sid in set(_simulations) - before
        ]
        assert len(states) == 1, events
        sim = states[0]["session"].simulator
        assert sim.record.feedstock_key == "mars_basalt"
        assert sim.record.batch_mass_kg == pytest.approx(321.0)
        assert states[0]["session"]._config.runtime_campaign_overrides[
            "C2A"
        ]["carrier_gas"] == "Kr"
        sim.start_campaign(CampaignPhase.C2A)
        result = states[0]["session"].advance()
        assert result.snapshot.overhead.composition.get("Kr", 0.0) > 0.0
        assert result.snapshot.overhead.composition.get("N2", 0.0) == pytest.approx(0.0)
        assert result.per_hour_summary["carrier_identity"] == "Kr"
        assert result.per_hour_summary["p_carrier_bar"] > 0.0
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


@pytest.mark.parametrize(
    "payload",
    [
        _socket_single_run_payload(""),
        {"single_run": {}},
        {
            **_socket_single_run_payload("mars_basalt"),
            "feedstock": "",
        },
    ],
)
def test_socket_single_run_envelope_refuses_absent_or_ambiguous_feedstock(
    monkeypatch, payload
):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    before = set(_simulations)

    try:
        client.emit("start_simulation", payload)
        statuses = [
            (message.get("args") or [{}])[0]
            for message in client.get_received()
            if message.get("name") == "simulation_status"
        ]
        assert not (set(_simulations) - before)
        assert "started" not in {
            status.get("status") for status in statuses
            if isinstance(status, dict)
        }
        assert "invalid_single_run" in {
            status.get("error_type") for status in statuses
            if isinstance(status, dict)
        }
    finally:
        client.disconnect()
        for sid in set(_simulations) - before:
            _clear_simulation_state(sid)


def test_socket_start_unknown_carrier_refuses_before_run_creation(monkeypatch):
    _force_socketio_internal_analytical(monkeypatch)
    app = app_module.create_app()
    client = _identified_socket_client(app)
    before = set(_simulations)

    try:
        client.emit(
            "start_simulation",
            _socket_single_run_payload(
                "mars_basalt",
                runtime_campaign_overrides={
                    "C2A": {"carrier_gas": "pXenon"},
                },
            ),
        )
        statuses = [
            event["args"][0]
            for event in client.get_received()
            if event["name"] == "simulation_status"
        ]

        assert statuses[-1]["status"] == "error"
        assert "supported carrier gases:" in statuses[-1]["message"]
        assert set(_simulations) == before
    finally:
        client.disconnect()


def test_refusal_message_explains_without_replacing_the_machine_reason():
    """A lawful refusal explains itself; the token stays authoritative.

    The refusal payload set message=exc.reason, so the operator's status line
    read `refused - viscous_p_bulk_transport_out_of_domain` -- a raw token that
    cannot distinguish "the furnace broke" from "the model declined to
    extrapolate". It was reported as a stall. The run had not stalled; it had
    correctly refused, because viscous Poiseuille P_bulk has no valid solution
    in the transitional Knudsen band.

    Two properties matter and are both asserted here:
      1. the human message is prose, NOT the bare token;
      2. `reason` is UNCHANGED, so nothing downstream that switches on the
         machine-readable token is affected by the wording.
    An unmapped reason must pass through verbatim -- inventing prose for a
    reason nobody wrote would be a different failure, so that is pinned too.
    """
    reason = "viscous_p_bulk_transport_out_of_domain"
    message = web_events._refusal_message(reason)
    assert message != reason, "mapped refusal should be explained, not echoed"
    assert "Knudsen" in message and "mbar" in message, (
        f"explanation should name the actual domain limit; got {message!r}"
    )
    # the machine-readable token must be untouched by the wording layer
    assert web_events._REFUSAL_EXPLANATIONS[reason] == message

    unmapped = "some_reason_nobody_has_written_prose_for"
    assert web_events._refusal_message(unmapped) == unmapped, (
        "an unmapped reason must surface verbatim rather than be softened"
    )


def test_knudsen_refusal_message_uses_actual_geometry_threshold():
    from simulator.condensation import minimum_pressure_mbar_for_knudsen
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
    from simulator.transport_constants import VISCOUS_KNUDSEN_MAX

    diagnostic = {
        "gas_temperature_K": 1160.0 + CELSIUS_TO_KELVIN_OFFSET,
        "pipe_diameter_m": 0.12,
        "carrier_gas": "N2",
        "VISCOUS_KNUDSEN_MAX": VISCOUS_KNUDSEN_MAX,
        "segments": [
            {"name": "narrow_duct", "characteristic_length_m": 0.01},
        ],
    }
    expected = minimum_pressure_mbar_for_knudsen(
        gas_temperature_C=1160.0,
        pipe_diameter_m=0.01,
        carrier_gas="N2",
        knudsen_ceiling=VISCOUS_KNUDSEN_MAX,
    )["minimum_pressure_mbar"]

    message = web_events._refusal_message(
        "viscous_p_bulk_transport_out_of_domain",
        diagnostic,
    )

    assert f"{expected:.2f} mbar" in message
    assert "0.26 mbar" not in message


def test_knudsen_pressure_basis_skips_invalid_segment_diameter():
    diagnostic = {
        "gas_temperature_C": 1160.0,
        "pipe_diameter_m": 0.12,
        "carrier_gas": "N2",
        "segments": [
            {"name": "narrow_duct", "characteristic_length_m": 1.0e-12},
        ],
    }

    assert web_events._knudsen_pressure_basis(diagnostic) is None


def test_knudsen_refusal_message_without_geometry_omits_a_number():
    import re

    message = web_events._refusal_message(
        "viscous_p_bulk_transport_out_of_domain"
    )

    assert "Knudsen" in message
    assert re.search(r"\b\d+(?:\.\d+)?\s*mbar\b", message) is None


def test_web_refusal_registry_covers_stable_typed_reasons():
    expected = {
        "viscous_p_bulk_transport_out_of_domain",
        "knudsen_outside_viscous_flow",
        "knudsen_policy_unconfigured",
        "invalid_pipe_diameter",
        "uncertified_melt_resistance_model",
        "evaporation_flux_configuration_error",
        "vapour_batch_no_debiting_pressure_outcome",
        "vapour_batch_builder_missing",
        "vapour_batch_resolve_failed",
        "vapour_batch_unavailable",
        "missing_vapour_batch_flux_pressures_Pa",
        "invalid_vapour_batch_flux_pressures_Pa",
        "invalid_overhead_partials_Pa",
        "invalid_molar_mass_kg_mol",
        "invalid_available_oxide_kg",
        "invalid_stoich_by_species",
        "invalid_melt_surface_area_m2",
        "invalid_stir_factor",
        "unavailable",
        "refused",
        "not_run",
        "uncertified_multi_oxide_current_partition",
        "non_authoritative_fallback_raw_margin_nonpositive",
        "mre_product_phase_mismatch_refused",
        "c4_target_window_not_acquired",
        "c4_process_window_lost",
        "c4_process_wall_clock_exhausted",
        "c4_preheat_wall_clock_exhausted",
    }

    assert expected <= set(web_events._REFUSAL_EXPLANATIONS)
    for reason in expected:
        assert web_events._refusal_message(reason) != reason


def test_every_refusal_message_call_forwards_available_diagnostic():
    import ast
    from pathlib import Path

    source = Path(web_events.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_refusal_message"
    ]

    assert len(calls) == 2
    assert all(len(call.args) == 2 for call in calls)


def test_every_refusal_payload_explains_itself_not_just_one_of_them():
    """EVERY refusal builder must route through the explanation table.

    The first fix for the raw-token status line patched only the typed-exception
    handler, and the C4 endpoint refusal is built at a SECOND site that still
    assigned `'message': reason`. So the operator kept seeing
    `refused - viscous_p_bulk_transport_out_of_domain` in the live app while the
    unit test for the mapping function passed. The e2e harness caught it by
    capturing the emitted socket payload verbatim.

    This is a SOURCE-LEVEL guard and that is deliberate: the defect was a MISSED
    SITE, not wrong logic at a site, so the property worth pinning is "no refusal
    payload assigns the bare reason as its message" across the whole module. A
    behavioural test at one site is exactly what failed to catch this. Reaching
    the C4 branch behaviourally needs a 35-hour simulated run, which does not
    belong in a unit suite; the e2e harness covers that end.
    """
    import re
    from pathlib import Path

    source = Path(web_events.__file__).read_text(encoding="utf-8")

    # every dict literal that declares itself a refusal
    refusal_blocks = [
        m.start() for m in re.finditer(r"'status':\s*'refused'", source)
    ]
    assert refusal_blocks, "expected at least one refusal payload in web.events"

    offenders = []
    for start in refusal_blocks:
        block = source[start:start + 400]
        message_line = re.search(r"'message':\s*([^,\n]+)", block)
        if not message_line:
            continue
        expr = message_line.group(1).strip()
        # the bare token, however it is spelled, is the defect
        if expr in {"reason", "exc.reason", "str(reason)", "str(exc.reason)"}:
            offenders.append((start, expr))

    assert not offenders, (
        "refusal payload(s) emit the raw reason token as the operator-facing "
        f"message instead of routing through _refusal_message: {offenders}"
    )


def _web_export_session(campaign="C0", factory=None):
    from dataclasses import replace

    projector = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign=campaign,
        hours=1,
        additives_kg={},
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-11-01T00:00:00Z",
            "kernel_commit_sha": "web-export",
        },
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    config = replace(projector._session_config(), result_document_factory=factory)
    session.start(config, backend=backend)
    return projector, session


def test_web_export_is_repeatable_and_preserves_live_evidence():
    projector, session = _web_export_session()
    session.advance()
    sim = session.simulator
    model = sim.condensation_model
    model.last_condensation_refusals_by_species = {
        "Mg": {"hot_wall": {"status": "refused"}}
    }
    model.last_sticking_alpha_provenance_notice = {
        "wall_saturation_pressure_refusals_by_species": copy.deepcopy(
            model.last_condensation_refusals_by_species
        )
    }
    sim.record.cost_rollup = {"source": "live"}

    def state():
        return copy.deepcopy((
            model.last_condensation_refusals_by_species,
            model.last_sticking_alpha_provenance_notice,
            model.last_condensation_authority_by_species,
            sim.record.cost_rollup,
            sim.melt.hour,
            sim.atom_ledger.mol_by_account(),
        ))

    before = state()
    documents = []
    for _ in range(2):
        payload = web_events._full_runner_payload(
            session, projector=projector, status="ok"
        )
        documents.append(json.dumps(payload, allow_nan=False))
        assert state() == before
    assert documents[0] == documents[1]


def test_web_export_keeps_failed_cost_summary_out_of_live_ledger(monkeypatch):
    import simulator.cost_ledger as cost_ledger

    projector, session = _web_export_session()
    session.advance()
    live = session.simulator.cost_ledger
    # A real run's ledger holds lots, whose provenance is a read-only mapping.
    assert live.seed_external_material(
        account="reservoir.reagent.C", species="C", quantity_kg=1.0,
    ) is not None
    before = live.warnings
    payload = web_events._full_runner_payload(session, projector=projector, status="ok")
    rollup = json.dumps(payload["run_metadata"]["cost_rollup_diagnostic"])
    assert "reservoir.reagent.C" in rollup
    assert live.warnings == before

    def fail(**_kwargs):
        raise RuntimeError("cost summary unavailable")

    monkeypatch.setattr(cost_ledger, "_build_cost_rollup_diagnostic", fail)
    payload = web_events._full_runner_payload(session, projector=projector, status="ok")
    assert "cost summary unavailable" in json.dumps(payload)
    assert session.simulator.cost_ledger is live
    assert live.warnings == before


def test_web_export_keeps_backend_evidence_when_cache_summary_fails():
    projector, session = _web_export_session()
    session.advance()

    class BrokenStore:
        cached_real_miss_policy = None

        def summary(self):
            raise OSError("cache store closed")

    expected = web_events._full_runner_payload(
        session, projector=projector, status="failed", reason="poisoned",
    )
    session.simulator._pt0_determinism_store = BrokenStore()
    payload = web_events._full_runner_payload(
        session, projector=projector, status="failed", reason="poisoned",
    )
    assert payload["status"] == "failed"
    assert payload["reason"] == "poisoned"
    backend_keys = {key for key in expected["run_metadata"] if key.startswith("backend")}
    assert backend_keys
    for key in backend_keys:
        assert payload["run_metadata"][key] == expected["run_metadata"][key]
    assert "reduced_real_cache_summary_failed" in json.dumps(payload)


def test_web_export_never_invokes_advancing_result_factory():
    def advance_session(session):
        session.advance()
        return {"status": "ok"}

    projector, session = _web_export_session(factory=advance_session)
    hour = session.simulator.melt.hour
    payload = web_events._full_runner_payload(session, projector=projector, status="ok")
    assert session.simulator.melt.hour == hour
    assert payload["per_hour_summary"] == []


@pytest.mark.parametrize("export", [
    web_events._full_runner_payload,
    web_events._available_runner_payload,
])
def test_web_export_reports_live_c4_time_cap(export):
    from simulator.run_executor import campaign_stop_record

    projector, session = _web_export_session(campaign="C4")
    sim = session.simulator
    sim.record.branch = "two"
    sim.campaign_mgr.campaigns["C4"]["max_target_acquisition_hr"] = 1.0
    step = session.advance()
    expected = campaign_stop_record(step.campaign_summary)
    assert expected["campaign"] == "C4"
    assert expected["stop_reason"] == "time_cap"
    payload = export(
        session, projector=projector, status="ok", reason="",
        error_message="", refusal_diagnostic=None,
    )
    assert payload["run_metadata"]["campaign_stops"] == [expected]
