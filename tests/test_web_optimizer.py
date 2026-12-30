from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import sqlite3
import subprocess
import threading
import zipfile
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import Flask
import pytest
import yaml

from simulator import mre_ladder
from simulator.backends import backend_resolution_status
from simulator.backend_names import (
    ANALYTICAL_BACKEND_CLASS_DISPLAY_NAME,
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
)
from simulator.condensation import (
    BOLTZMANN_CONSTANT_J_K,
    CARRIER_GAS_CATALOG,
    CONTINUUM_BUFFER_KN,
    DEFAULT_PIPE_DIAMETER_M,
    N2_COLLISION_DIAMETER_M,
    carrier_gas_catalog_payload,
    knudsen_regime_diagnostic,
)
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET, PA_PER_MBAR
from simulator.transport_constants import (
    CARRIER_GAS_PROPERTIES,
    MEAN_FREE_PATH_DENOMINATOR_FACTOR,
    MEAN_FREE_PATH_FORMULA_ID,
)
from simulator.transport_regime import single_species_mean_free_path_m
from simulator.corpus_version import current_corpus_version, interoperable_corpus_versions
from simulator.fidelity_vocabulary import UnknownFidelityVocabularyTokenError
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.optimize.evalspec import EvalSpec, cache_key, current_code_version
from simulator.optimize.evaluate import (
    FailureCategory,
    RunReference,
    ScoredResult,
    _build_eval_inputs,
)
from simulator.optimize import job_runner as optimizer_job_runner
from simulator.optimize.objective import (
    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    ObjectiveValue,
    ObjectiveVector,
)
from simulator.optimize.physics import GateMargin, ThresholdSpec
from simulator.optimize.recipe import RecipePatch, RecipeSchema
from simulator.optimize.results_store import ResultStore, _serialize_margins
from simulator.fidelity_vocabulary import FidelityVocabularyTranslationError
from web import routes as web_routes


def _base_spec(**overrides: object) -> EvalSpec:
    data = {
        "recipe_id": "recipe-id",
        "feedstock_recipe_digest": "feedstock-recipe-digest",
        "feedstock_id": "lunar_mare_low_ti",
        "profile_id": "oxygen-yield-v1",
        "fidelity": "fast",
        "code_version": current_code_version(),
        "data_digests": {
            "setpoints": "setpoints-digest",
            "feedstocks": "feedstock-digest",
            "foulant_thermo": "foulant-thermo-digest",
            "materials": "materials-digest",
            "vapor_pressures": "vapor-digest",
            "species_catalog": "species-catalog-digest",
            "profile": "profile-digest",
        },
        "chemistry_kernel": {
            "engine": "builtin",
            "allow_builtin_fallback": False,
            "pressure_Pa": 0.001,
        },
        "campaign": "C0",
        "hours": 24,
        "mass_kg": 1000.0,
        "additives_kg": {"CaO": 1.5},
        "track": "pyrolysis",
        # ★ THE DEFAULT MODELS A CERTIFIABLE BACKEND, and tests whose subject is
        # the ANALYTICAL badge override it explicitly.
        #
        # Most fixtures here store a FEASIBLE result and then render it. The
        # result store admits a feasible result only if it could be certified,
        # and the analytical backend denies authority by design
        # (backend_name_denies_authority('stub') has always been True) -- these
        # fixtures used to pass only because they supplied NO backend_name at
        # all, and the empty token failed open. So the honest default for a
        # fixture that gets stored and read back is a real backend.
        #
        # `_scored` derives its provenance FROM this spec, so the two cannot
        # contradict each other; an earlier attempt hard-coded the provenance
        # instead and the fidelity vocabulary rejected the mismatch outright.
        "backend_name": "alphamelts",
        "runtime_campaign_overrides": {"C0": {"hold_time_h": 1.0}},
    }
    data.update(overrides)
    return EvalSpec(**data)


def _margin(
    gate: str = "delivered_stream_purity",
    feasible: bool = True,
    *,
    margin: float | None = None,
    observed: float | None = None,
) -> GateMargin:
    return GateMargin(
        gate=gate,
        feasible=feasible,
        margin=margin if margin is not None else (0.25 if feasible else -0.25),
        threshold=ThresholdSpec(
            id=f"{gate}-threshold",
            value=0.95,
            units="fraction",
            source="profile",
            source_ref="test profile",
        ),
        observed=observed if observed is not None else (0.98 if feasible else 0.90),
        detail="test margin",
    )


def _objectives(oxygen: float = 10.0, energy: float = 2.0) -> ObjectiveVector:
    return ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", energy, "kWh", ordinal=1),
        )
    )


def _closed_mass_closure() -> dict[str, object]:
    return {"status": "closed", "mass_balance_error_pct": 0.0}


def _product_summary_with_mass_proof(
    product_summary: Mapping[str, object] | None,
    *,
    oxygen: float,
) -> Mapping[str, object]:
    payload = dict(product_summary or {})
    payload.setdefault("oxygen_kg", oxygen)
    payload.setdefault("mass_closure", _closed_mass_closure())
    return payload


def _scored(
    spec: EvalSpec,
    *,
    candidate_id: str = "candidate-a",
    oxygen: float = 10.0,
    energy: float = 2.0,
    feasible: bool = True,
    failure_category: FailureCategory | None = None,
    objectives: ObjectiveVector | None = None,
    margins: Mapping[str, GateMargin] | None = None,
    product_summary: Mapping[str, object] | None = None,
    trace: Mapping[str, object] | None = None,
    backend_status: str | None = "ok",
    backend_authoritative: bool | None = True,
    backend_name: str | None = None,
    evidence_class: str | None = None,
) -> ScoredResult:
    result_objectives = objectives or _objectives(oxygen, energy)
    # Provenance is DERIVED FROM THE SPEC, never hard-coded, so a fixture cannot
    # claim one backend in its eval_spec and another in its result. That
    # contradiction is exactly what the earlier version of this helper produced
    # -- it stamped alphamelts/melts onto every authoritative result, including
    # analytical specs -- and it is what let feasible ANALYTICAL rows reach the
    # ResultStore in fixtures. Production cannot reach that state: it stamps an
    # analytical run backend_authoritative=False (pool.py
    # _ensure_pool_backend_provenance) and the store's certifiability gate
    # rejects it. So an analytical spec deliberately gets NO provenance here and
    # its feasible results are not cacheable -- the rule, not a gap.
    if backend_authoritative is True:
        spec_backend = str(getattr(spec, "backend_name", "") or "")
        if spec_backend and spec_backend not in {
            "internal-analytical",
            ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        }:
            backend_name = backend_name or spec_backend
            evidence_class = evidence_class or "melts"
    trace_payload = dict(
        trace
        or {"hours": [{"hour": 1, "oxygen_kg": oxygen, "backend_status": "ok"}]}
    )
    if (
        feasible
        and backend_authoritative is True
        and backend_status in (None, "ok")
        and evidence_class in {"melts", "magemin"}
        and isinstance(backend_name, str)
        and backend_name
        and trace_payload.get("backend_name") in (None, backend_name)
    ):
        diagnostics = trace_payload.get("diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        diagnostics.setdefault("backend_name", backend_name)
        diagnostics.setdefault("engine_version", "petthermotools 1.2.3")
        trace_payload["diagnostics"] = diagnostics
        trace_payload.setdefault("backend_name", backend_name)
        trace_payload.setdefault("engine_version", "petthermotools 1.2.3")
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=feasible,
        failure_category=(
            None
            if feasible
            else failure_category or FailureCategory.BACKEND_UNAVAILABLE
        ),
        objectives=result_objectives if feasible else None,
        feasibility_margins=margins or {
            "delivered_stream_purity": _margin(feasible=feasible)
        },
        failing_gates=(),
        run_reference=RunReference(
            status="ok",
            trace=trace_payload,
            product_summary=_product_summary_with_mass_proof(
                product_summary,
                oxygen=oxygen,
            ),
            backend_status=backend_status,
            backend_authoritative=backend_authoritative,
            backend_name=backend_name,
            evidence_class=evidence_class,
        ),
        notes=("stored",),
    )


def _leaderboard_objectives_payload(
    oxygen: float,
    *,
    energy: float = 2.0,
) -> str:
    return json.dumps(
        [
            {
                "metric": "oxygen_kg",
                "sense": "maximize",
                "value": oxygen,
                "units": "kg",
                "ordinal": 0,
            },
            {
                "metric": "energy_kWh",
                "sense": "minimize",
                "value": energy,
                "units": "kWh",
                "ordinal": 1,
            },
        ]
    )


def _seed_leaderboard_fixture(
    run_dir: Path,
    rows: list[Mapping[str, object]],
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    store = ResultStore(run_dir / "cache.sqlite")
    for index, row in enumerate(rows):
        candidate_id = str(row["candidate_id"])
        oxygen = float(row.get("oxygen", 10.0))
        stored_oxygen = oxygen if math.isfinite(oxygen) else 10.0
        spec = _base_spec(recipe_id=f"recipe-{candidate_id}")
        store.store(
            spec,
            _scored(
                spec,
                candidate_id=candidate_id,
                oxygen=stored_oxygen,
                energy=float(row.get("energy", 2.0)),
            ),
            created_at=f"2026-06-03T00:00:{index:02d}Z",
        )
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        for row in rows:
            margin_feasible = bool(row.get("margin_feasible", row.get("feasible", True)))
            stored_feasible = bool(row.get("stored_feasible", row.get("feasible", True)))
            conn.execute(
                """
                UPDATE results
                SET feasible = ?, objectives = ?, feasibility_margins = ?
                WHERE candidate_id = ?
                """,
                (
                    1 if stored_feasible else 0,
                    _leaderboard_objectives_payload(
                        float(row.get("oxygen", 10.0)),
                        energy=float(row.get("energy", 2.0)),
                    ),
                    json.dumps(
                        _serialize_margins(
                            {
                                "delivered_stream_purity": _margin(
                                    feasible=margin_feasible
                                )
                            }
                        )
                    ),
                    str(row["candidate_id"]),
                ),
            )
            if "corpus_version" in row:
                conn.execute(
                    """
                    UPDATE results
                    SET corpus_version = ?
                    WHERE candidate_id = ?
                    """,
                    (
                        row["corpus_version"],
                        str(row["candidate_id"]),
                    ),
                )


def _product_yield_table(status: str = "closed") -> dict[str, object]:
    return {
        "status": status,
        "inputs": [
            {"kind": "input", "id": "feedstock", "label": "Feedstock", "kg": 1000.0},
            {"kind": "input", "id": "additive:CaO", "label": "CaO", "kg": 1.5},
        ],
        "outputs": [
            {
                "kind": "output",
                "id": "ingots_metals",
                "label": "Ingots/metals",
                "kg": 50.0,
                "yield_pct": 4.992511,
            },
            {
                "kind": "output",
                "id": "glass",
                "label": "Glass",
                "kg": 40.0,
                "yield_pct": 3.994009,
            },
            {
                "kind": "output",
                "id": "oxygen",
                "label": "O2",
                "kg": 20.0,
                "yield_pct": 1.997004,
            },
            {
                "kind": "output",
                "id": "captured_volatiles",
                "label": "Captured volatiles",
                "kg": 5.0,
                "yield_pct": 0.499251,
            },
            {
                "kind": "output",
                "id": "refractory_ceramic_rump",
                "label": "Refractory ceramic/rump",
                "kg": 80.0,
                "yield_pct": 7.988018,
            },
        ],
        "mass_closure": {
            "kind": "mass_closure",
            "label": "Mass closure",
            "mass_in_kg": 1001.5,
            "accountable_mass_out_kg": 1001.5,
            "products_out_kg": 195.0,
            "balance_error_pct": 0.0,
            "tolerance_pct": 5e-12,
            "status": "closed",
        },
        "total_input_kg": 1001.5,
        "products_out_kg": 195.0,
    }


@pytest.fixture
def client(tmp_path):
    optimizer_job_runner.reset_runner_cache()
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-only-secret-key"
    app.config["OPTIMIZER_RUNS_DIR"] = str(tmp_path / "runs")
    app.register_blueprint(web_routes.bp)
    yield app.test_client()
    optimizer_job_runner.reset_runner_cache()


def test_optimizer_run_download_route_returns_rpstudy_zip(client) -> None:
    runs_root = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_root / "manual-run"
    run_dir.mkdir(parents=True)
    (run_dir / "cache.sqlite").write_bytes(b"SQLite format 3\x00")
    (run_dir / "leaderboard.csv").write_text("candidate_id\n", encoding="utf-8")
    (run_dir / "pareto.json").write_text(
        json.dumps({"member_schema_version": 1, "pareto": []}) + "\n",
        encoding="utf-8",
    )
    (run_dir / "job_status.json").write_text(
        json.dumps({"status": "SUCCEEDED", "success": True}) + "\n",
        encoding="utf-8",
    )
    (run_dir / "study.profile.yaml").write_text("profile_id: study-test\n", encoding="utf-8")
    (run_dir / "study.summary.json").write_text(
        json.dumps(
            {
                "member_schema_version": 1,
                "save_schema_version": 1,
                    "study_id": "study123",
                    "feedstock_id": "lunar_mare_low_ti",
                    "profile_id": "study-test",
                    "study_status": "completed",
                }
            )
        + "\n",
        encoding="utf-8",
    )
    (run_dir / "study.manifest.json").write_text(
        json.dumps(
            {
                "member_schema_version": 1,
                    "save_schema_version": 1,
                    "study_id": "study123",
                    "study_status": "completed",
                }
            )
        + "\n",
        encoding="utf-8",
    )
    before = {
        path.name: path.read_bytes()
        for path in run_dir.iterdir()
        if path.is_file()
    }

    response = client.get("/optimizer/runs/manual-run/download.rpstudy.zip")

    assert response.status_code == 200
    assert ".rpstudy.zip" in response.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert "artifact.index.json" in archive.namelist()
        assert "study.summary.json" in archive.namelist()
    assert {
        path.name: path.read_bytes()
        for path in run_dir.iterdir()
        if path.is_file()
    } == before

    barrier = threading.Barrier(2)

    def download() -> tuple[int, bytes]:
        with client.application.test_client() as concurrent_client:
            barrier.wait()
            concurrent = concurrent_client.get(
                "/optimizer/runs/manual-run/download.rpstudy.zip"
            )
            return concurrent.status_code, concurrent.data

    with ThreadPoolExecutor(max_workers=2) as executor:
        concurrent_downloads = list(executor.map(lambda _index: download(), range(2)))

    assert [status for status, _body in concurrent_downloads] == [200, 200]
    for _status, body in concurrent_downloads:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.testzip() is None


class _FakeProcess:
    def __init__(self, pid: int, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


class _FakePopenFactory:
    def __init__(self, *, output: bytes = b"") -> None:
        self.output = output
        self.calls: list[dict[str, object]] = []
        self.processes: list[_FakeProcess] = []

    def __call__(self, cmd, *, cwd=None, stdout=None, stderr=None, env=None):
        process = _FakeProcess(pid=5000 + len(self.processes))
        self.processes.append(process)
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "stderr": stderr,
                "env": dict(env or {}),
            }
        )
        if stdout is not None and self.output:
            stdout.write(self.output)
            stdout.flush()
        return process


def _write_minimal_result_table(job_dir: Path) -> None:
    with sqlite3.connect(job_dir / "cache.sqlite") as conn:
        conn.execute("CREATE TABLE results (id INTEGER)")
        conn.execute("INSERT INTO results VALUES (1)")


def _write_job_status_marker(
    job_dir: Path,
    *,
    status: str,
    reason: str = "completed",
    message: str = "",
    study_status: str | None = None,
) -> None:
    payload = {
        "status": status,
        "success": status != "FAILED",
        "reason": reason,
        "message": message,
    }
    if study_status is not None:
        payload["study_status"] = study_status
    (job_dir / "job_status.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_running_job_meta(job_dir: Path, job_id: str) -> None:
    (job_dir / ".job_meta.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "feedstock": "lunar_mare_low_ti",
                "profile": "lunar-mare-low-ti-objectives-v1",
                "feedstock_id": "lunar_mare_low_ti",
                "profile_id": "lunar-mare-low-ti-objectives-v1",
                "strategy": "random",
                "fidelity": "internal-analytical",
                "budget": 1,
                "parallel": 1,
                "seed": 0,
                "pid": 999999999,
                "status": "RUNNING",
                "created_at": "2026-06-08T00:00:00+00:00",
                "started_at": "2026-06-08T00:00:01+00:00",
                "eta": None,
                "stderr_tail": "",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _job_request(
    *,
    feedstock_id: str = "lunar_mare_low_ti",
    profile_id: str = "lunar-mare-low-ti-objectives-v1",
    strategy: str = "random",
    fidelity: str = "internal-analytical",
    budget: int = 2,
    parallel: int = 1,
    seed: int = 0,
) -> optimizer_job_runner.OptimizerJobRequest:
    return optimizer_job_runner.OptimizerJobRequest(
        feedstock_id=feedstock_id,
        profile_id=profile_id,
        strategy=strategy,
        fidelity=fidelity,
        budget=budget,
        parallel=parallel,
        seed=seed,
        profile_arg=str(Path("data/optimize_profiles/lunar_mare_low_ti.yaml")),
    )


def test_mre_preset_catalog_route_returns_shared_ladder(client) -> None:
    response = client.get("/api/mre-preset-catalog")

    assert response.status_code == 200
    payload = response.get_json()
    presets = payload["presets"]
    source = mre_ladder.preset_catalog(web_routes._load_yaml("setpoints.yaml"))
    canonical_fields = {
        "id",
        "label",
        "target_oxide",
        "c5_enabled",
        "mre_target_species",
        "mre_max_voltage_V",
        "enabled",
        "disabled_reason",
        "legacy",
    }
    ui_derived_fields = {"included_species", "included_species_label"}

    def canonical(preset: Mapping[str, object]) -> dict[str, object | None]:
        return {
            field: preset.get(field, "") if field == "disabled_reason"
            else preset.get(field)
            for field in sorted(canonical_fields)
        }

    assert [canonical(preset) for preset in presets] == [
        canonical(preset)
        for preset in source
    ]
    for preset in presets:
        assert set(preset) <= canonical_fields | ui_derived_fields

    by_target = {preset.get("mre_target_species"): preset for preset in presets}
    assert by_target[""]["c5_enabled"] is False
    assert by_target["SiO2"]["mre_max_voltage_V"] == pytest.approx(
        1.4910580719159003
    )
    assert by_target["SiO2"]["included_species"] == ["Ni", "Fe", "Cr", "Mn", "Si"]
    assert by_target["Na2O"]["enabled"] is False
    assert "pre-depleted" in by_target["Na2O"]["disabled_reason"]
    assert by_target["K2O"]["enabled"] is False


def test_mre_preset_catalog_fragment_is_golden(client) -> None:
    response = client.get("/partials/mre-preset-catalog")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'value="off"' in html
    assert 'data-c5-enabled="false"' in html
    assert 'value="target:SiO2"' in html
    assert 'data-max-voltage="1.4910580719159003"' in html
    assert 'data-included-species="Ni, Fe, Cr, Mn, Si"' in html
    assert "Na2O" in html
    assert "disabled" in html
    assert "pre-depleted by C3" in html


def test_simulator_config_renders_mre_default_off_backend_badge_and_levers(
    client,
) -> None:
    response = client.get("/")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="mre-enabled"' in html
    assert 'id="mre-enabled" checked' not in html
    assert 'id="mre-fields" hidden' in html
    assert 'data-catalog-url="/api/mre-preset-catalog"' in html
    assert 'id="mre-max-voltage" value="0" readonly' in html
    assert 'id="status-backend"' in html
    assert 'id="lever-po2-mbar"' in html
    assert 'id="lever-pn2-mbar"' in html
    assert 'id="knudsen-indicator"' in html
    assert "No live wall-temperature offset path exists yet" in html
    assert "Buffer pressure and wall-temperature controls are display-only" in html
    assert 'id="carrier-gas"' in html
    assert 'value="N2"' in html
    assert 'data-legacy="true"' in html


def test_knudsen_config_exposes_condensation_model_constants(client) -> None:
    response = client.get("/api/knudsen-config")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["boltzmann_constant_j_k"] == BOLTZMANN_CONSTANT_J_K
    assert payload["characteristic_length_m"] == DEFAULT_PIPE_DIAMETER_M
    assert payload["carrier_gas"] == "N2"
    assert payload["carrier_collision_diameter_m"] == (
        CARRIER_GAS_PROPERTIES["N2"].collision_diameter_m
    )
    assert payload["carrier_gas_options"] == carrier_gas_catalog_payload()
    assert payload["n2_collision_diameter_m"] == N2_COLLISION_DIAMETER_M
    assert payload["continuum_buffer_kn"] == CONTINUUM_BUFFER_KN
    assert payload["mean_free_path_formula_id"] == MEAN_FREE_PATH_FORMULA_ID
    assert (
        payload["mean_free_path_denominator_factor"]
        == pytest.approx(MEAN_FREE_PATH_DENOMINATOR_FACTOR)
    )
    assert payload["temperature_k_offset"] == CELSIUS_TO_KELVIN_OFFSET
    assert payload["pressure_pa_per_mbar"] == PA_PER_MBAR
    assert payload["default_pressure_band_mbar"] == {
        "role": "default",
        "source_campaign": "C2A_continuous",
        "min": 5.0,
        "max": 15.0,
        "label": "viscous-flow band",
        "warning_message": (
            "Buffer pressure outside 5-15 mbar viscous-flow band; "
            "no carrier flow rate is modeled"
        ),
    }

    html = client.get("/").get_data(as_text=True)
    assert (
        f'data-characteristic-length-m="{DEFAULT_PIPE_DIAMETER_M}"'
        in html
    )
    assert (
        f'data-carrier-collision-diameter-m="{CARRIER_GAS_PROPERTIES["N2"].collision_diameter_m}"'
        in html
    )
    assert f'data-continuum-buffer-kn="{CONTINUUM_BUFFER_KN}"' in html
    assert f'data-mean-free-path-formula-id="{MEAN_FREE_PATH_FORMULA_ID}"' in html
    assert (
        f'data-mean-free-path-denominator-factor="{MEAN_FREE_PATH_DENOMINATOR_FACTOR}"'
        in html
    )
    assert f'data-temperature-k-offset="{CELSIUS_TO_KELVIN_OFFSET}"' in html
    assert f'data-pressure-pa-per-mbar="{PA_PER_MBAR}"' in html
    assert 'data-default-pressure-band-role="default"' in html
    assert 'data-default-pressure-band-min-mbar="5.0"' in html
    assert 'data-default-pressure-band-max-mbar="15.0"' in html
    assert (
        'data-default-pressure-band-warning-message="Buffer pressure outside '
        '5-15 mbar viscous-flow band; no carrier flow rate is modeled"'
    ) in html


def test_catalog_drives_carrier_picker_and_kr_knudsen_uses_kr_diameter(client):
    from simulator.condensation import _canonical_carrier_gas_key

    response = client.get("/api/knudsen-config")
    options = response.get_json()["carrier_gas_options"]
    html = client.get("/").get_data(as_text=True)
    controls_path = (
        Path(web_routes.__file__).parent
        / "static"
        / "js"
        / "simulator-controls.js"
    )
    controls = controls_path.read_text()

    assert [option["token"] for option in options] == [
        entry.token for entry in CARRIER_GAS_CATALOG
    ]
    for entry in CARRIER_GAS_CATALOG:
        assert all(
            _canonical_carrier_gas_key(alias) == entry.token
            for alias in entry.aliases
        )
        assert all(
            _canonical_carrier_gas_key(pattern.replace("{percentage}", "96"))
            == entry.token
            for pattern in entry.alias_patterns
        )
    assert all(
        f'value="{option["token"]}"' in html
        and option["physical_selection_reason"] in html
        for option in options
    )
    argon = next(option for option in options if option["token"] == "Ar")
    krypton = next(option for option in options if option["token"] == "Kr")
    assert argon["legacy"] is True
    assert "87.3 K" in argon["physical_selection_reason"]
    assert "3 K" in argon["physical_selection_reason"]
    assert "30 K above LOX" in krypton["physical_selection_reason"]
    assert "carrierCollisionDiameterM" in controls
    assert "carrierGas ? null : legacyN2CollisionDiameterM" in controls
    assert "option.dataset.collisionDiameterM" in controls

    temperature_K = 1773.15
    pressure_pa = 1000.0
    n2_mfp = single_species_mean_free_path_m(
        pressure_pa,
        temperature_K,
        CARRIER_GAS_PROPERTIES["N2"].collision_diameter_m,
    )
    kr_mfp = single_species_mean_free_path_m(
        pressure_pa,
        temperature_K,
        CARRIER_GAS_PROPERTIES["Kr"].collision_diameter_m,
    )
    assert kr_mfp != pytest.approx(n2_mfp)
    n2_kn = knudsen_regime_diagnostic(
        overhead_pressure_mbar=10.0,
        gas_temperature_C=1500.0,
        pipe_diameter_m=DEFAULT_PIPE_DIAMETER_M,
        carrier_gas="N2",
    )["knudsen_number"]
    kr_kn = knudsen_regime_diagnostic(
        overhead_pressure_mbar=10.0,
        gas_temperature_C=1500.0,
        pipe_diameter_m=DEFAULT_PIPE_DIAMETER_M,
        carrier_gas="Kr",
    )["knudsen_number"]
    assert kr_kn != pytest.approx(n2_kn)
    assert n2_kn == pytest.approx(n2_mfp / DEFAULT_PIPE_DIAMETER_M)
    assert kr_kn == pytest.approx(kr_mfp / DEFAULT_PIPE_DIAMETER_M)
    assert krypton["collision_diameter_m"] == (
        CARRIER_GAS_PROPERTIES["Kr"].collision_diameter_m
    )

    javascript = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
const config = JSON.parse(process.argv[3]);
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
const functions = [
    functionSource('numericDataAttribute'),
    functionSource('knudsenDisplayConfig'),
    functionSource('updateKnudsenIndicator'),
].join('\n');
const common = {
    'data-boltzmann-constant-j-k': config.boltzmann_constant_j_k,
    'data-characteristic-length-m': config.characteristic_length_m,
    'data-n2-collision-diameter-m': config.n2_collision_diameter_m,
    'data-continuum-buffer-kn': config.continuum_buffer_kn,
    'data-mean-free-path-formula-id': config.mean_free_path_formula_id,
    'data-mean-free-path-denominator-factor': config.mean_free_path_denominator_factor,
    'data-temperature-k-offset': config.temperature_k_offset,
    'data-pressure-pa-per-mbar': config.pressure_pa_per_mbar,
    'data-default-pressure-band-role': 'default',
    'data-default-pressure-band-min-mbar': config.default_pressure_band_mbar.min,
    'data-default-pressure-band-max-mbar': config.default_pressure_band_mbar.max,
    'data-default-pressure-band-label': config.default_pressure_band_mbar.label,
    'data-default-pressure-band-warning-message': config.default_pressure_band_mbar.warning_message,
};
function render(extra) {
    const classes = new Set();
    const classList = {
        add: name => classes.add(name),
        remove: name => classes.delete(name),
        contains: name => classes.has(name),
        toggle(name, force) {
            const shouldAdd = force === undefined ? !classes.has(name) : Boolean(force);
            if (shouldAdd) classes.add(name);
            else classes.delete(name);
            return shouldAdd;
        },
    };
    const indicator = {
        getAttribute: name => ({...common, ...extra})[name] ?? null,
        classList,
        textContent: '',
    };
    const pressure = {value: '10'};
    const temperature = {value: '1500'};
    const context = {
        document: {
            getElementById: id => id === 'knudsen-indicator'
                ? indicator
                : id === 'lever-pn2-mbar' ? pressure : temperature,
        },
    };
    vm.runInNewContext(functions + '\nupdateKnudsenIndicator();', context);
    return {
        text: indicator.textContent,
        configWarning: classList.contains('config-warning'),
    };
}
console.log(JSON.stringify({
    legacyN2: render({}),
    carrierKr: render({
        'data-carrier-gas': 'Kr',
        'data-carrier-collision-diameter-m': config.kr_collision_diameter_m,
    }),
}));
"""
    config = {
        **response.get_json(),
        "kr_collision_diameter_m": CARRIER_GAS_PROPERTIES[
            "Kr"
        ].collision_diameter_m,
    }
    completed = subprocess.run(
        ["node", "-", str(controls_path), json.dumps(config)],
        input=javascript,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    display = json.loads(completed.stdout)
    legacy_kn = float(display["legacyN2"]["text"].split()[1])
    carrier_kr_kn = float(display["carrierKr"]["text"].split()[1])
    assert legacy_kn == pytest.approx(n2_kn, rel=0.005)
    assert carrier_kr_kn == pytest.approx(kr_kn, rel=0.005)
    continuum_buffer_kn = config["continuum_buffer_kn"]
    assert display["legacyN2"]["configWarning"] is (
        n2_kn >= continuum_buffer_kn
    )
    assert display["carrierKr"]["configWarning"] is (
        kr_kn >= continuum_buffer_kn
    )


def test_cli_web_evalspec_parity_for_mre_preset(client, tmp_path) -> None:
    catalog = client.get("/api/mre-preset-catalog").get_json()["presets"]
    si_preset = next(
        preset for preset in catalog
        if preset["mre_target_species"] == "SiO2"
    )
    profile = {
        "profile_id": "web-parity-mre-policy",
        "profile_schema_version": "profile-schema-v1",
        "feedstock": "lunar_mare_low_ti",
        "objectives": [
            {
                "metric": "oxygen_kg",
                "sense": "maximize",
                "units": "kg",
                "weight": 1.0,
                "rationale": "web parity test objective",
            }
        ],
        "constraints": {"gates": ["delivered_stream_purity"]},
        "seed_recipes": [{"id": "seed", "source_campaign": "C0", "patch": {}}],
        "run": {
            "campaign": "C5",
            "hours": 1,
            "mass_kg": 1000.0,
            # A leaderboard row must be CERTIFIABLE: production stamps an
            # analytical run backend_authoritative=False (pool.py
            # _ensure_pool_backend_provenance), which the store's
            # certifiability gate rejects while feasible. The MRE eval_spec
            # parity this test exists to check is backend-independent, so it
            # runs a certifiable backend. Analytical DISPLAY is covered by the
            # detail-page tests, which store an infeasible row.
            "backend_name": "alphamelts",
            "c5_enabled": si_preset["c5_enabled"],
            "mre_max_voltage_V": si_preset["mre_max_voltage_V"],
            "mre_target_species": si_preset["mre_target_species"],
        },
        "fidelities": {"high": {"backend_name": "alphamelts"}},
    }
    spec, run_config = _build_eval_inputs(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "high",
        profile,
        RecipeSchema(),
    )
    assert run_config.c5_enabled is True
    assert run_config.mre_target_species == "SiO2"

    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-web-parity"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-web-parity",
            trace={"backend_status": "ok", "hours": [{"hour": 1}]},
        ),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=web-parity-mre-policy"
    )
    detail = client.get(f"/optimizer/runs/run-web-parity/results/{key}")
    download = client.get(f"/optimizer/runs/run-web-parity/results/{key}/recipe.yaml")

    assert leaderboard.status_code == 200
    entry = leaderboard.get_json()["entries"][0]
    assert entry["eval_spec"]["c5_enabled"] is True
    assert entry["eval_spec"]["mre_target_species"] == spec.mre_target_species
    assert entry["eval_spec"]["mre_max_voltage_V"] == pytest.approx(
        spec.mre_max_voltage_V
    )
    # "ok", not "unavailable": _optimizer_backend_payload maps an ANALYTICAL
    # eval_spec to "unavailable" unconditionally, so the old value was a
    # restatement of the stub spec rather than of the stored status. This row
    # runs a certifiable backend, so the stored status survives to the wire.
    assert entry["backend"]["backend_status"] == "ok"
    assert detail.status_code == 200
    assert "candidate-web-parity" in detail.get_data(as_text=True)
    assert download.status_code == 200
    payload = yaml.safe_load(download.get_data(as_text=True))
    assert payload["eval_spec"]["c5_enabled"] is True
    assert payload["eval_spec"]["mre_target_species"] == spec.mre_target_species
    assert payload["eval_spec"]["mre_max_voltage_V"] == pytest.approx(
        spec.mre_max_voltage_V
    )


def test_leaderboard_contains_one_unreadable_row_without_losing_the_page(
    client,
) -> None:
    """One row the vocabulary cannot read must not take the whole board down.

    Rendering a row runs its STORED provenance through the fidelity vocabulary,
    which RAISES on a token it does not know. Stored rows outlive the vocabulary
    that wrote them, so a token retired after the row was cached arrives here as
    an unknown one -- and uncontained, that single row aborted the request and
    the operator lost every OTHER run's results with it.

    The bad row is written by mutating the STORED payload directly rather than
    by going through the store, because the write gate would reject it. That is
    the point: this row cannot be created today, only INHERITED from an older
    vocabulary, which is exactly the case the containment exists for.

    Asserts the survivor is still ranked AND that the loss is declared. A silent
    skip would leave the board looking complete while under-reporting it.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-contained"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    good = _base_spec(recipe_id="row-good")
    bad = _base_spec(recipe_id="row-bad")
    store.store(good, _scored(good, candidate_id="candidate-good", oxygen=10.0),
                created_at="2026-06-01T00:00:00Z")
    store.store(bad, _scored(bad, candidate_id="candidate-bad", oxygen=99.0),
                created_at="2026-06-01T00:00:00Z")

    # Retire the token on ONE row, the way an older vocabulary would have left it.
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            "SELECT cache_key, run_reference FROM results"
        ).fetchall():
            reference = json.loads(row["run_reference"])
            if reference.get("product_summary", {}).get("oxygen_kg") != 99.0:
                continue
            reference["evidence_class"] = "a-token-this-build-never-heard-of"
            conn.execute(
                "UPDATE results SET run_reference = ? WHERE cache_key = ?",
                (json.dumps(reference), row["cache_key"]),
            )

    response = client.get(
        "/api/optimizer/leaderboard?feedstock_id=lunar_mare_low_ti"
    )

    assert response.status_code == 200
    payload = response.get_json()
    candidates = {entry["candidate_id"] for entry in payload["entries"]}
    assert "candidate-good" in candidates
    assert "candidate-bad" not in candidates
    assert payload["excluded_unreadable"] == 1


def test_optimizer_backend_payload_marks_analytical_unavailable() -> None:
    """An analytical eval_spec displays as unavailable and non-certifiable.

    This is the coverage the stored-row fixtures used to carry, moved to the
    payload builder because a FEASIBLE analytical row cannot exist in the
    ResultStore: production stamps an analytical run backend_authoritative=False
    (pool.py _ensure_pool_backend_provenance) and the store's certifiability gate
    rejects it. Asserting the badge through a store round-trip therefore required
    a fixture claiming one backend in eval_spec and another in the result -- the
    contradiction this suite now refuses to express.
    """
    payload = web_routes._optimizer_backend_payload(
        {"backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN},
        # A healthy-looking STORED status that must not survive: the analytical
        # mapping is unconditional, which is what stops a cheap screening run
        # from displaying as a real one.
        {"backend_status": "ok"},
        {},
    )
    assert payload["backend_requested"] == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert payload["backend_active"] == ANALYTICAL_BACKEND_CLASS_DISPLAY_NAME
    assert payload["backend_status"] == "unavailable"
    assert payload["tier_label"]["certification_allowed"] is False


def test_optimizer_reader_returns_fixture_db_metadata(client, tmp_path) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-a"
    run_dir.mkdir(parents=True)
    (run_dir / "leaderboard.csv").write_text(
        "rank,candidate_id\n1,candidate-b\n",
        encoding="utf-8",
    )
    (run_dir / "search_provenance.json").write_text(
        json.dumps({"proposal_source_counts": {"sobol": 1}}),
        encoding="utf-8",
    )

    spec_a = _base_spec(recipe_id="recipe-a")
    spec_b = replace(
        spec_a,
        recipe_id="recipe-b",
        c5_enabled=True,
        mre_max_voltage_V=1.45,
        mre_target_species="SiO2",
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec_a,
        _scored(spec_a, candidate_id="candidate-a", oxygen=10.0, energy=2.0),
        created_at="2026-06-01T00:00:00Z",
    )
    store.store(
        spec_b,
        _scored(spec_b, candidate_id="candidate-b", oxygen=12.0, energy=4.0),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/api/optimizer/runs")
    assert response.status_code == 200
    payload = response.get_json()
    run = payload["runs"][0]

    assert run["id"] == "run-a"
    assert run["result_count"] == 2
    assert run["selectors"] == [
        {
            "feedstock_id": spec_a.feedstock_id,
            "profile_id": spec_a.profile_id,
            "fidelity": spec_a.fidelity,
            "count": 2,
        }
    ]
    assert {artifact["name"] for artifact in run["artifacts"]} >= {
        "cache.sqlite",
        "leaderboard.csv",
        "search_provenance.json",
    }
    assert run["latest_result"]["candidate_id"] == "candidate-b"
    assert run["latest_result"]["objectives"]["oxygen_kg"] == 12.0
    assert (
        run["latest_result"]["run_reference"]["product_summary"]["oxygen_kg"]
        == 12.0
    )
    assert run["latest_result"]["eval_spec"]["c5_enabled"] is True
    assert run["latest_result"]["eval_spec"]["mre_max_voltage_V"] == 1.45
    assert run["latest_result"]["eval_spec"]["mre_target_species"] == "SiO2"
    # These rows are STORED ResultStore rows, and the store admits a feasible
    # row only if it could be certified -- an analytical run is stamped
    # backend_authoritative=False in production (pool.py
    # _ensure_pool_backend_provenance) and is rejected. So a feasible analytical
    # row on this surface is not a state production can reach; asserting it here
    # only held while the fixture stamped alphamelts provenance onto an
    # analytical spec. The analytical badge is covered directly, without a
    # store round-trip, by test_optimizer_backend_payload_marks_analytical_unavailable.
    assert run["latest_result"]["backend"]["backend_requested"] == "alphamelts"
    assert run["latest_result"]["backend"]["backend_active"] == "alphamelts"
    assert run["latest_result"]["backend"]["backend_status"] == "ok"
    assert run["latest_result"]["backend"]["backend_authoritative"] is True
    assert run["latest_result"]["backend"]["evidence_class"] == "melts"
    assert run["latest_result"]["backend"]["runtime_status"] == "ok"
    assert run["latest_result"]["backend"]["certification_allowed"] is True

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&objective=oxygen_kg&limit=1"
    )
    assert leaderboard.status_code == 200
    board_payload = leaderboard.get_json()
    assert board_payload["objective_metric"] == "oxygen_kg"
    assert [entry["candidate_id"] for entry in board_payload["entries"]] == [
        "candidate-b"
    ]
    assert board_payload["entries"][0]["objective_value"] == 12.0
    assert board_payload["entries"][0]["eval_spec"]["c5_enabled"] is True
    assert (
        board_payload["entries"][0]["eval_spec"]["mre_target_species"]
        == "SiO2"
    )
    assert board_payload["entries"][0]["backend"] == run["latest_result"]["backend"]


def test_optimizer_reader_renders_not_run_backend_labels(client, tmp_path) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-not-run"
    run_dir.mkdir(parents=True)

    spec = _base_spec(recipe_id="recipe-not-run", backend_name="alphamelts")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-not-run",
            feasible=False,
            trace={
                "backend_status": "not_run",
                "backend_authoritative": False,
                "execution_status": "not_run",
            },
            backend_status="not_run",
            backend_authoritative=False,
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/api/optimizer/runs")

    assert response.status_code == 200
    run = response.get_json()["runs"][0]
    assert run["latest_result"]["candidate_id"] == "candidate-not-run"
    assert run["latest_result"]["backend"]["backend_requested"] == "alphamelts"
    assert run["latest_result"]["backend"]["backend_active"] == "alphamelts"
    assert run["latest_result"]["backend"]["backend_status"] == "not_run"
    assert run["latest_result"]["backend"]["backend_authoritative"] is False
    assert run["latest_result"]["backend"]["evidence_class"] == "melts"
    assert run["latest_result"]["backend"]["runtime_status"] == "not_run"
    assert run["latest_result"]["backend"]["backend_real_active"] is False
    assert run["latest_result"]["backend"]["certification_allowed"] is False


def test_optimizer_reader_replays_legacy_no_compared_results_status(client, tmp_path) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-legacy-no-compared"
    run_dir.mkdir(parents=True)

    spec = _base_spec(recipe_id="recipe-legacy-no-compared", backend_name="alphamelts")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-legacy-no-compared",
            feasible=False,
            trace={
                "backend_status": "no_compared_results",
                "backend_authoritative": False,
                "execution_status": "no_compared_results",
            },
            backend_status="no_compared_results",
            backend_authoritative=False,
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/api/optimizer/runs")

    assert response.status_code == 200
    run = response.get_json()["runs"][0]
    assert run["latest_result"]["candidate_id"] == "candidate-legacy-no-compared"
    assert run["latest_result"]["backend"]["backend_status"] == "no_compared_results"
    assert run["latest_result"]["backend"]["runtime_status"] == "not_run"
    assert run["latest_result"]["backend"]["degradation_reason"] == "not_run"
    assert run["latest_result"]["backend"]["backend_authoritative"] is False


def test_optimizer_backend_payload_unknown_status_fails_closed() -> None:
    with pytest.raises(UnknownFidelityVocabularyTokenError):
        web_routes._optimizer_backend_payload(
            {"backend_name": "alphamelts"},
            {"backend_status": "opaque-status"},
            {},
        )


@pytest.mark.parametrize("backend_name", ["internal-analytical", "stub"])
def test_optimizer_backend_payload_preserves_analytical_alias_contract(
    backend_name: str,
) -> None:
    payload = web_routes._optimizer_backend_payload(
        {"backend_name": backend_name},
        {"backend_status": "ok"},
        {},
    )

    assert payload["backend_requested"] == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert payload["backend_active"] == "InternalAnalyticalBackend"
    assert payload["backend_status"] == "unavailable"
    assert payload["evidence_class"] == "internal-analytical"
    assert payload["certification_allowed"] is False


def test_optimizer_backend_payload_diagnostic_stub_does_not_masquerade_as_real() -> None:
    payload = web_routes._optimizer_backend_payload(
        {"backend_name": "alphamelts"},
        {"backend_status": "diagnostic_stub"},
        {},
    )

    assert payload["backend_requested"] == "alphamelts"
    assert payload["backend_active"] == "InternalAnalyticalBackend"
    assert payload["evidence_class"] == "internal-analytical"
    assert payload["certification_allowed"] is False


def test_optimizer_backend_payload_ok_status_without_authority_evidence_fails_closed() -> None:
    payload = web_routes._optimizer_backend_payload(
        {"backend_name": "alphamelts"},
        {"backend_status": "ok"},
        {},
    )

    assert payload["backend_requested"] == "alphamelts"
    assert payload["backend_status"] == "ok"
    assert payload["runtime_status"] == "ok"
    assert payload["evidence_class"] == "melts"
    assert payload["certification_allowed"] is True
    assert payload["backend_authoritative"] is False
    assert "backend_real_active" not in payload


def test_optimizer_tier_label_requires_backend_authority_for_certified_cache() -> None:
    label = web_routes._optimizer_tier_label(
        {"cache_state": "cached_exact"},
        {},
        backend_payload={
            "backend_name": "alphamelts",
            "backend_status": "ok",
            "backend_authoritative": False,
            "evidence_class": "melts",
        },
    )

    assert label["tier"] == "cached_exact"
    assert label["canonical"]["runtime_status"] == "ok"
    assert label["certification_allowed"] is True
    assert label["ux_label"] == "UNVERIFIED"


@pytest.mark.parametrize(
    "margins_payload",
    (
        "{malformed-json",
        None,
        "{}",
        '{"mass_balance":{"status":"legacy"}}',
    ),
)
def test_result_row_feasible_fails_closed_for_ungroundable_margins(
    margins_payload: str | None,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT 1 AS feasible, NULL AS failure_category, ? AS feasibility_margins
        """,
        (margins_payload,),
    ).fetchone()

    assert web_routes._result_row_feasible(row) is False


def test_optimizer_metadata_and_detail_use_grounded_feasible_for_legacy_row(
    client,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-legacy-feasible-grounding"
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-legacy-feasible-grounding")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-legacy-feasible", oxygen=99.0),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 1, failure_category = NULL, feasibility_margins = '{}'
            WHERE cache_key = ?
            """,
            (key,),
        )

    runs = client.get("/api/optimizer/runs")
    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )
    detail = client.get(
        f"/optimizer/runs/run-legacy-feasible-grounding/results/{key}"
    )
    download = client.get(
        f"/optimizer/runs/run-legacy-feasible-grounding/results/{key}/recipe.yaml"
    )

    assert runs.status_code == 200
    assert runs.get_json()["runs"][0]["latest_result"]["feasible"] is False
    assert leaderboard.status_code == 200
    board_payload = leaderboard.get_json()
    assert board_payload["entries"] == []
    assert board_payload["excluded_infeasible"] == 1
    assert detail.status_code == 200
    assert "<tr><td>Feasible</td><td>no</td></tr>" in detail.get_data(as_text=True)
    assert download.status_code == 200
    assert yaml.safe_load(download.get_data(as_text=True))["result"]["feasible"] is False


def test_optimizer_marks_stub_smoke_rows_previously_ungated(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-previously-ungated"
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-previously-ungated")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-previously-ungated", oxygen=42.0),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasibility_margins = ?
            WHERE cache_key = ?
            """,
            (
                json.dumps(
                    _serialize_margins(
                        {"stub_smoke": _margin("stub_smoke", feasible=True)}
                    )
                ),
                key,
            ),
        )

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )
    table = client.get(
        "/partials/optimizer-table"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )
    detail = client.get(f"/optimizer/runs/run-previously-ungated/results/{key}")

    assert leaderboard.status_code == 200
    entry = leaderboard.get_json()["entries"][0]
    assert entry["previously_ungated"] is True
    assert entry["constraint_label"]["key"] == "previously_ungated"
    assert table.status_code == 200
    assert "previously_ungated" in table.get_data(as_text=True)
    assert detail.status_code == 200
    assert "previously_ungated" in detail.get_data(as_text=True)


def test_optimizer_result_surfaces_knudsen_and_not_attempted_margins(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-constraint-margins"
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-constraint-margins")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-constraint-margins", oxygen=42.0),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)
    margins = {
        "knudsen_viscous": replace(
            _margin("knudsen_viscous", feasible=False, margin=-1.0, observed=1.0),
            detail=(
                "population-bug-missing-overhead-flow-state: "
                "snapshot 0 flow present but knudsen_regime_summary absent"
            ),
        ),
        "delivered_stream_purity": replace(
            _margin("delivered_stream_purity", feasible=False),
            detail="not-attempted-no-volatilization: zero delivered stream",
            status="not-attempted",
            output_status="not_attempted",
            status_reason="not-attempted-no-volatilization",
            status_payload={
                "reason": "not-attempted-no-volatilization",
                "predicate": "melt_never_reached_solidus",
            },
        ),
    }
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 0,
                failure_category = ?,
                objectives = ?,
                feasibility_margins = ?,
                failing_gates = ?
            WHERE cache_key = ?
            """,
            (
                FailureCategory.INFEASIBLE_RECIPE.value,
                "[]",
                json.dumps(_serialize_margins(margins)),
                json.dumps(list(margins)),
                key,
            ),
        )

    runs = client.get("/api/optimizer/runs")
    detail = client.get(f"/optimizer/runs/run-constraint-margins/results/{key}")

    assert runs.status_code == 200
    latest = runs.get_json()["runs"][0]["latest_result"]
    margin_by_gate = {row["gate"]: row for row in latest["constraint_margins"]}
    assert margin_by_gate["knudsen_viscous"]["verdict"] == "fail"
    assert "population-bug-missing-overhead-flow-state" in margin_by_gate[
        "knudsen_viscous"
    ]["detail"]
    assert margin_by_gate["delivered_stream_purity"]["verdict"] == "not-attempted"
    assert margin_by_gate["delivered_stream_purity"]["predicate"] == (
        "melt_never_reached_solidus"
    )
    assert detail.status_code == 200
    html = detail.get_data(as_text=True)
    assert "Constraint Margins" in html
    assert "population-bug-missing-overhead-flow-state" in html
    assert "not-attempted-no-volatilization" in html
    assert "melt_never_reached_solidus" in html


def test_optimizer_run_page_bounds_large_shared_coating_authority(client) -> None:
    from optimizer_fixtures import large_coating_margin
    from web.routes import _constraint_margin_readout

    run_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"]) / (
        "run-large-coating-authority"
    )
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-large-coating-authority")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-large-coating-authority"),
        created_at="2026-12-04T00:00:00Z",
    )
    margin = large_coating_margin(200)
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 0,
                failure_category = ?,
                feasibility_margins = ?,
                failing_gates = ?
            WHERE cache_key = ?
            """,
            (
                FailureCategory.INFEASIBLE_RECIPE.value,
                json.dumps(_serialize_margins({"coating": margin})),
                json.dumps(["coating"]),
                cache_key(spec),
            ),
        )

    response = client.get(
        f"/optimizer/runs/run-large-coating-authority/results/{cache_key(spec)}"
    )

    assert response.status_code == 200
    authority = margin.status_payload["sticking_alpha_authority"]
    authority_bytes = len(json.dumps(
        authority, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    bound = 2 * authority_bytes + 400 * 1024
    readout = _constraint_margin_readout(margin)
    assert readout["status_payload"]["sticking_alpha_authority"] == authority
    assert all(
        "authority" not in record and "flags" not in record
        for field in ("coating_warning_flags", "coating_violation_reasons")
        for record in readout["status_payload"][field]
    )
    readout_bytes = len(json.dumps(
        readout, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    assert readout_bytes < bound
    assert b"synthetic authority is status-bearing" in response.data


def test_optimizer_leaderboard_ranks_feasible_finite_objectives(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-leaderboard-green"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {"candidate_id": "candidate-low", "oxygen": 6.0, "energy": 1.0},
            {"candidate_id": "candidate-high", "oxygen": 12.0, "energy": 3.0},
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-high",
        "candidate-low",
    ]
    assert [entry["objective_value"] for entry in payload["entries"]] == [
        12.0,
        6.0,
    ]
    assert [entry["rank"] for entry in payload["entries"]] == [1, 2]
    assert payload["excluded_infeasible"] == 0
    assert payload["excluded_nonfinite"] == 0

    legacy_energy_response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=energy_kWh&limit=5"
    )

    assert legacy_energy_response.status_code == 200
    legacy_energy_payload = legacy_energy_response.get_json()
    assert (
        legacy_energy_payload["objective_metric"]
        == ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
    )
    assert [entry["candidate_id"] for entry in legacy_energy_payload["entries"]] == [
        "candidate-low",
        "candidate-high",
    ]
    assert [entry["objective_value"] for entry in legacy_energy_payload["entries"]] == [
        1.0,
        3.0,
    ]


def test_optimizer_leaderboard_excludes_infeasible_rows_with_objectives(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-leaderboard-infeasible-poison"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {"candidate_id": "candidate-low", "oxygen": 6.0},
            {"candidate_id": "candidate-high", "oxygen": 12.0},
            {
                "candidate_id": "candidate-infeasible-poison",
                "oxygen": 99.0,
                "feasible": False,
            },
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-high",
        "candidate-low",
    ]
    assert payload["excluded_infeasible"] == 1
    assert payload["excluded_nonfinite"] == 0


def test_optimizer_leaderboard_rederives_stale_false_feasible_from_margins(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-leaderboard-stale-feasible"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {"candidate_id": "candidate-low", "oxygen": 6.0},
            {
                "candidate_id": "candidate-stale-feasible",
                "oxygen": 99.0,
                "stored_feasible": False,
                "margin_feasible": True,
            },
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-stale-feasible",
        "candidate-low",
    ]
    assert payload["excluded_infeasible"] == 0


def test_optimizer_leaderboard_all_infeasible_returns_empty_with_counts(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-leaderboard-all-infeasible"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {
                "candidate_id": "candidate-infeasible-only",
                "oxygen": 99.0,
                "feasible": False,
            },
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["entries"] == []
    assert payload["excluded_infeasible"] == 1
    assert payload["excluded_nonfinite"] == 0


@pytest.mark.parametrize("poison_value", [math.nan, math.inf, -math.inf])
def test_optimizer_leaderboard_excludes_nonfinite_objective_rows(
    client,
    poison_value: float,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-leaderboard-nonfinite-poison"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {"candidate_id": "candidate-low", "oxygen": 6.0},
            {"candidate_id": "candidate-high", "oxygen": 12.0},
            {
                "candidate_id": "candidate-nonfinite-poison",
                "oxygen": poison_value,
            },
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-high",
        "candidate-low",
    ]
    assert payload["excluded_infeasible"] == 0
    assert payload["excluded_nonfinite"] == 1


def test_optimizer_leaderboard_keeps_gui_version_rows_but_excludes_stale_digest(
    client,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-stale-scope"
    run_dir.mkdir(parents=True)

    current_spec = _base_spec(recipe_id="recipe-current")
    stale_version_spec = replace(
        current_spec,
        recipe_id="recipe-old-version",
        code_version="0.5.5",
    )
    stale_digest_spec = replace(
        current_spec,
        recipe_id="recipe-old-digest",
        data_digests={**current_spec.data_digests, "profile": "old-profile-digest"},
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        stale_version_spec,
        _scored(
            stale_version_spec,
            candidate_id="candidate-old-version",
            oxygen=99.0,
            energy=1.0,
        ),
        created_at="2026-06-01T00:00:00Z",
    )
    store.store(
        stale_digest_spec,
        _scored(
            stale_digest_spec,
            candidate_id="candidate-old-digest",
            oxygen=98.0,
            energy=1.0,
        ),
        created_at="2026-06-02T00:00:00Z",
    )
    store.store(
        current_spec,
        _scored(
            current_spec,
            candidate_id="candidate-current",
            oxygen=10.0,
            energy=2.0,
        ),
        created_at="2026-06-03T00:00:00Z",
    )

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert leaderboard.status_code == 200
    payload = leaderboard.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-old-version",
        "candidate-current",
    ]
    assert {entry["eval_spec"]["code_version"] for entry in payload["entries"]} == {
        "0.5.5",
        current_code_version(),
    }
    assert {
        entry["data_digest_scope"]["data_digests"]["profile"]
        for entry in payload["entries"]
    } == {current_spec.data_digests["profile"]}
    assert payload["data_digest_scope"]["mode"] == "exact_data_digests"
    assert payload["data_digest_scope"]["data_digests"] == current_spec.data_digests
    assert payload["data_digest_scope"]["narrowed_to_latest"] is True


def test_optimizer_leaderboard_filters_by_interoperable_corpus_and_labels_legacy(
    client,
) -> None:
    """Filter accepts current + unversioned/legacy; rejects foreign corpora.

    Post-B1 the interoperable set is often a singleton (current only). The
    seed must not require a second accepted corpus via ``next(...)`` — that
    StopIteration-crashed this test (and would be the wrong fixture shape for
    a singleton production config). Multi-corpus coverage lives in
    ``test_optimizer_leaderboard_multi_corpus_interoperable_filter``.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-corpus-scope"
    current_corpus = current_corpus_version()
    accepted_corpus_versions = list(interoperable_corpus_versions())
    assert current_corpus in accepted_corpus_versions
    legacy_compatible_corpus = next(
        (version for version in accepted_corpus_versions if version != current_corpus),
        None,
    )

    seed_rows: list[dict[str, object]] = [
        {
            "candidate_id": "candidate-accepted",
            "oxygen": 8.0,
            "corpus_version": current_corpus,
        },
        {
            "candidate_id": "candidate-legacy",
            "oxygen": 11.0,
            "corpus_version": None,
        },
        {
            "candidate_id": "candidate-incompatible",
            "oxygen": 99.0,
            "corpus_version": "future-incompatible-corpus",
        },
    ]
    if legacy_compatible_corpus is not None:
        seed_rows.insert(
            1,
            {
                "candidate_id": "candidate-alpha-series",
                "oxygen": 9.0,
                "corpus_version": legacy_compatible_corpus,
            },
        )
    _seed_leaderboard_fixture(run_dir, seed_rows)

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["gui_version"] == current_code_version()
    assert payload["current_corpus_version"] == current_corpus
    assert payload["accepted_corpus_versions"] == accepted_corpus_versions
    # Oxygen sort is descending; unversioned/legacy (11) before current (8).
    # Incompatible corpus never appears. Optional second accepted corpus (9)
    # sits between them when the interoperable set is multi-valued.
    expected_ids = ["candidate-legacy"]
    if legacy_compatible_corpus is not None:
        expected_ids.append("candidate-alpha-series")
    expected_ids.append("candidate-accepted")
    assert [entry["candidate_id"] for entry in payload["entries"]] == expected_ids
    entries = {entry["candidate_id"]: entry for entry in payload["entries"]}
    assert entries["candidate-accepted"]["corpus_version"] == current_corpus
    assert entries["candidate-accepted"]["corpus_version_badge"]["status"] == "accepted"
    if legacy_compatible_corpus is not None:
        assert entries["candidate-alpha-series"]["corpus_version"] == legacy_compatible_corpus
        assert entries["candidate-alpha-series"]["corpus_version_badge"]["status"] == "accepted"
    assert "candidate-incompatible" not in entries
    assert entries["candidate-legacy"]["corpus_version"] is None
    assert entries["candidate-legacy"]["corpus_version_label"] == "unversioned/legacy"
    assert entries["candidate-legacy"]["corpus_version_badge"]["status"] == "legacy"


def test_optimizer_leaderboard_multi_corpus_interoperable_filter(
    client,
    monkeypatch,
) -> None:
    """Production filter must accept every interoperable corpus, not only current.

    Forces a two-value accepted set so the multi-corpus path is exercised even
    when the live corpus_version.yaml is a post-B1 singleton.
    """
    import web.routes as routes_mod

    current_corpus = "test-corpus-current"
    legacy_compatible_corpus = "test-corpus-legacy"
    accepted = (current_corpus, legacy_compatible_corpus)
    monkeypatch.setattr(routes_mod, "current_corpus_version", lambda: current_corpus)
    monkeypatch.setattr(routes_mod, "interoperable_corpus_versions", lambda: accepted)

    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-corpus-multi"
    _seed_leaderboard_fixture(
        run_dir,
        [
            {
                "candidate_id": "candidate-accepted",
                "oxygen": 8.0,
                "corpus_version": current_corpus,
            },
            {
                "candidate_id": "candidate-alpha-series",
                "oxygen": 9.0,
                "corpus_version": legacy_compatible_corpus,
            },
            {
                "candidate_id": "candidate-legacy",
                "oxygen": 11.0,
                "corpus_version": None,
            },
            {
                "candidate_id": "candidate-incompatible",
                "oxygen": 99.0,
                "corpus_version": "future-incompatible-corpus",
            },
        ],
    )

    response = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&profile_id=oxygen-yield-v1"
        "&objective=oxygen_kg&limit=5"
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["current_corpus_version"] == current_corpus
    assert payload["accepted_corpus_versions"] == list(accepted)
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-legacy",
        "candidate-alpha-series",
        "candidate-accepted",
    ]
    entries = {entry["candidate_id"]: entry for entry in payload["entries"]}
    assert entries["candidate-alpha-series"]["corpus_version"] == legacy_compatible_corpus
    assert entries["candidate-alpha-series"]["corpus_version_badge"]["status"] == "accepted"
    assert "candidate-incompatible" not in entries


def test_corpus_filter_clause_singleton_and_empty_accepted() -> None:
    """_corpus_filter_clause must not assume multi-valued accepted sets."""
    import web.routes as routes_mod

    # In-memory sqlite with the results.corpus_version column the clause expects.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE results (corpus_version TEXT)")
    conn.execute("INSERT INTO results VALUES (?)", ("only-one",))
    conn.execute("INSERT INTO results VALUES (?)", (None,))
    conn.execute("INSERT INTO results VALUES (?)", ("foreign",))

    where, params = routes_mod._corpus_filter_clause(conn, ("only-one",))
    rows = conn.execute(
        f"SELECT corpus_version FROM results WHERE {where}",
        params,
    ).fetchall()
    assert {r["corpus_version"] for r in rows} == {"only-one", None}

    where_empty, params_empty = routes_mod._corpus_filter_clause(conn, ())
    rows_empty = conn.execute(
        f"SELECT corpus_version FROM results WHERE {where_empty}",
        params_empty,
    ).fetchall()
    assert [r["corpus_version"] for r in rows_empty] == [None]
    conn.close()


def test_optimizer_result_detail_and_yaml_filter_incompatible_corpus(
    client,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-corpus-detail"
    run_dir.mkdir(parents=True)
    current_corpus = current_corpus_version()
    accepted_spec = _base_spec(recipe_id="recipe-accepted")
    incompatible_spec = replace(accepted_spec, recipe_id="recipe-incompatible")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        accepted_spec,
        _scored(accepted_spec, candidate_id="candidate-accepted"),
        created_at="2026-06-01T00:00:00Z",
    )
    store.store(
        incompatible_spec,
        _scored(incompatible_spec, candidate_id="candidate-incompatible"),
        created_at="2026-06-02T00:00:00Z",
    )
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            "UPDATE results SET corpus_version = ? WHERE candidate_id = ?",
            (current_corpus, "candidate-accepted"),
        )
        conn.execute(
            "UPDATE results SET corpus_version = ? WHERE candidate_id = ?",
            ("future-incompatible-corpus", "candidate-incompatible"),
        )

    accepted_key = cache_key(accepted_spec)
    incompatible_key = cache_key(incompatible_spec)
    accepted_detail = client.get(
        f"/optimizer/runs/run-corpus-detail/results/{accepted_key}"
    )
    incompatible_detail = client.get(
        f"/optimizer/runs/run-corpus-detail/results/{incompatible_key}"
    )
    accepted_yaml = client.get(
        f"/optimizer/runs/run-corpus-detail/results/{accepted_key}/recipe.yaml"
    )
    incompatible_yaml = client.get(
        f"/optimizer/runs/run-corpus-detail/results/{incompatible_key}/recipe.yaml"
    )

    assert accepted_detail.status_code == 200
    assert "candidate-accepted" in accepted_detail.get_data(as_text=True)
    assert accepted_yaml.status_code == 200
    assert yaml.safe_load(accepted_yaml.get_data(as_text=True))["result"][
        "candidate_id"
    ] == "candidate-accepted"
    assert incompatible_detail.status_code == 404
    assert incompatible_yaml.status_code == 404


def test_web_optimizer_readers_decode_shared_coating_payloads(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-shared-coating-payload"
    run_dir.mkdir(parents=True)
    spec = _base_spec(profile_id="shared-coating-payload")
    authority = {
        "source": "wall saturation",
        "history": [{"hour": 1, "status": "bounded"}],
    }
    flags = {"output_status": "status_bearing"}
    margin = GateMargin(
        gate="coating",
        feasible=True,
        margin=1.0,
        threshold=ThresholdSpec(
            id="coating",
            value=1.0,
            units="campaigns",
            source="test",
            source_ref="test",
        ),
        observed=2.0,
        detail="shared coating payload",
        status_payload={
            "coating_verdict": "clear",
            "coating_warning_flags": [
                {"reason": f"warning-{index}", "authority": authority, "flags": flags}
                for index in range(3)
            ],
        },
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-shared-coating-payload",
            margins={"coating": margin},
            trace={"backend_status": "ok", "hours": [{"hour": 1}]},
        ),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        stored_margins, stored_result_blob = conn.execute(
            "SELECT feasibility_margins, result_blob FROM results WHERE cache_key = ?",
            (key,),
        ).fetchone()
    assert "__optimizer_result_store_ref_v1__" in stored_margins
    assert "__optimizer_result_store_envelope_v1__" in stored_result_blob

    leaderboard = client.get(
        "/api/optimizer/leaderboard",
        query_string={
            "feedstock_id": spec.feedstock_id,
            "profile_id": spec.profile_id,
        },
    )
    detail = client.get(f"/optimizer/runs/run-shared-coating-payload/results/{key}")

    assert leaderboard.status_code == 200
    entry = leaderboard.get_json()["entries"][0]
    coating = next(
        item for item in entry["constraint_margins"] if item["gate"] == "coating"
    )
    assert coating["verdict"] == "pass"
    assert detail.status_code == 200
    assert "Constraint Margins" in detail.get_data(as_text=True)
    with client.application.app_context():
        resolved = web_routes._optimizer_result_row(
            "run-shared-coating-payload",
            key,
        )
        assert resolved is not None
        root, detail_dir, row = resolved
        detail_model = web_routes._result_detail_model(root, detail_dir, row)
        assert detail_model["result_blob"]["backend_status"] == "ok"
        assert "__optimizer_result_store_envelope_v1__" not in detail_model[
            "result_blob"
        ]


@pytest.mark.parametrize(
    "stored_blob",
    [
        "null",
        json.dumps({
            "__optimizer_result_store_envelope_v1__": {
                "trace": ["non-mapping trace"],
                "shared_status_payloads": {},
            }
        }),
    ],
    ids=("null-blob", "non-mapping-envelope-trace"),
)
def test_optimizer_result_detail_handles_non_mapping_result_blob(
    client,
    stored_blob: str,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-non-mapping-result-blob"
    run_dir.mkdir(parents=True, exist_ok=True)
    store = ResultStore(run_dir / "cache.sqlite")
    spec = _base_spec(profile_id="non-mapping-result-blob")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-non-mapping-result-blob"),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            "UPDATE results SET result_blob = ? WHERE cache_key = ?",
            (stored_blob, key),
        )

    response = client.get(
        f"/optimizer/runs/run-non-mapping-result-blob/results/{key}"
    )

    assert response.status_code == 200
    assert "candidate-non-mapping-result-blob" in response.get_data(as_text=True)


def test_optimizer_leaderboard_exposes_multiple_current_digest_scopes(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-multi-digest-scope"
    run_dir.mkdir(parents=True)

    spec_a = _base_spec(
        recipe_id="recipe-current-a",
        profile_id="oxygen-yield-v1",
        data_digests={
            "setpoints": "setpoints-digest",
            "feedstocks": "feedstock-digest",
            "foulant_thermo": "foulant-thermo-digest",
            "materials": "materials-digest",
            "vapor_pressures": "vapor-digest",
            "species_catalog": "species-catalog-digest",
            "profile": "profile-a-digest",
        },
    )
    spec_b = replace(
        spec_a,
        recipe_id="recipe-current-b",
        profile_id="glass-yield-v1",
        data_digests={**spec_a.data_digests, "profile": "profile-b-digest"},
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec_a,
        _scored(spec_a, candidate_id="candidate-a", oxygen=10.0, energy=2.0),
        created_at="2026-06-03T00:00:00Z",
    )
    store.store(
        spec_b,
        _scored(spec_b, candidate_id="candidate-b", oxygen=12.0, energy=2.0),
        created_at="2026-06-04T00:00:00Z",
    )

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&objective=oxygen_kg&limit=5"
    )

    assert leaderboard.status_code == 200
    payload = leaderboard.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-b",
        "candidate-a",
    ]
    assert payload["data_digest_scope"]["mode"] == "multiple_current_data_digests"
    assert payload["data_digest_scope"]["available_current_data_digest_count"] == 2
    assert {entry["data_digest_scope"]["data_digests"]["profile"] for entry in payload["entries"]} == {
        "profile-a-digest",
        "profile-b-digest",
    }


def test_optimizer_leaderboard_excludes_infeasible_rows_on_multi_digest_path(
    client,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-multi-digest-infeasible-poison"
    run_dir.mkdir(parents=True)

    spec_a = _base_spec(
        recipe_id="recipe-current-a",
        profile_id="oxygen-yield-v1",
        data_digests={
            "setpoints": "setpoints-digest",
            "feedstocks": "feedstock-digest",
            "foulant_thermo": "foulant-thermo-digest",
            "materials": "materials-digest",
            "vapor_pressures": "vapor-digest",
            "species_catalog": "species-catalog-digest",
            "profile": "profile-a-digest",
        },
    )
    spec_b = replace(
        spec_a,
        recipe_id="recipe-current-b",
        profile_id="glass-yield-v1",
        data_digests={**spec_a.data_digests, "profile": "profile-b-digest"},
    )
    poison_spec = replace(
        spec_a,
        recipe_id="recipe-current-poison",
        profile_id="metals-yield-v1",
        data_digests={**spec_a.data_digests, "profile": "profile-poison-digest"},
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec_a,
        _scored(spec_a, candidate_id="candidate-a", oxygen=10.0, energy=2.0),
        created_at="2026-06-03T00:00:00Z",
    )
    store.store(
        spec_b,
        _scored(spec_b, candidate_id="candidate-b", oxygen=12.0, energy=2.0),
        created_at="2026-06-04T00:00:00Z",
    )
    store.store(
        poison_spec,
        _scored(poison_spec, candidate_id="candidate-infeasible-poison", oxygen=99.0),
        created_at="2026-06-05T00:00:00Z",
    )
    with sqlite3.connect(run_dir / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 0, objectives = ?, feasibility_margins = ?
            WHERE candidate_id = ?
            """,
            (
                _leaderboard_objectives_payload(99.0),
                json.dumps(
                    _serialize_margins(
                        {
                            "delivered_stream_purity": _margin(feasible=False)
                        }
                    )
                ),
                "candidate-infeasible-poison",
            ),
        )

    leaderboard = client.get(
        "/api/optimizer/leaderboard"
        "?feedstock_id=lunar_mare_low_ti&objective=oxygen_kg&limit=5"
    )

    assert leaderboard.status_code == 200
    payload = leaderboard.get_json()
    assert [entry["candidate_id"] for entry in payload["entries"]] == [
        "candidate-b",
        "candidate-a",
    ]
    assert payload["data_digest_scope"]["mode"] == "multiple_current_data_digests"
    assert payload["excluded_infeasible"] == 1
    assert payload["excluded_nonfinite"] == 0


def test_optimizer_reader_discovers_completed_job_result_dirs(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    job_id = "job-complete-001"
    run_id = f"jobs/{job_id}"
    job_dir = runs_dir / "jobs" / job_id
    job_dir.mkdir(parents=True)

    spec = _base_spec(
        recipe_id="job-recipe",
        profile_id="job-profile",
        fidelity="high",
    )
    store = ResultStore(job_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id="candidate-job", oxygen=14.0, energy=3.0),
        created_at="2026-06-09T00:00:00Z",
    )
    key = cache_key(spec)

    runs = client.get("/api/optimizer/runs")
    assert runs.status_code == 200
    run = runs.get_json()["runs"][0]
    assert run["id"] == run_id
    assert run["latest_result"]["run_id"] == run_id

    table = client.get(
        "/partials/optimizer-table"
        "?feedstock_id=lunar_mare_low_ti&profile_id=job-profile&objective=oxygen_kg"
    )
    assert table.status_code == 200
    table_html = table.get_data(as_text=True)
    assert "job-profile" in table_html
    assert f'href="/optimizer/runs/{run_id}/results/{key}"' in table_html

    detail = client.get(f"/optimizer/runs/{run_id}/results/{key}")
    assert detail.status_code == 200
    assert "candidate-job" in detail.get_data(as_text=True)


def test_optimizer_feedstock_profile_scanner(client, tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    profiles_dir = data_dir / "optimize_profiles"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "oxygen.yaml").write_text(
        "\n".join(
            (
                "profile_id: oxygen-yield-v1",
                "feedstock: lunar_mare_low_ti",
                "objectives:",
                "  - {metric: oxygen_kg, sense: maximize, units: kg}",
                "constraints:",
                "  gates: [mass_balance]",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(web_routes, "DATA_DIR", data_dir)

    response = client.get("/api/optimizer/feedstock-profiles")
    assert response.status_code == 200
    payload = response.get_json()

    assert payload["feedstocks"] == {
        "lunar_mare_low_ti": ["oxygen-yield-v1"],
    }
    assert payload["profiles"] == [
        {
            "profile_id": "oxygen-yield-v1",
            "feedstock_id": "lunar_mare_low_ti",
            "relative_path": "optimize_profiles/oxygen.yaml",
            "objective_metrics": ["oxygen_kg"],
            "constraints_gates": ["mass_balance"],
        }
    ]


def test_optimizer_job_submit_spawns_cli_under_runs_jobs(client) -> None:
    popen = _FakePopenFactory()
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen
    client.application.config["OPTIMIZER_JOB_BUDGET_CAP"] = 3

    response = client.post(
        "/api/optimizer/jobs",
        json={
            "feedstock_id": "lunar_mare_low_ti",
            "profile_id": "lunar-mare-low-ti-objectives-v1",
            "strategy": "random",
            "fidelity": "internal-analytical",
            "budget": 3,
            "parallel": 1,
            "seed": 11,
        },
    )

    assert response.status_code == 202
    job = response.get_json()["job"]
    assert job["status"] == "RUNNING"
    assert job["feedstock_id"] == "lunar_mare_low_ti"
    assert job["profile_id"] == "lunar-mare-low-ti-objectives-v1"
    assert job["eta"] is None
    assert job["version_badge"]["status"] == "current"

    assert len(popen.calls) == 1
    cmd = popen.calls[0]["cmd"]
    assert cmd[1:3] == ["-m", "simulator.optimize"]
    assert cmd[cmd.index("--feedstock") + 1] == "lunar_mare_low_ti"
    assert cmd[cmd.index("--strategy") + 1] == "random"
    assert cmd[cmd.index("--fidelity") + 1] == (
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    )
    assert cmd[cmd.index("--budget") + 1] == "3"
    assert cmd[cmd.index("--parallel") + 1] == "1"
    assert cmd[cmd.index("--seed") + 1] == "11"
    assert cmd[cmd.index("--profile") + 1].endswith(
        "data/optimize_profiles/lunar_mare_low_ti.yaml"
    )
    out_dir = Path(cmd[cmd.index("--out") + 1])
    assert out_dir.parent == Path(client.application.config["OPTIMIZER_RUNS_DIR"]) / "jobs"
    assert Path(job["log_path"]).name == "job.log"
    meta = yaml.safe_load((out_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "RUNNING"
    assert meta["pid"] == popen.processes[0].pid


@pytest.mark.parametrize(
    ("config_key", "resolver"),
    (
        ("OPTIMIZER_JOB_PARALLEL_CAP", web_routes._optimizer_job_parallel_cap),
        ("OPTIMIZER_JOB_BUDGET_CAP", web_routes._optimizer_job_budget_cap),
        ("OPTIMIZER_JOB_QUEUE_CAP", web_routes._optimizer_job_queue_cap),
    ),
)
def test_malformed_optimizer_resource_caps_fail_closed_to_one(
    client,
    config_key,
    resolver,
) -> None:
    client.application.config[config_key] = "not-an-integer"

    with client.application.app_context():
        assert resolver() == 1


def test_optimizer_job_submit_rejects_cross_origin_before_mutation(client) -> None:
    response = client.post(
        "/api/optimizer/jobs",
        headers={"Origin": "https://attacker.example"},
        json={},
    )

    assert response.status_code == 403
    assert response.get_json() == {"error": "cross-origin mutation refused"}
    jobs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"]) / "jobs"
    assert not jobs_dir.exists()


def test_optimizer_job_submit_refuses_when_open_queue_is_full(client) -> None:
    popen = _FakePopenFactory()
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen
    client.application.config["OPTIMIZER_JOB_QUEUE_CAP"] = 1
    payload = {
        "feedstock_id": "lunar_mare_low_ti",
        "profile_id": "lunar-mare-low-ti-objectives-v1",
        "strategy": "random",
        "fidelity": "internal-analytical",
        "budget": 1,
        "parallel": 1,
        "seed": 0,
    }

    barrier = threading.Barrier(2)

    def submit() -> tuple[int, dict[str, object]]:
        with client.application.test_client() as concurrent_client:
            barrier.wait()
            response = concurrent_client.post("/api/optimizer/jobs", json=payload)
            return response.status_code, response.get_json()

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _index: submit(), range(2)))

    assert sorted(status for status, _payload in responses) == [202, 429]
    refused = next(payload for status, payload in responses if status == 429)
    assert refused == {"error": "optimizer job queue is full"}
    assert len(popen.calls) == 1


def test_optimizer_jobs_partial_keeps_polling_attrs_after_outer_swap(client) -> None:
    response = client.get("/partials/optimizer-jobs")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="optimizer-jobs"' in html
    assert 'hx-get="/partials/optimizer-jobs"' in html
    assert 'hx-trigger="load, every 5s"' in html
    assert 'hx-swap="outerHTML"' in html


def test_optimizer_job_submit_rejects_unknown_profile_before_spawn(client) -> None:
    popen = _FakePopenFactory()
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen

    response = client.post(
        "/api/optimizer/jobs",
        json={
            "feedstock_id": "lunar_mare_low_ti",
            "profile_id": "unknown-profile",
            "strategy": "random",
            "fidelity": "internal-analytical",
            "budget": 1,
            "parallel": 1,
            "seed": 0,
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "unknown profile_id: unknown-profile"
    assert popen.calls == []


@pytest.mark.parametrize(
    ("override", "expected_error"),
    [
        ({"budget": "many"}, "budget must be a positive integer"),
        ({"budget": True}, "budget must be a positive integer"),
        ({"budget": 1.5}, "budget must be a positive integer"),
        ({"budget": math.inf}, "budget must be a positive integer"),
        ({"budget": "9" * 5000}, "budget must be a positive integer"),
        ({"budget": 0}, "budget must be a positive integer"),
        ({"budget": 6}, "budget must be <= 5"),
        ({"parallel": "wide"}, "parallel must be a positive integer"),
        ({"parallel": False}, "parallel must be a positive integer"),
        ({"parallel": 1.0}, "parallel must be a positive integer"),
        ({"parallel": 0}, "parallel must be a positive integer"),
        ({"parallel": 3}, "parallel must be <= 2"),
        ({"seed": "late"}, "seed must be a non-negative integer"),
        ({"seed": -math.inf}, "seed must be a non-negative integer"),
        ({"seed": -1}, "seed must be a non-negative integer"),
        ({"strategy": "magic"}, "unknown strategy: magic"),
        ({"fidelity": "oracle"}, "unknown fidelity: oracle"),
    ],
)
def test_optimizer_job_submit_rejects_bad_launch_values_before_spawn(
    client,
    override,
    expected_error,
) -> None:
    popen = _FakePopenFactory()
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen
    client.application.config["OPTIMIZER_JOB_BUDGET_CAP"] = 5
    client.application.config["OPTIMIZER_JOB_PARALLEL_CAP"] = 2
    payload = {
        "feedstock_id": "lunar_mare_low_ti",
        "profile_id": "lunar-mare-low-ti-objectives-v1",
        "strategy": "random",
        "fidelity": "internal-analytical",
        "budget": 1,
        "parallel": 1,
        "seed": 0,
    }
    payload.update(override)

    response = client.post("/api/optimizer/jobs", json=payload)

    assert response.status_code == 400
    assert response.get_json()["error"] == expected_error
    assert popen.calls == []
    jobs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"]) / "jobs"
    assert not jobs_dir.exists() or list(jobs_dir.iterdir()) == []


def test_optimizer_routes_surface_corrupt_result_store_as_error(client) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "corrupt-run"
    run_dir.mkdir(parents=True)
    (run_dir / "cache.sqlite").write_bytes(b"not a sqlite database")

    table = client.get("/partials/optimizer-table")
    detail = client.get("/optimizer/runs/corrupt-run/results/missing")

    assert table.status_code == 500
    assert table.get_json() == {"error": "optimizer result store unreadable"}
    assert detail.status_code == 500
    assert detail.get_json() == {"error": "optimizer result store unreadable"}


def test_headline_results_preserve_declared_zero_completion_values() -> None:
    context = {
        "last_completion_payload": {
            "products": {"glass": 0.0, "pure_silica_glass": 8.0},
            "oxygen_kg": 0.0,
            "terminal_rump_kg": 0.0,
            "yield_pct": 0.0,
            "energy_electrical_plus_evaporation_kWh": 0.0,
        },
        "last_recipe_capture": {
            "tick": {
                "oxygen_kg": 9.0,
                "glass_kg": 9.0,
                "yield_pct": 9.0,
                "energy_electrical_plus_evaporation_cumulative_kWh": 9.0,
                "process_buckets_kg": {"terminal_slag": {"SiO2": 9.0}},
            },
            "per_hour_summary": {"wall_deposit_cumulative_kg": 0.0},
        },
    }

    payload = web_routes._headline_results_from_context(context)

    assert payload["oxygen_kg"] == 0.0
    assert payload["glass_kg"] == 0.0
    assert payload["refractory_rump_kg"] == 0.0
    assert payload["yield_pct"] == 0.0
    assert payload["energy_electrical_plus_evaporation_kWh"] == 0.0
    assert payload["wall_deposit_kg"] == 0.0


def test_import_route_records_canonical_upload_filename(
    client,
    tmp_path,
    monkeypatch,
) -> None:
    captured = {}

    class Imported:
        path = tmp_path / "imported"
        deduped = False

    def fake_import(_source, _root, *, uploader_note, origin):
        captured["uploader_note"] = uploader_note
        captured["origin"] = origin
        return Imported()

    monkeypatch.setattr(web_routes, "import_study_bundle", fake_import)
    monkeypatch.setattr(
        web_routes,
        "imported_study_model",
        lambda _path, _root: {"study_id": "imported"},
    )

    response = client.post(
        "/api/optimizer/import",
        data={"bundle": (io.BytesIO(b"bundle"), "source.rpstudy.zip")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 201
    assert captured["origin"] == {"filename": "source.rpstudy.zip"}


def test_import_route_rejects_oversize_body_before_multipart_parse(client) -> None:
    response = client.open(
        "/api/optimizer/import",
        method="POST",
        environ_overrides={
            "CONTENT_LENGTH": str(web_routes.BUNDLE_CAP_BYTES + 1),
        },
    )

    assert response.status_code == 413
    assert response.get_json() == {"error": "request body exceeds 512MB cap"}


def test_recipe_collision_reservation_is_atomic(tmp_path, monkeypatch) -> None:
    destination = tmp_path / "same-name.yaml"

    def fake_write(path, _patch, *, metadata):
        assert metadata == {"title": "Same Name"}
        Path(path).write_text("complete: true\n", encoding="utf-8")

    monkeypatch.setattr(web_routes, "write_recipe_patch", fake_write)

    def reserve() -> bool:
        return web_routes._write_recipe_patch_exclusive(
            destination,
            {},
            metadata={"title": "Same Name"},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: reserve(), range(2)))

    assert sorted(results) == [False, True]
    assert destination.read_text(encoding="utf-8") == "complete: true\n"


def test_recipe_runtime_override_numeric_boundary_pin():
    from web.routes import _recipe_inputs_from_controls
    assert _recipe_inputs_from_controls({"runtime_campaign_overrides": {
        "C4": {"hold_temp_C": "1600.125", "pO2_mbar": 0,
               "max_hours": None, "ramp_rate": "",
               "stage3_product_purity": "0.999", "stage3_instantaneous_purity": 0.99},
    }}) == {"runtime_campaign_overrides": {
        "C4": {"hold_temp_C": 1600.125, "pO2_mbar": 0.0,
               "stage3_product_purity": 0.999, "stage3_instantaneous_purity": 0.99},
    }}


@pytest.mark.parametrize("value", [True, "bad", "nan", "inf", -1])
@pytest.mark.parametrize("field", ["pO2_mbar", "hold_temp_C", "ramp_rate"])
def test_recipe_runtime_override_numeric_error_pin(value, field):
    from web.routes import _recipe_inputs_from_controls
    from werkzeug.exceptions import BadRequest
    with pytest.raises(BadRequest) as caught:
        _recipe_inputs_from_controls({"runtime_campaign_overrides": {
            "C4": {field: value},
        }})
    if field in {"pO2_mbar", "p_total_mbar"}:
        from simulator.campaigns import CampaignManager

        # Pressure fields keep the raw value for the typed refusal. The
        # recipe boundary reports that owner text, not the generic
        # non-negative prose used for hold temperature and ramp rate.
        with pytest.raises(ValueError) as owner:
            CampaignManager.validate_runtime_campaign_overrides(
                {"C4": {field: value}}
            )
        assert caught.value.description == str(owner.value)
    else:
        assert caught.value.description == (
            f"controls.runtime_campaign_overrides.C4.{field} "
            "must be a finite non-negative number"
        )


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
def test_recipe_runtime_override_purity_refusal_is_qualified(field, value, message):
    from web.routes import _recipe_inputs_from_controls
    from werkzeug.exceptions import BadRequest

    with pytest.raises(BadRequest) as caught:
        _recipe_inputs_from_controls({"runtime_campaign_overrides": {
            "C4": {field: value},
        }})
    assert caught.value.description == (
        f"controls.runtime_campaign_overrides.C4.{field} {message}"
    )


@pytest.mark.parametrize("field", ["stage3_product_purity", "stage3_instantaneous_purity"])
@pytest.mark.parametrize("value", [0.0001, 1.0])
def test_recipe_runtime_override_purity_accepts_open_lower_and_closed_upper_end(field, value):
    from web.routes import _recipe_inputs_from_controls

    assert _recipe_inputs_from_controls({"runtime_campaign_overrides": {
        "C4": {field: value},
    }}) == {"runtime_campaign_overrides": {"C4": {field: value}}}


@pytest.mark.parametrize("route", ["divert", "through", "garbage"])
def test_recipe_capture_stage3_route(client, tmp_path, monkeypatch, route):
    from web import events as web_events
    monkeypatch.setattr(web_events, "recipe_save_context", lambda _sid: {})
    client.application.config["RECIPE_LIBRARY_DIR"] = tmp_path / "recipes"
    response = client.post("/recipes/save", json={
        "title": "Route Recipe", "sid": "sid-1",
        "setpoints_patch": {"furnace_max_T_C": 1800.0},
        "controls": {
            "feedstock": "lunar_mare_low_ti", "mass_kg": 1,
            "backend": "internal-analytical", "track": "pyrolysis",
            "runtime_campaign_overrides": {"C2A_staged": {"stage3_route": route}},
        },
    })
    if route == "garbage":
        assert response.status_code == 400
        assert response.get_json()["error"] == (
            "controls.runtime_campaign_overrides.C2A_staged.stage3_route "
            "must be divert or through"
        )
        return
    assert response.status_code == 200, response.get_json()
    loaded = client.post("/recipes/load", json={"name": "route-recipe"})
    assert loaded.status_code == 200, loaded.get_json()
    assert loaded.get_json()["controls"]["runtime_campaign_overrides"] == {
        "C2A_staged": {"stage3_route": route},
    }


def test_recipe_save_load_start_behavior_identity_uses_browser_controls(
    client,
    tmp_path,
    monkeypatch,
) -> None:
    import web.events as web_events

    stale_patch = {
        "campaigns": {
            "C4": {
                "temp_range_C": [1580.0, 1580.0],
                "pO2_mbar_default": 0.08,
                "p_total_mbar_default": 0.08,
            }
        }
    }

    def fake_recipe_save_context(sid: str) -> dict[str, object]:
        assert sid == "sid-1"
        return {
            "recipe_inputs": {
                "feedstock": "stale_feedstock",
                "runtime_campaign_overrides": {
                    "C4": {"hold_temp_C": 1580.0, "pO2_mbar": 0.08}
                },
                "c4_max_temp_C": 1580.0,
            },
            "setpoints_patch": stale_patch,
            "resolved_setpoints_patch": stale_patch,
            "last_recipe_capture": {"tick": {"campaign": "C4", "pO2_mbar": 0.08}},
            "last_completion_payload": {},
        }

    monkeypatch.setattr(web_events, "recipe_save_context", fake_recipe_save_context)
    recipe_dir = tmp_path / "recipes"
    client.application.config["RECIPE_LIBRARY_DIR"] = recipe_dir

    save = client.post(
        "/recipes/save",
        json={
            "title": "Identity Recipe",
            "sid": "sid-1",
            "controls": {
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1250.0,
                "backend": "internal-analytical",
                "track": "mre_baseline",
                "speed": 0.0,
                "runtime_campaign_overrides": {
                    "C4": {
                        "hold_temp_C": 1600.0,
                        "pO2_mbar": 0.12,
                    },
                    "C2A": {"carrier_gas": "pKr"},
                },
                "c4_max_temp_C": 1660.0,
                "c5_enabled": True,
                "mre_target_species": "SiO2",
                "mre_max_voltage_V": 1.25,
                "mre_preset_id": "si-limited",
                "additives": {
                    "Na": 10.0,
                    "K": 2.0,
                    "Mg": 3.0,
                    "Ca": 4.0,
                    "C": 5.0,
                },
                "furnace_material_id": "alumina-hot-face",
            },
        },
    )

    assert save.status_code == 200, save.get_json()
    recipe_path = recipe_dir / "identity-recipe.yaml"
    saved = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    assert saved["campaigns"]["C4"]["temp_range_C"] == [1600.0, 1660.0]
    assert saved["campaigns"]["C4"]["pO2_mbar_default"] == 0.12
    assert saved["campaigns"].get("C2A", {}).get("carrier_gas") is None
    assert saved["metadata"]["headline_recipe"]["pinned_knobs"][
        "runtime_campaign_overrides"
    ]["C2A"]["carrier_gas"] == "Kr"
    assert "C5" not in saved["campaigns"]
    assert "C3" not in saved["campaigns"]
    assert saved["metadata"]["headline_recipe"]["feedstock"] == "lunar_mare_low_ti"
    assert saved["metadata"]["headline_recipe"]["mass_kg"] == 1250.0

    load = client.post("/recipes/load", json={"name": "identity-recipe"})

    assert load.status_code == 200
    controls = load.get_json()["controls"]
    assert controls["feedstock"] == "lunar_mare_low_ti"
    assert controls["mass_kg"] == 1250.0
    assert controls["backend"] == "internal-analytical"
    assert controls["track"] == "mre_baseline"
    assert controls["speed"] == 0.0
    assert controls["lever_campaign"] == "C4"
    assert controls["stage_temp_C"] == 1600.0
    assert controls["c4_max_temp_C"] == 1660.0
    assert controls["mre_preset_id"] == "si-limited"
    assert controls["mre_target_species"] == "SiO2"
    assert controls["additives"] == {
        "Na": 10.0,
        "K": 2.0,
        "Mg": 3.0,
        "Ca": 4.0,
        "C": 5.0,
    }
    assert controls["furnace_material_id"] == "alumina-hot-face"
    assert controls["runtime_campaign_overrides"]["C2A"][
        "carrier_gas"
    ] == "Kr"

    controls_path = (
        Path(web_routes.__file__).parent
        / "static"
        / "js"
        / "simulator-controls.js"
    )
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
const elements = Object.fromEntries([
    'carrier-gas', 'lever-campaign', 'lever-po2-mbar', 'lever-pn2-mbar',
    'lever-stage-temp', 'lever-stage-duration', 'lever-stage-ramp',
    'c4-max-temp', 'feedstock-select', 'batch-mass', 'engine-select',
    'furnace-material', 'add-na', 'add-k', 'add-mg', 'add-ca', 'add-c',
].map(id => [id, {id, value: '', dataset: {}}]));
elements['carrier-gas'].value = 'N2';
const context = {
    document: {
        getElementById: id => elements[id] || null,
        querySelectorAll: () => [],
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
context.loadedControls = JSON.parse(process.argv[3]);
vm.runInContext(`
applyLoadedRecipeControls(loadedControls);
const savedCarrierAfterLoad = document.getElementById('carrier-gas').value;
const launchPayload = {};
applyLoadedRecipeStartIdentity(launchPayload);
document.getElementById('carrier-gas').value = 'Ar';
applyLoadedRecipeControls({lever_campaign: 'C4'});
console.log(JSON.stringify({
    savedCarrierAfterLoad,
    launchPayload,
    candidateCarrierAfterLoad: document.getElementById('carrier-gas').value,
}));
`, context);
"""
    browser_round_trip = subprocess.run(
        ["node", "-", str(controls_path), json.dumps(controls)],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert browser_round_trip.returncode == 0, browser_round_trip.stderr
    browser_result = json.loads(browser_round_trip.stdout)
    assert browser_result["savedCarrierAfterLoad"] == "Kr"
    assert browser_result["launchPayload"]["runtime_campaign_overrides"][
        "C2A"
    ]["carrier_gas"] == "Kr"
    assert browser_result["launchPayload"]["runtime_campaign_overrides"][
        "C2A_staged"
    ]["carrier_gas"] == "Kr"
    assert browser_result["candidateCarrierAfterLoad"] == "Ar"


def test_recipe_save_unknown_carrier_is_a_typed_bad_request(
    client,
    tmp_path,
    monkeypatch,
):
    import web.events as web_events

    monkeypatch.setattr(web_events, "recipe_save_context", lambda _sid: {})
    client.application.config["RECIPE_LIBRARY_DIR"] = tmp_path / "recipes"
    response = client.post(
        "/recipes/save",
        json={
            "title": "Unknown Carrier",
            "sid": "carrier-save-sid",
            "controls": {
                "runtime_campaign_overrides": {
                    "C2A": {"carrier_gas": "pXenon"},
                },
            },
        },
    )

    assert response.status_code == 400
    assert "supported carrier gases:" in response.get_json()["error"]
    assert not (tmp_path / "recipes" / "unknown-carrier.yaml").exists()


def test_loaded_recipe_start_payload_keeps_patch_and_runtime_overrides() -> None:
    source = (
        Path(web_routes.__file__).parent
        / "static"
        / "js"
        / "simulator-controls.js"
    ).read_text(encoding="utf-8")
    function = source.split(
        "function applyLoadedRecipeStartIdentity(payload) {", 1
    )[1].split("\n}", 1)[0]

    assert "payload.setpoints_patch = loadedRecipePatch" in function
    assert "payload.runtime_campaign_overrides = buildRuntimeCampaignOverrides()" in function
    assert "applyLoadedRecipeStartIdentity(payload);" in source


def test_recipe_manual_controls_clear_stale_disabled_campaigns(
    client,
    tmp_path,
    monkeypatch,
) -> None:
    import web.events as web_events

    stale_patch = {
        "campaigns": {
            "C4": {
                "temp_range_C": [1600.0, 1660.0],
                "pO2_mbar_default": 0.12,
                "p_total_mbar_default": 0.12,
            },
            "C3": {"alkali_dosing": {"Na_kg": 4.0}},
            "C5": {"allow_mre_voltage_cap_V": 1.4},
        }
    }
    monkeypatch.setattr(
        web_events,
        "recipe_save_context",
        lambda _sid: {
            "recipe_inputs": {
                "c5_enabled": True,
                "mre_max_voltage_V": 1.4,
                "additives_kg": {"Na": 4.0},
            },
            "setpoints_patch": stale_patch,
            "resolved_setpoints_patch": stale_patch,
        },
    )
    client.application.config["RECIPE_LIBRARY_DIR"] = tmp_path / "recipes"

    response = client.post(
        "/recipes/save",
        json={
            "title": "Disabled Campaigns",
            "sid": "sid-1",
            "controls": {
                "runtime_campaign_overrides": {
                    "C4": {"hold_temp_C": 1600.0, "pO2_mbar": 0.12}
                },
                "c4_max_temp_C": 1660.0,
                "c5_enabled": False,
                "mre_max_voltage_V": 0,
                "additives": {"Na": 0, "K": 0, "Mg": 0, "Ca": 0, "C": 0},
            },
        },
    )

    assert response.status_code == 200, response.get_json()
    saved = yaml.safe_load(
        (tmp_path / "recipes" / "disabled-campaigns.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "C3" not in saved.get("campaigns", {})
    assert "C5" not in saved.get("campaigns", {})


def test_recipe_manual_controls_overwrite_positive_c3_c5_patch_values() -> None:
    stale_patch = {
        "campaigns": {
            "C4": {
                "temp_range_C": [1600.0, 1660.0],
                "pO2_mbar_default": 0.12,
                "p_total_mbar_default": 0.12,
            },
            "C3": {"alkali_dosing": {"Na_kg": 4.0, "K_kg": 3.0}},
            "C5": {"allow_mre_voltage_cap_V": 1.4},
        }
    }
    patch = web_routes._canonical_recipe_patch_from_context(
        {
            "setpoints_patch": stale_patch,
            "manual_recipe_controls_supplied": True,
            "recipe_inputs": {
                "c5_enabled": True,
                "mre_max_voltage_V": 1.45,
                "additives_kg": {"Na": 1.5, "K": 1.0},
            },
        },
    )
    assert patch == {"campaigns": {"C4": stale_patch["campaigns"]["C4"]}}


@pytest.mark.parametrize("value", ["true", "false", "yes", "1", 1, None])
def test_recipe_save_rejects_non_boolean_c5_enabled(
    client,
    tmp_path,
    monkeypatch,
    value,
) -> None:
    import web.events as web_events

    monkeypatch.setattr(web_events, "recipe_save_context", lambda _sid: {})
    client.application.config["RECIPE_LIBRARY_DIR"] = tmp_path / "recipes"

    response = client.post(
        "/recipes/save",
        json={
            "title": "Strict Boolean",
            "sid": "sid-1",
            "controls": {"c5_enabled": value},
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "controls.c5_enabled must be a boolean"


def test_recipe_load_rejects_invalid_saved_runtime_overrides(client, tmp_path) -> None:
    recipe_dir = tmp_path / "recipes"
    recipe_dir.mkdir()
    client.application.config["RECIPE_LIBRARY_DIR"] = recipe_dir
    (recipe_dir / "invalid-runtime.yaml").write_text(
        yaml.safe_dump(
            {
                "furnace_max_T_C": 1800.0,
                "metadata": {
                    "title": "Invalid Runtime",
                    "created_utc": "2026-07-12T00:00:00Z",
                    "feedstock": "lunar_mare_low_ti",
                    "campaign": "C4",
                    "headline_recipe": {
                        "pinned_knobs": {
                            "runtime_campaign_overrides": {
                                "NOT_A_CAMPAIGN": {"not_a_field": 1.0}
                            }
                        }
                    },
                    "headline_results": {},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    response = client.post("/recipes/load", json={"name": "invalid-runtime"})

    assert response.status_code == 400
    assert "invalid saved runtime_campaign_overrides" in response.get_json()["error"]


@pytest.mark.parametrize("limit", ["1.5", "true", "Infinity", "NaN"])
def test_optimizer_leaderboard_refuses_non_integer_limit(client, limit) -> None:
    response = client.get("/api/optimizer/leaderboard", query_string={"limit": limit})

    assert response.status_code == 400
    assert response.get_json()["error"] == "limit must be an integer"


def test_optimizer_job_exit_zero_without_results_fails_loud(client) -> None:
    popen = _FakePopenFactory(output=b"finished without persisting rows\n")
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen
    created = client.post(
        "/api/optimizer/jobs",
        json={
            "feedstock_id": "lunar_mare_low_ti",
            "profile_id": "lunar-mare-low-ti-objectives-v1",
            "strategy": "random",
            "fidelity": "internal-analytical",
            "budget": 1,
            "parallel": 1,
            "seed": 0,
        },
    ).get_json()["job"]
    popen.processes[0].returncode = 0

    detail = client.get(f"/api/optimizer/jobs/{created['job_id']}")

    assert detail.status_code == 200
    job = detail.get_json()["job"]
    assert job["status"] == "FAILED"
    assert "finished without persisting rows" in job["stderr_tail"]
    assert "optimizer exited 0 without stored results" in job["stderr_tail"]
    assert not (Path(created["out_dir"]) / "cache.sqlite").exists()


def test_optimizer_job_nonzero_exit_fails_loud_and_surfaces_stderr(client) -> None:
    popen = _FakePopenFactory(output=b"backend license missing\n")
    client.application.config["OPTIMIZER_JOB_POPEN_FACTORY"] = popen
    created = client.post(
        "/api/optimizer/jobs",
        json={
            "feedstock_id": "lunar_mare_low_ti",
            "profile_id": "lunar-mare-low-ti-objectives-v1",
            "strategy": "random",
            "fidelity": "high",
            "budget": 1,
            "parallel": 1,
            "seed": 0,
        },
    ).get_json()["job"]
    popen.processes[0].returncode = 2

    detail = client.get(f"/api/optimizer/jobs/{created['job_id']}")
    html = client.get(f"/optimizer/jobs/{created['job_id']}").get_data(as_text=True)

    assert detail.status_code == 200
    job = detail.get_json()["job"]
    assert job["status"] == "FAILED"
    assert "backend license missing" in job["stderr_tail"]
    assert "FAILED" in html
    assert "backend license missing" in html


def test_optimizer_job_runner_fifo_queue_and_single_running(tmp_path) -> None:
    popen = _FakePopenFactory()
    moments = [
        datetime(2026, 6, 8, tzinfo=UTC) + timedelta(seconds=offset)
        for offset in range(20)
    ]
    runner = optimizer_job_runner.OptimizerJobRunner(
        tmp_path / "runs",
        popen_factory=popen,
        now_factory=lambda: moments.pop(0),
    )

    first = runner.submit(_job_request(seed=1))
    second = runner.submit(_job_request(seed=2))
    third = runner.submit(_job_request(seed=3))

    assert len(popen.calls) == 1
    jobs = {job["job_id"]: job for job in runner.list_jobs()}
    assert jobs[first["job_id"]]["status"] == "RUNNING"
    assert jobs[second["job_id"]]["status"] == "QUEUED"
    assert jobs[second["job_id"]]["queue_depth"] == 1
    assert jobs[third["job_id"]]["status"] == "QUEUED"
    assert jobs[third["job_id"]]["queue_depth"] == 2

    _write_minimal_result_table(Path(first["out_dir"]))
    popen.processes[0].returncode = 0
    jobs = {job["job_id"]: job for job in runner.list_jobs()}

    assert len(popen.calls) == 2
    assert jobs[first["job_id"]]["status"] == "SUCCEEDED"
    assert jobs[second["job_id"]]["status"] == "RUNNING"
    assert jobs[third["job_id"]]["status"] == "QUEUED"
    assert jobs[third["job_id"]]["queue_depth"] == 1


def test_optimizer_job_runner_preserves_no_feasible_status_on_live_completion(
    tmp_path,
) -> None:
    popen = _FakePopenFactory()
    runner = optimizer_job_runner.OptimizerJobRunner(
        tmp_path / "runs",
        popen_factory=popen,
    )
    job = runner.submit(_job_request(seed=1))
    job_dir = Path(job["out_dir"])
    _write_minimal_result_table(job_dir)
    _write_job_status_marker(
        job_dir,
        status="completed-no-feasible-winner",
        reason="completed-no-feasible-winner",
        study_status="completed-no-feasible-winner",
    )
    popen.processes[0].returncode = 0

    completed = runner.get_job(job["job_id"])

    assert completed is not None
    assert completed["status"] == "completed-no-feasible-winner"
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "completed-no-feasible-winner"


def test_optimizer_job_register_rebuilds_from_disk_on_fresh_app(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "job-from-disk"
    job_dir.mkdir(parents=True)
    (job_dir / ".job_meta.json").write_text(
        json.dumps(
            {
                "job_id": "job-from-disk",
                "feedstock": "lunar_mare_low_ti",
                "profile": "lunar-mare-low-ti-objectives-v1",
                "feedstock_id": "lunar_mare_low_ti",
                "profile_id": "lunar-mare-low-ti-objectives-v1",
                "strategy": "random",
                "fidelity": "internal-analytical",
                "budget": 1,
                "parallel": 1,
                "seed": 0,
                "pid": None,
                "status": "SUCCEEDED",
                "created_at": "2026-06-08T00:00:00+00:00",
                "completed_at": "2026-06-08T00:01:00+00:00",
                "eta": None,
                "stderr_tail": "",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    optimizer_job_runner.reset_runner_cache()
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["OPTIMIZER_RUNS_DIR"] = str(runs_dir)
    app.register_blueprint(web_routes.bp)

    response = app.test_client().get("/api/optimizer/jobs")

    assert response.status_code == 200
    job = response.get_json()["jobs"][0]
    assert job["job_id"] == "job-from-disk"
    assert job["status"] == "SUCCEEDED"
    assert job["version_badge"]["status"] == "unknown"


def test_optimizer_job_register_marks_orphan_with_success_marker_succeeded_on_rebuild(
    tmp_path,
) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "orphan-with-success-marker"
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, "orphan-with-success-marker")
    _write_minimal_result_table(job_dir)
    _write_job_status_marker(job_dir, status="SUCCEEDED")

    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)
    jobs = runner.list_jobs()

    assert jobs[0]["job_id"] == "orphan-with-success-marker"
    assert jobs[0]["status"] == "SUCCEEDED"
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "SUCCEEDED"
    assert meta["completed_at"] is not None


@pytest.mark.parametrize("status", ["SUCCESS", "COMPLETED", "COMPLETE", "ERROR", "FAILURE"])
def test_optimizer_job_marker_rejects_producer_impossible_status_aliases(
    tmp_path,
    status,
) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "alias-status"
    job_dir.mkdir(parents=True)
    (job_dir / "job_status.json").write_text(
        json.dumps({"status": status, "success": status not in {"ERROR", "FAILURE"}}),
        encoding="utf-8",
    )
    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)

    terminal = runner._terminal_status_from_marker("alias-status")

    assert terminal is not None
    assert terminal[0] == "FAILED"
    assert "invalid status" in terminal[1]


def test_optimizer_job_reload_and_web_render_no_feasible_status(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    job_id = "orphan-no-feasible"
    job_dir = runs_dir / "jobs" / job_id
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, job_id)
    _write_minimal_result_table(job_dir)
    _write_job_status_marker(
        job_dir,
        status="completed-no-feasible-winner",
        reason="completed-no-feasible-winner",
        study_status="completed-no-feasible-winner",
    )
    optimizer_job_runner.reset_runner_cache()
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["OPTIMIZER_RUNS_DIR"] = str(runs_dir)
    app.register_blueprint(web_routes.bp)
    client = app.test_client()

    api_job = client.get("/api/optimizer/jobs").get_json()["jobs"][0]
    list_html = client.get("/partials/optimizer-jobs").get_data(as_text=True)
    detail_html = client.get(f"/partials/optimizer-jobs/{job_id}").get_data(as_text=True)

    assert api_job["status"] == "completed-no-feasible-winner"
    assert "completed-no-feasible-winner" in list_html
    assert "optimizer-status-completed-no-feasible-winner" in list_html
    assert "completed-no-feasible-winner" in detail_html
    assert "optimizer-status-succeeded" not in list_html
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "completed-no-feasible-winner"


def test_optimizer_job_register_marks_orphan_success_marker_without_results_failed(
    tmp_path,
) -> None:
    # A success marker is necessary but not sufficient: if the persisted result
    # store is missing/unreadable, the orphaned-reload path must NOT advertise
    # SUCCEEDED (symmetric with the live-completion stored-results gate).
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "orphan-success-marker-no-results"
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, "orphan-success-marker-no-results")
    # Deliberately NO _write_minimal_result_table: marker says success, store absent.
    _write_job_status_marker(job_dir, status="SUCCEEDED")

    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)
    jobs = runner.list_jobs()

    assert jobs[0]["job_id"] == "orphan-success-marker-no-results"
    assert jobs[0]["status"] == "FAILED"
    assert "no stored results" in jobs[0]["stderr_tail"]
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "FAILED"


def test_optimizer_job_register_marks_orphan_with_failure_marker_failed_despite_results(
    tmp_path,
) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "orphan-failed-with-results"
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, "orphan-failed-with-results")
    _write_minimal_result_table(job_dir)
    _write_job_status_marker(
        job_dir,
        status="FAILED",
        reason="StudyNoFeasibleError",
        message="no feasible candidates; winner.recipe.yaml not written",
    )

    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)
    jobs = runner.list_jobs()

    assert jobs[0]["job_id"] == "orphan-failed-with-results"
    assert jobs[0]["status"] == "FAILED"
    assert "StudyNoFeasibleError" in jobs[0]["stderr_tail"]
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "FAILED"


def test_optimizer_job_register_marks_orphan_without_terminal_marker_failed_even_with_results(
    tmp_path,
) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "orphan-no-marker-with-results"
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, "orphan-no-marker-with-results")
    _write_minimal_result_table(job_dir)

    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)
    jobs = runner.list_jobs()

    assert jobs[0]["job_id"] == "orphan-no-marker-with-results"
    assert jobs[0]["status"] == "FAILED"
    assert "terminal status marker" in jobs[0]["stderr_tail"]
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "FAILED"


def test_optimizer_job_register_marks_dead_running_job_failed_on_rebuild(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    job_dir = runs_dir / "jobs" / "dead-running-job"
    job_dir.mkdir(parents=True)
    _write_running_job_meta(job_dir, "dead-running-job")

    runner = optimizer_job_runner.OptimizerJobRunner(runs_dir)
    jobs = runner.list_jobs()

    assert jobs[0]["job_id"] == "dead-running-job"
    assert jobs[0]["status"] == "FAILED"
    assert "terminal status marker" in jobs[0]["stderr_tail"]
    meta = json.loads((job_dir / ".job_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "FAILED"


def test_winners_table_pins_one_objective_metric_across_selector_pairs(
    client,
) -> None:
    """Every ranked row must be scored on the SAME metric.

    Each selector pair used to be queried with the caller's objective_metric
    (usually None), so each pair independently resolved its own PRIMARY
    objective. A profile whose objective vector is ordered differently resolves
    a different metric -- and the table then ranked kilograms of oxygen against
    kilowatt-hours of energy in a single column, which is not a comparison.

    The fixture makes the two pairs disagree on purpose: the strong pair lists
    energy FIRST, so on its own it would rank on energy_kWh (minimize, 1.0)
    while the weak pair ranks on oxygen_kg (maximize, 6.0). Ranked on the
    pinned oxygen axis the strong pair leads at 20.0; ranked on each pair's own
    axis the weak pair's 6.0 outranks the strong pair's 1.0 and the order
    inverts.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-metric-pin"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    weak = _base_spec(recipe_id="recipe-weak", feedstock_id="ceres_regolith")
    strong = _base_spec(recipe_id="recipe-strong", feedstock_id="mars_basalt")
    store.store(
        weak,
        _scored(weak, candidate_id="candidate-weak", oxygen=6.0, energy=1.0),
        created_at="2026-06-01T00:00:00Z",
    )
    store.store(
        strong,
        _scored(
            strong,
            candidate_id="candidate-strong",
            objectives=ObjectiveVector(
                (
                    # energy first: this pair's OWN primary objective
                    ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=0),
                    ObjectiveValue("oxygen_kg", "maximize", 20.0, "kg", ordinal=1),
                )
            ),
        ),
        created_at="2026-06-01T00:00:00Z",
    )

    response = client.get("/partials/optimizer-table")
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    assert "candidate-strong" in body
    assert "candidate-weak" in body
    assert body.index("candidate-strong") < body.index("candidate-weak"), (
        "pairs were ranked on their own objective metrics, not one pinned axis"
    )


def test_winners_table_declares_rows_it_excluded(client) -> None:
    """A board that dropped rows must say so; the JSON reader already did.

    The per-pair exclusion counters were unpacked and thrown away, so the page
    rendered a clean Rank 1..N board while the JSON reader for the same store
    reported 1094 excluded infeasible rows. The operator had no way to know the
    board was a filtered view.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-excl-declared"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    spec = _base_spec(recipe_id="recipe-ok", feedstock_id="ceres_regolith")
    store.store(spec, _scored(spec, candidate_id="candidate-ok", oxygen=9.0),
                created_at="2026-06-01T00:00:00Z")
    dud = _base_spec(recipe_id="recipe-dud", feedstock_id="ceres_regolith")
    store.store(
        dud,
        _scored(dud, candidate_id="candidate-dud", oxygen=1.0, feasible=False),
        created_at="2026-06-01T00:00:00Z",
    )

    body = client.get("/partials/optimizer-table").get_data(as_text=True)
    assert "candidate-ok" in body
    assert "excluded from this board" in body, (
        "board dropped rows without declaring them"
    )
    assert "infeasible" in body


def test_empty_board_caused_by_exclusions_does_not_claim_nothing_matched(
    client,
) -> None:
    """"Nothing matched your filters" is a different claim from "everything was thrown out".

    The second is the operator's problem to act on; the first tells them to go
    away. The empty branch made only the reassuring claim.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-excl-empty"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    dud = _base_spec(recipe_id="recipe-dud", feedstock_id="ceres_regolith")
    store.store(
        dud,
        _scored(dud, candidate_id="candidate-dud", oxygen=1.0, feasible=False),
        created_at="2026-06-01T00:00:00Z",
    )

    body = client.get("/partials/optimizer-table").get_data(as_text=True)
    assert "No rows could be ranked" in body
    assert "No stored optimizer winners match the current filters." not in body


def test_rows_lacking_the_ranked_metric_are_counted_not_silently_dropped(
    client,
) -> None:
    """Pinning one metric drops pairs that lack it -- and that drop must be counted.

    Pinning the ranked metric across selector pairs is correct, but it makes
    this path reachable: a pair whose profile carries a different objective now
    falls out. It fell out through a bare `continue` with no counter, so the
    board could shrink with nothing to show for it.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-excl-metric"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    # alphabetically first: pins oxygen_kg as the board axis
    pinner = _base_spec(recipe_id="recipe-pin", feedstock_id="ceres_regolith")
    store.store(pinner, _scored(pinner, candidate_id="candidate-pin", oxygen=9.0),
                created_at="2026-06-01T00:00:00Z")
    # carries NO oxygen_kg at all, so it cannot be ranked on that axis
    offaxis = _base_spec(recipe_id="recipe-offaxis", feedstock_id="mars_basalt")
    store.store(
        offaxis,
        _scored(
            offaxis,
            candidate_id="candidate-offaxis",
            objectives=ObjectiveVector(
                (ObjectiveValue("energy_kWh", "minimize", 3.0, "kWh", ordinal=0),)
            ),
        ),
        created_at="2026-06-01T00:00:00Z",
    )

    body = client.get("/partials/optimizer-table").get_data(as_text=True)
    assert "candidate-pin" in body
    assert "candidate-offaxis" not in body
    assert "no value for the ranked metric" in body, (
        "a pair dropped for lacking the ranked metric was not counted"
    )


def test_reported_completeness_is_shown_not_called_missing(client) -> None:
    """A status the surface does not recognise is not a missing metric.

    Both the table and the detail page gated the number on
    status == "available" and fell through to "metric missing" for anything
    else. A stored metric with status "reported" therefore rendered as absent
    -- while the same row went on printing its metal and oxygen masses.

    The hidden number in the observed case was 0.21 % SiO extraction
    completeness, which is the Mandate's incomplete-extraction failure mode.
    The surface erased exactly the evidence that the run had failed and kept
    the part that looked like success, so this fixture uses that shape
    verbatim: status "reported", completeness_fraction 0.002125, target SiO.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-completeness-reported"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    spec = _base_spec(recipe_id="recipe-reported")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-reported",
            oxygen=9.02,
            product_summary={
                "product_yield_table": _product_yield_table(),
                # ★ THE REAL PRODUCER SHAPE, not a flattened stand-in.
                # extraction_completeness_report puts target_species,
                # denominator_account and product_bin INSIDE targets[<species>]
                # and names the aggregate's owner in worst_target_species. The
                # earlier version of this fixture claimed to use the observed
                # payload "verbatim" while actually feeding the flat keys the
                # consumer already read -- so it could not fail if the readout
                # never learned the nested shape, which it had not. An
                # independent audit caught that by comparing against the
                # PRODUCER, which the test never did.
                "extraction_completeness": {
                    "status": "reported",
                    "worst_target_species": "SiO",
                    "completeness_fraction": 0.002125,
                    "targets": {
                        "SiO": {
                            "status": "reported",
                            "target_species": "SiO",
                            "denominator_account": "cleaned_silicate_feed",
                            "product_bin": "silica_glass",
                            "completeness_fraction": 0.002125,
                        },
                    },
                },
            },
        ),
        created_at="2026-06-01T00:00:00Z",
    )

    table = client.get("/partials/optimizer-table").get_data(as_text=True)
    assert "candidate-reported" in table
    assert "0.2125 %" in table, "a reported completeness value was not rendered"
    assert "metric missing" not in table, (
        "a metric that is present was reported as missing"
    )
    # the non-certified status is disclosed rather than dropped
    assert "reported" in table
    # the target the number is ABOUT must survive, not just the number
    assert "SiO" in table
    assert "not declared" not in table


def test_published_backend_never_reports_a_null_certification_allowance() -> None:
    """The API may answer yes or no on certification. It may not answer null.

    canonicalize_fidelity_emission leaves certification_allowed as None
    whenever nothing established one, and the backend object published that
    null straight out of the API while the tier label beside it resolved the
    same question to boolean false. A consumer reading a missing allowance as
    "not forbidden" takes permission from silence -- the fail-open the result
    store was already corrected for.

    ★ THIS EXERCISES THE READ PATH DIRECTLY, ON PURPOSE. The shape below is no
    longer writable: the store now refuses a non-authoritative feasible result
    outright (non_authoritative_backend), so a fixture that goes through
    ResultStore.store cannot reach this branch and a test built that way passes
    whether or not the bug is fixed. The rows that DO carry this shape are
    already on disk, written by a looser earlier path, and reading them back is
    exactly the surface under test.

    Deliberately NOT asserted: the stored run reference may still carry None
    for "nobody ever ruled", which test_optimizer_results_store pins. The rule
    is about the answer handed to a caller, not about storage.
    """
    run_reference = {
        "backend_name": "cached-real",
        "backend_status": "ok",
        "backend_real_active": True,
        "backend_authoritative": False,
    }

    payload = web_routes._optimizer_backend_payload({}, {}, run_reference)

    allowed = payload["certification_allowed"]
    assert allowed is not None, (
        "published backend certification allowance was null; "
        "a consumer reading absence as permission fails open"
    )
    assert allowed is False
    # and it must not disagree with the tier label rendered beside it
    assert allowed is payload["tier_label"]["certification_allowed"]


def test_product_strip_shows_the_unclassified_mass_beside_the_named_bins(
    client,
) -> None:
    """"Product inconclusive" must come with the number that made it inconclusive.

    The strip tested the unclassified mapping for truthiness, set the status
    from it, and then dropped the value -- so the card said "unclassified
    product mass present" while the only figures it printed were the named
    bins. The unclassified total lived on the detail page's diagnostics table.

    The fixture uses the observed proportions on purpose: 92.27 kg of ingots on
    the face of the card, and 139.82 kg that could not be classified at all. A
    product story that omits the LARGEST number in its own ledger is not
    inconclusive, it is misleading.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-unclassified-strip"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    spec = _base_spec(recipe_id="recipe-unclassified-strip")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-unclassified",
            product_summary={
                "product_classes": {
                    "unclassified": {
                        "kg_by_species": {
                            "unspent_K_reagent": 56.0,
                            "unspent_Na_reagent": 83.6,
                            "unspent_Mg_reagent": 0.22,
                        },
                        "total_kg": 139.82,
                    },
                },
                "product_yield_table": {
                    "status": "closed",
                    "outputs": [
                        {
                            "kind": "output",
                            "id": "ingots_metals",
                            "label": "Ingots/metals",
                            "kg": 92.27,
                            "yield_pct": 7.715,
                        },
                    ],
                    "total_input_kg": 1000.0,
                    "products_out_kg": 92.27,
                },
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    table = client.get("/partials/optimizer-table").get_data(as_text=True)

    assert "Product inconclusive" in table
    assert "92.27 kg" in table
    assert "Unclassified" in table
    assert "139.8 kg" in table, (
        "the mass that made the ledger inconclusive was not shown beside the bins"
    )


def test_wide_winners_table_is_wrapped_in_a_scroll_container(client) -> None:
    """The 15-column table must carry its own horizontal scroll box.

    Measured at 1623px against both a 1440px and a 1280px viewport, the table
    pushed the whole DOCUMENT sideways -- so the filter controls and every
    other card moved with it, not only the table.

    ★ HONEST LIMIT OF THIS TEST: it proves the containment element is EMITTED
    and that the stylesheet defines it. It does NOT prove the overflow is
    actually contained, because nothing here lays out a viewport or measures a
    box. Treat a green here as necessary and not sufficient; the measurement
    belongs in a browser pass. It is still worth pinning, because the failure
    it guards against is someone removing the wrapper during unrelated markup
    edits, which is silent and easy.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-scroll-wrap"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")
    spec = _base_spec(recipe_id="recipe-scroll-wrap")
    store.store(spec, _scored(spec, candidate_id="candidate-scroll-wrap"),
                created_at="2026-06-01T00:00:00Z")

    table = client.get("/partials/optimizer-table").get_data(as_text=True)
    assert "candidate-scroll-wrap" in table
    wrap = table.index('class="table-scroll"')
    assert wrap < table.index('class="composition-table"'), (
        "the wide table is not inside its scroll container"
    )

    # NOT client.application.root_path: the test module creates the app, so
    # Flask roots it at tests/. Anchor on the web package itself.
    css = (
        Path(web_routes.__file__).parent / "static" / "css" / "style.css"
    ).read_text(encoding="utf-8")
    assert ".table-scroll" in css and "overflow-x: auto" in css


@pytest.mark.parametrize(
    "unreadable_token", ["not_converged", "refused", "not_attempted"]
)
def test_runs_listing_survives_one_unreadable_latest_result(
    client, unreadable_token: str
) -> None:
    """One bad row in ONE run must not take the whole run library down.

    /api/optimizer/runs builds each summary's latest_result through
    _result_metadata. The surrounding try in _read_cache_summary catches
    sqlite3.Error ONLY, so a stored backend_status the fidelity vocabulary
    cannot read raised straight through the endpoint and every HEALTHY run went
    with it.

    ★ THIS GAP SURVIVED MY OWN CONTAINMENT AUDIT for 3582fb38. That audit asked
    whether each caller of _result_metadata sat inside a `try` -- and this one
    does. It catches the wrong exception. Presence of a guard is not coverage by
    that guard, and checking for the former while claiming the latter is a
    structural test wearing a behavioural claim. An independent reviewer found
    it by executing the endpoint rather than reading the callers.

    The fixture therefore asserts the thing that actually matters and that a
    single-run fixture cannot show: a HEALTHY run stored alongside the bad one
    is still listed.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])

    healthy_dir = runs_dir / f"run-healthy-{unreadable_token}"
    healthy_dir.mkdir(parents=True)
    healthy_store = ResultStore(healthy_dir / "cache.sqlite")
    healthy_spec = _base_spec(recipe_id=f"recipe-healthy-{unreadable_token}")
    healthy_store.store(
        healthy_spec,
        _scored(healthy_spec, candidate_id="candidate-healthy"),
        created_at="2026-06-01T00:00:00Z",
    )

    unreadable_dir = runs_dir / f"run-unreadable-latest-{unreadable_token}"
    unreadable_dir.mkdir(parents=True)
    unreadable_store = ResultStore(unreadable_dir / "cache.sqlite")
    unreadable_spec = _base_spec(
        recipe_id=f"recipe-unreadable-latest-{unreadable_token}"
    )
    unreadable_store.store(
        unreadable_spec,
        _scored(
            unreadable_spec,
            candidate_id="candidate-unreadable-latest",
            feasible=False,
            trace={"backend_status": unreadable_token},
            backend_status=unreadable_token,
            backend_authoritative=False,
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/api/optimizer/runs")

    assert response.status_code == 200, (
        "one unreadable latest result took the whole runs listing down"
    )
    payload = response.get_json()
    candidates = {
        (run.get("latest_result") or {}).get("candidate_id")
        for run in payload.get("runs", [])
    }
    assert "candidate-healthy" in candidates, (
        "the healthy run was lost along with the unreadable one"
    )
    assert "candidate-unreadable-latest" in candidates


@pytest.mark.parametrize(
    "unreadable_token", ["not_converged", "refused", "not_attempted"]
)
def test_detail_page_renders_a_row_whose_backend_token_is_unreadable(
    client,
    unreadable_token: str,
) -> None:
    """END-TO-END: the page must come back 200, not 500.

    The companion test asserts the containment SHAPE; this one asserts the
    consequence, because a shape test passes as soon as the helper exists and
    would go on passing if the detail model never called it. The failure being
    guarded against is an operator opening a stored result and getting a 500.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / f"run-unreadable-{unreadable_token}"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    spec = _base_spec(recipe_id=f"recipe-unreadable-{unreadable_token}")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-unreadable",
            feasible=False,
            trace={"backend_status": unreadable_token},
            backend_status=unreadable_token,
            backend_authoritative=False,
        ),
        created_at="2026-06-01T00:00:00Z",
    )
    key = cache_key(spec)

    response = client.get(
        f"/optimizer/runs/run-unreadable-{unreadable_token}/results/{key}"
    )

    assert response.status_code == 200, (
        "detail page failed on a stored row the fidelity vocabulary cannot read"
    )
    body = response.get_data(as_text=True)
    assert "candidate-unreadable" in body
    # ★ 200 IS NOT ENOUGH. Review noted this would also pass if the page
    # rendered a CERTIFIED badge -- a page that survives by flattering is not
    # the fix. Assert the marking the containment exists to produce.
    assert "unreadable" in body
    assert "UNVERIFIED" in body
    assert "CERTIFIED" not in body


def _unreadable_backend_row() -> dict[str, object]:
    """Minimal results-table row whose stored provenance the vocabulary refuses.

    Uses a CASE VARIANT rather than a vocabulary member. Every one of the eight
    intent-result tokens is now readable (d-003 closed that crossover), so the
    remaining unreadable class is stored or foreign data carrying a token the
    vocabulary does not recognise. A live IntentResult cannot carry 'Refused' --
    its constructor validates -- but stored carriers are NOT re-validated on
    read, which is the same legacy-data channel this containment exists for.
    """
    import json as _json
    return {
        "cache_key": "key-unreadable",
        "candidate_id": "candidate-unreadable",
        "feedstock_id": "lunar_mare_low_ti",
        "recipe_id": "recipe-unreadable",
        "profile_id": "oxygen-yield-v1",
        "fidelity": "fast",
        "created_at": "2026-06-01T00:00:00Z",
        "corpus_version": None,
        "notes": "[]",
        "objectives": "[]",
        "feasible": 0,
        "feasibility_margins": "{}",
        "eval_spec": "{}",
        "result_blob": "{}",
        "run_reference": _json.dumps({
            "backend_name": "alphamelts",
            "backend_status": "Refused",
            "evidence_class": "melts",
            "backend_authoritative": True,
        }),
    }


def test_result_metadata_contains_an_unreadable_backend_only_when_asked() -> None:
    """The detail page renders a bad row; the board keeps DROPPING AND COUNTING it.

    canonicalize_fidelity_emission refuses any backend_status it cannot
    resolve. This test originally used `not_converged`, which was unreadable
    because INTENT_RESULT_STATUSES was not a subset of RuntimeStatus; d-003
    closed that crossover, so all eight intent tokens now resolve and a
    genuinely unrecognised token is needed instead. The exposure is unchanged:
    stored carriers are not re-validated on read, so foreign or legacy data can
    still carry something the vocabulary refuses. _leaderboard_entries catches
    that and reports excluded_unreadable; _result_detail_model had no
    equivalent and returned a 500, because the page IS the row and cannot drop
    itself.

    ★ The containment is OPT-IN, and this test is what pins that. Containing
    unconditionally would stop _leaderboard_entries ever raising, so its
    excluded_unreadable counter would silently stop firing for this cause -- a
    live counter going quietly dead, which is the same defect class it exists to
    report. So both halves are asserted here: default still RAISES, opt-in
    contains.
    """
    row = {
        "backend_name": "alphamelts",
        "backend_status": "Refused",
        "evidence_class": "melts",
        "backend_authoritative": True,
    }

    with pytest.raises(FidelityVocabularyTranslationError):
        web_routes._optimizer_backend_payload({}, {}, row)

    # ★ DRIVE _result_metadata ITSELF THROUGH BOTH FLAG STATES. An independent
    # review caught that this test previously called only the inner helpers, so
    # it was flag-INDEPENDENT: had contain_unreadable_backend defaulted to True,
    # the leaderboard would have stopped raising and excluded_unreadable would
    # have died for this cause -- and this test, whose docstring claims to
    # prevent exactly that, would have stayed green.
    stored = _unreadable_backend_row()
    with pytest.raises(FidelityVocabularyTranslationError):
        web_routes._result_metadata(stored, run_id="run-x")
    opted_in = web_routes._result_metadata(
        stored, run_id="run-x", contain_unreadable_backend=True
    )
    assert opted_in["backend"]["certification_allowed"] is False
    assert opted_in["backend"]["backend_active"] == "unreadable"

    contained = web_routes._unreadable_backend_payload("unreadable: token")
    # every field says the same thing, and none of them flatters
    assert contained["backend_authoritative"] is False
    assert contained["backend_real_active"] is False
    assert contained["certification_allowed"] is False
    assert contained["tier_label"]["ux_label"] == "UNVERIFIED"
    # named, not blank: a blank renders as absence, and absence is what gets misread
    assert contained["backend_active"] == "unreadable"


def test_html_and_json_mixed_sense_ranking_is_order_independent(client) -> None:
    """Both surfaces flag the same pair before HTML selects a representative."""
    base_runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    candidate_ids = ("candidate-sense-max", "candidate-sense-min")
    values = {
        "maximum": (10.0, "maximize", candidate_ids[0]),
        "minimum": (1.0, "minimize", candidate_ids[1]),
    }
    outcomes: list[dict[str, object]] = []

    for order_index, order in enumerate(
        (("minimum", "maximum"), ("maximum", "minimum"))
    ):
        runs_dir = base_runs_dir.parent / f"runs-mixed-sense-{order_index}"
        client.application.config["OPTIMIZER_RUNS_DIR"] = str(runs_dir)
        for position, label in enumerate(order):
            value, sense, candidate_id = values[label]
            run_dir = runs_dir / f"run-{position}"
            run_dir.mkdir(parents=True)
            store = ResultStore(run_dir / "cache.sqlite")
            spec = _base_spec(recipe_id=f"recipe-{label}")
            store.store(
                spec,
                _scored(
                    spec,
                    candidate_id=candidate_id,
                    objectives=ObjectiveVector(
                        (
                            ObjectiveValue(
                                "oxygen_kg",
                                sense,
                                value,
                                "kg",
                                ordinal=0,
                            ),
                        )
                    ),
                ),
                created_at="2026-06-01T00:00:00Z",
            )

        html_response = client.get(
            "/partials/optimizer-table?objective_metric=oxygen_kg"
        )
        assert html_response.status_code == 200
        html_body = html_response.get_data(as_text=True)
        json_payload = client.get(
            "/api/optimizer/leaderboard?objective_metric=oxygen_kg"
        ).get_json()
        outcomes.append(
            {
                "html_candidates": tuple(
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id in html_body
                ),
                "html_ambiguous": (
                    "rows mix minimize and maximize objectives" in html_body
                ),
                "json_candidates": tuple(
                    (
                        entry["candidate_id"],
                        bool(entry.get("rank_ambiguous")),
                    )
                    for entry in json_payload["entries"]
                ),
            }
        )

    expected = {
        "html_candidates": ("candidate-sense-max",),
        "html_ambiguous": True,
        "json_candidates": (
            ("candidate-sense-max", True),
            ("candidate-sense-min", True),
        ),
    }
    assert outcomes == [expected, expected], (
        "mixed-sense verdict changed with row order or one surface presented "
        f"a confident rank: {outcomes}"
    )


def test_json_leaderboard_marks_a_mixed_sense_set_ambiguous(client) -> None:
    """The JSON surface marks every member of a mixed-sense set ambiguous.

    Earlier coverage falsely claimed the HTML winners table already refused
    the set. It did not: pair selection discarded one sense before the HTML
    ambiguity check. The order-sensitive sibling test above covers both paths.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-mixed-sense-json"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    maximize = _base_spec(recipe_id="recipe-sense-max")
    store.store(
        maximize,
        _scored(maximize, candidate_id="candidate-sense-max",
                objectives=ObjectiveVector(
                    (ObjectiveValue("oxygen_kg", "maximize", 10.0, "kg", ordinal=0),))),
        created_at="2026-06-01T00:00:00Z",
    )
    minimize = _base_spec(recipe_id="recipe-sense-min")
    store.store(
        minimize,
        _scored(minimize, candidate_id="candidate-sense-min",
                objectives=ObjectiveVector(
                    (ObjectiveValue("oxygen_kg", "minimize", 1.0, "kg", ordinal=0),))),
        created_at="2026-06-01T00:00:00Z",
    )

    payload = client.get(
        "/api/optimizer/leaderboard?objective_metric=oxygen_kg"
    ).get_json()
    entries = payload["entries"]
    assert len(entries) == 2

    for entry in entries:
        assert entry.get("rank_ambiguous"), (
            f"{entry.get('candidate_id')} was ranked without an ambiguity mark "
            "across opposing objective senses"
        )


def test_winners_table_ranks_by_score_not_by_selector_pair_order(
    client,
) -> None:
    """Rank 1 must be the best candidate, not the first pair alphabetically.

    The winners table walked selector pairs, took the best row per pair, and
    then assigned rank by ENUMERATION of that walk -- so Rank 1 was simply the
    alphabetically-first feedstock. Worse, it stopped the walk once `limit` rows
    had accumulated, so a later pair holding the actual best could never be
    collected at all. Observed on a real store: HTML Rank 1 = 6.749 kg beside
    HTML Rank 8 = 19.955 kg, with 119 of 169 pairs missing entirely.

    The fixture inverts alphabetical order against score on purpose: the pair
    that sorts FIRST by name carries the LOWER score, so a table that still
    ranks by pair order puts it at Rank 1 and fails.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-rank-order"
    run_dir.mkdir(parents=True)
    store = ResultStore(run_dir / "cache.sqlite")

    # sorts FIRST by feedstock name, LOWER score
    weak = _base_spec(recipe_id="recipe-weak", feedstock_id="ceres_regolith")
    # sorts LATER by feedstock name, HIGHER score
    strong = _base_spec(recipe_id="recipe-strong", feedstock_id="mars_basalt")
    store.store(weak, _scored(weak, candidate_id="candidate-weak", oxygen=6.7),
                created_at="2026-06-01T00:00:00Z")
    store.store(strong, _scored(strong, candidate_id="candidate-strong", oxygen=19.9),
                created_at="2026-06-01T00:00:00Z")

    response = client.get("/partials/optimizer-table")
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    # Both rows present, and the STRONGER one is rendered first.
    assert "candidate-strong" in body
    assert "candidate-weak" in body
    assert body.index("candidate-strong") < body.index("candidate-weak"), (
        "winners table still ranks by selector-pair order, not by score"
    )


def test_optimizer_winner_entries_opens_each_run_store_once(
    client,
    monkeypatch,
) -> None:
    """The winners table must not re-scan every run store for every pair.

    GET /optimizer used to call _leaderboard_entries(run_dirs) once per
    selector pair. Each of those calls opened every run store, so the page
    did O(pairs × run_dirs) sqlite opens. At 169 pairs and 326 runs that is
    ~55k opens and a multi-minute render. Fixture-size tests hid it because
    2 pairs × a few dirs collapses to a handful of opens.

    The first repair (one open per run) still left an O(pairs × run_dirs)
    Python loop: digest-scope on every run for every pair, including empty
    (run, pair) cells. Opens stayed linear while the page stayed unusable.
    This fixture is large enough that BOTH nested loops are distinguishable:
    8 run dirs × 8 unique pairs is 72 inner scans on the old shape.

    Assert on COUNTS, never on wall-clock time. Each run holds a DISTINCT
    pair so empty (run, pair) cells exist for the old nested walk to visit
    and for a linear grouped walk to skip.
    """
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    n_runs = 8
    for index in range(n_runs):
        run_dir = runs_dir / f"run-open-count-{index:02d}"
        run_dir.mkdir(parents=True)
        store = ResultStore(run_dir / "cache.sqlite")
        spec = _base_spec(
            recipe_id=f"recipe-{index:02d}",
            feedstock_id=f"feedstock-{index:02d}",
            profile_id=f"profile-{index:02d}",
        )
        store.store(
            spec,
            _scored(
                spec,
                candidate_id=f"candidate-{index:02d}",
                oxygen=10.0 + index,
            ),
            created_at="2026-06-01T00:00:00Z",
        )

    opens: list[Path] = []
    query_calls: list[int] = []
    filter_calls: list[int] = []
    yaml_loads: list[int] = []
    real_connect = web_routes._connect_result_store
    real_query = web_routes._query_result_rows
    real_interoperable = web_routes.interoperable_corpus_versions

    def counting_connect(cache_path: Path) -> sqlite3.Connection:
        opens.append(Path(cache_path))
        return real_connect(cache_path)

    def counting_query(*args: object, **kwargs: object):
        query_calls.append(1)
        return real_query(*args, **kwargs)

    def counting_interoperable() -> tuple[str, ...]:
        yaml_loads.append(1)
        return real_interoperable()

    monkeypatch.setattr(web_routes, "_connect_result_store", counting_connect)
    monkeypatch.setattr(web_routes, "_query_result_rows", counting_query)
    monkeypatch.setattr(
        web_routes, "interoperable_corpus_versions", counting_interoperable
    )
    if hasattr(web_routes, "_filter_rows_to_digest_scope"):
        real_filter = web_routes._filter_rows_to_digest_scope

        def counting_filter(*args: object, **kwargs: object):
            filter_calls.append(1)
            return real_filter(*args, **kwargs)

        monkeypatch.setattr(
            web_routes, "_filter_rows_to_digest_scope", counting_filter
        )

    with client.application.test_request_context("/optimizer"):
        run_dirs = web_routes._optimizer_run_dirs(web_routes._optimizer_runs_root())
        entries, _metric, _excluded = web_routes._optimizer_winner_entries(
            run_dirs,
            feedstock_id=None,
            profile_id=None,
            fidelity=None,
            objective_metric=None,
            limit=50,
        )

    n_pairs = n_runs
    quadratic = n_runs * n_pairs
    inner_python = len(query_calls) + len(filter_calls)
    assert len(run_dirs) == n_runs
    assert len(entries) == n_pairs, (
        "linear-scan repair returned no ranked rows; a vacuous empty board "
        "must not pass this count"
    )
    assert n_runs <= len(opens) <= n_runs + n_pairs, (
        f"winner-table store opens should be O(run_dirs)+O(pairs) "
        f"[{n_runs}..{n_runs + n_pairs}], got {len(opens)}; "
        f"nested per-pair scan is {n_runs * (1 + n_pairs)}"
    )
    assert len(opens) < n_runs * (1 + n_pairs)
    assert inner_python <= n_runs + n_pairs, (
        f"per-run/per-pair Python work should be O(run_dirs + pairs)="
        f"{n_runs + n_pairs}, got {inner_python} "
        f"(query={len(query_calls)} filter={len(filter_calls)}); "
        f"nested empty digest-scope is {quadratic}"
    )
    assert inner_python < quadratic
    assert len(yaml_loads) <= 2, (
        f"corpus-version YAML should load O(1) per winners scan, got "
        f"{len(yaml_loads)}; per-row _corpus_version_badge re-parse is "
        f"O(rows)"
    )

    yaml_loads.clear()
    with client.application.test_request_context("/api/optimizer/leaderboard"):
        board, _metric, _scope, _excluded = web_routes._leaderboard_entries(
            run_dirs,
            feedstock_id=None,
            profile_id=None,
            fidelity=None,
            objective_metric=None,
            limit=50,
        )
    assert board, "JSON leaderboard scan returned no rows"
    assert len(yaml_loads) <= 2, (
        f"corpus-version YAML should load O(1) per leaderboard scan, got "
        f"{len(yaml_loads)}; per-row re-parse is O(rows)"
    )


def test_optimizer_page_and_table_render_feedstock_profile_winners(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-page"
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-page")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-page",
            oxygen=14.0,
            product_summary={
                "product_yield_table": _product_yield_table(),
                "wall_deposit_kg_by_segment_species": {
                    "C4-cold-wall": {"SiO2": 0.25, "Al2O3": 0.05},
                },
                "campaigns_to_resinter": 3,
                "extraction_completeness": {
                    "status": "available",
                    "target_species": "Fe",
                    "denominator_account": "cleaned_silicate_feed",
                    "allowed_residual": "0.1 kg",
                    "product_bin": "ingots_metals",
                    "fraction": 0.95,
                },
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/optimizer")
    partial = client.get("/partials/optimizer-table")

    assert response.status_code == 200
    assert partial.status_code == 200
    html = response.get_data(as_text=True)
    table = partial.get_data(as_text=True)
    assert 'hx-get="/partials/optimizer-table"' in html
    assert f"GUI version {current_code_version()}" in html
    assert f"Current corpus {current_corpus_version()}" in html
    assert "accepted result corpus versions" in html
    assert "Launch Optimizer Job" in html
    assert "minutes to hours" in html
    assert 'hx-post="/optimizer/jobs"' in html
    assert 'hx-get="/partials/optimizer-jobs"' in html
    assert "candidate-page" in table
    assert "lunar_mare_low_ti" in table
    assert "oxygen-yield-v1" in table
    assert "oxygen_kg" in table
    assert "14.0" in table
    assert "95.00 %" in table
    assert "campaigns to resinter" in table
    assert "Ingots/metals" in table
    assert "Glass" in table
    assert "O2" in table
    assert "Captured volatiles" in table
    assert "Refractory ceramic/rump" in table
    assert "backend-badge" in table
    # Certifiable backend: see the note in
    # test_optimizer_reader_returns_fixture_db_metadata for why a stored row
    # cannot carry the analytical badge.
    assert "alphamelts / ok" in table
    assert "current" in table
    assert current_corpus_version() in table


def test_optimizer_page_marks_missing_readouts_inconclusive(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-inconclusive-page"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    product_yield_table = {
        "status": "closed",
        "inputs": [
            {"kind": "input", "id": "feedstock", "label": "Feedstock", "kg": 1000.0},
        ],
        "outputs": [
            {"kind": "output", "id": "oxygen", "label": "O2", "kg": 20.0},
        ],
        "mass_closure": {
            "kind": "mass_closure",
            "label": "Mass closure",
            "mass_in_kg": 1000.0,
            "accountable_mass_out_kg": 1000.0,
            "products_out_kg": 20.0,
            "balance_error_pct": 0.0,
            "tolerance_pct": 5e-12,
            "status": "closed",
        },
    }
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-inconclusive",
            product_summary={
                "product_yield_table": product_yield_table,
                "product_classes": {
                    "unclassified": {
                        "kg_by_species": {"MysteryOxide": 7.0},
                        "total_kg": 7.0,
                    },
                },
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/optimizer")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "candidate-inconclusive" in html
    assert "Product inconclusive" in html
    assert "Completeness inconclusive" in html
    assert "Coating inconclusive" in html
    assert "extraction completeness metric missing" in html
    assert "coating artifact missing" in html


def test_optimizer_page_marks_unclassified_product_status_inconclusive(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-unclassified-status-page"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    product_yield_table = _product_yield_table(status="unclassified")
    product_yield_table["reason"] = "stored product classes unresolved"
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-unclassified-status",
            product_summary={
                "product_yield_table": product_yield_table,
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/optimizer")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "candidate-unclassified-status" in html
    assert "Product inconclusive" in html
    assert "product_yield_table status unclassified" in html
    assert "stored product classes unresolved" in html


def test_optimizer_result_detail_yaml_and_recipe_viewer_contract(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-detail"
    run_dir.mkdir(parents=True)
    spec = _base_spec(
        recipe_id="recipe-detail",
        hours=36,
        additives_kg={"Na": 2.0},
        c5_enabled=True,
        mre_max_voltage_V=1.35,
        mre_target_species="FeO",
        target_spec_id="pc-glass-clear",
        target_spec_digest="target-digest",
        target_provenance={
            "targets": [
                {
                    "id": "pc-glass-clear",
                    "provenance": {
                        "thermal_window": "C2B window 1260-1480 C",
                    },
                }
            ]
        },
        runtime_campaign_overrides={
            "C4": {
                "temperature_ramp_C_per_h": 25,
                "hold_temperature_C": 1300,
                "hold_time_h": 3,
                "p_total_mbar": 0.01,
                "pO2_mbar": 0.001,
                "pN2_mbar": 0.009,
                "wall_temp_offset_C": -40,
                "wall_temp_zone": "cold-wall",
                "alkali_dosing": {"Na_kg": 2.0},
            },
        },
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-detail",
            product_summary={
                "product_yield_table": _product_yield_table(),
                "extraction_completeness": {
                    "status": "available",
                    "target_species": "Fe",
                    "denominator_account": "cleaned_silicate_feed",
                    "product_bin": "ingots_metals",
                    "fraction": 0.9,
                },
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)

    detail = client.get(f"/optimizer/runs/run-detail/results/{key}")
    download = client.get(f"/optimizer/runs/run-detail/results/{key}/recipe.yaml")

    assert detail.status_code == 200
    html = detail.get_data(as_text=True)
    assert "candidate-detail" in html
    assert "Recipe Patch" in html
    assert "Run Recipe" in html
    assert "Stage C4" in html
    assert "Temperature ramp rate" in html
    assert "Hold point" in html
    assert "Overhead pressure setpoint" in html
    assert "pO2" in html
    assert "Carrier / buffer pressure" in html
    assert "MRE policy" in html
    assert "Wall-temp offset" in html
    assert "Alkali-shuttle dosing" in html
    assert "Declared" in html
    assert "Derived" in html
    assert "Hours at run" in html
    assert "computed from EvalSpec.hours" in html
    assert "Backend" in html
    assert "backend-badge" in html
    # Certifiable backend: see the note in
    # test_optimizer_reader_returns_fixture_db_metadata for why a stored row
    # cannot carry the analytical badge.
    assert "alphamelts / ok" in html
    assert "Target thermal window" in html
    assert "pc-glass-clear: C2B window 1260-1480 C" in html

    assert download.status_code == 200
    assert download.mimetype == "application/x-yaml"
    payload = yaml.safe_load(download.get_data(as_text=True))
    assert payload["result"]["candidate_id"] == "candidate-detail"
    assert payload["eval_spec"]["runtime_campaign_overrides"]["C4"][
        "hold_temperature_C"
    ] == 1300
    assert payload["eval_spec"]["mre_target_species"] == "FeO"
    assert (
        payload["eval_spec"]["target_provenance"]["targets"][0]["provenance"][
            "thermal_window"
        ]
        == "C2B window 1260-1480 C"
    )
    assert payload["provenance"]["cache_key"] == key


def test_optimizer_result_detail_renders_missing_product_yield_table_inconclusive(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-missing-product-yield-table"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    scored = _scored(
        spec,
        candidate_id="candidate-missing-product-yield-table",
        feasible=False,
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        replace(
            scored,
            run_reference=replace(
                scored.run_reference,
                product_summary={"product_ledger_kg": {}},
            ),
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    summary_response = client.get("/api/optimizer/runs")
    response = client.get(
        f"/optimizer/runs/run-missing-product-yield-table/results/{cache_key(spec)}"
    )

    assert summary_response.status_code == 200
    panel = summary_response.get_json()["runs"][0]["latest_result"][
        "product_ledger_panel"
    ]
    assert panel == {
        "status": "inconclusive",
        "reason": "product_yield_table missing",
        "inputs": [],
        "outputs": [],
        "mass_closure": None,
        "diagnostics": [],
    }
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "candidate-missing-product-yield-table" in html
    assert "Product inconclusive" in html
    assert "product_yield_table missing" in html


def test_product_ledger_panel_detects_product_content_without_mapping_truthiness(
) -> None:
    class FalseyProductSummary(dict[str, object]):
        def __bool__(self) -> bool:
            return False

    panel = web_routes._product_ledger_panel(
        FalseyProductSummary(product_ledger_kg={})
    )

    assert panel["reason"] == "product_yield_table missing"


def test_product_ledger_panel_distinguishes_absent_empty_and_populated_outputs(
) -> None:
    absent_summary = web_routes._product_ledger_panel({})
    absent_table = web_routes._product_ledger_panel({"product_ledger_kg": {}})
    empty_outputs = web_routes._product_ledger_panel({
        "product_yield_table": {"outputs": []},
    })
    populated_outputs = web_routes._product_ledger_panel({
        "product_yield_table": {
            "outputs": [{"product_class": "metal_ingots", "kg": 1.0}],
        },
    })

    assert absent_summary["reason"] == "product summary missing"
    assert absent_table["reason"] == "product_yield_table missing"
    assert empty_outputs["status"] == "inconclusive"
    assert empty_outputs["reason"] == "product_yield_table outputs empty"
    assert "reason" not in populated_outputs
    assert populated_outputs["outputs"] == [
        {"product_class": "metal_ingots", "kg": 1.0}
    ]


def test_optimizer_result_detail_renders_metadata_only_product_summary_missing(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-metadata-only-product-summary"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    scored = _scored(
        spec,
        candidate_id="candidate-metadata-only-product-summary",
        feasible=False,
    )
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        replace(
            scored,
            run_reference=replace(scored.run_reference, product_summary={}),
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    summary_response = client.get("/api/optimizer/runs")
    response = client.get(
        f"/optimizer/runs/run-metadata-only-product-summary/results/{cache_key(spec)}"
    )

    assert summary_response.status_code == 200
    latest_result = summary_response.get_json()["runs"][0]["latest_result"]
    round_tripped_summary = latest_result["run_reference"]["product_summary"]
    assert round_tripped_summary
    assert "coating_authoritative" in round_tripped_summary
    panel = latest_result["product_ledger_panel"]
    assert panel == {
        "status": "inconclusive",
        "reason": "product summary missing",
        "inputs": [],
        "outputs": [],
        "mass_closure": None,
        "diagnostics": [],
    }
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "candidate-metadata-only-product-summary" in html
    assert "Product inconclusive" in html
    assert "product summary missing" in html


def test_optimizer_result_detail_renders_product_table_missing_outputs_inconclusive(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-product-table-missing-outputs"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    product_yield_table = _product_yield_table()
    del product_yield_table["outputs"]
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            candidate_id="candidate-product-table-missing-outputs",
            product_summary={"product_yield_table": product_yield_table},
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    summary_response = client.get("/api/optimizer/runs")
    response = client.get(
        "/optimizer/runs/run-product-table-missing-outputs/"
        f"results/{cache_key(spec)}"
    )

    assert summary_response.status_code == 200
    panel = summary_response.get_json()["runs"][0]["latest_result"][
        "product_ledger_panel"
    ]
    assert panel["status"] == "inconclusive"
    assert panel["reason"] == "product_yield_table outputs missing"
    assert panel["outputs"] == []
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "candidate-product-table-missing-outputs" in html
    assert "Product inconclusive" in html
    assert "product_yield_table outputs missing" in html


def test_optimizer_result_yaml_download_sanitizes_stored_candidate_id(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-unsafe-name"
    run_dir.mkdir(parents=True)
    spec = _base_spec(recipe_id="recipe-unsafe-name")
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(spec, candidate_id='candidate"\r\nbad/name'),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)

    response = client.get(
        f"/optimizer/runs/run-unsafe-name/results/{key}/recipe.yaml"
    )

    assert response.status_code == 200
    disposition = response.headers["Content-Disposition"]
    assert "\r" not in disposition
    assert "\n" not in disposition
    assert '"' not in disposition
    assert "/" not in disposition
    assert "candidate-bad-name-recipe.yaml" in disposition
    payload = yaml.safe_load(response.get_data(as_text=True))
    assert payload["result"]["candidate_id"] == 'candidate"\r\nbad/name'


@pytest.mark.parametrize("mass_kg", ["abc", "-1", "0", "nan", "inf", "1e309"])
def test_additive_calc_rejects_invalid_mass_kg(client, mass_kg: str) -> None:
    response = client.get(f"/api/additive-calc/lunar_mare_low_ti?mass_kg={mass_kg}")

    assert response.status_code == 400
    assert "mass_kg" in response.get_json()["error"]


def test_additive_calc_returns_finite_non_negative_masses(client) -> None:
    response = client.get("/api/additive-calc/lunar_mare_low_ti?mass_kg=1000")

    assert response.status_code == 200
    payload = response.get_json()
    assert set(payload) == {"Na", "K", "Mg", "Ca", "C"}
    assert all(isinstance(value, (int, float)) for value in payload.values())
    assert all(math.isfinite(value) and value >= 0.0 for value in payload.values())


def test_web_k_shuttle_counts_measured_ferric_iron(client, monkeypatch) -> None:
    feedstocks = {
            "measured_split": {
                "composition_wt_pct": {"SiO2": 70.0, "FeO": 10.0, "Fe2O3": 20.0},
                "composition_basis": {
                    "FeO": {"method": "synthetic assay", "source": "test"},
                    "Fe2O3": {
                        "method": "synthetic assay",
                        "source": "test",
                    },
                },
            },
        "ferrous_control": {
            "composition_wt_pct": {"SiO2": 90.0, "FeO": 10.0},
        },
    }
    monkeypatch.setattr(
        web_routes,
        "get_visible_feedstock",
        lambda key, include_custom=True: feedstocks.get(key),
    )

    split_k = client.get("/api/additive-calc/measured_split?mass_kg=1000").get_json()["K"]
    ferrous_k = client.get("/api/additive-calc/ferrous_control?mass_kg=1000").get_json()["K"]
    # FeO + 2K -> Fe + K2O; Fe2O3 + 6K -> 2Fe + 3K2O.
    # The feed contains 100 kg FeO and 200 kg Fe2O3 on its 1000 kg basis.
    expected_split_k = round(
        (100.0 / 71.84 * 2.0 + 200.0 / 159.687 * 6.0)
        * 39.10
        * 0.25
        * 1.2,
        1,
    )
    assert split_k == pytest.approx(expected_split_k)
    assert split_k > ferrous_k


def test_product_ledger_panel_has_ingots_glass_o2_volatiles_ceramic_and_mass_closure(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-products"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    product_yield_table = {
        "status": "closed",
        "inputs": [
            {"kind": "input", "id": "feedstock", "label": "Feedstock", "kg": 1000.0},
            {"kind": "input", "id": "additive:CaO", "label": "CaO", "kg": 1.5},
        ],
        "outputs": [
            {"kind": "output", "id": "ingots_metals", "label": "Ingots/metals", "kg": 50.0, "yield_pct": 4.992511},
            {"kind": "output", "id": "glass", "label": "Glass", "kg": 40.0, "yield_pct": 3.994009},
            {"kind": "output", "id": "oxygen", "label": "O2", "kg": 20.0, "yield_pct": 1.997004},
            {"kind": "output", "id": "captured_volatiles", "label": "Captured volatiles", "kg": 5.0, "yield_pct": 0.499251},
            {"kind": "output", "id": "refractory_ceramic_rump", "label": "Refractory ceramic/rump", "kg": 80.0, "yield_pct": 7.988018},
        ],
        "mass_closure": {
            "kind": "mass_closure",
            "label": "Mass closure",
            "mass_in_kg": 1001.5,
            "accountable_mass_out_kg": 1001.5,
            "products_out_kg": 195.0,
            "balance_error_pct": 0.0,
            "tolerance_pct": 5e-12,
            "status": "closed",
        },
        "total_input_kg": 1001.5,
        "products_out_kg": 195.0,
    }
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            product_summary={
                "product_bins": {
                    row["id"]: {"label": row["label"], "kg": row["kg"]}
                    for row in product_yield_table["outputs"]
                },
                "product_yield_table": product_yield_table,
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )

    response = client.get("/api/optimizer/runs")

    assert response.status_code == 200
    result = response.get_json()["runs"][0]["latest_result"]
    panel = result["product_ledger_panel"]
    outputs = {row["id"]: row for row in panel["outputs"]}
    assert set(outputs) == {
        "ingots_metals",
        "glass",
        "oxygen",
        "captured_volatiles",
        "refractory_ceramic_rump",
    }
    assert result["product_bins"]["oxygen"]["kg"] == 20.0
    assert panel["inputs"][1]["id"] == "additive:CaO"
    assert panel["mass_closure"]["status"] == "closed"
    assert panel["mass_closure"]["tolerance_pct"] == 5e-12


def test_product_ledger_panel_surfaces_unclassified_mass_as_inconclusive(
    client,
    tmp_path,
) -> None:
    runs_dir = Path(client.application.config["OPTIMIZER_RUNS_DIR"])
    run_dir = runs_dir / "run-unclassified"
    run_dir.mkdir(parents=True)
    spec = _base_spec()
    product_yield_table = {
        "status": "closed",
        "inputs": [
            {"kind": "input", "id": "feedstock", "label": "Feedstock", "kg": 1000.0},
        ],
        "outputs": [
            {"kind": "output", "id": "oxygen", "label": "O2", "kg": 20.0},
        ],
        "mass_closure": {
            "kind": "mass_closure",
            "label": "Mass closure",
            "mass_in_kg": 1000.0,
            "accountable_mass_out_kg": 1000.0,
            "products_out_kg": 20.0,
            "balance_error_pct": 0.0,
            "tolerance_pct": 5e-12,
            "status": "closed",
        },
        "total_input_kg": 1000.0,
        "products_out_kg": 20.0,
    }
    store = ResultStore(run_dir / "cache.sqlite")
    store.store(
        spec,
        _scored(
            spec,
            product_summary={
                "product_classes": {
                    "unclassified": {
                        "kg_by_species": {"MysteryOxide": 7.0},
                        "total_kg": 7.0,
                    },
                },
                "product_yield_table": product_yield_table,
            },
        ),
        created_at="2026-06-02T00:00:00Z",
    )
    key = cache_key(spec)

    response = client.get("/api/optimizer/runs")

    assert response.status_code == 200
    panel = response.get_json()["runs"][0]["latest_result"]["product_ledger_panel"]
    assert panel["mass_closure"]["status"] == "closed"
    assert panel["status"] == "inconclusive"
    assert panel["unclassified_product_mass"]["total_kg"] == 7.0
    assert panel["unclassified_product_mass"]["kg_by_species"] == {
        "MysteryOxide": 7.0,
    }
    diagnostics = {row["id"]: row for row in panel["diagnostics"]}
    assert diagnostics["unclassified_product_mass"]["kind"] == "diagnostic"

    detail = client.get(f"/optimizer/runs/run-unclassified/results/{key}")
    assert detail.status_code == 200
    html = detail.get_data(as_text=True)
    assert "Unclassified product mass" in html
    assert "MysteryOxide 7.0 kg" in html
    assert "product ledger species are outside named product bins" in html


def test_web_routes_do_not_import_evaluate_or_worker_runtime() -> None:
    forbidden: list[str] = []

    for path in (
        Path(web_routes.__file__),
        Path(optimizer_job_runner.__file__),
    ):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                forbidden.extend(
                    alias.name
                    for alias in node.names
                    if alias.name == "simulator.optimize.evaluate"
                )
            if isinstance(node, ast.ImportFrom):
                if node.module == "simulator.optimize.evaluate":
                    forbidden.append(f"{path.name}:{node.module}")
                if node.module and node.module.endswith("worker_runtime"):
                    forbidden.append(f"{path.name}:{node.module}")
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id in {
                    "evaluate",
                    "evaluate_batch",
                }:
                    forbidden.append(f"{path.name}:{func.id}()")
                if isinstance(func, ast.Attribute) and func.attr in {
                    "evaluate",
                    "evaluate_batch",
                }:
                    forbidden.append(f"{path.name}:*.{func.attr}()")
        assert "worker_runtime" not in source

    assert forbidden == []
