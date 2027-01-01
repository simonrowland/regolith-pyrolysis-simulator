from __future__ import annotations

import copy
import csv
from dataclasses import is_dataclass, fields, replace
import hashlib
import itertools
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Mapping
import zipfile

import pytest
import yaml

from engines.builtin.melt_effect_adjustment import CertifiedPointRefusedError
from engines.builtin.vapor_pressure import VaporPressureRangeError
import scripts.make_recipe_db_profile as generator
from simulator.campaigns import CampaignPressureSetpointRefusal
from simulator.chemistry.kernel import ProposalRejected
from simulator.core import PoisonedHourError, PoisonedHourState
from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    LEGACY_ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    canonical_backend_name,
)
from simulator.condensation import KnudsenRegimeRefusal
from simulator.condensation_routing import STAGE3_BYPASS_SEGMENT_NAME
from simulator.electrolysis import (
    MRE_MULTI_OXIDE_PARTITION_REFUSAL,
    MRE_RAW_MARGIN_REFUSAL,
)
from simulator.cost_parameters import default_cost_parameters_block
from simulator.optimize import cli as optimizer_cli
import simulator.optimize.evaluate as evaluation_module
from simulator.optimize import physics as physics_module
from simulator.optimize import pool as optimizer_pool
from simulator.optimize import study
from simulator.optimize.doe import SCIPY_SOBOL_SAMPLER, sample_recipe_candidates
from simulator.optimize.evalspec import EvalSpec, cache_key
from simulator.optimize.evaluate import (
    FailureCategory,
    RunReference,
    ScoredResult,
    _build_eval_inputs,
)
from simulator.optimize.evaluate import evaluate
from simulator.optimize.knob_saturation import compute_knob_saturation
from simulator.optimize.objective import (
    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    LEGACY_ENERGY_KWH_METRIC,
    ObjectiveComputationError,
    ObjectiveValue,
    ObjectiveVector,
    cost_adjusted_objective_scores,
    compute_objectives,
    furnace_amortization_cost_per_run,
    objective_definitions,
)
from simulator.optimize.physics import GateMargin, PhysicsConstraintSet, ThresholdSpec
from simulator.optimize.physics import physics_constraints_digest
from simulator.optimize.profiles import constrained_max_profile, physics_constraints_from_profile
from simulator.optimize.recipe import (
    C5_ALLOW_MRE_VOLTAGE_CAP_PATH,
    RecipePatch,
    RecipeSchema,
    conditional_context_from_metadata,
    conditional_context_metadata,
)
from simulator.optimize.results_store import ResultStore, _decode_result_payload
from simulator.optimize.save_bundle import ALLOWED_MEMBERS, export_study_bundle
from simulator.optimize.strategy import (
    Candidate,
    MorrisScreenStrategy,
    OptunaNSGA2Strategy,
    OptunaTPEStrategy,
    RandomStrategy,
    StagedStrategy,
    WarmStartSeed,
)
from simulator.transport_regime import TransportRegimeRefusal


PROFILE = {
    "profile_id": "study-test",
    "profile_schema_version": "profile-schema-v1",
    "feedstock": "lunar_mare_low_ti",
    "objectives": [
        {
            "metric": "oxygen_kg",
            "sense": "maximize",
            "units": "kg",
            "weight": 0.6,
            "rationale": "test oxygen objective evidence",
        },
        {
            "metric": ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
            "sense": "minimize",
            "units": "kWh",
            "weight": 0.4,
            "rationale": "test energy objective evidence",
        },
    ],
    "constraints": {"gates": ["delivered_stream_purity"]},
    "run": {
        "campaign": "C2A_continuous",
        "hours": 1,
        "mass_kg": 1000.0,
        "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    },
    "fidelities": {
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN: {
            "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            "hours": 1,
        }
    },
    "seed_recipes": [
        {
            "id": "study-c0-seed",
            "source_campaign": "C0",
            "patch": {"campaigns": {"C0": {"temp_range_C": [900, 950]}}},
        }
    ],
}
FEEDSTOCK = "lunar_mare_low_ti"
C6_WINDOW_REFUSAL = "c6_joint_thermodynamic_liquid_fraction_window_empty"


def _run_reference(**kwargs: Any) -> RunReference:
    product_summary = dict(kwargs.pop("product_summary", {}) or {})
    product_summary.setdefault("furnace_amortization_status", "available")
    product_summary.setdefault(
        "furnace_amortization_batch_cost_equivalents",
        0.0,
    )
    trace = kwargs.get("trace")
    authoritative = kwargs.get("backend_authoritative")
    if authoritative is None and isinstance(trace, Mapping):
        authoritative = trace.get("backend_authoritative")
    if authoritative is True and kwargs.get("backend_name") is None:
        kwargs["backend_name"] = "alphamelts"
        kwargs.setdefault("evidence_class", "melts")
    evidence_class = kwargs.get("evidence_class")
    backend_name = kwargs.get("backend_name")
    status = kwargs.get("backend_status")
    trace = kwargs.get("trace")
    if status is None and isinstance(trace, Mapping):
        status = trace.get("backend_status")
    if (
        authoritative is True
        and status in (None, "ok")
        and evidence_class in {"melts", "magemin"}
        and isinstance(backend_name, str)
        and backend_name
        and isinstance(trace, dict)
        and trace.get("backend_name") in (None, backend_name)
    ):
        diagnostics = trace.get("diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        diagnostics.setdefault("backend_name", backend_name)
        diagnostics.setdefault("engine_version", "petthermotools 1.2.3")
        trace["diagnostics"] = diagnostics
        trace.setdefault("backend_name", backend_name)
        trace.setdefault("engine_version", "petthermotools 1.2.3")
    elif (
        authoritative is True
        and status in (None, "ok")
        and evidence_class in {"melts", "magemin"}
        and isinstance(backend_name, str)
        and backend_name
        and trace is None
    ):
        kwargs["trace"] = {
            "backend_name": backend_name,
            "engine_version": "petthermotools 1.2.3",
            "diagnostics": {
                "backend_name": backend_name,
                "engine_version": "petthermotools 1.2.3",
            },
        }
    return RunReference(product_summary=product_summary, **kwargs)


def _write_cli_physics_smoke_profile(tmp_path: Path) -> Path:
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = "cli-physics-smoke"
    # Stay on the profile's one-hour campaign. A C0 pyrolysis start follows
    # the campaign controller through later steps, and a staged beam of
    # those sequences does not fit this wiring smoke's wall guard.
    # The live continuation pin is
    # test_lunar_highland_c0_horizon_changes_extracted_metals.
    # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
    profile["run"]["allow_unmeasured_alpha_fallback"] = True
    profile["constraints"] = {
        "gates": ["furnace_temperature"],
        "furnace_T_max_C": 1800.0,
    }
    path = tmp_path / "cli-physics-smoke.yaml"
    path.write_text(yaml.safe_dump(profile), encoding="utf-8")
    return path


def _threshold() -> ThresholdSpec:
    return ThresholdSpec(
        id="test_gate_min",
        value=0.0,
        units="unit",
        source="engineering_envelope",
        source_ref="test",
    )


def _margin(
    *,
    feasible: bool = True,
    margin: float | None = None,
    observed: float | None = None,
) -> GateMargin:
    return GateMargin(
        gate="delivered_stream_purity",
        feasible=feasible,
        margin=margin if margin is not None else (1.0 if feasible else -1.0),
        threshold=_threshold(),
        observed=observed if observed is not None else (1.0 if feasible else 0.0),
        detail="test",
    )


def _sequence(candidate_id: str | None) -> int:
    assert candidate_id is not None
    return int(candidate_id.rsplit("-", 1)[1])


def _spec(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    profile: Mapping[str, Any],
    constraints: Any | None = None,
    cost_parameters: Mapping[str, Any] | None = None,
) -> EvalSpec:
    spec, _ = _build_eval_inputs(
        patch.validated(RecipeSchema()),
        feedstock,
        str(canonical_backend_name(fidelity)),
        profile,
        RecipeSchema(),
        constraints=constraints,
        cost_parameters=cost_parameters,
    )
    return spec


class _StudyFakeExecutor:
    def __init__(self, *, exc: Exception | None = None, execution: object | None = None):
        self.exc = exc
        self.execution = execution

    def execute(self, config: object) -> object:
        if self.exc is not None:
            raise self.exc
        assert self.execution is not None
        return self.execution


def _study_refused_execution(reason: str) -> SimpleNamespace:
    return SimpleNamespace(
        session=SimpleNamespace(),
        simulator=SimpleNamespace(),
        snapshots=(SimpleNamespace(mass_balance_error_pct=0.0),),
        trace={"backend_status": "ok"},
        per_hour=(),
        backend_status="ok",
        backend_authoritative=True,
        status="refused",
        error_message=reason,
        reason=reason,
        refusal_diagnostic={
            "status": "refused",
            "diagnostic": {"reason_refused": reason},
        },
    )


def _study_typed_refusal_cases() -> tuple[tuple[str, str, Exception | None, object | None], ...]:
    campaign_pressure = CampaignPressureSetpointRefusal(
        {"status": "refused", "detail": "empty pN2 operating band"}
    )
    return (
        (
            "mre_raw_margin",
            MRE_RAW_MARGIN_REFUSAL,
            None,
            _study_refused_execution(MRE_RAW_MARGIN_REFUSAL),
        ),
        (
            "mre_multi_oxide_partition",
            MRE_MULTI_OXIDE_PARTITION_REFUSAL,
            None,
            _study_refused_execution(MRE_MULTI_OXIDE_PARTITION_REFUSAL),
        ),
        (
            "c6_static_window",
            C6_WINDOW_REFUSAL,
            None,
            _study_refused_execution(C6_WINDOW_REFUSAL),
        ),
        (
            "campaign_pressure",
            campaign_pressure.reason,
            campaign_pressure,
            None,
        ),
        (
            "knudsen",
            KnudsenRegimeRefusal.reason,
            KnudsenRegimeRefusal(
                {"status": "refused", "reason_refused": KnudsenRegimeRefusal.reason}
            ),
            None,
        ),
        (
            "vapor_pressure_range",
            "metal_vapor_pressure_out_of_source_certified_range",
            VaporPressureRangeError(
                "metal_vapor_pressure_out_of_source_certified_range: species=Mg"
            ),
            None,
        ),
        (
            "liquidus_authority",
            "liquidus_authority_refused",
            CertifiedPointRefusedError(
                "certified-point refused for ungrounded effect CI.liquidus"
            ),
            None,
        ),
        (
            "transport_regime",
            "invalid_transport_regime_input",
            TransportRegimeRefusal("invalid_transport_regime_input", "bad Kn"),
            None,
        ),
    )


def _scope_spec() -> EvalSpec:
    return _spec(
        RecipePatch({}),
        FEEDSTOCK,
        "internal-analytical",
        PROFILE,
        physics_constraints_from_profile(PROFILE),
    )


def _save_format_record(
    cost_parameters: Mapping[str, Any] | None = None,
) -> study.StudyRecord:
    return study.StudyRecord(
        candidate_id="candidate-001",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"oxygen_kg": 41.2},
        feasibility_margins={
            "delivered_stream_purity": {
                "feasible": True,
                "margin": 1.0,
                "observed": 1.0,
                "detail": "test",
            }
        },
        cache_key="cache-key-001",
        product_summary={
            "product_ledger_kg": {"O2": 41.2, "Fe": 12.9},
            "product_classes": {
                "metals_plus_O2": {
                    "O2_kg": 41.2,
                    "metals_kg_by_species": {"Fe": 12.9},
                    "class_total_kg": 54.1,
                },
                "ingots_metals": {
                    "kg_by_species": {"Fe": 12.9},
                    "class_total_kg": 12.9,
                },
                "glass": {
                    "kg_by_species": {"fused_silica": 3.1},
                    "class_total_kg": 3.1,
                },
                "captured_volatiles": {
                    "kg_by_species": {"Na": 0.9, "K": 0.5},
                    "class_total_kg": 1.4,
                },
                "refractory_ceramic_rump": {
                    "kg_by_species": {"CaO": 31.0, "Al2O3": 24.5},
                    "class_total_kg": 55.0,
                },
            },
            "extraction_completeness": {"status": "complete", "percent": 100.0},
            "wall_deposit_kg_by_segment_species": {
                "stage_1_to_stage_2": {"SiO2": 4.2e-7, "K": 4.8e-7}
            },
            "campaigns_to_resinter": 12.4,
            "coating_status": "slow-fouling",
        },
        trace_summary={
            "backend_name": "alphamelts",
            "backend_status": "ok",
            "backend_authoritative": True,
            "evidence_class": "melts",
            "reduced_real_cache_state": "live_fill",
            "terminal_rump_by_species_kg": {"CaO": 31.0, "Al2O3": 24.5},
        },
        result_blob={"cache_state": "live_fill", "cache_rung": 3},
        proposal_source="staged_child",
        seed_lineage=False,
        eval_spec=_spec(
            RecipePatch({}),
            FEEDSTOCK,
            "internal-analytical",
            PROFILE,
            cost_parameters=cost_parameters,
        ),
    )


def _write_save_format_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    warm_start_from: Path | None = None,
    cost_parameters: Mapping[str, Any] | None = None,
) -> Path:
    out = tmp_path / "run"
    out.mkdir()
    calls: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []

    def fake_honesty(
        run_reference: Mapping[str, Any],
        result_blob: Mapping[str, Any],
        *,
        backend_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append((run_reference, result_blob))
        return {
            "tier": "live_fill",
            "evidence_class": "melts",
            "ux_label": "CERTIFIED",
            "certification_allowed": True,
            "title": "tier=live_fill",
            "canonical": {"evidence_class": "melts", "runtime_status": "ok"},
        }

    monkeypatch.setattr(study, "optimizer_tier_label", fake_honesty)
    record = _save_format_record(cost_parameters)
    config = study.StudyConfig(
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        strategy="random",
        fidelity="internal-analytical",
        budget=4,
        parallel=1,
        out_dir=out,
        seed=7,
        warm_start_from=warm_start_from,
    )
    (out / "study.events.jsonl").write_text(
        json.dumps({"event_kind": "candidate_asked", "event_version": 1}) + "\n",
        encoding="utf-8",
    )
    (out / "strategy_state.jsonl").write_text(
        json.dumps(
            {
                "member_schema_version": 1,
                "event_version": 1,
                "event_kind": "strategy_state",
                "batch_seq": 0,
                "strategy_state": {"strategies": []},
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    study._write_artifacts(
        out,
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(PROFILE),
        pareto=(record,),
        leaderboard=(record,),
        winner=record,
        schema=RecipeSchema(),
        failure_counts={"physics_constraint": 1},
        config=config,
        strategy_name="RandomStrategy",
        sampler_name="random",
    )
    assert calls == [(record.trace_summary, record.result_blob)]
    return out


def test_winner_recipe_records_evaluated_cost_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cost_parameters = default_cost_parameters_block()
    cost_parameters["parameters"]["electricity_cost_per_kWh"]["value"] = 0.42

    out = _write_save_format_artifacts(
        tmp_path,
        monkeypatch,
        cost_parameters=cost_parameters,
    )

    winner = yaml.safe_load((out / "winner.recipe.yaml").read_text(encoding="utf-8"))
    assert winner["cost_parameters"]["parameters"]["electricity_cost_per_kWh"][
        "value"
    ] == pytest.approx(0.42)


def test_write_artifacts_emits_study_summary_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _write_save_format_artifacts(tmp_path, monkeypatch)

    summary = json.loads((out / "study.summary.json").read_text(encoding="utf-8"))

    assert summary["save_schema_version"] == 2
    for key in (
        "save_schema_version",
        "member_schema_version",
        "study_id",
        "created_at",
        "study_status",
        "feedstock_id",
        "profile_id",
        "profile_display_name",
        "strategy",
        "seed",
        "budget",
        "evaluated",
        "verdict_counts",
        "objectives_spec",
        "winner",
        "winner_provenance",
        "dual_winner_non_seeded",
        "honesty",
        "badges",
        "coating",
        "products_source",
        "products",
        "origin",
        "verification",
    ):
        assert key in summary
    assert summary["honesty"]["ux_label"] == "CERTIFIED"
    assert summary["honesty"]["cache_states_seen"] == ["live_fill"]
    assert summary["badges"]["corpus"]["raw_status"] == "accepted"
    assert summary["products_source"] == "winner"
    assert summary["products"]["oxygen_kg"] == pytest.approx(41.2)
    assert summary["products"]["metals_kg"] == {"Fe": 12.9}
    assert summary["products"]["terminal_rump_by_class_kg"] == {
        "refractory_ceramic_rump": pytest.approx(55.0)
    }
    assert summary["products"]["ceramic_rump_panel"]["status"] in {
        "match",
        "ambiguous",
        "no-match",
        "n/a",
    }
    assert summary["coating"]["wall_deposit_kg_by_segment_species"] == {
        "stage_1_to_stage_2": {"SiO2": 4.2e-7, "K": 4.8e-7}
    }
    manifest = json.loads((out / "study.manifest.json").read_text(encoding="utf-8"))
    assert manifest["strategy"]["config"]["seed"] == 7
    assert manifest["strategy"]["config"]["budget"] == 4
    assert manifest["strategy"]["config"]["sampler_name"] == "random"
    assert summary["winner_provenance"] == "in_archive"
    assert manifest["winner_provenance"] == "in_archive"
    assert manifest["replayable"] is True


@pytest.mark.parametrize(
    ("archive_contains_winner", "expected_provenance"),
    ((True, "in_archive"), (False, "pruned_record")),
)
def test_study_manifest_reports_staged_winner_provenance(
    tmp_path: Path,
    archive_contains_winner: bool,
    expected_provenance: str,
) -> None:
    out = tmp_path / expected_provenance
    out.mkdir()
    record = _save_format_record()
    candidate = SimpleNamespace(id=record.candidate_id)
    strategy = SimpleNamespace(
        name="staged",
        _archive=(SimpleNamespace(candidate=candidate),) if archive_contains_winner else (),
        results=((candidate, None),),
    )
    artifacts = study._write_artifacts(
        out,
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(PROFILE),
        pareto=(record,),
        leaderboard=(record,),
        winner=record,
        schema=RecipeSchema(),
        failure_counts={},
        strategy=strategy,
        staged_strategies=(strategy,),
        strategy_name="staged",
        sampler_name="scipy-sobol",
    )

    summary = json.loads(artifacts["summary"].read_text(encoding="utf-8"))
    manifest = json.loads(artifacts["manifest"].read_text(encoding="utf-8"))
    assert summary["winner_provenance"] == expected_provenance
    assert manifest["winner_provenance"] == expected_provenance


def test_study_summary_distinguishes_unavailable_and_empty_stage_three_glass() -> None:
    from simulator.three_product_report import classify_products

    def summarize(stages: list[object]) -> Mapping[str, Any]:
        products = classify_products(
            SimpleNamespace(
                product_ledger=lambda: {},
                train=SimpleNamespace(stages=stages),
                atom_ledger=None,
            )
        )
        record = SimpleNamespace(
            product_summary={"product_classes": products},
            trace_summary={},
        )
        payload = study._summary_products_payload(record)
        assert payload is not None
        return payload

    missing_stage = summarize([])
    assert missing_stage["glass_kg"] is None
    assert missing_stage["glass_status"] == "unavailable"
    assert missing_stage["glass_status_reason"] == "stage_3_missing"

    empty_stage = summarize(
        [None, None, None, SimpleNamespace(collected_kg={})]
    )
    assert empty_stage["glass_kg"] == {}
    assert empty_stage["glass_status"] == "available"
    assert empty_stage["glass_status_reason"] == ""


def test_export_study_bundle_round_trip_hash_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _write_save_format_artifacts(tmp_path, monkeypatch)
    (out / "cache.sqlite").write_bytes(b"SQLite format 3\x00")
    (out / "job_status.json").write_text(
        json.dumps({"status": "SUCCEEDED", "success": True}, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    bundle = export_study_bundle(out)

    with zipfile.ZipFile(bundle) as archive:
        names = set(archive.namelist())
        assert names <= ALLOWED_MEMBERS
        for required in (
            "study.manifest.json",
            "study.summary.json",
            "study.profile.yaml",
            "artifact.index.json",
            "cache.sqlite",
            "pareto.json",
            "leaderboard.csv",
            "job_status.json",
            "study.events.jsonl",
            "strategy_state.jsonl",
        ):
            assert required in names
        index = json.loads(archive.read("artifact.index.json"))
        assert "artifact.index.json" not in index["members"]
        for name, entry in index["members"].items():
            data = archive.read(name)
            assert entry["sha256"] == hashlib.sha256(data).hexdigest()
            assert entry["size_bytes"] == len(data)
            assert entry["member_schema_version"] >= 1
            if name.endswith(".json"):
                member = json.loads(data)
                assert member["member_schema_version"] == entry["member_schema_version"]


def test_export_study_bundle_sanitizes_manifest_host_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_start = tmp_path / "prior-run" / "pareto.json"
    out = _write_save_format_artifacts(
        tmp_path,
        monkeypatch,
        warm_start_from=warm_start,
    )
    (out / "cache.sqlite").write_bytes(b"SQLite format 3\x00")
    (out / "job_status.json").write_text(
        json.dumps({"status": "SUCCEEDED", "success": True}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    manifest_path = out / "study.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["strategy"]["config"]["diagnostic_path"] = str(tmp_path / "host-secret")
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    bundle = export_study_bundle(out)

    with zipfile.ZipFile(bundle) as archive:
        manifest_text = archive.read("study.manifest.json").decode("utf-8")
        exported = json.loads(manifest_text)
    config = exported["strategy"]["config"]
    # warm_start_from is REDACTED-not-dropped: the key must survive so study.py's journal
    # -replay guard (which demands bundled seed state iff the imported manifest carries a
    # non-None warm_start_from) still fires. Only the host path itself is elided.
    assert config["warm_start_from"] == "<redacted-host-path>"
    assert config["warm_start_from"] is not None
    assert config["diagnostic_path"] == "<redacted-host-path>"
    assert str(tmp_path) not in manifest_text


def test_export_host_path_redaction_resists_encoding_and_case_bypass() -> None:
    # WHOLE-VALUE host paths (the realistic export vector: warm_start_from / diagnostic_path)
    # are redacted across case / single+double percent-encoding / unicode-slash / Windows /
    # UNC / home-shorthand forms. Legitimate machine-generated values — INCLUDING relative
    # repo paths used as data_digests KEYS (e.g. `pkg/data/feedstocks.yaml`) — must NOT be
    # over-redacted. Embedded/nested paths inside a larger string are out of scope (theoretical;
    # the exporter emits whole-value paths, not attacker-crafted concatenations).
    from simulator.optimize.save_bundle import _sanitize_manifest_for_export

    redacted = {
        "upper_uri": "FILE:///opt/probe/secret",
        "mixed_uri": "File:/opt/probe/secret",
        "encoded_uri": "file:%2Fopt%2Fprobe%2Fsecret",
        "encoded_abs": "%2Fopt%2Fprobe%2Fsecret",
        "double_encoded_abs": "%252Fopt%252Fprobe%252Fsecret%252Fseed.json",
        "unicode_solidus": "／opt／probe／secret",
        "plain_abs": "/opt/probe/secret",
        "win_drive": "C:\\Users\\simon\\secret\\seed.json",
        "win_drive_encoded": "C:%5CUsers%5Csimon%5Csecret",
        "backslash_root": "\\work\\prior\\pareto.json",
        "unc": "\\\\host\\share\\secret",
        "home_shorthand": "~/runs/prior/pareto.json",
        "home_named_user": "~simonrowland/prior-run/pareto.json",
        "home_named_bare": "~simonrowland",
    }
    preserved = {
        "keep_relative": "runs/prior",
        "data_digest_key": "pkg/data/feedstocks.yaml",
        "dot_relative": "./data/vapor_pressures.yaml",
        "innocent_file_substr": "profile: oxygen-yield-v1",
        "tilde_approx": "~5 minutes to converge",
        "public_url": "https://example.com/a/b",
        "scheme_url_multi_letter": "ftp://example.com/pub",
        "version": "2026-07-08T00:00:00+00:00",
    }
    out = _sanitize_manifest_for_export({**redacted, **preserved})
    for key in redacted:
        assert out[key] == "<redacted-host-path>", f"leaked: {key}"
    for key, value in preserved.items():
        assert out[key] == value, f"over-redacted: {key}"


def test_export_study_bundle_refuses_non_terminal_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _write_save_format_artifacts(tmp_path, monkeypatch)
    (out / "cache.sqlite").write_bytes(b"SQLite format 3\x00")
    (out / "job_status.json").write_text(
        json.dumps({"status": "RUNNING", "success": False}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    for name in ("study.manifest.json", "study.summary.json"):
        path = out / name
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["study_status"] = "running"
        path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not terminal"):
        export_study_bundle(out)


def _journal_cache_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    index = _sequence(candidate_id)
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    objectives = ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
        )
    )
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "reduced_real_cache_state": "cached_exact",
                "physics_bucket_rung": "h40",
            },
            product_summary={"oxygen_kg": 10.0 + index},
        ),
    )


def _journal_coating_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    scored = _journal_cache_evaluator(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        **kwargs,
    )
    authority = {"source": "wall saturation", "history": [{"hour": 1}]}
    flags = {"output_status": "status_bearing"}
    warning_flags = [
        {"reason": f"warning-{index}", "authority": authority, "flags": flags}
        for index in range(3)
    ]
    return replace(
        scored,
        feasibility_margins={
            "coating": GateMargin(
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
                detail="journal coating margin",
                status_payload={
                    "coating_verdict": "clear",
                    "coating_warning_flags": warning_flags,
                },
            ),
        },
    )


def _journal_any_id_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    token = hashlib.sha256(str(candidate_id).encode("utf-8")).hexdigest()
    index = int(token[:6], 16) % 1000
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    objectives = ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
        )
    )
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "reduced_real_cache_state": "cached_exact",
                "physics_bucket_rung": "h40",
            },
            product_summary={"oxygen_kg": 10.0 + index},
        ),
    )


def _infeasible_journal_cache_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    **kwargs: Any,
) -> ScoredResult:
    scored = _journal_cache_evaluator(patch, feedstock, fidelity, **kwargs)
    return replace(
        scored,
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
        failing_gates=("delivered_stream_purity",),
    )


def test_finished_study_artifact_records_cpu_and_hostname(tmp_path: Path) -> None:
    out = tmp_path / "cpu-provenance"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=out,
        seed=7,
        evaluator=_journal_any_id_evaluator,
    )

    summary = json.loads((out / "study.summary.json").read_text(encoding="utf-8"))
    assert math.isfinite(summary["process_cpu_seconds"])
    assert summary["process_cpu_seconds"] >= 0
    assert isinstance(summary["hostname"], str) and summary["hostname"].strip()


def test_study_events_journal_replay_round_trip(tmp_path: Path) -> None:
    out = tmp_path / "journal-round-trip"
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=2,
        budget=4,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )

    rows = [
        json.loads(line)
        for line in (out / "study.events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["event_kind"] for row in rows].count("candidate_asked") == 4
    assert [row["event_kind"] for row in rows].count("candidate_evaluated") == 4
    assert all("cache_state" in row and "rung" in row for row in rows)
    assert all("created_at" not in row for row in rows)
    assert all("journal_metadata" in row for row in rows)
    told = [row for row in rows if row["event_kind"] == "candidate_evaluated"]
    assert {row["cache_state"] for row in told} == {"cached_exact"}
    assert {row["rung"] for row in told} == {"h40"}
    manifest = json.loads((out / "study.manifest.json").read_text(encoding="utf-8"))
    assert manifest["replayable"] is True
    assert "scipy_version" in manifest
    assert "optuna_version" in manifest

    replay = study.replay_study(out)

    assert replay.consumed_rows == 8
    assert replay.pending_candidates == ()
    assert [record.candidate_id for record in replay.records] == [
        record.candidate_id for record in result.records
    ]
    assert [record.candidate_id for record in replay.pareto] == [
        record.candidate_id for record in result.pareto
    ]
    state_rows = [
        json.loads(line)
        for line in (out / "strategy_state.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert state_rows[-1]["strategy_state"] == dict(replay.strategy_state)
    assert state_rows[-1]["strategy_state"]["strategies"][0]["ask_cursor"] == 4


def test_study_journal_and_provenance_share_payload_round_trip(tmp_path: Path) -> None:
    out = tmp_path / "shared-payload-journal"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=out,
        seed=5,
        evaluator=_journal_coating_evaluator,
    )

    event = next(
        json.loads(line)
        for line in (out / "study.events.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event_kind"] == "candidate_evaluated"
    )
    journal_payload = event["scored_result"]
    provenance_payload = _read_provenance(out)[0]
    for payload in (journal_payload, provenance_payload):
        assert "__optimizer_result_store_ref_v1__" in json.dumps(payload)
        margins, result_blob = _decode_result_payload(
            payload["feasibility_margins"],
            payload["result_blob"],
        )
        assert [
            warning["reason"]
            for warning in margins["coating"].status_payload[
                "coating_warning_flags"
            ]
        ] == ["warning-0", "warning-1", "warning-2"]
        assert result_blob["backend_status"] == "ok"

    replay = study.replay_study(out)
    assert len(replay.records) == 1
    assert replay.records[0].feasibility_margins["coating"]["status_payload"][
        "coating_verdict"
    ] == "clear"


def test_infeasible_objectives_survive_cache_hits_and_journal_replay(
    tmp_path: Path,
) -> None:
    store = ResultStore(tmp_path / "infeasible-cache.sqlite")
    live = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=tmp_path / "cache-live",
        seed=37,
        evaluator=_infeasible_journal_cache_evaluator,
        result_store=store,
    )
    cached = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=tmp_path / "cache-replay",
        seed=37,
        evaluator=_infeasible_journal_cache_evaluator,
        result_store=store,
    )

    assert cached.records[0].cache_hit is True
    assert cached.records[0].feasible is False
    assert cached.records[0].objectives == live.records[0].objectives
    assert cached.records[0].objectives["oxygen_kg"] == 10.0

    journal_out = tmp_path / "infeasible-journal"
    journal_live = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=journal_out,
        seed=41,
        evaluator=_infeasible_journal_cache_evaluator,
    )
    journal_replay = study.replay_study(journal_out)

    assert journal_replay.records[0].feasible is False
    assert journal_replay.records[0].objectives == journal_live.records[0].objectives
    assert journal_replay.records[0].objectives["oxygen_kg"] == 10.0


def test_study_stops_after_scalar_and_pareto_stalls(tmp_path: Path) -> None:
    definitions = study.objective_definitions(PROFILE)
    budget = 8

    class ProgressStrategy:
        name = "synthetic-progress"
        seed = 0

        def __init__(self) -> None:
            self.next_index = 0
            self.told_batches: list[tuple[Any, ...]] = []

        def ask(self, n: int) -> list[Candidate]:
            count = min(n, budget - self.next_index)
            candidates = [
                Candidate(
                    id=f"progress-{index}",
                    patch=RecipePatch(
                        {
                            ("campaigns", "C0", "temp_range_C"): [
                                900.0 - index,
                                950.0 - index,
                            ]
                        }
                    ),
                )
                for index in range(self.next_index, self.next_index + count)
            ]
            self.next_index += count
            return candidates

        def tell(self, results) -> None:
            self.told_batches.append(tuple(results))

    def run_case(
        name: str,
        objective_values_for: Any,
        *,
        feasible_for: Any | None = None,
    ) -> tuple[Any, ProgressStrategy]:
        strategy = ProgressStrategy()

        def scored_evaluator(
            patch: RecipePatch,
            feedstock: str,
            fidelity: str,
            *,
            profile: Mapping[str, Any],
            candidate_id: str | None = None,
            **kwargs: Any,
        ) -> ScoredResult:
            scored = _evaluator()(
                patch,
                feedstock,
                fidelity,
                profile=profile,
                candidate_id=candidate_id,
                **kwargs,
            )
            values = objective_values_for(_sequence(candidate_id))
            objectives = ObjectiveVector(
                tuple(
                    ObjectiveValue(
                        definition.metric,
                        definition.sense,
                        values[ordinal],
                        definition.units,
                        ordinal=definition.ordinal,
                    )
                    for ordinal, definition in enumerate(definitions)
                )
            )
            reference = scored.run_reference
            assert reference is not None
            product_summary = dict(reference.product_summary)
            product_summary.update(
                {
                    definition.metric: values[ordinal]
                    for ordinal, definition in enumerate(definitions)
                }
            )
            feasible = True if feasible_for is None else bool(feasible_for(_sequence(candidate_id)))
            return replace(
                scored,
                feasible=feasible,
                failure_category=(
                    None if feasible else FailureCategory.INFEASIBLE_RECIPE
                ),
                objectives=objectives,
                feasibility_margins={
                    "delivered_stream_purity": _margin(feasible=feasible)
                },
                failing_gates=(
                    () if feasible else ("delivered_stream_purity",)
                ),
                run_reference=replace(reference, product_summary=product_summary),
            )

        result = study.run(
            PROFILE,
            FEEDSTOCK,
            strategy,
            "internal-analytical",
            parallel=1,
            budget=budget,
            out_dir=tmp_path / name,
            evaluator=scored_evaluator,
        )
        return result, strategy

    stalled, stalled_strategy = run_case("scalar-stall", lambda _index: (0.0, 0.0))
    assert len(stalled.records) == 4  # First score, then three unchanged batches.
    assert len(stalled_strategy.told_batches) == len(stalled.records)

    improving, improving_strategy = run_case(
        "scalar-improves",
        lambda index: (float(index + 1), 0.0),
    )
    assert len(improving.records) == budget
    assert len(improving_strategy.told_batches) == budget

    outlier_then_improving, _ = run_case(
        "infeasible-outlier",
        lambda index: ((1.0e9, 0.0) if index == 0 else (float(index), 100.0)),
        feasible_for=lambda index: index != 0,
    )
    assert outlier_then_improving.records[0].feasible is False
    assert all(record.feasible for record in outlier_then_improving.records[1:])
    assert len(outlier_then_improving.records) == budget

    pareto_values = ((1.0, 1.0), (2.0, 3.0), (3.0, 5.0))
    pareto, pareto_strategy = run_case(
        "pareto-stall",
        lambda index: pareto_values[min(index, len(pareto_values) - 1)],
    )
    # Two frontier advances beat the stalled scalar; three repeated fronts stop it.
    assert len(pareto.records) == 6
    assert len(pareto_strategy.told_batches) == len(pareto.records)


def test_study_reuses_one_engine_worker_generation_across_batches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_pools: list[Any] = []
    submitted_pools: list[Any] = []
    original_pool_type = optimizer_pool.EngineWorkerPool
    original_submit = original_pool_type.submit

    class RecordingEngineWorkerPool(original_pool_type):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_pools.append(self)

    def record_submit(self: Any, *args: Any, **kwargs: Any) -> Any:
        submitted_pools.append(self)
        return original_submit(self, *args, **kwargs)

    monkeypatch.setattr(optimizer_pool, "EngineWorkerPool", RecordingEngineWorkerPool)
    monkeypatch.setattr(original_pool_type, "submit", record_submit)
    budget = 4
    parallel = 2
    out = tmp_path / "one-worker-generation"

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=parallel,
        budget=budget,
        out_dir=out,
        seed=7,
    )

    events = [
        json.loads(line)
        for line in (out / "study.events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    asked = [row for row in events if row["event_kind"] == "candidate_asked"]
    batch_count = len({row["batch_seq"] for row in asked})
    assert len(result.records) == budget
    # Each loop asks up to `parallel` candidates, so batches are ceil(budget / parallel).
    assert batch_count == math.ceil(budget / parallel)
    assert len(created_pools) == 1
    assert {id(pool) for pool in submitted_pools} == {id(created_pools[0])}
    assert created_pools[0]._closed


def test_study_journal_replay_fails_closed_on_strategy_state_mismatch(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-state-mismatch"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    state_path = out / "strategy_state.jsonl"
    state_rows = [
        json.loads(line)
        for line in state_path.read_text(encoding="utf-8").splitlines()
    ]
    state_rows[-1]["strategy_state"]["strategies"][0]["ask_cursor"] = 999
    state_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in state_rows),
        encoding="utf-8",
    )

    with pytest.raises(study.StudyReplayError, match="strategy_state snapshot differs"):
        study.replay_study(out)


def test_study_journal_replay_fails_closed_on_corrupt_strategy_state(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-state-corrupt"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    (out / "strategy_state.jsonl").write_text("{not-json}\n", encoding="utf-8")

    with pytest.raises(study.StudyReplayError, match="not valid JSON"):
        study.replay_study(out)


def test_study_journal_replay_relevant_projection_is_seed_deterministic(
    tmp_path: Path,
) -> None:
    def replay_relevant_jsonl(path: Path) -> list[str]:
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            row.pop("journal_metadata", None)
            row.pop("created_at", None)
            rows.append(json.dumps(row, sort_keys=True, separators=(",", ":")))
        return rows

    for name in ("a", "b"):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "random",
            "internal-analytical",
            parallel=2,
            budget=4,
            out_dir=tmp_path / name,
            seed=7,
            evaluator=_journal_cache_evaluator,
        )

    assert replay_relevant_jsonl(tmp_path / "a" / "study.events.jsonl") == (
        replay_relevant_jsonl(tmp_path / "b" / "study.events.jsonl")
    )
    assert replay_relevant_jsonl(tmp_path / "a" / "strategy_state.jsonl") == (
        replay_relevant_jsonl(tmp_path / "b" / "strategy_state.jsonl")
    )


def test_staged_journal_replay_reconstructs_beam_archive(tmp_path: Path) -> None:
    out = tmp_path / "journal-staged"
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = "journal-staged"
    profile["staged"] = {
        "beam_width": 1,
        "children_per_parent": 2,
        "allowlist": ("C0",),
        "max_backward_passes": 0,
        "joint_refine": False,
    }

    result = study.run(
        profile,
        FEEDSTOCK,
        "staged",
        "internal-analytical",
        parallel=2,
        budget=2,
        out_dir=out,
        seed=4,
        evaluator=_journal_any_id_evaluator,
    )

    replay = study.replay_study(out)

    assert [record.candidate_id for record in replay.pareto] == [
        record.candidate_id for record in result.pareto
    ]
    state_rows = [
        json.loads(line)
        for line in (out / "strategy_state.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    replay_state = dict(replay.strategy_state)
    assert state_rows[-1]["strategy_state"] == replay_state
    staged_state = replay_state["strategies"][0]
    assert staged_state["archive_ids"]
    assert staged_state["archive_cache_keys"]


def test_study_journal_replay_fails_closed_on_manifest_mismatch(tmp_path: Path) -> None:
    out = tmp_path / "journal-mismatch"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    manifest_path = out / "study.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["search_space_identity"]["bounds_digest"] = "stale-bounds"
    manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")

    with pytest.raises(study.StudyManifestMismatchError, match="bounds_digest"):
        study.replay_study(out)


def test_study_journal_replay_rejects_top_level_objectives_mismatch(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-objectives-mismatch"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    events_path = out / "study.events.jsonl"
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        if row.get("event_kind") == "candidate_evaluated":
            row["objectives"] = []
            break
    else:
        raise AssertionError("expected candidate_evaluated journal row")
    events_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )

    with pytest.raises(study.StudyReplayError, match="journal objectives mismatch"):
        study.replay_study(out)


def test_run_resume_continues_pending_asks_without_overwriting_journal(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-resume"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=2,
        budget=4,
        out_dir=out,
        seed=9,
        evaluator=_journal_cache_evaluator,
    )
    events_path = out / "study.events.jsonl"
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    rows = [
        row
        for row in rows
        if not (row["batch_seq"] == 2 and row["event_kind"] == "candidate_evaluated")
    ]
    events_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    state_path = out / "strategy_state.jsonl"
    state_rows = [
        json.loads(line)
        for line in state_path.read_text(encoding="utf-8").splitlines()
    ]
    state_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in state_rows[:-1]),
        encoding="utf-8",
    )
    provenance_path = out / "provenance.jsonl"
    provenance_path.write_text(
        "".join(provenance_path.read_text(encoding="utf-8").splitlines(True)[:2]),
        encoding="utf-8",
    )

    resumed = study.load_study_resume_state(out)

    assert len(resumed.records) == 2
    assert [candidate.id for candidate in resumed.pending_candidates] == [
        "random-9-000002",
        "random-9-000003",
    ]
    with pytest.raises(study.StudyReplayError, match="without recorded tell"):
        study.replay_study(out)

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=2,
        budget=4,
        out_dir=out,
        seed=9,
        evaluator=_journal_cache_evaluator,
    )
    final_rows = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
    ]

    assert len(result.records) == 4
    assert [row["event_seq"] for row in final_rows] == list(range(1, 9))
    assert [row["event_kind"] for row in final_rows].count("candidate_asked") == 4
    assert [row["event_kind"] for row in final_rows].count("candidate_evaluated") == 4
    assert [row["event_kind"] for row in final_rows if row["batch_seq"] == 2] == [
        "candidate_asked",
        "candidate_asked",
        "candidate_evaluated",
        "candidate_evaluated",
    ]


def test_run_completed_resume_preserves_existing_provenance_rows(
    tmp_path: Path,
) -> None:
    out = tmp_path / "completed-resume"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    provenance_path = out / "provenance.jsonl"
    before_text = provenance_path.read_text(encoding="utf-8")
    before_rows = _read_provenance(out)
    assert before_rows
    for name in ("study.summary.json", "pareto.json", "search_provenance.json"):
        assert "evaluation_coverage" not in json.loads((out / name).read_text())
    assert all(row["cache_hit"] is False for row in before_rows)

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )

    assert len(result.records) == 2
    assert provenance_path.read_text(encoding="utf-8") == before_text
    assert _read_provenance(out) == before_rows


def test_study_journal_replay_fails_closed_on_out_of_order_events(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-order"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    events_path = out / "study.events.jsonl"
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    rows[0], rows[1] = rows[1], rows[0]
    events_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )

    with pytest.raises(study.StudyReplayError, match="event_seq must be strictly increasing"):
        study.replay_study(out)


def test_study_journal_replay_fails_closed_on_tell_before_ask(
    tmp_path: Path,
) -> None:
    out = tmp_path / "journal-tell-before-ask"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        parallel=1,
        budget=1,
        out_dir=out,
        seed=7,
        evaluator=_journal_cache_evaluator,
    )
    events_path = out / "study.events.jsonl"
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    ask = rows[0]
    tell = rows[1]
    tell["event_seq"] = 1
    ask["event_seq"] = 2
    events_path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in (tell, ask)),
        encoding="utf-8",
    )

    with pytest.raises(study.StudyReplayError, match="appears before its ask"):
        study.replay_study(out)


def test_strategy_manifest_matching_hard_fail_vs_warn_split(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        out = _write_save_format_artifacts(tmp_path, monkeypatch)
    manifest = json.loads((out / "study.manifest.json").read_text(encoding="utf-8"))

    staged_manifest = copy.deepcopy(manifest)
    staged_manifest["strategy"]["class"] = "StagedStrategy"
    staged_manifest["strategy"]["name"] = "StagedStrategy"
    staged_manifest["sampler_name"] = "not-the-active-sampler"
    with pytest.raises(study.StudyManifestMismatchError, match="sampler mismatch"):
        study._assert_replay_manifest_current(
            staged_manifest,
            schema=RecipeSchema(),
            search_space_identity=staged_manifest["search_space_identity"],
        )

    optuna_manifest = copy.deepcopy(manifest)
    optuna_manifest["strategy"]["class"] = "OptunaTPEStrategy"
    optuna_manifest["strategy"]["name"] = "OptunaTPEStrategy"
    optuna_manifest["optuna_version"] = "old-optuna"
    with pytest.raises(study.StudyManifestMismatchError, match="Optuna mismatch"):
        study._assert_replay_manifest_current(
            optuna_manifest,
            schema=RecipeSchema(),
            search_space_identity=optuna_manifest["search_space_identity"],
        )


@pytest.mark.serial  # red under -n auto trains 11-12, green -n0 serial rerun 2026-08-02, timeout/subprocess-timing class
@pytest.mark.xdist_group("serial")
def test_write_empty_artifacts_synthesizes_aborted_ledgers_from_cache(
    tmp_path: Path,
) -> None:
    out = tmp_path / "aborted-with-cache"
    out.mkdir()
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = "aborted-scope-a"
    profile["run"] = {
        **profile["run"],
        # Data digests are provenance-only under the two-level cache contract.
        # Use a behavior-bearing geometry input to exercise scope selection.
        "lab_overlay_scope": {
            "effective_exposed_area_m2": 1.0,
            "area_basis": "explicit_test_fixture",
        },
    }
    config = study.StudyConfig(
        profile=profile,
        feedstock=FEEDSTOCK,
        strategy="random",
        fidelity="internal-analytical",
        budget=3,
        parallel=1,
        out_dir=out,
        seed=2,
    )
    spec = _spec(
        RecipePatch({}),
        FEEDSTOCK,
        "internal-analytical",
        profile,
        physics_constraints_from_profile(profile),
    )
    store = ResultStore(out / "cache.sqlite")

    def store_cached_result(
        spec: EvalSpec,
        *,
        candidate_id: str,
        oxygen_kg: float,
        created_at: str,
    ) -> None:
        store.store(
            spec,
            ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=True,
                objectives=ObjectiveVector(
                    (
                        ObjectiveValue(
                            "oxygen_kg", "maximize", oxygen_kg, "kg", ordinal=0
                        ),
                        ObjectiveValue(
                            ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
                            "minimize",
                            2.0,
                            "kWh",
                            ordinal=1,
                        ),
                    )
                ),
                feasibility_margins={"delivered_stream_purity": _margin()},
                run_reference=_run_reference(
                    status="ok",
                    trace={
                        "backend_name": "alphamelts",
                        "backend_status": "ok",
                        "backend_authoritative": True,
                        "evidence_class": "melts",
                        "cache_state": "live_fill",
                        "mass_closure": {
                            "status": "closed",
                            "mass_balance_error_pct": 0.0,
                        },
                    },
                    product_summary={
                        "oxygen_kg": oxygen_kg,
                        "mass_closure": {
                            "status": "closed",
                            "mass_balance_error_pct": 0.0,
                        },
                    },
                    backend_name="alphamelts",
                    backend_status="ok",
                    backend_authoritative=True,
                    evidence_class="melts",
                ),
            ),
            created_at=created_at,
        )

    store_cached_result(
        spec,
        candidate_id="cached-candidate",
        oxygen_kg=25.0,
        created_at="2026-07-07T00:00:00Z",
    )
    other_scope = replace(
        spec,
        effective_exposed_area_m2=2.0,
    )
    store_cached_result(
        other_scope,
        candidate_id="wrong-scope-candidate",
        oxygen_kg=99.0,
        created_at="2026-07-07T00:00:01Z",
    )

    study._write_empty_artifacts(
        out,
        profile=profile,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(profile),
        failure_counts={},
        config=config,
    )

    summary = json.loads((out / "study.summary.json").read_text(encoding="utf-8"))
    pareto = json.loads((out / "pareto.json").read_text(encoding="utf-8"))
    leaderboard_rows = list(csv.DictReader((out / "leaderboard.csv").open()))
    assert summary["study_status"] == "aborted"
    assert summary["evaluated"] == 1
    assert summary["winner"] is None
    assert summary["products_source"] == "none"
    assert summary["products"] is None
    assert pareto["status"] == "aborted"
    assert pareto["winner_candidate_id"] is None
    assert [row["candidate_id"] for row in leaderboard_rows] == ["cached-candidate"]


def test_write_empty_artifacts_synthesizes_aborted_save_sidecars(tmp_path: Path) -> None:
    out = tmp_path / "aborted"
    out.mkdir()
    config = study.StudyConfig(
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        strategy="random",
        fidelity="internal-analytical",
        budget=3,
        parallel=1,
        out_dir=out,
        seed=2,
    )

    study._write_empty_artifacts(
        out,
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(PROFILE),
        failure_counts={"no_candidates": 1},
        config=config,
    )

    summary = json.loads((out / "study.summary.json").read_text(encoding="utf-8"))
    manifest = json.loads((out / "study.manifest.json").read_text(encoding="utf-8"))
    assert summary["study_status"] == "aborted"
    assert summary["products_source"] == "none"
    assert summary["products"] is None
    assert manifest["study_status"] == "aborted"
    assert (out / "study.profile.yaml").is_file()
def _assert_candidate_pressure_pairs_valid(candidates: list[Any]) -> None:
    schema = RecipeSchema()
    c2a_pairs = schema.C2A_STAGED_STAGE_PRESSURE_TOTAL_BY_PO2
    pressure_pairs = tuple(schema.PRESSURE_COUPLED_DEFAULT_PAIRS) + tuple(
        c2a_pairs.items()
    )
    for candidate in candidates:
        for po2_path, total_path in pressure_pairs:
            if po2_path not in candidate.patch.values or total_path not in candidate.patch.values:
                continue
            po2 = candidate.patch.values[po2_path]
            total = candidate.patch.values[total_path]
            if po2_path in c2a_pairs:
                mode_path = po2_path[:-1] + ("gas_cover_mode",)
                mode = candidate.patch.values.get(mode_path, "pn2_sweep")
                if mode == "pn2_sweep":
                    assert po2 < total, (
                        candidate.id,
                        ".".join(po2_path),
                        po2,
                        ".".join(total_path),
                        total,
                        ".".join(mode_path),
                        mode,
                    )
                    continue
            assert po2 <= total, (
                candidate.id,
                ".".join(po2_path),
                po2,
                ".".join(total_path),
                total,
            )


def _pressure_feasible_scored(candidate: Any) -> ScoredResult:
    spec = _spec(candidate.patch, FEEDSTOCK, "internal-analytical", PROFILE)
    objectives = ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", 10.0, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", 2.0, "kWh", ordinal=1),
        )
    )
    return ScoredResult(
        candidate_id=candidate.id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(status="ok", trace={"backend_status": "ok"}),
    )


def _joint_refine_pressure_strategy(schema: RecipeSchema) -> StagedStrategy:
    profile = {
        **PROFILE,
        "staged": {
            "beam_width": 1,
            "children_per_parent": 4,
            "allowlist": ("C2A_staged",),
            "joint_refine": True,
            "max_backward_passes": 0,
            "topology": {"path_ab": "A_staged", "branch": "two", "c6": False},
        },
    }
    strategy = StagedStrategy(schema, seed=0, objective_profile=profile)
    while True:
        candidates = strategy.ask(64)
        if not candidates:
            break
        strategy.tell([(candidate, _pressure_feasible_scored(candidate)) for candidate in candidates])
    assert strategy.joint_refine() is True
    return strategy


@pytest.mark.parametrize(
    ("name", "factory", "draws"),
    (
        ("random", lambda schema: RandomStrategy(schema, seed=23), 128),
        (
            "morris",
            lambda schema: MorrisScreenStrategy(schema, seed=23, num_trajectories=16),
            10_000,
        ),
        (
            "tpe",
            lambda schema: OptunaTPEStrategy(
                schema,
                seed=23,
                objective_profile=PROFILE,
            ),
            64,
        ),
        (
            "nsga2",
            lambda schema: OptunaNSGA2Strategy(
                schema,
                seed=23,
                objective_profile=PROFILE,
            ),
            64,
        ),
        ("staged_joint_refine", _joint_refine_pressure_strategy, 64),
    ),
)
def test_strategy_ask_paths_emit_pressure_feasible_candidates(
    name: str,
    factory: Any,
    draws: int,
) -> None:
    schema = RecipeSchema()
    try:
        strategy = factory(schema)
    except ImportError as exc:
        pytest.skip(str(exc))
    count = min(draws, getattr(strategy, "plan_length", draws))

    candidates = strategy.ask(count)

    assert candidates, name
    _assert_candidate_pressure_pairs_valid(candidates)


def _stale_melt_target_profile() -> dict[str, Any]:
    # C2A does not claim this residual melt. C2B's CMAS_glass does. The stale
    # refusal under test is the purity gate, which runs only if the objective
    # is still eligible. Copy run so the shared PROFILE stays C2A.
    profile = {
        **PROFILE,
        "profile_id": "stale-melt-target-profile",
        "constraints": {"gates": ["delivered_stream_purity"]},
        "objectives": [
            {
                "type": "composition_target",
                "id": "stale-profile-target",
                "metric": "composition_target:stale-profile-target",
                "sense": "maximize",
                "units": "score_0_1",
                "weight": 1.0,
                "rationale": "test stale-profile refusal",
                "target": {
                    "pool": "residual_rump_at_stop",
                    "species_vector": {"Ca": "retain"},
                    "composition_window": {
                        "pool": "residual_rump_at_stop",
                        "basis": "oxide_wt_pct",
                        "mode": "hard_window",
                        "oxides": {"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
                    },
                    "maturity": {"mode": "campaign_hours", "campaign": "C2B", "hours": 24},
                    "constraints": {"furnace_T_max_C": "profile_or_study_constraint"},
                    "score_weights": {"extraction": 0.0, "composition": 1.0},
                },
            }
        ],
    }
    profile["run"] = {**PROFILE["run"], "campaign": "C2B"}
    return profile


def _stored_rows(out_dir: Path) -> list[ScoredResult]:
    spec = _scope_spec()
    store = ResultStore(
        out_dir / "cache.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    return store.query(FEEDSTOCK, profile_id=spec.profile_id, fidelity=spec.fidelity)


def _read_provenance(out_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (out_dir / "provenance.jsonl").read_text().splitlines()]


def _sso2_objective_profile(profile_id: str) -> dict[str, Any]:
    return {
        **PROFILE,
        "profile_id": profile_id,
        "objectives": [
            {
                "metric": "sso2_pn2_fe_drain_silica",
                "sense": "maximize",
                "units": "score_0_1",
                "weight": 1.0,
                "rationale": "test SSO-2 evidence projection",
            }
        ],
    }


def test_study_record_and_journal_bound_large_shared_coating_authority(
    tmp_path: Path,
) -> None:
    from optimizer_fixtures import large_coating_margin
    from simulator.optimize.sso2_evidence import _gate_margin_payload

    metric = "sso2_pn2_fe_drain_silica"
    margin = large_coating_margin(200)
    authority = margin.status_payload["sticking_alpha_authority"]
    candidate = Candidate("large-coating-candidate", RecipePatch({}))
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.0, "score_0_1"),),
        evidence={metric: _gate_margin_payload(margin)},
    )
    scored = ScoredResult(
        candidate_id=candidate.id,
        eval_spec=None,
        cache_key="large-coating-cache-key",
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        objectives=objectives,
        feasibility_margins={"coating": margin},
        failing_gates=("coating",),
    )
    record = study._to_record(candidate, scored, cache_hit=False)
    record_payload = study._record_payload(record, RecipeSchema(), PROFILE)
    record_bytes = len(study._json_dump_value(record_payload).encode("utf-8"))
    authority_bytes = len(json.dumps(
        authority, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    record_count = 400
    one_payload_bound = 2 * authority_bytes + record_count * 1024
    assert record_bytes < one_payload_bound

    store = ResultStore(tmp_path / "journal-cache.sqlite")
    event_path = tmp_path / "study.events.jsonl"
    events = study._LockedLineWriter(event_path, "w", store)
    strategy_state = study._LockedLineWriter(
        tmp_path / "strategy_state.jsonl", "w", store
    )
    events.initialize()
    journal = study._StudyJournalWriter(
        events,
        strategy_state,
        schema=RecipeSchema(),
        strategy_name="random",
    )
    journal.write_tell(
        batch_seq=0,
        ask_seq=0,
        candidate=candidate,
        scored=scored,
        source_scored=scored,
        cache_hit=False,
    )
    event_text = event_path.read_text(encoding="utf-8")
    event = json.loads(event_text)
    serialized_payloads = (
        event["objectives"],
        event["feasibility_margins"],
        event["scored_result"]["objectives"],
        event["scored_result"]["feasibility_margins"],
    )
    assert all(
        len(study._json_dump_value(payload).encode("utf-8")) < one_payload_bound
        for payload in serialized_payloads
    )
    assert len(event_text.encode("utf-8")) < (
        4 * authority_bytes + 4 * record_count * 1024
    )


def test_sso2_objective_evidence_projects_reader_failure_without_field_collision(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    profile = _sso2_objective_profile("sso2-study-test")
    spec = _spec(RecipePatch({}), FEEDSTOCK, "internal-analytical", profile)
    evidence = {
        "reader": metric,
        "status": "wall_coating_failed",
        "status_reason": "wall coating failed",
        "consumed_fields": (
            "delivered_stream_purity.margin",
            "fe_tap.Fe_kg",
        ),
        "score": 0.0,
        "evidence": {
            "status": "available",
            "status_reason": "",
            "certified_sso_r_surface": {
                "dose_species": "Na",
                "declared_pN2_mbar": 99.99,
                "source": "quoted \"surface\", line\nnext",
            },
            "fe_tap": {
                "status": "available",
                "status_reason": "",
            },
            "wall_coating": {
                "status": "wall_coating_failed",
                "status_reason": "liner failed",
            },
        },
    }
    scored = ScoredResult(
        candidate_id="sso2-candidate",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (ObjectiveValue(metric, "maximize", 0.0, "score_0_1", ordinal=0),),
            evidence={metric: evidence},
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        failing_gates=(),
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
        ),
    )

    record = study._to_record(
        Candidate("sso2-candidate", RecipePatch({})),
        scored,
        cache_hit=True,
    )
    summary = record.trace_summary["sso2_objective_evidence"]
    assert summary["status"] == "wall_coating_failed"
    assert summary["status_reason"] == "wall coating failed"
    assert summary["evidence_status"] == "available"
    assert summary["consumed_fields"] == [
        "delivered_stream_purity.margin",
        "fe_tap.Fe_kg",
    ]
    assert summary["certified_sso_r_surface"]["dose_species"] == "Na"

    leaderboard_path = tmp_path / "leaderboard.csv"
    study._write_leaderboard(
        leaderboard_path,
        (record,),
        (record,),
        record,
        study.objective_definitions(profile),
        RecipeSchema(),
        profile=profile,
    )
    row = next(csv.DictReader(leaderboard_path.open(encoding="utf-8")))

    assert row["sso2_reader_status"] == "wall_coating_failed"
    assert row["sso2_reader_status_reason"] == "wall coating failed"
    assert json.loads(row["sso2_consumed_fields_json"]) == [
        "delivered_stream_purity.margin",
        "fe_tap.Fe_kg",
    ]
    certified_surface = json.loads(row["sso2_certified_surface_json"])
    assert certified_surface["dose_species"] == "Na"
    assert certified_surface["source"] == "quoted \"surface\", line\nnext"


class _Sso2AbsenceLedger:
    registry = {}
    transitions = (SimpleNamespace(name="native_fe_saturation_split"),)

    def kg_by_account(self, account: str | None = None) -> dict[str, dict[str, float]] | dict[str, float]:
        balances = {
            "terminal.drain_tap_material": {},
            "process.metal_phase": {"Fe": 1.0},
        }
        if account is None:
            return {key: dict(value) for key, value in balances.items()}
        return dict(balances.get(account, {}))

    def project_account_kg(self, account: str) -> dict[str, float]:
        return {
            species: float(kg)
            for species, kg in self.kg_by_account(account).items()
            if float(kg) > 0.0
        }


class _Sso2AbsenceSim:
    def __init__(self, snapshots: tuple[Any, ...]) -> None:
        self.atom_ledger = _Sso2AbsenceLedger()
        self.species_formula_registry = {}
        self.train = SimpleNamespace(
            stages=(
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={"SiO": 1.0}),
            )
        )
        self.record = SimpleNamespace(
            feedstock_key=FEEDSTOCK,
            batch_mass_kg=1000.0,
            additives_kg={},
            snapshots=snapshots,
            total_hours=1,
        )
        self.melt = SimpleNamespace(hour=1)
        self.energy_electrical_plus_evaporation_cumulative_kWh = 1.0

    def product_ledger(self) -> dict[str, float]:
        return {}

    def _terminal_rump_by_species(self) -> dict[str, float]:
        return {}

    def _oxygen_terminal_partition_kg(self) -> dict[str, float]:
        return {"stored": 0.0, "vented": 0.0, "total": 0.0}


def _sso2_absent_tap_run_execution() -> SimpleNamespace:
    native_partition = {
        "native_fe_source_account": "process.cleaned_melt",
        "native_fe_split_commit_status": "ok",
        "native_fe_pool_mol": 1.0,
        "native_fe_tap_mol": 1.0,
        "native_fe_vapor_mol": 0.0,
    }
    snapshot = SimpleNamespace(
        hour=1,
        mass_balance_error_pct=0.0,
        fe_redox_split={"native_fe_partition": native_partition},
    )
    snapshots = (snapshot,)
    trace = SimpleNamespace(
        snapshots=snapshots,
        condensed_by_stage_species_delta=({(3, "SiO"): 1.0},),
        wall_deposit_by_segment_species_delta=({},),
        wall_zone_by_segment={},
    )
    return SimpleNamespace(
        simulator=_Sso2AbsenceSim(snapshots),
        snapshots=snapshots,
        trace=trace,
    )


def _stored_sso2_record(
    tmp_path: Path,
    *,
    profile_id: str,
    objectives: ObjectiveVector,
) -> study.StudyRecord:
    profile = _sso2_objective_profile(profile_id)
    spec = _spec(RecipePatch({}), FEEDSTOCK, "internal-analytical", profile)
    scored = ScoredResult(
        candidate_id=f"{profile_id}-candidate",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        failing_gates=(),
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
        ),
    )
    store = ResultStore(
        tmp_path / f"{profile_id}.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(spec, scored, created_at="2026-07-06T00:00:00Z")
    loaded = store.fetch(cache_key(spec))
    assert loaded is not None
    return study._to_record(
        Candidate(f"{profile_id}-candidate", RecipePatch({})),
        loaded,
        cache_hit=True,
    )


def test_sso2_missing_tap_evidence_chains_through_store_to_leaderboard(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    profile = _sso2_objective_profile("sso2-missing-tap")
    objectives = compute_objectives(profile, _sso2_absent_tap_run_execution())
    assert objectives.evidence[metric]["status"] == "missing_fe_tap_evidence"

    record = _stored_sso2_record(
        tmp_path,
        profile_id="sso2-missing-tap",
        objectives=objectives,
    )
    summary = record.trace_summary["sso2_objective_evidence"]
    assert summary["status"] == "missing_fe_tap_evidence"
    assert "terminal.drain_tap_material kg evidence is absent" in summary["status_reason"]
    assert summary["fe_tap"]["Fe_kg"] is None

    leaderboard_path = tmp_path / "missing-tap-leaderboard.csv"
    study._write_leaderboard(
        leaderboard_path,
        (record,),
        (record,),
        record,
        study.objective_definitions(profile),
        RecipeSchema(),
        profile=profile,
    )
    row = next(csv.DictReader(leaderboard_path.open(encoding="utf-8")))
    assert row["sso2_reader_status"] == "missing_fe_tap_evidence"
    assert "terminal.drain_tap_material kg evidence is absent" in row[
        "sso2_reader_status_reason"
    ]


def test_sso2_legacy_row_without_evidence_reads_as_evidence_absent(tmp_path) -> None:
    metric = "sso2_pn2_fe_drain_silica"
    profile = _sso2_objective_profile("sso2-legacy-no-evidence")
    record = _stored_sso2_record(
        tmp_path,
        profile_id="sso2-legacy-no-evidence",
        objectives=ObjectiveVector(
            (ObjectiveValue(metric, "maximize", 0.25, "score_0_1", ordinal=0),)
        ),
    )
    summary = record.trace_summary["sso2_objective_evidence"]
    assert summary == {
        "reader": metric,
        "status": "evidence_absent",
        "status_reason": "stored objective row has no SSO-2 evidence payload",
        "consumed_fields": [],
    }

    leaderboard_path = tmp_path / "legacy-leaderboard.csv"
    study._write_leaderboard(
        leaderboard_path,
        (record,),
        (record,),
        record,
        study.objective_definitions(profile),
        RecipeSchema(),
        profile=profile,
    )
    row = next(csv.DictReader(leaderboard_path.open(encoding="utf-8")))
    assert row["sso2_reader_status"] == "evidence_absent"
    assert row["sso2_certified_surface_json"] == "{}"


def _evaluator(
    *,
    infeasible: set[int] | None = None,
    engine_bug: set[int] | None = None,
    out_of_domain: set[int] | None = None,
    earned_rump_ood: set[int] | None = None,
    non_finite_payload: set[int] | None = None,
    invalid_recipe: set[int] | None = None,
):
    bad = infeasible or set()
    aborts = engine_bug or set()
    domain_rejects = out_of_domain or set()
    earned_rump_domain = earned_rump_ood or set()
    non_finite = non_finite_payload or set()
    invalid = invalid_recipe or set()

    def evaluate_patch(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        index = _sequence(candidate_id)
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        if index in aborts:
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=False,
                failure_category=FailureCategory.ENGINE_BUG,
                feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
                failing_gates=("delivered_stream_purity",),
                run_reference=_run_reference(
                    status="failed",
                    trace={"backend_status": "diagnostic_stub", "snapshots": ["heavy"]},
                ),
            )
        if index in domain_rejects:
            crash_point = {
                "temperature_C": 865.0,
                "pressure_bar": 1.0e-6,
                "fO2_log": -9.0,
                "composition_wt_pct": {"SiO2": 55.0, "CaO": 45.0},
                "composition_mol": {"SiO2": 1.0, "CaO": 1.0},
            }
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=False,
                failure_category=FailureCategory.OUT_OF_DOMAIN,
                feasibility_margins={"backend_domain": GateMargin(
                    gate="backend_domain",
                    feasible=False,
                    margin=-1.0,
                    threshold=_threshold(),
                    observed=0.0,
                    detail="test alphamelts domain rejection",
                )},
                failing_gates=("backend_domain",),
                run_reference=_run_reference(
                    status="ok",
                    trace={
                        "backend_status": "out_of_domain",
                        "backend_diagnostics": {
                            "backend_status": "out_of_domain",
                            "out_of_domain_crash_point": crash_point,
                        },
                        "out_of_domain_crash_point": crash_point,
                        "rump_terminal": {
                            "status": "not_earned",
                            "reason": "kernel_liquidus_disagree",
                            "liquid_fraction": 0.5,
                            "solidus_T_C": 900.0,
                            "T_crash_C": 865.0,
                        },
                        "terminal_rump_by_species_kg": {"CaO": 2.0},
                        "snapshots": ["heavy"],
                    },
                    backend_status="out_of_domain",
                ),
            )
        if index in earned_rump_domain:
            objectives = ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
                )
            )
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=True,
                objectives=objectives,
                feasibility_margins={"delivered_stream_purity": _margin()},
                run_reference=_run_reference(
                    status="ok",
                    trace={
                        "backend_status": "out_of_domain",
                        "backend_authoritative": True,
                        "backend_status_reason": "earned_terminal_rump_out_of_domain",
                        "rump_terminal": {"status": "earned"},
                        "terminal_rump_by_species_kg": {"CaO": 2.0},
                        "snapshots": [{"mass_balance_error_pct": 0.0}],
                    },
                    product_summary={
                        "oxygen_kg": 10.0 + index,
                        "mass_closure": {
                            "status": "closed",
                            "mass_balance_error_pct": 0.0,
                        },
                    },
                    backend_status="out_of_domain",
                    backend_authoritative=True,
                    backend_status_reason="earned_terminal_rump_out_of_domain",
                ),
                notes=("backend_status=out_of_domain",),
            )
        if index in non_finite:
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=False,
                failure_category=FailureCategory.NON_FINITE_PAYLOAD,
                feasibility_margins={
                    "non_finite_payload": GateMargin(
                        gate="non_finite_payload",
                        feasible=False,
                        margin=-1.0,
                        threshold=_threshold(),
                        observed=1.0,
                        detail="test PT-0 non-finite payload",
                    )
                },
                failing_gates=("non_finite_payload",),
                run_reference=_run_reference(
                    status="failed",
                    error_message="PT0NonFinitePayload: $.SCSS_ppm inf",
                    trace={"backend_status": "ok", "snapshots": ["heavy"]},
                    backend_status="ok",
                ),
                notes=("CALC_BUG: PT-0 payload contained a non-finite derived value",),
            )
        if index in invalid:
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=False,
                failure_category=FailureCategory.INVALID_RECIPE,
                feasibility_margins={
                    "inventory_overdraw": GateMargin(
                        gate="inventory_overdraw",
                        feasible=False,
                        margin=-0.125,
                        threshold=_threshold(),
                        observed=0.125,
                        detail="test inventory overdraw",
                    )
                },
                failing_gates=("inventory_overdraw",),
                run_reference=_run_reference(
                    status="failed",
                    error_message="ProposalRejected: balance would be -0.125 kg",
                    trace={"backend_status": "ok", "snapshots": ["heavy"]},
                    backend_status="ok",
                ),
                notes=("overdraw_kg=0.125",),
            )
        if index in bad:
            return ScoredResult(
                candidate_id=candidate_id,
                eval_spec=spec,
                cache_key=cache_key(spec),
                feasible=False,
                failure_category=FailureCategory.INFEASIBLE_RECIPE,
                feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
                failing_gates=("delivered_stream_purity",),
                run_reference=_run_reference(
                    status="ok",
                    trace={"backend_status": "diagnostic_stub", "snapshots": ["heavy"]},
                ),
            )
        objectives = ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
            )
        )
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=objectives,
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "oxygen_kg": 10.0 + index,
                    "mass_closure": {
                        "status": "closed",
                        "mass_balance_error_pct": 0.0,
                    },
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    return evaluate_patch


def _seed_safe_certified_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    seed_bonus = 100.0 if candidate_id and "seed" in candidate_id else 0.0
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 10.0 + seed_bonus, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", 5.0, "kWh", ordinal=1),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "per_hour_summary": [{"reduced_real_cache_state": "cached_exact"}],
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "oxygen_kg": 10.0 + seed_bonus,
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                },
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def _write_prior_warm_start_run(
    out_dir: Path,
    patch: RecipePatch,
    *,
    profile_payload: Mapping[str, Any] = PROFILE,
    candidate_id: str = "prior-winner",
) -> ScoredResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    schema = RecipeSchema()
    profile = study.resolve_profile(
        profile_payload,
        expected_feedstock=FEEDSTOCK,
        schema=schema,
    )
    scored = _seed_safe_certified_evaluator(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        profile=profile,
        candidate_id=candidate_id,
        constraints=study._constraints_for_profile(profile),
    )
    ResultStore(out_dir / "cache.sqlite").store(
        scored.eval_spec,
        scored,
        created_at="2026-07-07T00:00:00Z",
    )
    record = study._to_record(
        Candidate(
            id=candidate_id,
            patch=patch,
            metadata={"proposal_source": "sobol", "strategy": "test"},
        ),
        scored,
        cache_hit=False,
    )
    study._write_artifacts(
        out_dir,
        profile=profile,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(PROFILE),
        pareto=(record,),
        leaderboard=(record,),
        winner=record,
        schema=schema,
        failure_counts={},
        search_space_identity=study._search_space_identity(
            schema,
            profile_pinned_paths=(),
            cli_pinned_paths=(),
        ),
    )
    return scored


# One-candidate-times-out timing budget. THIRD setting of these numbers, and the
# first derived from a measurement rather than multiplied.
#
# History: 20 s sleep / 2.0 s wall -> both candidates timed out under load
# (t-419, 2026-07-25). Raised 5x to 30 s / 10.0 s. STILL FAILING the same way in
# both of the last two full-suite runs, as `AttributeError: 'NoneType' object
# has no attribute 'candidate_id'` -- which is this failure wearing a different
# hat, because when BOTH candidates time out the study correctly returns
# winner=None with COMPLETED_NO_FEASIBLE_WINNER_STATUS and the test derefs it.
# Production is right; the bounds are wrong. A fourth blind multiply is not the
# fix.
#
# Derived instead, from measured numbers:
#   the OK candidate's real eval           ~1-2 s idle (measured, this file's
#                                          own prior comment)
#   measured CI inflation on this suite    1.6-3.4x under 24-way xdist
#                                          self-contention (2026-08-29 sweep)
#   => worst-case contended OK eval        ~7 s
#   EVAL_WALL = 30 s                       >4x that, so the OK candidate has
#                                          room it can no longer plausibly lose
#   SLOW_SLEEP = 120 s                     4x EVAL_WALL, so candidate 0 is still
#                                          sleeping when its wall fires -- the
#                                          constraint is bounded on this side
#                                          too, and a sleep BELOW the wall would
#                                          silently stop testing the timeout
#   test wall = 150 s                      idle duration is EVAL_WALL (waiting
#                                          candidate 0 out) + ~7 + ~10 pool
#                                          spawn ~= 47 s; 150 is >3x, and stays
#                                          under the 300 s global default so no
#                                          suite-shape roster entry is needed
#
# Cost: the test goes from ~22 s to ~47 s idle. It is currently red in every
# run, so it contributes nothing today; 25 s buys a test that actually reports.
_SLOW_FIRST_EVAL_WALL_S = 30.0
_SLOW_FIRST_SLEEP_S = 120.0


def _slow_first_then_ok_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    if _sequence(candidate_id) == 0:
        # Must OUTLAST the caller's eval wall, so exactly one candidate times
        # out. See the derivation above _SLOW_FIRST_EVAL_WALL_S.
        time.sleep(_SLOW_FIRST_SLEEP_S)
    return _evaluator()(patch, feedstock, fidelity, profile=profile, candidate_id=candidate_id, **kwargs)


class _SingleCandidateStrategy:
    name = "single"
    seed = 0

    def __init__(self, patch: RecipePatch | None = None) -> None:
        self._pending = [study.Candidate(id="single-000000", patch=patch or RecipePatch({}))]

    def ask(self, n: int) -> list[study.Candidate]:
        batch = self._pending[:n]
        self._pending = self._pending[n:]
        return batch

    def tell(self, results) -> None:
        return None


def test_study_write_lock_is_not_held_during_solve(tmp_path) -> None:
    out_dir = tmp_path / "slow-solve"
    constraints = physics_constraints_from_profile(PROFILE)
    store = ResultStore(
        out_dir / "cache.sqlite",
        busy_timeout_ms=1000,
        write_lock_path=out_dir / ".study-results.write.lock",
        write_lock_timeout_ms=1000,
    )
    solve_entered = out_dir / "solve-entered"
    release_solve = out_dir / "release-solve"
    failures: list[BaseException] = []

    def slow_evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        solve_entered.write_text("entered\n", encoding="utf-8")
        deadline = time.monotonic() + 5
        while not release_solve.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not release_solve.exists():
            raise TimeoutError("test slow solve was not released")
        return _evaluator()(
            patch,
            feedstock,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            **kwargs,
        )

    def run_study() -> None:
        try:
            study.run(
                PROFILE,
                FEEDSTOCK,
                _SingleCandidateStrategy(),
                "internal-analytical",
                parallel=1,
                budget=1,
                out_dir=out_dir,
                evaluator=slow_evaluator,
                result_store=store,
                constraints=constraints,
            )
        except BaseException as exc:  # pragma: no cover - asserted by parent thread
            failures.append(exc)

    thread = threading.Thread(target=run_study)
    thread.start()
    deadline = time.monotonic() + 5
    while not solve_entered.exists() and time.monotonic() < deadline:
        if failures:
            break
        time.sleep(0.01)
    assert solve_entered.exists(), failures

    patch = RecipePatch({})
    spec = _spec(patch, FEEDSTOCK, "internal-analytical", PROFILE, constraints)
    direct_scored = _evaluator()(
        patch,
        FEEDSTOCK,
        "internal-analytical",
        profile=PROFILE,
        candidate_id="direct-000000",
        constraints=constraints,
    )
    started = time.perf_counter()
    store.store(spec, direct_scored, created_at="direct")
    elapsed = time.perf_counter() - started

    release_solve.write_text("release\n", encoding="utf-8")
    thread.join(timeout=5)

    assert elapsed < 0.8
    assert not thread.is_alive()
    assert failures == []
    loaded = store.lookup(spec)
    assert loaded is not None
    assert loaded.candidate_id == "single-000000"


class _FixedCandidateStrategy:
    name = "fixed"
    seed = 0

    def __init__(self, candidates: tuple[Candidate, ...]) -> None:
        self._pending = list(candidates)

    def ask(self, n: int) -> list[Candidate]:
        batch = self._pending[:n]
        self._pending = self._pending[n:]
        return batch

    def tell(self, results) -> None:
        return None


class _ClosedLoopLedger:
    registry = {}

    def __init__(self, cleaned_melt: Mapping[str, float]) -> None:
        self._balances = {"process.cleaned_melt": dict(cleaned_melt)}

    def mol_by_account(self, account: str | None = None):
        if account is None:
            return {key: dict(value) for key, value in self._balances.items()}
        return dict(self._balances.get(account, {}))

    def kg_by_account(self, account: str | None = None):
        return {}


class _ClosedLoopSim:
    def __init__(self, snapshots: tuple[object, ...], configured_hours: int) -> None:
        self.atom_ledger = _ClosedLoopLedger({"SiO2": 1.0, "CaO": 1.0})
        self.train = SimpleNamespace(
            stages=(
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={}),
                SimpleNamespace(collected_kg={}),
            )
        )
        self.record = SimpleNamespace(
            feedstock_key=FEEDSTOCK,
            batch_mass_kg=1000.0,
            additives_kg={},
            snapshots=snapshots,
            total_hours=configured_hours,
            cost_rollup={
                "run_input_cost": {
                    "allocation_status": "allocated_by_product_mass",
                    "owner_ratify_money_projection": 10.0,
                }
            },
        )
        self.melt = SimpleNamespace(hour=configured_hours)
        self.energy_electrical_plus_evaporation_cumulative_kWh = 1.0

    def product_ledger(self) -> dict[str, float]:
        return {}

    def _terminal_rump_by_species(self) -> dict[str, float]:
        return {"SiO2": 50.0, "CaO": 50.0}

    def _oxygen_terminal_partition_kg(self) -> dict[str, float]:
        return {
            "stored": 0.0,
            "vented": 0.0,
            "total": 0.0,
            "mre_anode_stored": 0.0,
        }


class _ClosedLoopTapExecutor:
    def __init__(self) -> None:
        self.durations: list[int] = []

    def execute(self, config: object) -> object:
        configured_hours = int(getattr(config, "hours", 3))
        duration = self._duration_from_config(config, configured_hours)
        self.durations.append(duration)
        snapshots = _closed_loop_snapshots()[:duration]
        return _closed_loop_run(snapshots, configured_hours=configured_hours)

    @staticmethod
    def _duration_from_config(config: object, fallback: int) -> int:
        setpoints = getattr(config, "setpoints", {})
        if isinstance(setpoints, Mapping):
            campaigns = setpoints.get("campaigns", {})
            if isinstance(campaigns, Mapping):
                for campaign in ("C0b_p_cleanup", "C2A_continuous"):
                    values = campaigns.get(campaign, {})
                    if not isinstance(values, Mapping):
                        continue
                    raw = values.get("duration_h")
                    if isinstance(raw, int | float) and math.isfinite(float(raw)):
                        return max(1, int(float(raw)))
        return fallback


def _closed_loop_snapshots() -> tuple[object, ...]:
    return (
        _closed_loop_snapshot(1, {"SiO2": 52.0, "CaO": 48.0}),
        _closed_loop_snapshot(2, {"SiO2": 50.0, "CaO": 50.0}),
        _closed_loop_snapshot(3, {"SiO2": 80.0, "CaO": 20.0}),
    )


def _closed_loop_snapshot(hour: int, composition_wt_pct: Mapping[str, float]) -> object:
    return SimpleNamespace(
        hour=hour,
        campaign=SimpleNamespace(name="C0B"),
        temperature_C=1200.0 + hour,
        melt_mass_kg=100.0,
        composition_wt_pct=dict(composition_wt_pct),
        inventory=SimpleNamespace(melt_oxide_kg={}),
        overhead=SimpleNamespace(composition={"O2": 0.25, "N2": 10.0}),
        condensed_by_stage_species_delta={},
        wall_deposit_by_segment_species_delta={},
        mass_in_kg=1000.0,
        mass_out_kg=1000.0,
        mass_balance_error_pct=0.0,
        # A real HourSnapshot declares this as a typed float defaulting to 0.0.
        # This double omitted it, and the sub-ambient pumping context refuses on
        # an ABSENT vented-O2 flow (a missing input is not a proven zero) -- a
        # refusal that propagates until every candidate is infeasible and the
        # study returns no winner at all. Carrying the field makes the double
        # faithful; it is not a workaround for the refusal.
        O2_vented_mol_hr=0.0,
    )


def _closed_loop_run(
    snapshots: tuple[object, ...],
    *,
    configured_hours: int,
) -> object:
    return SimpleNamespace(
        simulator=_ClosedLoopSim(snapshots, configured_hours),
        snapshots=snapshots,
        trace=SimpleNamespace(
            snapshots=snapshots,
            wall_deposit_by_segment_species_kg={},
            wall_zone_by_segment={"stage_1_to_stage_2": "Hot"},
        ),
        per_hour=tuple(
            {"hour": snapshot.hour, "backend_status": "diagnostic_stub"}
            for snapshot in snapshots
        ),
        backend_status="diagnostic_stub",
        status="ok",
        error_message="",
        reason="",
    )


def _closed_loop_best_tap_profile() -> dict[str, Any]:
    return {
        **PROFILE,
        "profile_id": "closed-loop-best-tap",
        "constraints": {"gates": ["furnace_temperature"]},
        "run": {
            "campaign": "C0b_p_cleanup",
            "hours": 3,
            "mass_kg": 1000.0,
            "backend_name": "internal-analytical",
        },
        "fidelities": {"internal-analytical": {"backend_name": "internal-analytical", "hours": 3}},
        "objectives": [
            {
                "type": "composition_target",
                "id": "closed-loop-glass",
                "metric": "composition_target:closed-loop-glass",
                "sense": "maximize",
                "units": "score_0_1",
                "weight": 1.0,
                "rationale": "closed-loop best-tap materialization test",
                "target": {
                    "pool": "residual_rump_at_stop",
                    "require_coating_gate": False,
                    "species_vector": {"Si": "retain", "Ca": "retain"},
                    "composition_window": {
                        "pool": "residual_rump_at_stop",
                        "basis": "oxide_wt_pct",
                        "mode": "hard_window",
                        "oxides": {
                            "SiO2": {"min": 45.0, "max": 55.0, "weight": 1.0},
                            "CaO": {
                                "min": 49.0,
                                "max": 51.0,
                                "strict": False,
                                "weight": 1.0,
                            },
                        },
                    },
                    "maturity": {"best_tap": {"enabled": True}},
                    "score_weights": {"extraction": 0.0, "composition": 1.0},
                },
            }
        ],
    }


def test_budget_three_stub_e2e_writes_artifacts_and_round_trips_winner(tmp_path) -> None:
    (tmp_path / "winner.tap-truncated.json").write_text(
        '{"stale": "tap"}\n',
        encoding="utf-8",
    )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(),
    )

    assert (tmp_path / "pareto.json").exists()
    assert (tmp_path / "leaderboard.csv").exists()
    assert (tmp_path / "winner.recipe.yaml").exists()
    assert not (tmp_path / "winner.tap-truncated.json").exists()
    assert (tmp_path / "provenance.jsonl").exists()
    assert (tmp_path / "cache.sqlite").exists()
    assert result.winner.candidate_id == "random-7-000002"

    provenance = _read_provenance(tmp_path)
    assert len(provenance) == 3

    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    assert {row["candidate_id"] for row in pareto_payload["pareto"]} == {
        "random-7-000000",
        "random-7-000001",
        "random-7-000002",
    }
    assert all(row["feasible"] is True for row in pareto_payload["pareto"])

    leaderboard = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert [row["rank"] for row in leaderboard] == ["1", "2", "3"]
    assert [row["candidate_id"] for row in leaderboard] == [
        "random-7-000002",
        "random-7-000001",
        "random-7-000000",
    ]
    assert pareto_payload["winner_candidate_id"] in {row["candidate_id"] for row in leaderboard}
    assert result.winner.candidate_id in {row["candidate_id"] for row in pareto_payload["pareto"]}
    assert [float(row["oxygen_kg"]) for row in leaderboard] == [12.0, 11.0, 10.0]
    assert [float(row[ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC]) for row in leaderboard] == [
        7.0,
        6.0,
        5.0,
    ]
    assert [float(row["margin_delivered_stream_purity"]) for row in leaderboard] == [1.0, 1.0, 1.0]
    assert len(_stored_rows(tmp_path)) == 3

    loaded = yaml.safe_load((tmp_path / "winner.recipe.yaml").read_text())
    assert RecipePatch.from_nested(loaded).validated(RecipeSchema())


def test_default_profile_leaderboard_uses_scoped_energy_metric_and_legacy_alias(
    tmp_path,
) -> None:
    profile = study.resolve_profile(
        study.DEFAULT_PROFILE_NAME,
        expected_feedstock=FEEDSTOCK,
    )
    definitions = study.objective_definitions(profile)
    # C0 claims oxygen because its evaporation route credits terminal O2.
    assert [definition.metric for definition in definitions] == [
        "oxygen_kg",
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
        "duration_h",
    ]
    record = study.StudyRecord(
        candidate_id="legacy-cache-row",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={
            "oxygen_kg": 1.0,
            LEGACY_ENERGY_KWH_METRIC: 2.0,
            "duration_h": 3.0,
        },
        feasibility_margins={},
        cache_key="legacy-cache-key",
    )

    leaderboard_path = tmp_path / "leaderboard.csv"
    study._write_leaderboard(
        leaderboard_path,
        [record],
        [record],
        record,
        definitions,
        RecipeSchema(),
        profile=profile,
    )

    with leaderboard_path.open(encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        row = next(reader)
        assert reader.fieldnames is not None
        assert "oxygen_kg" in reader.fieldnames
        assert ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC in reader.fieldnames
        assert LEGACY_ENERGY_KWH_METRIC not in reader.fieldnames
    assert float(row["oxygen_kg"]) == pytest.approx(1.0)
    assert float(row[ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC]) == pytest.approx(2.0)


def _strategy_for_legacy_cache_hit(
    name: str,
    schema: RecipeSchema,
    profile: Mapping[str, Any],
) -> Any:
    if name == "bayes":
        return OptunaTPEStrategy(schema, seed=916, objective_profile=profile)
    if name == "nsga2":
        return OptunaNSGA2Strategy(schema, seed=916, objective_profile=profile)
    if name == "screen":
        return MorrisScreenStrategy(schema, seed=916, num_trajectories=1)
    raise AssertionError(f"unknown strategy {name!r}")


def _legacy_energy_cached_scored(
    candidate: Candidate,
    profile: Mapping[str, Any],
    constraints: Any,
    *,
    index: int,
    energy_metric: str,
) -> ScoredResult:
    spec = _spec(candidate.patch, FEEDSTOCK, "internal-analytical", profile, constraints)
    return ScoredResult(
        candidate_id=candidate.id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
                ObjectiveValue(
                    energy_metric,
                    "minimize",
                    2.0 + index,
                    "kWh",
                    ordinal=1,
                ),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            backend_status="ok",
            backend_authoritative=True,
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
        ),
    )


@pytest.mark.parametrize("strategy_name", ["bayes", "nsga2", "screen"])
def test_strategy_cache_hit_legacy_energy_scores_against_canonical_profile(
    tmp_path,
    strategy_name: str,
) -> None:
    profile = copy.deepcopy(PROFILE)
    schema = RecipeSchema()
    constraints = physics_constraints_from_profile(profile)
    preview_strategy = _strategy_for_legacy_cache_hit(strategy_name, schema, profile)
    budget = (
        preview_strategy.plan_length
        if isinstance(preview_strategy, MorrisScreenStrategy)
        else 1
    )
    candidates = preview_strategy.ask(budget)
    store = ResultStore(tmp_path / f"{strategy_name}-cache.sqlite")
    for index, candidate in enumerate(candidates):
        energy_metric = (
            ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
            if strategy_name == "screen" and index % 2 == 0
            else LEGACY_ENERGY_KWH_METRIC
        )
        scored = _legacy_energy_cached_scored(
            candidate,
            profile,
            constraints,
            index=index,
            energy_metric=energy_metric,
        )
        store.store(
            scored.eval_spec,
            scored,
            created_at="2026-07-07T00:00:00+00:00",
        )

    def cache_miss_evaluator(*args: Any, **kwargs: Any) -> ScoredResult:
        raise AssertionError("expected cached optimizer result")

    active_strategy = _strategy_for_legacy_cache_hit(strategy_name, schema, profile)
    result = study.run(
        profile,
        FEEDSTOCK,
        active_strategy,
        "internal-analytical",
        parallel=budget,
        budget=budget,
        out_dir=tmp_path / f"{strategy_name}-out",
        evaluator=cache_miss_evaluator,
        schema=schema,
        result_store=store,
        constraints=constraints,
    )

    assert len(result.records) == budget
    assert all(record.cache_hit for record in result.records)
    if strategy_name == "screen":
        assert active_strategy.screen_result().completed_trajectories == 1
    else:
        trial = active_strategy.study.trials[0]
        assert trial.state.name == "COMPLETE"
        assert trial.values == [10.0, 2.0]


def test_study_applies_profile_and_cli_pins_to_strategy_search(tmp_path) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["pinned_paths"] = ["C2A_staged.stages.alkali_early_fe.target_C"]
    profile_pin = (
        "campaigns",
        "C2A_staged",
        "stages",
        "alkali_early_fe",
        "target_C",
    )
    cli_pin = (
        "campaigns",
        "C2A_staged",
        "stages",
        "sio_window",
        "target_C",
    )
    searched_pressure = ("campaigns", "C2A_staged", "p_total_mbar")
    searched_ramp = (
        "campaigns",
        "C2A_staged",
        "stages",
        "sio_window",
        "ramp_rate_C_per_hr",
    )
    observed_log = tmp_path / "observed-paths.jsonl"
    base_evaluator = _evaluator()

    def evaluator(patch: RecipePatch, *args: Any, **kwargs: Any) -> ScoredResult:
        with observed_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps([list(path) for path in patch.values]) + "\n")
        return base_evaluator(patch, *args, **kwargs)

    study.run(
        profile,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        1,
        tmp_path,
        seed=7,
        evaluator=evaluator,
        pinned_paths=["C2A_staged.stages.sio_window.target_C"],
    )

    observed_paths = [
        {tuple(path) for path in json.loads(line)}
        for line in observed_log.read_text(encoding="utf-8").splitlines()
    ]
    assert observed_paths
    assert profile_pin not in observed_paths[0]
    assert cli_pin not in observed_paths[0]
    assert searched_pressure in observed_paths[0]
    assert searched_ramp in observed_paths[0]
    pareto = json.loads((tmp_path / "pareto.json").read_text(encoding="utf-8"))
    identity = pareto["search_space_identity"]
    assert identity["bounds_digest"] == RecipeSchema().bounds_digest
    assert identity["profile_pinned_paths"] == [
        "C2A_staged.stages.alkali_early_fe.target_C"
    ]
    assert identity["cli_pinned_paths"] == ["C2A_staged.stages.sio_window.target_C"]
    assert "campaigns.C2A_staged.stages.sio_window.target_C" in identity[
        "resolved_pinned_paths"
    ]
    provenance = _read_provenance(tmp_path)
    assert provenance[0]["search_space_identity"] == identity


def test_study_search_space_identity_tracks_schema_bounds_digest(tmp_path) -> None:
    base_schema = RecipeSchema()
    same_bounds_schema = RecipeSchema(allowlist=base_schema.allowlist)
    target = next(spec for spec in base_schema.allowlist if spec.high is not None)
    shifted_bounds_schema = RecipeSchema(
        allowlist=tuple(
            replace(spec, high=float(spec.high) + 1.0)
            if spec.path == target.path
            else spec
            for spec in base_schema.allowlist
        )
    )

    def persisted_identity(schema: RecipeSchema, out_dir: Path) -> Mapping[str, Any]:
        study.run(
            PROFILE,
            FEEDSTOCK,
            _SingleCandidateStrategy(),
            "internal-analytical",
            1,
            1,
            out_dir,
            seed=7,
            evaluator=_evaluator(),
            schema=schema,
        )
        pareto = json.loads((out_dir / "pareto.json").read_text(encoding="utf-8"))
        identity = pareto["search_space_identity"]
        assert _read_provenance(out_dir)[0]["search_space_identity"] == identity
        return identity

    base_identity = persisted_identity(base_schema, tmp_path / "base")
    same_identity = persisted_identity(same_bounds_schema, tmp_path / "same")
    shifted_identity = persisted_identity(shifted_bounds_schema, tmp_path / "shifted")

    assert base_identity["bounds_digest"] == base_schema.bounds_digest
    assert same_identity["bounds_digest"] == same_bounds_schema.bounds_digest
    assert shifted_identity["bounds_digest"] == shifted_bounds_schema.bounds_digest
    assert same_identity == base_identity
    assert shifted_identity["bounds_digest"] != base_identity["bounds_digest"]
    assert shifted_identity != base_identity


def test_warm_start_rejects_stale_search_space_identity(tmp_path) -> None:
    prior = tmp_path / "prior"
    current = tmp_path / "current"
    prior.mkdir()
    ResultStore(prior / "cache.sqlite")
    (prior / "pareto.json").write_text(
        json.dumps(
            {
                "search_space_identity": {"bounds_digest": "stale"},
                "pareto": [
                    {
                        "candidate_id": "old-winner",
                        "cache_key": "missing",
                        "patch": {"campaigns": {"C0": {"temp_range_C": [900, 950]}}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(study.StudyError, match="search_space_identity mismatch"):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "staged",
            "internal-analytical",
            parallel=1,
            budget=1,
            out_dir=current,
            evaluator=_evaluator(),
            warm_start_from=prior,
        )


def test_warm_start_from_prior_run_store_admits_real_seed(tmp_path) -> None:
    prior = tmp_path / "prior"
    current = tmp_path / "current"
    _write_prior_warm_start_run(
        prior,
        RecipePatch.from_nested(
            {"campaigns": {"C0": {"temp_range_C": [900.0, 940.0]}}}
        ),
    )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "staged",
        "internal-analytical",
        parallel=1,
        budget=2,
        out_dir=current,
        seed=7,
        evaluator=_seed_safe_certified_evaluator,
        warm_start_from=prior,
    )
    search_provenance = json.loads(result.artifacts["search_provenance"].read_text())

    store_records = [
        record for record in result.records if record.proposal_source == "store_warm_start"
    ]
    assert store_records
    assert all(record.seed_lineage for record in store_records)
    assert search_provenance["proposal_source_counts"]["store_warm_start"] >= 1


def test_warm_start_rejects_corrupt_patch_recipe_identity(tmp_path) -> None:
    prior = tmp_path / "prior"
    current = tmp_path / "current"
    _write_prior_warm_start_run(
        prior,
        RecipePatch.from_nested(
            {"campaigns": {"C0": {"temp_range_C": [900.0, 940.0]}}}
        ),
    )
    pareto_path = prior / "pareto.json"
    payload = json.loads(pareto_path.read_text(encoding="utf-8"))
    payload["pareto"][0]["optimizer_patch"] = {
        "campaigns": {"C0": {"temp_range_C": [900.0, 950.0]}}
    }
    pareto_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(study.StudyError, match="recipe_id mismatch|cache_key mismatch"):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "staged",
            "internal-analytical",
            parallel=1,
            budget=1,
            out_dir=current,
            seed=7,
            evaluator=_seed_safe_certified_evaluator,
            warm_start_from=prior,
        )


def test_profile_seed_epoch_stamp_mismatch_warns_but_reevaluates(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["code_version"] = "stale-code"
    profile["corpus_version"] = "stale-corpus"

    with caplog.at_level(logging.WARNING, logger=study.__name__):
        result = study.run(
            profile,
            FEEDSTOCK,
            "staged",
            "internal-analytical",
            parallel=1,
            budget=1,
            out_dir=tmp_path,
            seed=7,
            evaluator=_seed_safe_certified_evaluator,
        )

    assert any(record.proposal_source == "seed_recipe" for record in result.records)
    messages = [record.getMessage() for record in caplog.records]
    assert any("profile_seed_epoch_warning" in message for message in messages)
    assert any("stale advisory seed_recipes" in message for message in messages)


def test_optuna_partial_warm_start_is_admitted_in_search_provenance(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pytest.importorskip("optuna")
    expected_seed_count = min(
        1,
        len(study._profile_warm_start_seeds(PROFILE, schema=RecipeSchema())),
    )

    with caplog.at_level(logging.WARNING):
        result = study.run(
            PROFILE,
            FEEDSTOCK,
            "bayes",
            "internal-analytical",
            parallel=1,
            budget=1,
            out_dir=tmp_path,
            seed=7,
            evaluator=_evaluator(),
        )
    payload = json.loads(result.artifacts["search_provenance"].read_text())
    strategy_provenance = payload.get("strategy_provenance", {})

    assert (
        payload["proposal_source_counts"].get("optuna_enqueued", 0)
        == expected_seed_count
    )
    assert strategy_provenance.get("optuna_incomplete_seed_dropped_count", 0) == 0
    assert strategy_provenance.get("optuna_incomplete_seed_dropped_ids", []) == []
    assert not any(
        "optuna_warm_start_seed_dropped" in record.getMessage()
        for record in caplog.records
    )


def test_optuna_warm_start_does_not_fix_default_outside_search_bounds() -> None:
    from simulator.optimize.strategy.bayesian import _optuna_params_from_seed

    schema = RecipeSchema()
    seed = WarmStartSeed(
        id="partial-c0-seed",
        patch=RecipePatch({}),
        proposal_source="seed_recipe",
    )

    params = _optuna_params_from_seed(seed, schema.search_allowlist, schema)

    # C0's production default is 200 C/hr while this search dimension remains
    # bounded at 10–100; this absent partial-seed value must be sampled normally.
    assert "campaigns.C0.dT_dt_C_per_hr" not in params


def test_evalspec_seed_identity_tracks_canonical_evalspec_fields() -> None:
    schema = RecipeSchema()
    patch = RecipePatch.from_nested(
        {"campaigns": {"C0": {"temp_range_C": [900.0, 950.0]}}}
    ).validated(schema)
    spec, _ = _build_eval_inputs(
        patch,
        FEEDSTOCK,
        "internal-analytical",
        PROFILE,
        schema,
        constraints=physics_constraints_from_profile(PROFILE),
    )
    rich_spec = replace(
        spec,
        stop_at_stage0_exit=True,
        stage0_redox_oxidant_kg=1.0,
        stage0_carbon_reductant_kg=1.0,
        o2_bubbler_settings={"O2": {"flow": 1.0}},
        allow_fallback_vapor=True,
        vapor_pressure_provider_code_fingerprint="fingerprint",
        lab_schedule={"campaigns": {"C0": {"operator": "test"}}},
        target_spec_id="target",
        target_spec_digest="target-digest",
        target_maturity={"level": "test"},
    )
    canonical_payload = json.loads(
        study.canonical_evalspec_json(rich_spec).decode("utf-8")
    )
    seed_identity = study._evalspec_seed_identity(rich_spec)
    intentionally_excluded: set[str] = set()

    assert set(seed_identity) == set(canonical_payload) - intentionally_excluded
    assert "recipe_id" in seed_identity


def test_study_records_seed_provenance_and_dual_winner_artifacts(tmp_path) -> None:
    def staged_id_evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        oxygen = 50.0 if candidate_id and "seed" in candidate_id else 10.0
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 2.0, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={"backend_status": "ok"},
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "staged",
        "internal-analytical",
        parallel=2,
        budget=2,
        out_dir=tmp_path / "run",
        evaluator=staged_id_evaluator,
    )

    assert any(record.proposal_source == "seed_recipe" for record in result.records)
    pareto = json.loads(result.artifacts["pareto"].read_text())
    search_provenance = json.loads(result.artifacts["search_provenance"].read_text())
    with result.artifacts["leaderboard"].open(newline="", encoding="utf-8") as handle:
        row = next(csv.DictReader(handle))

    assert "best_overall_candidate_id" in pareto
    assert "best_non_seeded_lineage_candidate_id" in pareto
    assert search_provenance["proposal_source_counts"]["seed_recipe"] >= 1
    assert row["proposal_source"]
    assert row["seed_lineage"] in {"True", "False"}


def test_study_surfaces_knob_saturation_in_pareto_and_provenance(tmp_path) -> None:
    diagnostic = {
        "schema_version": "knob-saturation-v1",
        "tolerance_fraction": 0.01,
        "pinned_count": 1,
        "no_opposing_cost_pinned_count": 1,
        "red_flag": True,
        "knobs": [
            {
                "key": "campaigns.C0.temp_range_C[1]",
                "value": 950.0,
                "low": 20,
                "high": 950,
                "pinned": "high",
                "frac_of_range": 1.0,
                "kind": "float",
                "units": "C",
                "has_opposing_cost": False,
                "opposing_cost_metrics": [],
            }
        ],
    }
    base_evaluator = _evaluator()

    def evaluator(*args: Any, **kwargs: Any) -> ScoredResult:
        scored = base_evaluator(*args, **kwargs)
        assert scored.run_reference is not None
        trace = dict(scored.run_reference.trace or {})
        trace["knob_saturation"] = diagnostic
        return replace(
            scored,
            run_reference=replace(scored.run_reference, trace=trace),
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=evaluator,
    )

    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    assert pareto_payload["winner_knob_saturation"] == diagnostic
    pareto_rows = {row["candidate_id"]: row for row in pareto_payload["pareto"]}
    assert (
        pareto_rows[result.winner.candidate_id]["trace_summary"]["knob_saturation"]
        == diagnostic
    )
    provenance_rows = {row["candidate_id"]: row for row in _read_provenance(tmp_path)}
    assert (
        provenance_rows[result.winner.candidate_id]["trace_summary"]["knob_saturation"]
        == diagnostic
    )

    header = (tmp_path / "leaderboard.csv").read_text().splitlines()[0]
    assert "knob_saturation" not in header


@pytest.mark.parametrize("saturated_at_high_bound", (True, False))
def test_study_hands_knob_saturation_to_next_bayesian_ask(
    tmp_path,
    saturated_at_high_bound: bool,
) -> None:
    schema = RecipeSchema(
        allowlist=tuple(
            spec
            for spec in RecipeSchema().allowlist
            if spec.path == ("furnace_max_T_C",)
        )
    )
    knob = schema.search_allowlist[0]
    assert knob.low is not None and knob.high is not None
    # The midpoint gives the control candidate equal margin from either bound.
    interior_value = (knob.low + knob.high) / 2
    saturated_value = knob.high if saturated_at_high_bound else knob.low
    # The synthetic unbound trajectory reaches the interior cap; a higher cap
    # cannot move metals, while a lower cap reduces them.
    trajectory_limit = interior_value
    objective_profile = {
        **PROFILE,
        "profile_id": "c14-saturation",
        "seed_recipes": [
            {
                "id": "c14-profile-seed",
                "source_campaign": "C0",
                "patch": {"furnace_max_T_C": interior_value},
            }
        ],
        "objectives": [
            {
                "metric": "metals_total_kg",
                "sense": "maximize",
                "units": "kg",
                "weight": 1.0,
                "rationale": "synthetic saturation test",
            }
        ],
    }
    strategy = OptunaTPEStrategy(
        schema,
        seed=41,
        objective_profile=objective_profile,
        warm_start_seeds=(
            WarmStartSeed(
                "interior",
                RecipePatch({knob.path: interior_value}),
                "seed_recipe",
            ),
            WarmStartSeed(
                "saturated",
                RecipePatch({knob.path: saturated_value}),
                "seed_recipe",
            ),
        ),
    )

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        cap = patch.values.get(knob.path, trajectory_limit)
        objective = min(float(cap), trajectory_limit)
        saturation = compute_knob_saturation(
            patch,
            schema,
            active_objective_metrics=("metals_total_kg",),
        )
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (ObjectiveValue("metals_total_kg", "maximize", objective, "kg"),)
            ),
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={"backend_status": "ok", "knob_saturation": saturation},
            ),
        )

    result = study.run(
        objective_profile,
        FEEDSTOCK,
        strategy,
        "internal-analytical",
        1,
        3,
        tmp_path / ("high" if saturated_at_high_bound else "low"),
        seed=41,
        evaluator=evaluator,
        schema=schema,
    )

    assert result.records[0].patch.values[knob.path] == interior_value
    assert result.records[1].patch.values[knob.path] == saturated_value
    if saturated_at_high_bound:
        assert result.records[1].objectives["metals_total_kg"] == trajectory_limit
        assert result.records[2].objectives["metals_total_kg"] == trajectory_limit
        assert knob.path not in result.records[2].patch.values
    else:
        assert result.records[1].objectives["metals_total_kg"] < trajectory_limit
        assert knob.path in result.records[2].patch.values


def test_best_tap_winner_recipe_replays_tap_claim_through_eval_path(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # C0b's duration bound is what this tap replay pins. C0b does not claim a
    # ceramic product, so claim the glass the composition target is scoring.
    from simulator.optimize import objective as objective_module

    monkeypatch.setattr(
        objective_module,
        "campaign_product_claim_keys",
        lambda _campaign_id: frozenset({"CMAS_glass", "Fe"}),
    )
    profile = _closed_loop_best_tap_profile()
    executor = _ClosedLoopTapExecutor()

    result = study.run(
        profile,
        FEEDSTOCK,
        _SingleCandidateStrategy(),
        "internal-analytical",
        1,
        1,
        tmp_path,
        evaluator=lambda patch, feedstock, fidelity, **kwargs: evaluate(
            patch,
            feedstock,
            fidelity,
            profile=kwargs["profile"],
            executor=executor,
            candidate_id=kwargs.get("candidate_id"),
        ),
    )

    leaderboard = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert len(leaderboard) == 1
    assert result.winner.candidate_id == "single-000000"
    tap_claim = result.winner.trace_summary["composition_target"]
    assert tap_claim["tap_hour"] == 2

    emitted_recipe = yaml.safe_load((tmp_path / "winner.recipe.yaml").read_text())
    assert emitted_recipe["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(2.0)
    emitted_patch = RecipePatch.from_nested(emitted_recipe).validated(RecipeSchema())
    replay_executor = _ClosedLoopTapExecutor()
    replay = evaluate(
        emitted_patch,
        FEEDSTOCK,
        "internal-analytical",
        profile=profile,
        executor=replay_executor,
        candidate_id="replay",
    )
    assert replay.feasible
    assert replay_executor.durations == [2]
    assert replay.run_reference is not None
    replay_claim = replay.run_reference.trace["composition_target"]

    assert replay_claim["pool_snapshot_hour"] == tap_claim["pool_snapshot_hour"]
    assert replay_claim["resolved_composition"]["oxide_wt_pct"] == pytest.approx(
        tap_claim["resolved_composition"]["oxide_wt_pct"]
    )
    assert replay_claim["resolved_composition"]["ratios"] == pytest.approx(
        tap_claim["resolved_composition"]["ratios"]
    )
    assert [
        (row["id"], row["pool"], row["pass"])
        for row in replay_claim["rows"]
        if row.get("strict", True)
    ] == [
        (row["id"], row["pool"], row["pass"])
        for row in tap_claim["rows"]
        if row.get("strict", True)
    ]


def test_parallel_composition_target_stub_study_completes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from simulator.optimize import objective as objective_module

    monkeypatch.setattr(generator, "_runtime_engine_identity", lambda: ("stub-engine", "test"))
    profile_path = tmp_path / "lunar_mare_low_ti__pc-glass-retain-na-k-c3.real.yaml"
    assert (
        generator.main(
            [
                "lunar_mare_low_ti",
                "--target",
                "pc-glass-retain-na-k-c3",
                "--campaign",
                "C3",
                "--hours",
                "24",
                "--gate",
                "physics",
                "--db",
                str(tmp_path / "profile.db"),
                "--out",
                str(profile_path),
            ]
        )
        == 0
    )

    profile = yaml.safe_load(profile_path.read_text())
    result = study.run(
        profile,
        "lunar_mare_low_ti",
        "screen",
        "internal-analytical",
        2,
        4,
        tmp_path / "study",
        seed=0,
    )

    pareto_path = tmp_path / "study" / "pareto.json"
    assert pareto_path.exists()
    payload = json.loads(pareto_path.read_text())
    # d-384 (2026-11-10) lowered the hot-wall search floor from 1400 C to the
    # 20 C collector band. The Morris base (seed 0, level 1/3) now places the
    # upstream walls at 746.67 C. b-1338: the cold candidates no longer
    # commit Fe there. Hour 22 (1175 C melt) releases 4.2e-12 kg/h, which is
    # 4.8e-11 Pa over the finite outlet, against 4.5e-7 Pa saturation of iron
    # at 746.67 C (1 Pa at 1455 K, 415 kJ/mol). The former deposit came from
    # 16 Pa, more than pure iron reaches at the melt (about 1 Pa at 1448 K).
    # This 24-hour run represents 24/35 of a campaign. The thermal remobilization
    # flag is diagnostic and does not subtract mass from the committed ledger.
    # The thermo step s003 still sits on the 2200 C ceiling. At 1773.15 K the
    # d-402 pO2-free SiO route resolves wall saturation; d-401 then classifies
    # its run-total supply below ledger resolution as an authorized zero. The
    # other booked deposits keep s003's lifetime projection and objective
    # values finite; it remains feasible but is dominated on Pareto objectives.
    priced_ids = {
        "morris-screen-0-t0000-s000",
        "morris-screen-0-t0000-s001",
        "morris-screen-0-t0000-s002",
    }
    hot_id = "morris-screen-0-t0000-s003"
    assert result.status == "completed"
    assert result.winner is not None
    assert result.winner.candidate_id == "morris-screen-0-t0000-s000"
    assert {record.candidate_id for record in result.pareto} == priced_ids
    assert payload["status"] == "completed"
    assert payload["winner_candidate_id"] == "morris-screen-0-t0000-s000"
    assert {row["candidate_id"] for row in payload["pareto"]} == priced_ids
    assert (tmp_path / "study" / "winner.recipe.yaml").is_file()
    assert {record.candidate_id for record in result.records} == priced_ids | {hot_id}
    assert all(record.feasible for record in result.records)

    for candidate in result.records:
        summary = candidate.product_summary
        if candidate.candidate_id in priced_ids:
            assert summary["furnace_amortization_status"] == (
                "resinter_threshold_ungrounded"
            )
            assert summary["has_positive_qualified_fouling"] is True
            assert "Fe" not in summary["wall_deposit_kg_by_species"]
            assert "Fe" not in summary["wall_deposit_cumulative_kg_by_species"]
            # Derivation (kg/run): the direct congruent JANAF pressure for
            # FeO(cr)=FeO(g) enters the 24-hour activity-1 Hertz-Knudsen
            # supply integral, sum(alpha * P_eq * sqrt(M/(2*pi*R*T)) *
            # area * 3600 * duration), giving FeO_association_gas
            # 4.4945768446829577e-5 kg. K and Na are not refused, so their
            # bound is the hourly computed release. b-1338 prices it at the
            # melt surface under this recipe's 1.5 mbar O2 cover: 150 Pa
            # instead of the 1e-4 Pa reference, (150/1e-4)^(-1/4) = 0.0286.
            # Hour 23, 1225 C: Na P_eq 0.01398 Pa x 7.38e-7 mol/s/Pa x 3.6 x
            # 22.99 = 8.5e-7 kg/h. The hours sum to K 7.77e-8 and, with
            # MnO_gas and SiO2_gas, 1.483e-6 kg for the rest. U = 4.650658e-5
            # kg is the unlocated bound in the Hottest zone. The 24-hour C3
            # run spans 24/35 of a campaign, so U / (24/35) =
            # 0.0000678220941631 kg/campaign, to 12 significant digits below.
            ungrounded_lifetime = (
                "resinter_threshold_kg / 6.78220941631e-05"
            )
            assert summary["campaigns_to_resinter"] == ungrounded_lifetime
            assert summary["campaigns_to_resinter_worst_segment"] == (
                ungrounded_lifetime
            )
            assert summary["furnace_amortization_cost_per_run_usd"] is None
        else:
            assert candidate.candidate_id == hot_id
            assert summary["furnace_amortization_status"] == (
                "resinter_threshold_ungrounded"
            )
            assert summary["lifespan_cost_status"] == "threshold_unavailable"
            assert summary["has_positive_qualified_fouling"] is True
            assert summary["furnace_amortization_batch_cost_equivalents"] is None
            assert summary.get("wall_deposit_refusal") is None
            assert candidate.objectives
            assert any(
                value is not None and math.isfinite(float(value))
                for value in candidate.objectives.values()
            )

        wall_authority = summary["wall_deposit_sticking_authority"]
        refused = wall_authority.get("wall_saturation_pressure_refused_species") or []
        if candidate.candidate_id == hot_id:
            # d-402 / 6927b5116c: at 1773.15 K, the resolved pO2-free route
            # is 2 SiO(g) -> Si(l) + SiO2 on NASA rows
            # NG-1135/NG-1859/NG-1864. It resolves to 2730.83 Pa and carries
            # wall_pO2_unknown_pO2_free_route_used. JANAF gives 3008 Pa for
            # liquid Si + cristobalite; the phase-selection issue is tracked
            # as b-1246. Do not pin the pressure while those phase choices
            # remain different.
            assert "SiO" not in list(refused)
            assert "SiO" not in (
                wall_authority.get("wall_saturation_pressure_refusals_by_species")
                or {}
            )
            assert summary["wall_deposit_upper_bound_used"] is True
            bookings = summary["wall_supply_bound_bookings"]
            bounds = summary[
                "wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign"
            ]
            sio_booking = next(
                item
                for item in bookings
                if item["species"] == "SiO"
            )
            assert bounds["SiO"] == pytest.approx(
                sio_booking["supply_upper_bound_kg"] / (24.0 / 35.0)
            )
            # b-1338: the last three hours release 7.3e-13, 5.9e-12 and
            # 5.6e-11 kg (1125, 1175, 1225 C melt), the Arrhenius rise of
            # SiO. The former rule compared hour 24 with the gas left from
            # hour 23 and booked zero, which kept the sum at 8.7e-12 kg.
            # The sum 6.29e-11 kg now exceeds the 5e-11 kg ledger resolution.
            assert sio_booking["reason"] == "wall_deposit_upper_bound_used"
            assert sio_booking["flag"] == "wall_deposit_upper_bound_used"
            assert sio_booking["supply_upper_bound_kg"] == pytest.approx(
                6.293468457588228e-11, rel=1e-9
            )
            assert sio_booking["deposit_kg"] == sio_booking["supply_upper_bound_kg"]
            assert (
                sio_booking["supply_upper_bound_kg"]
                > sio_booking["ledger_resolution_kg"]
            )
            assert "SiO" not in summary["wall_deposit_kg_by_species"]

            # The segment map is kg/run and contains only located deposit.
            # Grouping it independently, then dividing by the elapsed
            # 24/35 campaign fraction, gives the located kg/campaign total.
            located_by_species_run: dict[str, float] = {}
            for species_by_segment in summary[
                "wall_deposit_kg_by_segment_species"
            ].values():
                for species, kilograms in species_by_segment.items():
                    located_by_species_run[species] = (
                        located_by_species_run.get(species, 0.0) + kilograms
                    )
            located_total_run_kg = sum(located_by_species_run.values())
            located_total_per_campaign_kg = located_total_run_kg / (24.0 / 35.0)
            assert summary["wall_deposit_cumulative_total_kg"] == pytest.approx(
                located_total_run_kg
            )
            assert summary["wall_deposit_total_kg"] == pytest.approx(
                located_total_per_campaign_kg
            )
            assert bounds["SiO"] > 0.0
            assert sio_booking["ledger_resolution_kg"] == (
                objective_module._mass_balance_ledger_resolution_kg(
                    profile["run"]["mass_kg"]
                )
            )
            assert summary["campaigns_to_resinter_worst_segment"].startswith(
                "resinter_threshold_kg / "
            )
            assert summary["supply_interval_upper_bound_used"]["SiO"] > 0
            assert "SiO" not in summary["wall_deposit_cumulative_kg_by_species"]

            # d-431 keeps the unlocated alternative out of booked wall mass
            # and adds positive unlocated bounds once to the aggregate
            # re-sinter load. SiO is above the ledger resolution, so it is in U.
            unlocated = summary["unlocated_supply_bound_worst_segment"]
            unlocated_run_kg = sum(
                unlocated["supply_kg_by_species"].values()
            )
            aggregate_run_kg = located_total_run_kg + unlocated_run_kg
            assert unlocated["supply_kg_by_species"]["SiO"] == pytest.approx(
                sio_booking["supply_upper_bound_kg"]
            )
            assert unlocated["aggregate_potential_load_kg"] == pytest.approx(
                aggregate_run_kg
            )
            aggregate_per_campaign_kg = aggregate_run_kg / (24.0 / 35.0)
            assert summary["aggregate_campaigns_to_resinter"] == (
                f"resinter_threshold_kg / {aggregate_per_campaign_kg:.12g}"
            )
        else:
            assert "SiO" not in list(refused)
        fe_records = wall_authority["alpha_s_provenance_by_species"]["Fe"].values()
        # d-335 sets the fixed Fe collector to 1100 C = 1373.15 K;
        # d-384 changes the searched overhead walls independently. This
        # remains below the Tachibana fit lower bound of 1443 K and
        # predicts and flags the Arrhenius sticking coefficient flank.
        assert any(
            record.get("alpha_s_form") == "arrhenius"
            and record.get("citation_status") == "CITED"
            and record.get("alpha_s_domain_status") == "out_of_domain"
            and record.get("alpha_s_temperature_K") == pytest.approx(1373.15)
            for record in fe_records
        )


def test_parallel_composition_target_winner_ignores_completion_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Exact objective ties keep the earliest sample even if results arrive reversed.

    s000/s001/s002 share one priced objective vector (deposit 0, batch cost 0).
    Serial ask order is the reference winner. Reversing each evaluation batch
    is the completion-order perturbation: the winner, Pareto id order, and
    pareto.json bytes stay on that reference.
    """

    monkeypatch.setattr(generator, "_runtime_engine_identity", lambda: ("stub-engine", "test"))
    profile_path = tmp_path / "lunar_mare_low_ti__pc-glass-retain-na-k-c3.real.yaml"
    assert (
        generator.main(
            [
                "lunar_mare_low_ti",
                "--target",
                "pc-glass-retain-na-k-c3",
                "--campaign",
                "C3",
                "--hours",
                "24",
                "--gate",
                "physics",
                "--db",
                str(tmp_path / "profile.db"),
                "--out",
                str(profile_path),
            ]
        )
        == 0
    )
    profile = yaml.safe_load(profile_path.read_text())
    run_kwargs = dict(
        feedstock="lunar_mare_low_ti",
        strategy="screen",
        fidelity="internal-analytical",
        parallel=2,
        budget=4,
        seed=0,
    )
    reference = study.run(profile, out_dir=tmp_path / "reference", **run_kwargs)
    original = study._evaluate_candidates

    def reversed_completion(*args: Any, **kwargs: Any):
        completed, prefix_evals, pool = original(*args, **kwargs)
        return tuple(reversed(completed)), prefix_evals, pool

    monkeypatch.setattr(study, "_evaluate_candidates", reversed_completion)
    reversed_result = study.run(profile, out_dir=tmp_path / "reversed", **run_kwargs)

    priced_order = [
        "morris-screen-0-t0000-s000",
        "morris-screen-0-t0000-s001",
        "morris-screen-0-t0000-s002",
    ]
    record_order = priced_order + ["morris-screen-0-t0000-s003"]
    assert reference.winner is not None
    assert reference.winner.candidate_id == "morris-screen-0-t0000-s000"
    assert reversed_result.winner is not None
    assert reversed_result.winner.candidate_id == reference.winner.candidate_id
    assert [record.candidate_id for record in reference.pareto] == priced_order
    assert [record.candidate_id for record in reversed_result.pareto] == priced_order
    assert [record.candidate_id for record in reference.records] == record_order
    assert [record.candidate_id for record in reversed_result.records] == record_order
    assert (tmp_path / "reference" / "pareto.json").read_bytes() == (
        tmp_path / "reversed" / "pareto.json"
    ).read_bytes()


# Non-tied fronts. Rank order and sampling order disagree, so a tie-only
# regression cannot see a Pareto list that is still sorted by `_rank_key`.
# `ask_ordinal`, when set, is the whole sampling key even if `trial_number`
# and the candidate id sort the other way. With no ordinal, `trial` is the
# index when the strategy stored one; candidate id is then the remainder.
# Dominated and infeasible rows must stay off the front.
_PARETO_PUBLICATION_CASES = {
    "reviewer_non_tied": {
        "rows": (
            ("s000", 10.0, 1.0, None, True),
            ("s001", 20.0, 5.0, None, True),
            ("s002", 1.0, 50.0, None, True),
            ("s-bad", 100.0, 0.0, None, False),
        ),
        "published": ("s000", "s001"),
        "ranked": ("s001", "s000"),
        "winner": "s001",
    },
    "trial_before_candidate_id": {
        "rows": (
            ("z-first", 10.0, 1.0, 0, True),
            ("a-second", 30.0, 9.0, 1, True),
            ("m-third", 20.0, 4.0, 2, True),
            ("q-dominated", 5.0, 40.0, 3, True),
            ("b-infeasible", 80.0, 0.1, 4, False),
        ),
        "published": ("z-first", "a-second", "m-third"),
        "ranked": ("a-second", "m-third", "z-first"),
        "winner": "a-second",
    },
    # Ask order is z then a. Trial order and lexical id order are a then z.
    # Dropping ask_ordinal publishes the trial/id order.
    "ask_ordinal_beats_trial_and_candidate_id": {
        "rows": (
            ("z-asked-first", 10.0, 1.0, 5, True, 1),
            ("a-asked-second", 20.0, 5.0, 0, True, 2),
            ("m-dominated", 1.0, 50.0, 1, True, 3),
            ("b-infeasible", 80.0, 0.1, 4, False, 4),
        ),
        "published": ("z-asked-first", "a-asked-second"),
        "ranked": ("a-asked-second", "z-asked-first"),
        "winner": "a-asked-second",
    },
}


def _pareto_publication_record(
    candidate_id: str,
    oxygen: float,
    energy: float,
    trial: int | None,
    feasible: bool,
    ask_ordinal: int | None = None,
) -> study.StudyRecord:
    provenance: dict[str, Any] = {}
    if trial is not None:
        provenance["trial_number"] = trial
    if ask_ordinal is not None:
        provenance["ask_ordinal"] = ask_ordinal
    return study.StudyRecord(
        candidate_id=candidate_id,
        patch=RecipePatch({}),
        feasible=feasible,
        status="ok" if feasible else "infeasible",
        objectives={
            "oxygen_kg": oxygen,
            ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC: energy,
        },
        feasibility_margins={},
        cache_key=f"cache-{candidate_id}",
        product_summary={
            "furnace_amortization_status": "available",
            "furnace_amortization_batch_cost_equivalents": 0.0,
        },
        search_provenance=provenance,
    )


def _pareto_publication_case(
    case_name: str,
) -> tuple[tuple[study.StudyRecord, ...], tuple[str, ...], tuple[str, ...], str]:
    case = _PARETO_PUBLICATION_CASES[case_name]
    records = tuple(_pareto_publication_record(*row) for row in case["rows"])
    return records, case["published"], case["ranked"], case["winner"]


def _published_ids_for_sink(
    sink: str,
    records: tuple[study.StudyRecord, ...],
    *,
    definitions: list[study.ObjectiveDefinition],
    out: Path,
) -> list[str]:
    """One publication boundary. File sinks receive whatever order `records` has."""

    if sink == "select_pareto":
        return [
            record.candidate_id
            for record in study._select_pareto(records, definitions).published
        ]
    if sink == "pareto_payload":
        payload = study._pareto_payload(
            PROFILE,
            FEEDSTOCK,
            "internal-analytical",
            definitions,
            records,
            None,
            RecipeSchema(),
        )
        return [row["candidate_id"] for row in payload["pareto"]]
    if sink == "study_result":
        result = study.StudyResult(
            out_dir=out,
            store_path=out / "cache.sqlite",
            artifacts={},
            records=records,
            leaderboard=records,
            pareto=records,
            winner=None,
        )
        return [record.candidate_id for record in result.pareto]
    if sink == "replay_result":
        replay = study.StudyReplayResult(
            run_dir=out,
            manifest={},
            strategy=_FixedCandidateStrategy(()),
            records=records,
            leaderboard=records,
            pareto=records,
        )
        return [record.candidate_id for record in replay.pareto]
    if sink == "write_artifacts":
        out.mkdir(parents=True, exist_ok=True)
        study._write_artifacts(
            out,
            profile=PROFILE,
            feedstock=FEEDSTOCK,
            fidelity="internal-analytical",
            definitions=definitions,
            pareto=records,
            leaderboard=records,
            winner=None,
            schema=RecipeSchema(),
            failure_counts={},
            strategy_name="fixed",
        )
        payload = json.loads((out / "pareto.json").read_text(encoding="utf-8"))
        return [row["candidate_id"] for row in payload["pareto"]]
    if sink == "aborted_cache":
        out.mkdir(parents=True, exist_ok=True)
        wrote = study._write_aborted_artifacts_from_cache(
            out,
            profile=PROFILE,
            feedstock=FEEDSTOCK,
            fidelity="internal-analytical",
            definitions=definitions,
            fallback_records=records,
            schema=RecipeSchema(),
            failure_counts={},
            strategy_name="fixed",
        )
        assert wrote is True
        payload = json.loads((out / "pareto.json").read_text(encoding="utf-8"))
        return [row["candidate_id"] for row in payload["pareto"]]
    raise AssertionError(f"unknown Pareto publication sink {sink}")


@pytest.mark.parametrize("case_name", tuple(_PARETO_PUBLICATION_CASES))
@pytest.mark.parametrize(
    "sink",
    (
        "select_pareto",
        "pareto_payload",
        "study_result",
        "replay_result",
        "write_artifacts",
        "aborted_cache",
    ),
)
def test_pareto_publication_is_sampling_order_on_every_path(
    case_name: str,
    sink: str,
    tmp_path: Path,
) -> None:
    """Published Pareto order is sampling order on every sink.

    The winner stays the `_rank_key` minimum. Arrival order, including the
    objective-rank order a caller might hand a sink, must not leak out.
    `select_pareto` and the aborted-cache writer also drop dominated and
    infeasible rows. The other sinks publish the set they are given; those
    calls pass only the front, in every arrival permutation and in rank order.
    """

    records, published, ranked, winner = _pareto_publication_case(case_name)
    assert published != ranked
    definitions = study.objective_definitions(PROFILE)
    by_id = {record.candidate_id: record for record in records}
    front = tuple(by_id[candidate_id] for candidate_id in published)
    rank_ordered_front = tuple(by_id[candidate_id] for candidate_id in ranked)
    filters_membership = sink in {"select_pareto", "aborted_cache"}
    if sink == "select_pareto":
        # Every arrival order of the full batch, including dominated and
        # infeasible rows. This is the chokepoint the other sinks publish.
        arrivals = tuple(itertools.permutations(records))
    elif sink == "aborted_cache":
        # Same selector as select_pareto, then pareto.json. The distinguishing
        # arrivals are the reverse batch, objective rank, and rank-then-rest.
        rest = tuple(record for record in records if record.candidate_id not in published)
        arrivals = (
            tuple(reversed(records)),
            tuple(sorted(records, key=lambda row: study._rank_key(row, definitions))),
            rank_ordered_front + rest,
        )
    else:
        arrivals = tuple(itertools.permutations(front))
    checked_rank_order = False
    for index, arrival in enumerate(arrivals):
        ids = _published_ids_for_sink(
            sink,
            arrival,
            definitions=definitions,
            out=tmp_path / f"{case_name}-{sink}-{index}",
        )
        assert ids == list(published)
        if arrival == rank_ordered_front:
            checked_rank_order = True
    if not filters_membership:
        assert checked_rank_order
        # The reviewer's counterexample, handed over already sorted by objective.
        ids = _published_ids_for_sink(
            sink,
            rank_ordered_front,
            definitions=definitions,
            out=tmp_path / f"{case_name}-{sink}-ranked",
        )
        assert ids == list(published)
        assert ids != list(ranked)
    else:
        selection = study._select_pareto(rank_ordered_front, definitions)
        assert selection.winner is not None
        assert selection.winner.candidate_id == winner
        assert [record.candidate_id for record in selection.ranked] == list(ranked)
        assert [record.candidate_id for record in selection.published] == list(published)


def _non_tied_front_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    """s000 oxygen 10 energy 1, s001 oxygen 20 energy 5, s002 dominated."""

    oxygen, energy = {
        0: (10.0, 1.0),
        1: (20.0, 5.0),
        2: (1.0, 50.0),
    }[_sequence(candidate_id)]
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", energy, "kWh", ordinal=1),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "oxygen_kg": oxygen,
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                },
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def test_non_tied_pareto_publication_ignores_completion_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A better later sample wins, and the front is still published in ask order.

    Serial ask order is the reference. Reversing each evaluation batch is the
    completion-order perturbation. Two-phase certification and journal replay
    publish that same id order. Objective rank would emit the winner first.
    """

    run_kwargs = dict(
        feedstock=FEEDSTOCK,
        strategy="random",
        fidelity="internal-analytical",
        parallel=2,
        budget=3,
        seed=7,
        evaluator=_non_tied_front_evaluator,
    )
    reference = study.run(PROFILE, out_dir=tmp_path / "reference", **run_kwargs)
    original = study._evaluate_candidates

    def reversed_completion(*args: Any, **kwargs: Any):
        completed, prefix_evals, pool = original(*args, **kwargs)
        return tuple(reversed(completed)), prefix_evals, pool

    monkeypatch.setattr(study, "_evaluate_candidates", reversed_completion)
    reversed_result = study.run(PROFILE, out_dir=tmp_path / "reversed", **run_kwargs)
    monkeypatch.setattr(study, "_evaluate_candidates", original)
    certified = study.run(
        PROFILE,
        out_dir=tmp_path / "certified",
        two_phase_certify={"enabled": True, "top_k": 1},
        **run_kwargs,
    )
    replay = study.replay_study(tmp_path / "reference")

    sampling_order = ["random-7-000000", "random-7-000001"]
    rank_order = ["random-7-000001", "random-7-000000"]
    assert sampling_order != rank_order
    assert reference.winner is not None
    assert reference.winner.candidate_id == "random-7-000001"
    assert [record.candidate_id for record in reference.leaderboard[:2]] == rank_order
    for result in (reference, reversed_result, certified):
        assert result.winner is not None
        assert result.winner.candidate_id == reference.winner.candidate_id
        assert [record.candidate_id for record in result.pareto] == sampling_order
        payload = json.loads((result.out_dir / "pareto.json").read_text(encoding="utf-8"))
        assert [row["candidate_id"] for row in payload["pareto"]] == sampling_order
        assert payload["winner_candidate_id"] == "random-7-000001"
    assert [record.candidate_id for record in replay.pareto] == sampling_order
    assert (tmp_path / "reference" / "pareto.json").read_bytes() == (
        tmp_path / "reversed" / "pareto.json"
    ).read_bytes()


def test_leaderboard_separates_certified_envelope_from_preference_score(tmp_path) -> None:
    record = study.StudyRecord(
        candidate_id="targeted",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"composition_target:pc-glass-clear": 0.75},
        feasibility_margins={},
        cache_key="cache",
        trace_summary={
            "composition_target": {
                "certification_tier": "certified",
                "certified_envelope": [{"id": "FeO_total", "strict": True, "pass": True}],
                "preference_score": 0.75,
                "target_spec_digest": "digest",
            }
        },
    )

    study._write_leaderboard(
        tmp_path / "leaderboard.csv",
        [record],
        [record],
        record,
        [study.ObjectiveDefinition("composition_target:pc-glass-clear", "maximize", "score_0_1")],
        RecipeSchema(),
    )

    row = next(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert row["certification_tier"] == "certified"
    assert json.loads(row["certified_envelope_json"]) == [
        {"id": "FeO_total", "pass": True, "strict": True}
    ]


def test_furnace_cost_changes_study_ranking_without_hard_block() -> None:
    definitions = study.objective_definitions(PROFILE)

    def record(
        candidate_id: str,
        oxygen: float,
        margin: float,
        penalty: float,
    ) -> study.StudyRecord:
        return study.StudyRecord(
            candidate_id=candidate_id,
            patch=RecipePatch({}),
            feasible=True,
            status="ok",
            objectives={
                "oxygen_kg": oxygen,
                ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC: 2.0,
            },
            feasibility_margins={
                "coating": {
                    "feasible": True,
                    "margin": margin,
                    "status_payload": {"constraint_mode": "continuous"},
                }
            },
            cache_key=f"cache-{candidate_id}",
            product_summary={
                "furnace_amortization_status": "available",
                "furnace_amortization_batch_cost_equivalents": penalty,
            },
        )

    violates = record("violates", 100.0, -9.8, 2_500.0)
    satisfies = record("satisfies", 10.0, 1.0, 0.0)
    records = (violates, satisfies)

    ranked = sorted(records, key=lambda row: study._rank_key(row, definitions))
    front = study.pareto_front(
        records,
        definitions,
        objective_getter=lambda row: row.objectives,
        score_getter=lambda row: study._record_objective_scores(row, definitions),
    )

    assert [row.candidate_id for row in ranked] == ["satisfies", "violates"]
    assert [row.candidate_id for row in front] == ["satisfies"]
    assert violates.feasible is True
    assert violates.feasibility_margins["coating"]["margin"] == -9.8

    low_multiplier_records = (
        replace(
            violates,
            product_summary={
                "furnace_amortization_status": "available",
                "furnace_amortization_batch_cost_equivalents": 1.0,
            },
        ),
        replace(
            satisfies,
            product_summary={
                "furnace_amortization_status": "available",
                "furnace_amortization_batch_cost_equivalents": 0.0,
            },
        ),
    )
    assert sorted(
        low_multiplier_records,
        key=lambda row: study._rank_key(row, definitions),
    )[0].candidate_id == "violates"


def test_degenerate_furnace_lifetimes_complete_study_with_bounded_ordering(
    tmp_path,
) -> None:
    cases = (
        ("none", None, True),
        ("nan", math.nan, True),
        ("infinite", math.inf, True),
        ("negative", -1.0, True),
        ("instant-death", 0.0, True),
        ("tiny", 1e-9, True),
        ("one-campaign", 1.0, True),
        ("clean-nan", math.nan, False),
    )

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        label, lifetime, has_positive_fouling = cases[_sequence(candidate_id)]
        penalty = furnace_amortization_cost_per_run(
            20.0,
            lifetime,
            500.0,
            1.0,
            has_positive_fouling=has_positive_fouling,
        ) / 20.0
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 10.0, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 2.0, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "case": label,
                    "campaigns_to_resinter": lifetime,
                    "has_positive_qualified_fouling": has_positive_fouling,
                    "furnace_amortization_status": "available",
                    "furnace_amortization_batch_cost_equivalents": penalty,
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    # This fixture compares every lifetime case, so tell its full derived set at once.
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        len(cases),
        len(cases),
        tmp_path / "degenerate-lifetime",
        seed=7,
        evaluator=evaluator,
    )

    assert result.status == "completed"
    by_case = {record.product_summary["case"]: record for record in result.records}
    penalties = {
        label: record.product_summary["furnace_amortization_batch_cost_equivalents"]
        for label, record in by_case.items()
    }
    assert all(math.isfinite(value) for value in penalties.values())
    assert penalties["clean-nan"] == 0.0
    assert penalties["none"] == penalties["infinite"] == 1.0
    assert penalties["nan"] == penalties["negative"] == penalties["instant-death"]
    assert penalties["instant-death"] > penalties["tiny"]
    assert penalties["tiny"] >= penalties["one-campaign"] >= penalties["infinite"]
    assert result.winner.product_summary["case"] == "clean-nan"


@pytest.mark.parametrize("unpriced_oxygen", (10.0, 9.0))
def test_mixed_furnace_population_winner_leaderboard_and_provenance(tmp_path, unpriced_oxygen):
    definitions = objective_definitions(PROFILE)
    records = tuple(
        study.StudyRecord(
            candidate_id=candidate_id,
            patch=RecipePatch({}),
            feasible=True,
            status="ok",
            objectives={"oxygen_kg": oxygen, ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC: 2.0},
            feasibility_margins={},
            cache_key=candidate_id,
            product_summary=summary,
            search_provenance={"ask_ordinal": ordinal},
        )
        for ordinal, (candidate_id, oxygen, summary) in enumerate((
            ("A", 10.0, {"furnace_amortization_status": "available", "furnace_amortization_batch_cost_equivalents": 1.0}),
            ("B", unpriced_oxygen, {"furnace_amortization_status": "batch_cost_unavailable", "lifespan_cost_status": "wall_deposit_unavailable", "furnace_amortization_batch_cost_equivalents": None}),
        ))
    )
    leaderboard = study._rank_records(records, definitions)
    selection = study._select_pareto(records, definitions)
    assert leaderboard[0].candidate_id == selection.winner.candidate_id == "A"
    assert {row.candidate_id for row in selection.published} == ({"A", "B"} if unpriced_oxygen == 10.0 else {"A"})
    progress, _ = study._study_progress(records, definitions, (0.6, 0.4))
    assert progress == pytest.approx(5.2)
    path = tmp_path / "leaderboard.csv"
    study._write_leaderboard(path, leaderboard, selection.published, selection.winner, definitions, RecipeSchema())
    with path.open() as handle:
        rows = list(csv.DictReader(handle))
    assert [row["candidate_id"] for row in rows] == ["A", "B"]
    assert all(row["furnace_cost_comparison_flag"] == "furnace cost excluded: 1 of 2 unpriced" for row in rows)
    assert rows[0]["furnace_amortization_batch_cost_equivalents"] == "1.0"
    assert rows[0]["furnace_cost_penalty_applied"] == "False"
    assert rows[1]["furnace_cost_unpriced_reason"] == "wall_deposit_unavailable"
    provenance = study._search_provenance_payload(leaderboard, winner=selection.winner, best_non_seeded=None)
    comparison = provenance["furnace_cost_comparison"]
    assert comparison["flag"] == rows[0]["furnace_cost_comparison_flag"]
    assert comparison["candidates"]["A"]["penalty"] == 1.0
    assert comparison["candidates"]["A"]["applied"] is False
    assert comparison["candidates"]["B"]["unpriced_reason"] == "wall_deposit_unavailable"


def test_degraded_furnace_evidence_is_excluded_from_study_ranking() -> None:
    definitions = study.objective_definitions(PROFILE)

    def record(
        candidate_id: str,
        oxygen: float,
        penalty: float,
        *,
        status: str = "available",
    ) -> study.StudyRecord:
        return study.StudyRecord(
            candidate_id=candidate_id,
            patch=RecipePatch({}),
            feasible=True,
            status="ok",
            objectives={
                "oxygen_kg": oxygen,
                ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC: 2.0,
            },
            feasibility_margins={},
            cache_key=f"cache-{candidate_id}",
            product_summary={
                "furnace_amortization_status": status,
                "furnace_amortization_batch_cost_equivalents": penalty,
            },
        )

    correct_winner = record("correct-winner", 10.0, 0.0)
    normal_loser = record("normal-loser", 9.0, 0.0)
    degraded = record(
        "degraded",
        100.0,
        0.0,
        status="batch_cost_unavailable",
    )
    records = (degraded, normal_loser, correct_winner)

    ranked = tuple(sorted(records, key=lambda row: study._rank_key(row, definitions)))
    front = study.pareto_front(
        records,
        definitions,
        objective_getter=lambda row: row.objectives,
        score_getter=lambda row: study._record_objective_scores(row, definitions),
    )

    assert [row.candidate_id for row in ranked] == [
        "correct-winner",
        "normal-loser",
        "degraded",
    ]
    assert [row.candidate_id for row in front] == ["correct-winner"]
    with pytest.raises(study.ObjectiveComputationError, match="batch_cost_unavailable"):
        study.cost_adjusted_objective_scores(
            degraded.objectives,
            definitions,
            product_summary=degraded.product_summary,
        )

    spec = _scope_spec()
    fresh = ScoredResult(
        candidate_id="fresh-degraded",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 100.0, "kg", ordinal=0),
                ObjectiveValue(
                    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
                    "minimize",
                    2.0,
                    "kWh",
                    ordinal=1,
                ),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={"backend_status": "ok"},
            product_summary=degraded.product_summary,
        ),
    )
    study._assert_honest_result(fresh, definitions)


def _nullable_position_profile() -> dict[str, Any]:
    return {
        **PROFILE,
        "profile_id": "nullable-position-ranking",
        "objectives": [
            {
                "metric": "energy_kWh",
                "sense": "minimize",
                "units": "kWh",
                "weight": 0.4,
                "rationale": "primary nullable-position regression metric",
            },
            {
                "metric": "oxygen_kg",
                "sense": "maximize",
                "units": "kg",
                "weight": 0.3,
                "rationale": "middle nullable-position regression metric",
            },
            {
                "metric": "metals_total_kg",
                "sense": "maximize",
                "units": "kg",
                "weight": 0.3,
                "rationale": "last nullable-position regression metric",
            },
        ],
    }


def _nullable_position_values(candidate_id: str) -> tuple[float | None, float | None, float | None]:
    return {
        "nullable-baseline": (1.0, 1.0, 1.0),
        "nullable-primary": (None, 100.0, 0.0),
        "nullable-middle": (1.0, None, 100.0),
        "nullable-last": (1.0, 1.0, None),
    }[candidate_id]


def _nullable_position_candidates() -> tuple[Candidate, ...]:
    candidates: list[Candidate] = []
    for idx, candidate_id in enumerate(
        (
            "nullable-baseline",
            "nullable-primary",
            "nullable-middle",
            "nullable-last",
        )
    ):
        candidates.append(
            Candidate(
                id=candidate_id,
                patch=RecipePatch.from_nested(
                    {"campaigns": {"C0": {"temp_range_C": [900.0 + idx, 920.0 + idx]}}}
                ),
            )
        )
    return tuple(candidates)


def _nullable_position_objectives(
    candidate_id: str,
    definitions: tuple[study.ObjectiveDefinition, ...],
) -> ObjectiveVector:
    values = _nullable_position_values(candidate_id)
    return ObjectiveVector(
        tuple(
            ObjectiveValue(
                definition.metric,
                definition.sense,
                values[idx],
                definition.units,
                ordinal=definition.ordinal,
            )
            for idx, definition in enumerate(definitions)
        )
    )


def _nullable_position_record(candidate_id: str) -> study.StudyRecord:
    profile = _nullable_position_profile()
    definitions = study.objective_definitions(profile)
    values = _nullable_position_values(candidate_id)
    return study.StudyRecord(
        candidate_id=candidate_id,
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={
            definition.metric: values[idx]
            for idx, definition in enumerate(definitions)
        },
        feasibility_margins={},
        cache_key=f"cache-{candidate_id}",
        product_summary={
            "furnace_amortization_status": "available",
            "furnace_amortization_batch_cost_equivalents": 0.0,
        },
    )


def _nullable_position_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    assert candidate_id is not None
    definitions = study.objective_definitions(profile)
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=_nullable_position_objectives(candidate_id, definitions),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def _pareto_certification_candidates() -> tuple[Candidate, ...]:
    candidates: list[Candidate] = []
    for idx, candidate_id in enumerate(("pareto-a", "pareto-b", "scalar-c")):
        candidates.append(
            Candidate(
                id=candidate_id,
                patch=RecipePatch.from_nested(
                    {"campaigns": {"C0": {"temp_range_C": [910.0 + idx, 930.0 + idx]}}}
                ),
            )
        )
    return tuple(candidates)


def _pareto_certification_values(candidate_id: str) -> tuple[float, float]:
    return {
        "pareto-a": (10.0, 10.0),
        "pareto-b": (8.0, 0.0),
        "scalar-c": (9.0, 9.0),
    }[candidate_id]


def _pareto_certification_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    assert candidate_id is not None
    oxygen, energy = _pareto_certification_values(candidate_id)
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", energy, "kWh", ordinal=1),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def _single_objective_tie_profile() -> dict[str, Any]:
    profile = copy.deepcopy(PROFILE)
    profile["objectives"] = [copy.deepcopy(PROFILE["objectives"][0])]
    return profile


def _single_objective_tie_candidates() -> tuple[Candidate, ...]:
    candidates: list[Candidate] = []
    for idx, candidate_id in enumerate(("tie-a", "tie-b", "lower-c")):
        candidates.append(
            Candidate(
                id=candidate_id,
                patch=RecipePatch.from_nested(
                    {"campaigns": {"C0": {"temp_range_C": [920.0 + idx, 940.0 + idx]}}}
                ),
            )
        )
    return tuple(candidates)


def _single_objective_tie_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    assert candidate_id is not None
    oxygen = {"tie-a": 10.0, "tie-b": 10.0, "lower-c": 9.0}[candidate_id]
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),)
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def test_two_phase_certification_pool_includes_pareto_beyond_scalar_top_k(
    tmp_path,
) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        _FixedCandidateStrategy(_pareto_certification_candidates()),
        "internal-analytical",
        1,
        3,
        tmp_path / "two-phase-pareto-pool",
        evaluator=_pareto_certification_evaluator,
        two_phase_certify={"enabled": True, "top_k": 2},
    )
    certification = json.loads(
        (tmp_path / "two-phase-pareto-pool" / "two_phase_certification.json").read_text()
    )

    certified_ids = [row["candidate_id"] for row in certification["candidates"]]
    assert certified_ids == ["pareto-a", "scalar-c", "pareto-b"]
    assert "pareto-b" in {record.candidate_id for record in result.pareto}
    assert certification["top_k"] == 2
    assert certification["certification_pool_size"] == 3


def test_two_phase_certification_pool_preserves_single_objective_scalar_top_k_ties(
    tmp_path,
) -> None:
    profile = _single_objective_tie_profile()
    result = study.run(
        profile,
        FEEDSTOCK,
        _FixedCandidateStrategy(_single_objective_tie_candidates()),
        "internal-analytical",
        1,
        3,
        tmp_path / "two-phase-single-objective-tie",
        evaluator=_single_objective_tie_evaluator,
        two_phase_certify={"enabled": True, "top_k": 1},
    )
    certification = json.loads(
        (
            tmp_path
            / "two-phase-single-objective-tie"
            / "two_phase_certification.json"
        ).read_text()
    )
    definitions = study.objective_definitions(profile)
    scalar_top_id = sorted(result.records, key=lambda row: study._rank_key(row, definitions))[
        0
    ].candidate_id
    explore_pareto_ids = {
        row.candidate_id
        for row in study.pareto_front(
            result.records,
            definitions,
            objective_getter=lambda row: row.objectives,
        )
    }

    assert {"tie-a", "tie-b"} <= explore_pareto_ids
    assert [row["candidate_id"] for row in certification["candidates"]] == [scalar_top_id]
    assert certification["top_k"] == 1
    assert certification["certification_pool_size"] == 1
    assert certification["certification_pool_limit"] == 1


def test_two_phase_certification_preserves_seed_lineage_for_dual_winner(
    tmp_path,
) -> None:
    def seed_winner_evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        oxygen = 100.0 if candidate_id and "seed" in candidate_id else 10.0
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={"backend_status": "ok"},
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    out = tmp_path / "two-phase-seed-lineage"
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "staged",
        "internal-analytical",
        1,
        2,
        out,
        seed=7,
        evaluator=seed_winner_evaluator,
        two_phase_certify={"enabled": True, "top_k": 2},
    )
    pareto = json.loads((out / "pareto.json").read_text())
    search_provenance = json.loads((out / "search_provenance.json").read_text())

    assert result.winner is not None
    assert result.winner.proposal_source == "seed_recipe"
    assert result.winner.seed_lineage is True
    assert pareto["best_overall_candidate_id"] == result.winner.candidate_id
    assert pareto["best_non_seeded_lineage_candidate_id"] != result.winner.candidate_id
    assert result.winner.candidate_id in search_provenance["seeded_candidate_ids"]


def test_leaderboard_ranking_preserves_nullable_objective_positions(tmp_path) -> None:
    profile = _nullable_position_profile()
    definitions = study.objective_definitions(profile)
    records = tuple(
        _nullable_position_record(candidate.id)
        for candidate in _nullable_position_candidates()
    )
    leaderboard = tuple(sorted(records, key=lambda row: study._rank_key(row, definitions)))

    study._write_leaderboard(
        tmp_path / "leaderboard.csv",
        leaderboard,
        leaderboard,
        leaderboard[0],
        definitions,
        RecipeSchema(),
    )
    rows = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))

    assert [record.candidate_id for record in leaderboard] == [
        "nullable-baseline",
        "nullable-last",
        "nullable-middle",
        "nullable-primary",
    ]
    assert [row["candidate_id"] for row in rows] == [
        "nullable-baseline",
        "nullable-last",
        "nullable-middle",
        "nullable-primary",
    ]


def test_two_phase_ranking_preserves_nullable_objective_positions(tmp_path) -> None:
    profile = _nullable_position_profile()
    result = study.run(
        profile,
        FEEDSTOCK,
        _FixedCandidateStrategy(_nullable_position_candidates()),
        "internal-analytical",
        1,
        4,
        tmp_path / "two-phase-nullable-position",
        evaluator=_nullable_position_evaluator,
        two_phase_certify={"enabled": True, "top_k": 4},
    )
    certification = json.loads(
        (tmp_path / "two-phase-nullable-position" / "two_phase_certification.json").read_text()
    )

    assert [record.candidate_id for record in result.leaderboard] == [
        "nullable-baseline",
        "nullable-last",
        "nullable-middle",
        "nullable-primary",
    ]
    assert [row["candidate_id"] for row in certification["candidates"]] == [
        "nullable-baseline",
        "nullable-last",
        "nullable-middle",
        "nullable-primary",
    ]


def test_tap_truncated_winner_materializes_recipe_and_sidecar(tmp_path) -> None:
    profile = {
        **PROFILE,
        "run": {
            "campaign": "C0b_p_cleanup",
            "hours": 2,
            "mass_kg": 1000.0,
            "backend_name": "internal-analytical",
        },
    }
    record = study.StudyRecord(
        candidate_id="tap-winner",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"composition_target:pc-glass-clear": 1.0},
        feasibility_margins={},
        cache_key="cache",
        eval_spec=_scope_spec(),
        trace_summary={
            "composition_target": {
                "best_tap_enabled": True,
                "tap_hour": 1,
                "configured_hours": 2,
                "tap_provenance": "tap_truncated",
                "operator_instruction": {
                    "tap_hour": 1,
                    "configured_hours": 2,
                    "configured_campaign": "C0b_p_cleanup",
                    "phase_at_tap": "C0B",
                    "T_C": 950.0,
                    "pO2_mbar": 0.1,
                    "provenance": "tap_truncated",
                },
                "tap_grade_report": {
                    "melt_tap": {"oxide_wt_pct": {"SiO2": 50.0, "CaO": 50.0}},
                    "distillation_train_taps": {
                        "3": {
                            "dominant_species": "SiO2",
                            "dominant_species_purity_pct": 100.0,
                            "species_wt_pct": {"SiO2": 100.0},
                        }
                    },
                },
                "tap_score_curve": [{"hour": 1, "score": 1.0, "certified": True}],
            }
        },
    )

    artifacts = study._write_artifacts(
        tmp_path,
        profile=profile,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=[
            study.ObjectiveDefinition(
                "composition_target:pc-glass-clear",
                "maximize",
                "score_0_1",
            )
        ],
        pareto=[record],
        leaderboard=[record],
        winner=record,
        schema=RecipeSchema(),
        failure_counts={},
    )

    recipe = yaml.safe_load((tmp_path / "winner.recipe.yaml").read_text())
    assert recipe["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert RecipePatch.from_nested(recipe).validated(RecipeSchema())
    pareto = json.loads((tmp_path / "pareto.json").read_text())
    pareto_row = pareto["pareto"][0]
    assert pareto_row["patch"]["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert pareto_row["materialized_patch"]["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert pareto_row["parent_trajectory_patch"] == {}
    leaderboard_row = next(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert json.loads(leaderboard_row["patch_json"])["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert json.loads(leaderboard_row["materialized_patch_json"])["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert json.loads(leaderboard_row["parent_trajectory_patch_json"]) == {}
    sidecar = json.loads((tmp_path / "winner.tap-truncated.json").read_text())
    assert artifacts["winner_tap_truncated"] == tmp_path / "winner.tap-truncated.json"
    assert sidecar["materialized_patch"]["campaigns"]["C0b_p_cleanup"]["duration_h"] == pytest.approx(1.0)
    assert sidecar["parent_trajectory_patch"] == {}
    assert sidecar["operator_instruction"]["tap_hour"] == 1
    assert sidecar["tap_grade_report"]["melt_tap"]["oxide_wt_pct"] == {
        "CaO": 50.0,
        "SiO2": 50.0,
    }


def test_tap_truncated_c3_materialization_fails_loud_for_dosing_schedule(tmp_path) -> None:
    profile = {
        **PROFILE,
        "run": {
            "campaign": "C3",
            "hours": 6,
            "mass_kg": 1000.0,
            "backend_name": "internal-analytical",
        },
    }
    record = study.StudyRecord(
        candidate_id="tap-c3",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"composition_target:pc-glass-clear": 1.0},
        feasibility_margins={},
        cache_key="cache",
        trace_summary={
            "composition_target": {
                "best_tap_enabled": True,
                "tap_hour": 2,
                "configured_hours": 6,
                "tap_provenance": "tap_truncated",
                "operator_instruction": {
                    "tap_hour": 2,
                    "configured_hours": 6,
                    "configured_campaign": "C3",
                    "phase_at_tap": "C3_NA",
                    "provenance": "tap_truncated",
                },
            }
        },
    )

    with pytest.raises(study.StudyAbort, match="cannot be faithfully materialized"):
        study._write_artifacts(
            tmp_path,
            profile=profile,
            feedstock=FEEDSTOCK,
            fidelity="internal-analytical",
            definitions=[
                study.ObjectiveDefinition(
                    "composition_target:pc-glass-clear",
                    "maximize",
                    "score_0_1",
                )
            ],
            pareto=[record],
            leaderboard=[record],
            winner=record,
            schema=RecipeSchema(),
            failure_counts={},
        )


def test_tap_truncated_leaderboard_uses_tap_hour_coating_summary(tmp_path) -> None:
    spec = _scope_spec()
    scored = ScoredResult(
        candidate_id="tap-row",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue(
                    "composition_target:pc-glass-clear",
                    "maximize",
                    1.0,
                    "score_0_1",
                    ordinal=0,
                ),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            product_summary={
                "campaigns_to_resinter": "resinter_threshold_kg / 100",
                "aggregate_campaigns_to_resinter": "resinter_threshold_kg / 200",
                "wall_deposit_kg_by_segment_species": {
                    "stage_1_to_stage_2": {"SiO": 100.0}
                },
                "wall_deposit_kg_by_zone_species": {"Hot": {"SiO": 100.0}},
                "wall_deposit_remobilization_by_segment_species": {
                    "stage_1_to_stage_2": {"SiO": {"remobilized_kg": 100.0}}
                },
                "wall_deposit_cumulative_total_kg": 100.0,
                "wall_deposit_cumulative_kg_by_species": {"SiO": 100.0},
            },
            trace={
                "backend_status": "diagnostic_stub",
                "composition_target": {
                    "tap_provenance": "tap_truncated",
                    "tap_hour": 1,
                    "configured_hours": 2,
                    "operator_instruction": {
                        "tap_hour": 1,
                        "configured_hours": 2,
                        "configured_campaign": "C0b_p_cleanup",
                        "phase_at_tap": "C0B",
                    },
                    "tap_coating_product_summary": {
                        "campaigns_to_resinter": "resinter_threshold_kg / 0.001",
                        "aggregate_campaigns_to_resinter": (
                            "resinter_threshold_kg / 0.002"
                        ),
                        "wall_deposit_kg_by_segment_species": {
                            "stage_1_to_stage_2": {"SiO": 0.001}
                        },
                        "wall_deposit_kg_by_zone_species": {"Hot": {"SiO": 0.001}},
                        "wall_deposit_remobilization_by_segment_species": {
                            "stage_1_to_stage_2": {
                                "SiO": {"remobilized_kg": 0.001}
                            }
                        },
                        "wall_deposit_cumulative_total_kg": 0.001,
                        "wall_deposit_cumulative_kg_by_species": {"SiO": 0.001},
                    },
                },
            },
            backend_status="diagnostic_stub",
        ),
    )
    record = study._to_record(
        study.Candidate(id="tap-row", patch=RecipePatch({})),
        scored,
        cache_hit=False,
    )
    assert record.product_summary["campaigns_to_resinter"] == "resinter_threshold_kg / 0.001"
    assert record.product_summary["aggregate_campaigns_to_resinter"] == (
        "resinter_threshold_kg / 0.002"
    )
    assert record.product_summary["wall_deposit_kg_by_segment_species"] == {
        "stage_1_to_stage_2": {"SiO": 0.001}
    }
    assert record.product_summary["wall_deposit_kg_by_zone_species"] == {
        "Hot": {"SiO": 0.001}
    }
    assert record.product_summary[
        "wall_deposit_remobilization_by_segment_species"
    ] == {"stage_1_to_stage_2": {"SiO": {"remobilized_kg": 0.001}}}
    assert record.product_summary["wall_deposit_cumulative_total_kg"] == pytest.approx(
        0.001
    )
    assert record.product_summary["wall_deposit_cumulative_kg_by_species"] == {
        "SiO": 0.001
    }
    assert record.product_summary["coating_authoritative"] is False
    assert record.product_summary["coating_status"] == "warning"
    assert record.product_summary["coating_output_status"] == "status_bearing"
    assert (
        record.product_summary["wall_deposit_sticking_authority"][
            "authoritative_for_coating"
        ]
        is False
    )

    study._write_leaderboard(
        tmp_path / "leaderboard.csv",
        [record],
        [record],
        record,
        [study.ObjectiveDefinition("composition_target:pc-glass-clear", "maximize", "score_0_1")],
        RecipeSchema(),
        profile=PROFILE,
    )

    row = next(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert row["campaigns_to_resinter"] == "resinter_threshold_kg / 0.001"
    assert json.loads(row["wall_deposit_kg_by_segment_species_json"]) == {
        "stage_1_to_stage_2": {"SiO": 0.001}
    }
    assert json.loads(row["wall_deposit_kg_by_zone_species_json"]) == {
        "Hot": {"SiO": 0.001}
    }
    assert "100" not in row["wall_deposit_kg_by_segment_species_json"]
    pareto = study._pareto_payload(
        PROFILE,
        FEEDSTOCK,
        "internal-analytical",
        [study.ObjectiveDefinition("composition_target:pc-glass-clear", "maximize", "score_0_1")],
        [record],
        record,
        RecipeSchema(),
    )
    assert pareto["pareto"][0]["product_summary"]["campaigns_to_resinter"] == (
        "resinter_threshold_kg / 0.001"
    )
    assert pareto["pareto"][0]["product_summary"]["wall_deposit_kg_by_zone_species"] == {
        "Hot": {"SiO": 0.001}
    }


def test_tap_truncated_missing_genuine_hour_basis_coating_fields_fails_loud() -> None:
    spec = _scope_spec()
    scored = ScoredResult(
        candidate_id="tap-partial",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue(
                    "composition_target:pc-glass-clear",
                    "maximize",
                    1.0,
                    "score_0_1",
                    ordinal=0,
                ),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            product_summary={
                "campaigns_to_resinter": "resinter_threshold_kg / 100",
                "aggregate_campaigns_to_resinter": "resinter_threshold_kg / 200",
                "wall_deposit_kg_by_segment_species": {
                    "stage_1_to_stage_2": {"SiO": 100.0}
                },
                "wall_deposit_kg_by_zone_species": {"Hot": {"SiO": 100.0}},
                "wall_deposit_cumulative_total_kg": 100.0,
                "wall_deposit_cumulative_kg_by_species": {"SiO": 100.0},
            },
            trace={
                "backend_status": "diagnostic_stub",
                "composition_target": {
                    "tap_provenance": "tap_truncated",
                    "tap_hour": 1,
                    "configured_hours": 2,
                    "tap_coating_product_summary": {
                        "campaigns_to_resinter": "resinter_threshold_kg / 0.001",
                    },
                },
            },
            backend_status="diagnostic_stub",
        ),
    )

    with pytest.raises(study.StudyAbort) as exc_info:
        study._to_record(
            study.Candidate(id="tap-partial", patch=RecipePatch({})),
            scored,
            cache_hit=False,
        )
    message = str(exc_info.value)
    for field in (
        "aggregate_campaigns_to_resinter",
        "wall_deposit_cumulative_total_kg",
        "wall_deposit_cumulative_kg_by_species",
    ):
        assert field in message


def test_backend_status_field_survives_strip_and_store_for_real_backend(tmp_path) -> None:
    spec = replace(_scope_spec(), backend_name="alphamelts")
    scored = ScoredResult(
        candidate_id="real-backend-field",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 1.0, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={"snapshots": [{"mass_balance_error_pct": 0.0}]},
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )

    study._assert_result_artifact_floor(scored)
    light = study._strip_heavy_result(scored)

    assert light.run_reference is not None
    assert light.run_reference.backend_status == "ok"
    assert light.run_reference.backend_authoritative is True
    ResultStore(tmp_path / "cache.sqlite").store(spec, light, created_at="t1")


def test_clean_zero_wall_deposit_infinite_margin_optimizes_and_ranks_best(tmp_path) -> None:
    def clean_evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        index = _sequence(candidate_id)
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        coating_margin = math.inf if index == 1 else 0.5
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={
                "delivered_stream_purity": _margin(),
                "coating": GateMargin(
                    gate="coating",
                    feasible=True,
                    margin=coating_margin,
                    threshold=ThresholdSpec(
                        id="coating_min_campaigns_to_resinter",
                        value=10.0,
                        units="campaigns",
                        source="code_default",
                        source_ref="clean zero-wall-deposit test",
                    ),
                    observed=math.inf if index == 1 else 10.5,
                    detail="no wall deposit" if index == 1 else "finite deposit",
                ),
            },
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "mass_closure": {
                        "status": "closed",
                        "mass_balance_error_pct": 0.0,
                    }
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        2,
        tmp_path,
        seed=7,
        evaluator=clean_evaluator,
    )

    assert result.winner.candidate_id == "random-7-000001"
    provenance = _read_provenance(tmp_path)
    winner_row = next(row for row in provenance if row["candidate_id"] == result.winner.candidate_id)
    assert winner_row["feasibility_margins"]["coating"]["margin"] == "+inf"
    assert len(_stored_rows(tmp_path)) == 2


def test_constraint_threshold_change_misses_cached_verdict(tmp_path) -> None:
    profile = {
        **PROFILE,
        "constraints": {
            "gates": ["delivered_stream_purity", "furnace_temperature"]
        },
    }
    schema = RecipeSchema()
    patch = RecipePatch({})
    loose = physics_constraints_from_profile(profile)
    tight = replace(
        loose,
        furnace_T_max_C=ThresholdSpec(
            id="furnace_T_max_C",
            value=1300.0,
            units="degC",
            source="code_default",
            source_ref="test tightened furnace ceiling",
        )
    )
    spec_loose, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        profile,
        schema,
        constraints=loose,
    )
    spec_tight, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        profile,
        schema,
        constraints=tight,
    )
    store = ResultStore(tmp_path / "cache.sqlite")
    scored = ScoredResult(
        candidate_id="cached",
        eval_spec=spec_loose,
        cache_key=cache_key(spec_loose),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 1.0, "kg", ordinal=0),
                ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
            )
        ),
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )
    store.store(spec_loose, scored, created_at="t1")
    candidate = study.Candidate(id="random-7-000000", patch=patch)

    assert cache_key(spec_tight) != cache_key(spec_loose)
    assert study._lookup_cached(
        candidate,
        profile,
        FEEDSTOCK,
        "internal-analytical",
        schema,
        store,
        loose,
    )
    assert study._lookup_cached(
        candidate,
        profile,
        FEEDSTOCK,
        "internal-analytical",
        schema,
        store,
        tight,
    ) is None


def test_lookup_misses_feasible_legacy_row_without_extraction_binding(
    tmp_path: Path,
) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = "legacy-extraction-capture-probe"
    profile["constraints"] = {
        "gates": ["extraction_completeness"],
        "target_species": ["SiO", "Fe", "Ca", "Al", "Mg", "Na"],
        "extraction_min_fraction": 0.01,
    }
    schema = RecipeSchema()
    patch = RecipePatch({})
    constraints = physics_constraints_from_profile(profile)
    spec, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        profile,
        schema,
        constraints=constraints,
    )
    trace = {
        "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "backend_status": "diagnostic_stub",
        "backend_authoritative": False,
        "evidence_class": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "certification_allowed": False,
        "snapshots": [{"mass_balance_error_pct": 0.0}],
    }
    primary_captures = (
        "product_ledger_kg",
        "terminal_rump_by_species_kg",
        "terminal_rump_by_class_kg",
        "oxygen_terminal_partition_kg",
        "condensation_totals_kg",
        "extraction_completeness_by_target",
    )
    assert all(key not in trace for key in primary_captures)
    bound_margin = constraints.extraction_completeness(SimpleNamespace(**trace))
    assert not bound_margin.feasible
    assert bound_margin.status == "unavailable"
    assert bound_margin.observed is None
    assert "yield-disposition fraction table unavailable" in bound_margin.detail

    threshold = ThresholdSpec(
        id="extraction_completeness_min",
        value=0.01,
        units="fraction",
        source="profile",
        source_ref="legacy-extraction-capture-probe",
    )
    old_margin = GateMargin(
        gate="extraction_completeness",
        feasible=True,
        margin=0.02668332604274586,
        threshold=threshold,
        observed=0.03668332604274586,
        detail="legacy completeness without current capture evidence",
    )
    scored = ScoredResult(
        candidate_id="legacy-completeness-row",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=ObjectiveVector(
            (
                ObjectiveValue("oxygen_kg", "maximize", 10.0, "kg", ordinal=0),
                ObjectiveValue(
                    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
                    "minimize",
                    1.0,
                    "kWh",
                    ordinal=1,
                ),
            )
        ),
        feasibility_margins={"extraction_completeness": old_margin},
        run_reference=_run_reference(
            status="ok",
            trace=trace,
            product_summary={
                "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                },
            },
            backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            backend_status="diagnostic_stub",
            backend_authoritative=False,
            evidence_class=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            certification_allowed=False,
        ),
    )
    store = ResultStore(tmp_path / "legacy-extraction-cache.sqlite")
    store.store(spec, scored, created_at="legacy")

    cached = study._lookup_cached(
        Candidate("legacy-completeness-probe", patch),
        profile,
        FEEDSTOCK,
        "internal-analytical",
        schema,
        store,
        constraints,
    )

    assert cached is None

    product_ledger = {
        "SiO": 0.001,
        "Fe": 0.001,
        "Ca": 0.001,
        "Al": 0.001,
        "Mg": 0.001,
        "Na": 0.001,
    }
    terminal_rump = {
        "SiO2": 1.0,
        "FeO": 1.0,
        "Ca": 1.0,
        "Al": 1.0,
        "MgO": 1.0,
        "Na2O": 1.0,
    }
    valid_scored = replace(
        scored,
        run_reference=replace(
            scored.run_reference,
            trace={**trace, "terminal_rump_by_species_kg": terminal_rump},
            product_summary={
                **scored.run_reference.product_summary,
                "product_ledger_kg": product_ledger,
            },
        ),
    )
    store.store(spec, study._strip_heavy_result(valid_scored), created_at="bound")
    bound = constraints.extraction_completeness(
        SimpleNamespace(
            **{
                **trace,
                "product_ledger_kg": product_ledger,
                "terminal_rump_by_species_kg": terminal_rump,
            }
        )
    )
    assert bound.status == "unavailable"
    assert bound.observed is None
    assert "yield-disposition fraction table unavailable" in bound.detail
    assert not bound.feasible

    stored = store.lookup(spec)
    assert stored is not None
    assert (
        stored.feasibility_margins["extraction_completeness"].observed
        == scored.feasibility_margins["extraction_completeness"].observed
    )
    replayed = study._lookup_cached(
        Candidate("legacy-completeness-probe", patch),
        profile,
        FEEDSTOCK,
        "internal-analytical",
        schema,
        store,
        constraints,
    )
    assert replayed is None


def test_aborted_artifacts_skip_unbound_extraction_cache_rows(
    tmp_path: Path,
) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = "aborted-extraction-capture-probe"
    profile["constraints"] = {
        "gates": ["extraction_completeness"],
        "target_species": ["SiO", "Fe", "Ca", "Al", "Mg", "Na"],
        "extraction_min_fraction": 0.01,
    }
    constraints = physics_constraints_from_profile(profile)
    schema = RecipeSchema()
    patch = RecipePatch({}).validated(schema)
    scored = _seed_safe_certified_evaluator(
        patch,
        FEEDSTOCK,
        "internal-analytical",
        profile=profile,
        candidate_id="legacy-extraction-candidate",
        constraints=constraints,
    )
    assert scored.feasible
    assert not constraints.extraction_completeness(
        SimpleNamespace(**scored.run_reference.trace)
    ).feasible
    out = tmp_path / "aborted-extraction-cache"
    out.mkdir()
    ResultStore(out / "cache.sqlite").store(
        scored.eval_spec,
        scored,
        created_at="legacy",
    )

    study._write_empty_artifacts(
        out,
        profile=profile,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        definitions=study.objective_definitions(profile),
        failure_counts={},
        constraints=constraints,
    )

    summary = json.loads((out / "study.summary.json").read_text(encoding="utf-8"))
    pareto = json.loads((out / "pareto.json").read_text(encoding="utf-8"))
    leaderboard_rows = list(csv.DictReader((out / "leaderboard.csv").open()))
    assert summary["evaluated"] == 0
    assert pareto["pareto"] == []
    assert leaderboard_rows == []


def test_feasible_analytical_cache_hit_skips_evaluation_and_splits_keys(
    tmp_path: Path,
) -> None:
    schema = RecipeSchema()
    patch = RecipePatch({})
    constraints = physics_constraints_from_profile(PROFILE)
    spec, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        PROFILE,
        schema,
        constraints=constraints,
    )
    trace = {
        "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "backend_status": "diagnostic_stub",
        "backend_authoritative": False,
        "evidence_class": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        "certification_allowed": False,
        "snapshots": [{"mass_balance_error_pct": 0.0}],
    }
    reference = _run_reference(
        status="ok",
        trace=trace,
        product_summary={
            "backend_name": ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            "oxygen_kg": 10.0,
            "mass_closure": {"status": "closed", "mass_balance_error_pct": 0.0},
        },
        backend_name=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        backend_status="diagnostic_stub",
        backend_authoritative=False,
        evidence_class=ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        certification_allowed=False,
    )
    objectives = ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", 10.0, "kg", ordinal=0),
            ObjectiveValue(
                ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
                "minimize",
                1.0,
                "kWh",
                ordinal=1,
            ),
        )
    )
    scored = ScoredResult(
        candidate_id="first-eval",
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=reference,
    )
    store = ResultStore(tmp_path / "cache.sqlite")
    store.store(spec, scored, created_at="2026-09-29T00:00:00Z")
    candidate = Candidate(id="second-eval", patch=patch)
    evaluator_calls = 0

    def unexpected_evaluation(*args: Any, **kwargs: Any) -> ScoredResult:
        nonlocal evaluator_calls
        evaluator_calls += 1
        raise AssertionError("a cache hit must not evaluate the candidate")

    results, prefix_evals_run, _engine_worker_pool = study._evaluate_candidates(
        [candidate],
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        fidelity="internal-analytical",
        parallel=1,
        out_dir=tmp_path,
        evaluator=unexpected_evaluation,
        schema=schema,
        constraints=constraints,
        store=store,
        definitions=study.objective_definitions(PROFILE),
        prefix_replay_cache={},
    )

    assert evaluator_calls == 0
    assert prefix_evals_run == 0
    assert len(results) == 1
    replayed_candidate, replayed, cache_hit = results[0]
    assert replayed_candidate.id == candidate.id
    assert cache_hit is True
    assert replayed.objectives == scored.objectives

    high_spec = replace(spec, fidelity="high")
    certifying_spec = replace(spec, backend_name="thermoengine")
    assert cache_key(high_spec) != cache_key(spec)
    assert cache_key(certifying_spec) != cache_key(spec)
    assert store.lookup(high_spec) is None
    assert store.lookup(certifying_spec) is None

    infeasible_spec = replace(spec, recipe_id=f"{spec.recipe_id}-infeasible")
    infeasible = ScoredResult(
        candidate_id="infeasible-eval",
        eval_spec=infeasible_spec,
        cache_key=cache_key(infeasible_spec),
        feasible=False,
        failure_category=FailureCategory.INFEASIBLE_RECIPE,
        feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
        failing_gates=("delivered_stream_purity",),
        run_reference=reference,
    )
    store.store(infeasible_spec, infeasible, created_at="2026-09-29T00:00:01Z")
    assert store.lookup(infeasible_spec) is not None


def test_profile_constraint_threshold_change_changes_cache_digest() -> None:
    schema = RecipeSchema()
    patch = RecipePatch({})
    loose_profile = dict(PROFILE)
    loose_profile["constraints"] = {
        **PROFILE["constraints"],
        "furnace_T_max_C": 1800.0,
    }
    tight_profile = dict(PROFILE)
    tight_profile["constraints"] = {
        **PROFILE["constraints"],
        "furnace_T_max_C": 1300.0,
    }
    loose = physics_constraints_from_profile(loose_profile)
    tight = physics_constraints_from_profile(tight_profile)
    spec_loose, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        loose_profile,
        schema,
        constraints=loose,
    )
    spec_tight, _ = _build_eval_inputs(
        patch.validated(schema),
        FEEDSTOCK,
        "internal-analytical",
        tight_profile,
        schema,
        constraints=tight,
    )

    assert physics_constraints_digest(loose) != physics_constraints_digest(tight)
    assert cache_key(spec_loose) != cache_key(spec_tight)


def test_physics_policy_version_is_excluded_from_eval_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = RecipeSchema()
    patch = RecipePatch({})
    profile = dict(PROFILE)
    profile["constraints"] = {
        **PROFILE["constraints"],
        "furnace_T_max_C": 1800.0,
    }
    constraints = physics_constraints_from_profile(profile)
    validated = patch.validated(schema)
    current_version = physics_module.PHYSICS_GATE_VERSION
    changed_version = f"{current_version}-test-change"

    def build_for_version(version: str) -> tuple[str, str, str]:
        monkeypatch.setattr(physics_module, "PHYSICS_GATE_VERSION", version)
        spec, _ = _build_eval_inputs(
            validated,
            FEEDSTOCK,
            "internal-analytical",
            profile,
            schema,
            constraints=constraints,
        )
        return physics_constraints_digest(constraints), spec.recipe_id, cache_key(spec)

    current_digest, current_recipe_id, current_cache_key = build_for_version(
        current_version
    )
    changed_digest, changed_recipe_id, changed_cache_key = build_for_version(
        changed_version
    )

    # PHYSICS_GATE_VERSION is a label. Green excludes it from the eval cache
    # key; corpus_version is the cache lever. A version-string edit must not
    # change physics_constraints_digest.
    assert current_digest == changed_digest
    assert current_cache_key == changed_cache_key
    assert current_recipe_id == changed_recipe_id


def test_stub_smoke_selector_is_retired_from_live_profiles() -> None:
    profile = dict(PROFILE)
    profile["study_constraints"] = "stub_smoke"
    profile["constraints"] = {
        **PROFILE["constraints"],
        "furnace_T_max_C": 1300.0,
    }

    with pytest.raises(ValueError) as excinfo:
        study._constraints_for_profile(profile)
    message = str(excinfo.value)
    assert "stub_smoke" in message
    assert "retired" in message
    assert "FORCE_PROFILES=1" in message


def test_fidelity_pilot_profile_defaults_to_physics_constraints() -> None:
    profile_path = Path("data/optimize_profiles/lunar_mare_low_ti.yaml")
    profile = yaml.safe_load(profile_path.read_text())

    constraints = study._constraints_for_profile(profile)

    assert "study_constraints" not in profile
    assert isinstance(constraints, PhysicsConstraintSet)


def test_infeasible_results_declare_furnace_amortization_not_evaluated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch = RecipePatch({})
    spec = _spec(patch, FEEDSTOCK, "internal-analytical", PROFILE)
    execution = SimpleNamespace(status="ok", trace={})
    reference_calls: list[dict[str, Any]] = []

    def run_reference(*args: Any, **kwargs: Any) -> RunReference:
        reference_calls.append(kwargs)
        return RunReference(
            status="ok",
            product_summary={"furnace_amortization_status": "available"},
        )

    monkeypatch.setattr(evaluation_module, "_run_reference", run_reference)
    monkeypatch.setattr(
        evaluation_module,
        "_trace_payload_with_interpolation_feasibility",
        lambda trace, *_args: trace,
    )
    monkeypatch.setattr(
        evaluation_module,
        "_abort_on_mass_balance_breach",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        evaluation_module,
        "_assess_rump_terminal",
        lambda *_args: SimpleNamespace(earned=False, notes=(), trace_payload={}),
    )
    monkeypatch.setattr(
        evaluation_module,
        "composition_targets_require_terminal_rump",
        lambda *_args: False,
    )
    monkeypatch.setattr(
        evaluation_module,
        "_latest_backend_status_reason",
        lambda *_args: "backend-domain",
    )
    monkeypatch.setattr(
        evaluation_module,
        "_trace_payload_with_backend_status_reason",
        lambda _execution, trace: trace,
    )
    monkeypatch.setattr(
        evaluation_module,
        "_out_of_domain_note",
        lambda *_args: "out of domain",
    )
    monkeypatch.setattr(
        evaluation_module,
        "_out_of_domain_reason_notes",
        lambda *_args: (),
    )

    infeasible = evaluation_module._infeasible_result(
        "candidate",
        spec,
        cache_key(spec),
        SimpleNamespace(
            margins={"delivered_stream_purity": _margin(feasible=False)},
            failing_gates=("delivered_stream_purity",),
        ),
        execution,
        PROFILE,
    )
    target_infeasible = evaluation_module._target_infeasible_result(
        "candidate",
        spec,
        cache_key(spec),
        execution,
        PROFILE,
        gate="composition_target",
        detail="target not met",
        notes=(),
    )
    pumping_infeasible = evaluation_module._pumping_infeasible_result(
        "candidate",
        spec,
        cache_key(spec),
        execution,
        PROFILE,
        _margin(feasible=False),
    )
    out_of_domain = evaluation_module._out_of_domain_result(
        "candidate",
        spec,
        cache_key(spec),
        execution,
        PROFILE,
        patch=patch,
        schema=RecipeSchema(),
        constraints=None,
    )
    preflight_out_of_domain = evaluation_module._preflight_out_of_domain_result(
        "candidate",
        spec,
        cache_key(spec),
        "backend-domain",
    )

    for scored in (
        infeasible,
        target_infeasible,
        pumping_infeasible,
        out_of_domain,
        preflight_out_of_domain,
    ):
        assert scored.run_reference is not None
        assert (
            scored.run_reference.product_summary["furnace_amortization_status"]
            == "not_evaluated_infeasible"
        )
        assert (
            scored.run_reference.product_summary[
                "furnace_amortization_cost_per_run_usd"
            ]
            is None
        )

    assert len(reference_calls) == 4
    assert all("cost_parameters" not in kwargs for kwargs in reference_calls)
    assert all("coating_margin" not in kwargs for kwargs in reference_calls)

    definitions = objective_definitions(PROFILE)
    objectives = ObjectiveVector(
        tuple(
            ObjectiveValue(
                definition.metric,
                definition.sense,
                1.0,
                definition.units,
                ordinal=definition.ordinal,
            )
            for definition in definitions
        )
    )
    with pytest.raises(ObjectiveComputationError, match="not_evaluated_infeasible"):
        cost_adjusted_objective_scores(
            objectives,
            definitions,
            product_summary={
                "furnace_amortization_status": "not_evaluated_infeasible",
                "furnace_amortization_cost_per_run_usd": None,
            },
        )


def test_feasibility_filter_excludes_infeasible_from_pareto_but_logs_provenance(tmp_path) -> None:
    study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(infeasible={1}),
    )

    pareto = json.loads((tmp_path / "pareto.json").read_text())["pareto"]
    provenance = [
        json.loads(line)
        for line in (tmp_path / "provenance.jsonl").read_text().splitlines()
    ]

    assert "random-7-000001" not in {row["candidate_id"] for row in pareto}
    logged = {row["candidate_id"]: row for row in provenance}
    assert logged["random-7-000001"]["status"] == "infeasible_recipe"
    assert logged["random-7-000001"]["feasibility_margins"]["delivered_stream_purity"]["margin"] < 0


def test_out_of_domain_candidate_is_stored_and_study_continues(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(out_of_domain={1}),
    )

    assert result.winner.candidate_id == "random-7-000002"
    pareto = json.loads((tmp_path / "pareto.json").read_text())
    provenance = _read_provenance(tmp_path)
    logged = {row["candidate_id"]: row for row in provenance}
    stored = {row.candidate_id: row for row in _stored_rows(tmp_path)}

    assert pareto["failure_counts"] == {"out_of_domain": 1}
    assert logged["random-7-000001"]["status"] == "out_of_domain"
    assert logged["random-7-000001"]["failure_category"] == "out_of_domain"
    assert logged["random-7-000001"]["objectives"] == {}
    assert logged["random-7-000001"]["feasibility_margins"]["backend_domain"]["observed"] == 0.0
    trace_summary = logged["random-7-000001"]["trace_summary"]
    assert trace_summary["out_of_domain_crash_point"]["temperature_C"] == pytest.approx(865.0)
    assert trace_summary["out_of_domain_crash_point"]["composition_mol"]["CaO"] == pytest.approx(1.0)
    assert trace_summary["rump_terminal"]["liquid_fraction"] == pytest.approx(0.5)
    assert trace_summary["terminal_rump_by_species_kg"] == {"CaO": 2.0}
    assert "snapshots" not in trace_summary
    assert stored["random-7-000001"].failure_category is FailureCategory.OUT_OF_DOMAIN
    assert stored["random-7-000001"].run_reference is not None
    stored_trace = stored["random-7-000001"].run_reference.trace
    assert stored_trace["out_of_domain_crash_point"]["fO2_log"] == pytest.approx(-9.0)
    assert "snapshots" not in stored_trace


def test_feasible_earned_rump_ood_cache_rejection_warns_and_study_continues(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="simulator.optimize.study")

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(earned_rump_ood={1}),
    )

    assert result.winner.candidate_id == "random-7-000002"
    provenance = _read_provenance(tmp_path)
    logged = {row["candidate_id"]: row for row in provenance}
    stored = {row.candidate_id for row in _stored_rows(tmp_path)}

    assert logged["random-7-000001"]["feasible"] is True
    assert logged["random-7-000001"]["status"] == "ok"
    assert "random-7-000001" not in stored
    assert {"random-7-000000", "random-7-000002"} <= stored
    assert "result_store_write_rejected" in caplog.text
    assert "out_of_domain_provenance" in caplog.text


@pytest.mark.cpu_budget(150)
def test_parallel_one_timeout_records_gap_and_continues(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        2,
        tmp_path,
        seed=7,
        evaluator=_slow_first_then_ok_evaluator,
        # Derived from measured cost, not multiplied; see the budget above
        # _slow_first_then_ok_evaluator for why 2.0 and then 10.0 both failed.
        per_eval_timeout_seconds=_SLOW_FIRST_EVAL_WALL_S,
    )

    provenance = _read_provenance(tmp_path)
    assert result.winner.candidate_id == "random-7-000001"
    assert [row["candidate_id"] for row in provenance] == [
        "random-7-000000",
        "random-7-000001",
    ]
    assert provenance[0]["failure_category"] == "timeout"
    assert provenance[0]["status"] == "not_evaluated"
    assert "best of 1 evaluated, 1 not evaluated" in result.reason
    assert result.reason in (tmp_path / "pareto.json").read_text()
    assert result.reason in (tmp_path / "winner.recipe.yaml").read_text()
    assert result.reason in (tmp_path / "study.summary.json").read_text()
    summary = json.loads((tmp_path / "study.summary.json").read_text())
    gap, = summary["evaluation_coverage"]["gaps"]
    assert gap["patch"] == provenance[0]["optimizer_patch"]
    assert gap["last_simulated_hour"] is None
    assert gap["reason"] == "optimizer_eval_timeout"
    rows = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))
    assert [row["evaluation_coverage"] for row in rows] == ["best of 1 evaluated, 1 not evaluated"]
    assert provenance[1]["status"] == "ok"


def _all_slow_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    time.sleep(30.0)
    return _evaluator()(patch, feedstock, fidelity, profile=profile, candidate_id=candidate_id, **kwargs)


@pytest.mark.cpu_budget(25)
# The eval timeout is 2s. Wall stretches past 25s when the studio is
# busy with campaign-length neighbors. The eval-timeout process pool can
# still be waiting on a loaded studio after two 30s sleeps, so leave the
# project wall guard enough room to record the timeout outcome.
@pytest.mark.timeout(150)
def test_parallel_all_timeouts_is_a_designed_no_winner_outcome(tmp_path) -> None:
    """A study without observations has no result."""
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        2,
        2,
        tmp_path,
        seed=7,
        evaluator=_all_slow_evaluator,
        per_eval_timeout_seconds=2.0,
    )

    provenance = _read_provenance(tmp_path)
    assert result.winner is None
    assert [row["status"] for row in provenance] == ["not_evaluated"] * 2
    assert not result.records and not result.leaderboard
    assert "no result" in result.reason
    summary = json.loads((tmp_path / "study.summary.json").read_text())
    assert summary["evaluated"] == 0
    assert summary["verdict_counts"] == {
        "feasible": 0, "infeasible": 0, "not_attempted": 0, "proposed": 2, "not_evaluated": 2,
    }


@pytest.mark.parametrize("name", ["random", "bayes", "nsga2", "staged", "screen"])
def test_missing_candidate_never_told(tmp_path, monkeypatch, name):
    if name in {"bayes", "nsga2"}:
        pytest.importorskip("optuna")
    strategy = study.resolve_strategy(name, profile=PROFILE, schema=RecipeSchema(), seed=7)

    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap"]))
    result = study.run(PROFILE, FEEDSTOCK, strategy, "internal-analytical", 1, 1, tmp_path, seed=7)
    assert strategy.tell_count == 0
    if name in {"bayes", "nsga2"}:
        trial, = strategy._study.trials
        assert trial.state.name == "FAIL" and trial.values is None
        assert not any("constraint" in key for key in trial.user_attrs)
    if name in {"staged", "screen"}:
        assert "incomplete" in result.reason


def _script_attempts(outcomes, seen=None):
    outcomes = iter(outcomes)

    def evaluate_batch(candidates, *, profile, feedstock, fidelity, constraints, **kwargs):
        candidate, = candidates
        if seen is not None:
            seen.append(candidate)
        outcome = next(outcomes)
        if outcome == "abort":
            raise study.StudyAbort("stop")
        if outcome in ("gap", "legacy"):
            scored = ScoredResult(
                candidate.id, None, None, False, FailureCategory.TIMEOUT,
                notes=("optimizer_eval_timeout",),
                failing_gates=("optimizer_eval_wall_timeout",) if outcome == "legacy" else (),
                run_reference=RunReference(
                    status="timeout" if outcome == "legacy" else "not_evaluated",
                    reason="optimizer_eval_timeout",
                ),
            )
        else:
            scored = _journal_any_id_evaluator(
                candidate.patch, feedstock, fidelity, profile=profile,
                candidate_id=candidate.id, constraints=constraints,
            )
        return [(candidate, scored, False)], 0, None

    return evaluate_batch


@pytest.mark.parametrize("name", ["random", "bayes", "nsga2", "screen"])
def test_successful_late_retry_preserves_history(tmp_path, monkeypatch, name):
    if name in {"bayes", "nsga2"}:
        pytest.importorskip("optuna")
    seen = []
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap", "ok", "ok"], seen))
    args = PROFILE, FEEDSTOCK, name, "internal-analytical", 1, 2, tmp_path
    study.run(*args, seed=7)
    path = tmp_path / "study.events.jsonl"
    original = path.read_bytes()
    study.run(*args, seed=7)
    assert path.read_bytes().startswith(original)
    first, second, retry = seen
    assert retry.id == first.id and retry.patch.canonical_json() == first.patch.canonical_json()
    for _ in range(2):
        strategy = study.load_study_resume_state(tmp_path).strategy
        assert [c.id for c, _ in strategy.results] == [second.id, first.id]
        if name in {"bayes", "nsga2"}:
            assert [t.state.name for t in strategy._study.trials] == ["FAIL", "COMPLETE", "COMPLETE"]
        study.run(*args, seed=7)
    assert len(seen) == 3


@pytest.mark.parametrize("retry", [False, True])
def test_timeout_does_not_duplicate_queued_profile_seed(tmp_path, monkeypatch, retry):
    pytest.importorskip("optuna")
    profile = copy.deepcopy(PROFILE)
    profile["seed_recipes"].append({
        "id": "second", "source_campaign": "C0",
        "patch": {"campaigns": {"C0": {"temp_range_C": [910, 940]}}},
    })
    seen = []
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap", "ok", "ok"], seen))
    args = profile, FEEDSTOCK, "bayes", "internal-analytical", 1, 1 if retry else 3, tmp_path
    study.run(*args, seed=7)
    if retry:
        study.run(*args, seed=7)
        assert seen[1].id == seen[0].id
    else:
        assert seen[1].metadata["seed_id"] == "second"
    trials = study.replay_study(tmp_path).strategy._study.trials
    assert [trial.state.name for trial in trials] == ["FAIL", "WAITING" if retry else "COMPLETE", "COMPLETE"]


def test_abort_during_retry_keeps_unresolved_gap(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap", "ok", "abort", "abort"], seen))
    args = PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 2, tmp_path
    study.run(*args, seed=7)
    for _ in range(2):
        with pytest.raises(study.StudyAbort):
            study.run(*args, seed=7)
        summary = json.loads((tmp_path / "study.summary.json").read_text())
        assert summary["verdict_counts"]["not_evaluated"] == 1
        assert summary["evaluation_coverage"]["gaps"][0]["candidate_id"] == seen[0].id


def test_resume_retries_wall_gap_once(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap"] * 4, seen))
    args = PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 2, tmp_path
    study.run(*args, seed=7)
    study.run(*args, seed=7)
    assert len(seen) == 4 and seen[:2] == seen[2:]
    replay = study.replay_study(tmp_path)
    assert not replay.records and replay.strategy.tell_count == 0
    assert replay.manifest["evaluation_coverage"]["not_evaluated"] == 2


def test_refuse_legacy_timeout_before_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["legacy"]))
    args = PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 1, tmp_path
    study.run(*args, seed=7)
    journal = tmp_path / "study.events.jsonl"
    original = journal.read_bytes()
    monkeypatch.setattr(study, "_ask_batch", lambda *a, **k: pytest.fail("unexpected ask"))
    with pytest.raises(study.StudyReplayError, match="1 candidate scored as infeasible.*start a new study"):
        study.run(*args, seed=7)
    assert journal.read_bytes() == original


def test_report_legacy_timeouts_qualifies_winner(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["ok", "legacy", "legacy"]))
    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, tmp_path, seed=7)
    replay = study.replay_study(tmp_path)
    assert len(replay.records) == 1 and replay.records[0].feasible
    assert "best of 1 evaluated, 2 not evaluated; the search itself was influenced by 2 timeouts" in replay.warnings[-1]


def test_stage_transition_waits_for_original_member(tmp_path, monkeypatch):
    profile = {**PROFILE, "staged": {"beam_width": 1, "children_per_parent": 2}}
    seen = []
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap", "ok", "ok", "ok"], seen))
    args = profile, FEEDSTOCK, "staged", "internal-analytical", 1, 3, tmp_path
    first = study.run(*args, seed=7)
    assert "stage incomplete" in first.reason and len(seen) == 2
    study.run(*args, seed=7)
    assert seen[2].id == seen[0].id
    assert [candidate.metadata["stage_index"] for candidate in seen] == [0, 0, 0, 1]
    assert [r.candidate_id for r in study.replay_study(tmp_path).records] == [c.id for c in seen[1:]]


@pytest.mark.parametrize("prior", [[], ["ok"]])
def test_abort_retains_coverage(tmp_path, monkeypatch, prior):
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["gap", *prior, "abort"]))
    with pytest.raises(study.StudyAbort):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, tmp_path, seed=7)
    coverage = json.loads((tmp_path / "study.summary.json").read_text())["evaluation_coverage"]
    assert coverage["evaluated"] == len(prior) and coverage["not_evaluated"] == 1
    assert "evaluation_coverage" in (tmp_path / "leaderboard.csv").read_text().splitlines()[0]


def test_all_infeasible_completes_with_no_feasible_winner(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(infeasible={0, 1, 2}),
    )

    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    leaderboard_rows = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))

    assert result.status == "completed-no-feasible-winner"
    assert result.reason == "completed-no-feasible-winner"
    assert result.winner is None
    assert result.pareto == ()
    assert len(result.records) == 3
    assert len(result.leaderboard) == 3
    summary = json.loads((tmp_path / "study.summary.json").read_text())
    assert summary["verdict_counts"]["infeasible"] == 3
    assert "not_evaluated" not in summary["verdict_counts"]
    assert "best of" not in pareto_payload["selection_rule"]
    assert "evaluation_coverage" not in leaderboard_rows[0]
    assert pareto_payload["pareto"] == []
    assert pareto_payload["status"] == "completed-no-feasible-winner"
    assert pareto_payload["winner_candidate_id"] is None
    assert [row["candidate_id"] for row in leaderboard_rows] == [
        "random-7-000000",
        "random-7-000001",
        "random-7-000002",
    ]
    assert {row["is_winner"] for row in leaderboard_rows} == {"False"}
    assert all(row["margin_delivered_stream_purity"] for row in leaderboard_rows)
    assert len(_read_provenance(tmp_path)) == 3
    assert len(_stored_rows(tmp_path)) == 3
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_stale_profile_refusal_flows_through_study_as_named_failure(tmp_path) -> None:
    result = study.run(
        _stale_melt_target_profile(),
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        1,
        tmp_path,
        seed=7,
    )

    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    provenance = _read_provenance(tmp_path)
    leaderboard = list(csv.DictReader((tmp_path / "leaderboard.csv").open()))

    assert result.status == "completed-no-feasible-winner"
    assert result.winner is None
    assert pareto_payload["failure_counts"] == {"stale_profile": 1}
    assert provenance[0]["status"] == "stale_profile"
    assert provenance[0]["failure_category"] == "stale_profile"
    assert leaderboard[0]["rank"] == "1"
    assert leaderboard[0]["composition_target:stale-profile-target"] == ""
    assert "delivered_stream_purity" in provenance[0]["notes"][0]
    assert "residual_rump_at_stop" in provenance[0]["notes"][0]
    assert "FORCE_PROFILES=1" in provenance[0]["notes"][0]
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_cli_stale_profile_file_runs_as_ranked_unavailable_candidate(tmp_path) -> None:
    profile_path = tmp_path / "stale-melt-profile.yaml"
    profile_path.write_text(
        yaml.safe_dump(_stale_melt_target_profile()),
        encoding="utf-8",
    )
    out_dir = tmp_path / "stale-profile-cli"

    exit_code = optimizer_cli.main(
        [
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            str(profile_path),
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(out_dir),
            "--seed",
            "7",
        ]
    )

    assert exit_code == 0
    status = json.loads((out_dir / "job_status.json").read_text(encoding="utf-8"))
    pareto = json.loads((out_dir / "pareto.json").read_text(encoding="utf-8"))
    leaderboard = list(csv.DictReader((out_dir / "leaderboard.csv").open()))
    provenance = _read_provenance(out_dir)

    assert status["status"] == "completed-no-feasible-winner"
    assert status["success"] is True
    assert pareto["failure_counts"] == {"stale_profile": 1}
    assert len(leaderboard) == 1
    assert leaderboard[0]["rank"] == "1"
    assert leaderboard[0]["composition_target:stale-profile-target"] == ""
    assert provenance[0]["failure_category"] == "stale_profile"
    assert "FORCE_PROFILES=1" in provenance[0]["notes"][0]


def test_all_out_of_domain_completes_no_feasible_and_logs_count(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(out_of_domain={0, 1, 2}),
    )

    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    assert result.status == "completed-no-feasible-winner"
    assert result.winner is None
    assert pareto_payload["pareto"] == []
    assert pareto_payload["winner_candidate_id"] is None
    assert pareto_payload["status"] == "completed-no-feasible-winner"
    assert pareto_payload["failure_counts"] == {"out_of_domain": 3}
    assert len(_read_provenance(tmp_path)) == 3
    assert len(list(csv.DictReader((tmp_path / "leaderboard.csv").open()))) == 3
    stored = _stored_rows(tmp_path)
    assert len(stored) == 3
    assert {row.failure_category for row in stored} == {FailureCategory.OUT_OF_DOMAIN}
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_single_feasible_point_is_winner(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(infeasible={0, 2}),
    )

    assert [record.candidate_id for record in result.pareto] == ["random-7-000001"]
    assert result.winner.candidate_id == "random-7-000001"
    pareto_payload = json.loads((tmp_path / "pareto.json").read_text())
    assert [row["candidate_id"] for row in pareto_payload["pareto"]] == ["random-7-000001"]


def test_winner_tie_determinism_uses_sampling_order_not_cache_key() -> None:
    """Exact ties follow sampling order even when cache_key sorts the other way.

    Records arrive last-sample-first, which is what a reversed completion
    batch looks like. ``cache_key`` is not part of the rank key: a smaller
    hash on the later sample must not win, and dropping the sampling-order
    component makes a stable sort keep that arrival order.
    """

    definitions = study.objective_definitions(PROFILE)

    def record(candidate_id: str, cache: str) -> study.StudyRecord:
        return study.StudyRecord(
            candidate_id=candidate_id,
            patch=RecipePatch({}),
            feasible=True,
            status="ok",
            objectives={
                "oxygen_kg": 10.0,
                ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC: 5.0,
            },
            feasibility_margins={},
            cache_key=cache,
            product_summary={
                "furnace_amortization_status": "available",
                "furnace_amortization_batch_cost_equivalents": 0.0,
            },
        )

    # Arrival order is the reverse of sampling order. Later samples also
    # carry the lexicographically smaller cache key.
    records = (
        record("random-7-000002", "reverse-000000"),
        record("random-7-000001", "reverse-000001"),
        record("random-7-000000", "reverse-000002"),
    )
    ranked = sorted(records, key=lambda row: study._rank_key(row, definitions))
    assert [row.candidate_id for row in ranked] == [
        "random-7-000000",
        "random-7-000001",
        "random-7-000002",
    ]
    by_cache = sorted(records, key=lambda row: (row.cache_key or "", row.candidate_id))
    assert by_cache[0].candidate_id == "random-7-000002"


def test_completed_rerun_preserves_provenance_without_duplicating_rows(tmp_path) -> None:
    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, tmp_path, seed=7, evaluator=_evaluator())
    before = _read_provenance(tmp_path)
    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, tmp_path, seed=7, evaluator=_evaluator())

    provenance = _read_provenance(tmp_path)
    assert len(provenance) == 3
    assert provenance == before
    assert len(_stored_rows(tmp_path)) == 3


def test_completed_rerun_replays_journal_without_mutating_provenance(tmp_path) -> None:
    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, tmp_path, seed=7, evaluator=_evaluator())
    before = _read_provenance(tmp_path)
    with sqlite3.connect(tmp_path / "cache.sqlite") as conn:
        conn.execute(
            """
            UPDATE results
            SET feasible = 0, failing_gates = ?
            WHERE candidate_id = ?
            """,
            (json.dumps(["delivered_stream_purity"]), "random-7-000002"),
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(),
    )

    assert result.winner.candidate_id == "random-7-000002"
    by_id = {record.candidate_id: record for record in result.records}
    assert by_id["random-7-000002"].feasible is True
    assert _read_provenance(tmp_path) == before


def test_engine_bug_result_aborts_without_pareto(tmp_path) -> None:
    with pytest.raises(study.StudyAbort):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "random",
            "internal-analytical",
            1,
            1,
            tmp_path,
            seed=7,
            evaluator=_evaluator(engine_bug={0}),
        )

    assert not (tmp_path / "pareto.json").exists()


def test_nonfinite_payload_result_continues_and_counts_failure(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(non_finite_payload={0}),
    )

    assert result.winner is not None
    records = _read_provenance(tmp_path)
    assert len(records) == 3
    assert records[0]["failure_category"] == "non_finite_payload"
    summary = json.loads((tmp_path / "pareto.json").read_text())
    assert summary["failure_counts"] == {"non_finite_payload": 1}
    stored = _stored_rows(tmp_path)
    assert any(
        row.failure_category is FailureCategory.NON_FINITE_PAYLOAD
        for row in stored
    )


def test_invalid_recipe_result_continues_and_counts_failure(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        tmp_path,
        seed=7,
        evaluator=_evaluator(invalid_recipe={0}),
    )

    assert result.winner is not None
    records = _read_provenance(tmp_path)
    assert len(records) == 3
    assert records[0]["failure_category"] == "invalid_recipe"
    summary = json.loads((tmp_path / "pareto.json").read_text())
    assert summary["failure_counts"] == {"invalid_recipe": 1}
    stored = _stored_rows(tmp_path)
    assert any(
        row.failure_category is FailureCategory.INVALID_RECIPE
        for row in stored
    )


@pytest.mark.parametrize(
    ("bad_patch", "hours"),
    [
        pytest.param(
            RecipePatch({("campaigns", "C0", "temp_range_C"): 900.0}),
            1,
            id="scalar-campaign-temperature-range",
        ),
        pytest.param(
            RecipePatch(
                {
                    ("campaigns", "C0b_p_cleanup", "pO2_mbar"): 6.628,
                    ("campaigns", "C0b_p_cleanup", "pO2_mbar_default"): 4.108,
                    ("campaigns", "C0b_p_cleanup", "p_total_mbar_default"): 4.108,
                }
            ),
            30,
            id="runtime-oxygen-partial-above-total",
        ),
    ],
)
def test_bad_recipe_candidate_is_scored_and_study_reaches_budget(
    tmp_path: Path,
    bad_patch: RecipePatch,
    hours: int,
) -> None:
    budget = 4
    profile = yaml.safe_load(
        Path("data/optimize_profiles/lunar_highland.yaml").read_text(
            encoding="utf-8"
        )
    )
    feedstock = str(profile["feedstock"])
    profile["run"]["hours"] = hours
    profile["fidelities"][ANALYTICAL_BACKEND_SERIALIZATION_TOKEN]["hours"] = hours
    bad_candidate_id = "fixed-000000"
    bad_result = evaluate(
        bad_patch,
        feedstock,
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        profile=profile,
        candidate_id=bad_candidate_id,
    )
    assert not bad_result.feasible, bad_result
    assert bad_result.failure_category is FailureCategory.INVALID_RECIPE
    assert bad_result.eval_spec is not None
    assert bad_result.cache_key == cache_key(bad_result.eval_spec)
    assert bad_result.run_reference is not None
    assert bad_result.run_reference.backend_status == "unavailable"
    assert bad_result.run_reference.backend_authoritative is not True
    candidates = [
        Candidate(
            id=f"fixed-{index:06d}",
            patch=(
                bad_patch
                if index == 0
                else RecipePatch(
                    {
                        ("campaigns", "C0", "temp_range_C"):
                            [900.0 + index, 940.0 + index]
                    }
                )
            ),
        )
        for index in range(budget)
    ]

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        if candidate_id == bad_candidate_id:
            return bad_result
        cached_result = _journal_cache_evaluator(
            patch,
            feedstock,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            **kwargs,
        )
        objectives = ObjectiveVector(
            values=tuple(
                ObjectiveValue(
                    definition.metric,
                    definition.sense,
                    0.0,
                    definition.units,
                    ordinal=definition.ordinal,
                )
                for definition in objective_definitions(profile)
            )
        )
        return replace(cached_result, objectives=objectives)

    result = study.run(
        profile,
        feedstock,
        _FixedCandidateStrategy(tuple(candidates)),
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        parallel=1,
        budget=budget,
        out_dir=tmp_path / "bad-recipe-budget",
        evaluator=evaluator,
    )

    assert result.status == study.COMPLETED_STATUS
    assert len(result.records) == budget
    bad_result = next(
        record for record in result.records if record.candidate_id == bad_candidate_id
    )
    assert not bad_result.feasible
    assert bad_result.failure_category == FailureCategory.INVALID_RECIPE.value
    assert bad_result.eval_spec is not None
    assert bad_result.cache_key == cache_key(bad_result.eval_spec)


def test_invalid_patch_without_artifacts_does_not_abort_study(tmp_path: Path) -> None:
    budget = 4
    bad_candidate_id = "fixed-000000"
    bad_patch = RecipePatch(
        {("campaigns", "C0b_p_cleanup", "p_total_mbar_default"): 4.108}
    )
    candidates = [
        Candidate(
            id=f"fixed-{index:06d}",
            patch=(
                RecipePatch(
                    {
                        ("campaigns", "C0", "temp_range_C"):
                            [900.0 + index, 940.0 + index]
                    }
                )
            ),
        )
        for index in range(budget)
    ]

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        if candidate_id == bad_candidate_id:
            return evaluate(
                bad_patch,
                feedstock,
                fidelity,
                profile=profile,
                candidate_id=candidate_id,
                schema=kwargs.get("schema"),
                constraints=kwargs.get("constraints"),
            )
        return _journal_cache_evaluator(
            patch,
            feedstock,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            **kwargs,
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        _FixedCandidateStrategy(tuple(candidates)),
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        parallel=1,
        budget=budget,
        out_dir=tmp_path / "invalid-patch-budget",
        evaluator=evaluator,
    )

    assert result.status == study.COMPLETED_STATUS
    assert len(result.records) == budget
    bad_result = next(
        record for record in result.records if record.candidate_id == bad_candidate_id
    )
    assert bad_result.failure_category == FailureCategory.INVALID_PATCH.value
    assert bad_result.eval_spec is None
    assert bad_result.cache_key is None


def test_typed_physics_refusals_are_stored_and_study_continues(tmp_path) -> None:
    refusal_cases = _study_typed_refusal_cases()
    profile = copy.deepcopy(PROFILE)
    profile["fidelities"]["internal-analytical"] = copy.deepcopy(
        profile["fidelities"][ANALYTICAL_BACKEND_SERIALIZATION_TOKEN]
    )

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        index = _sequence(candidate_id)
        if index < len(refusal_cases):
            _, _, exc, execution = refusal_cases[index]
            return evaluate(
                patch,
                feedstock,
                fidelity,
                profile=profile,
                candidate_id=candidate_id,
                executor=_StudyFakeExecutor(exc=exc, execution=execution),
                schema=kwargs.get("schema") or RecipeSchema(),
                constraints=kwargs.get("constraints"),
            )
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 10.0 + index, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(status="ok", trace={"backend_status": "ok"}),
        )

    result = study.run(
        profile,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        len(refusal_cases) + 1,
        tmp_path,
        seed=7,
        evaluator=evaluator,
    )

    winner_id = f"random-7-{len(refusal_cases):06d}"
    assert result.winner is not None
    assert result.winner.candidate_id == winner_id
    summary = json.loads((tmp_path / "pareto.json").read_text())
    assert summary["failure_counts"] == {"physics_refused": len(refusal_cases)}
    provenance = {row["candidate_id"]: row for row in _read_provenance(tmp_path)}

    for index, (family, expected_reason, _, _) in enumerate(refusal_cases):
        candidate_id = f"random-7-{index:06d}"
        row = provenance[candidate_id]
        assert family
        assert row["status"] == "physics_refused"
        assert row["failure_category"] == "physics_refused"
        assert expected_reason in row["notes"]
        assert row["feasibility_margins"]["physics_refusal"]["detail"] == expected_reason
        assert row["trace_summary"]["refusal_reason"] == expected_reason


def test_poisoned_candidate_is_recorded_and_study_evaluates_healthy_candidate(
    tmp_path,
) -> None:
    poisoned = PoisonedHourError(
        PoisonedHourState(
            hour=160,
            committed_transition_count=3,
            aborting_exception_summary=(
                "ProposalRejected: partial withdrawal from mixed-origin "
                "process.overhead_gas.Na requires an explicitly amalgamated pool"
            ),
            aborting_exception_type=ProposalRejected,
        )
    )
    healthy_evaluator = _evaluator()

    def evaluator(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        if _sequence(candidate_id) == 0:
            return evaluate(
                patch,
                feedstock,
                fidelity,
                profile=profile,
                candidate_id=candidate_id,
                executor=_StudyFakeExecutor(exc=poisoned),
                schema=kwargs.get("schema") or RecipeSchema(),
                constraints=kwargs.get("constraints"),
            )
        return healthy_evaluator(
            patch,
            feedstock,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            **kwargs,
        )

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        2,
        tmp_path / "poisoned-candidate-study",
        seed=7,
        evaluator=evaluator,
    )

    assert result.status == study.COMPLETED_STATUS
    assert len(result.records) == 2
    poisoned_record = next(
        record for record in result.records if record.candidate_id.endswith("000000")
    )
    healthy_record = next(
        record for record in result.records if record.candidate_id.endswith("000001")
    )
    assert poisoned_record.failure_category == FailureCategory.PHYSICS_REFUSED.value
    assert poisoned_record.failing_gates == ("physics_refusal",)
    assert "process.overhead_gas.Na" in poisoned_record.feasibility_margins[
        "physics_refusal"
    ]["detail"]
    assert healthy_record.feasible
    summary = json.loads(
        (tmp_path / "poisoned-candidate-study" / "pareto.json").read_text()
    )
    assert summary["failure_counts"] == {"physics_refused": 1}


def test_all_invalid_recipe_results_fail_loud_with_counts(tmp_path) -> None:
    with pytest.raises(
        study.StudyNoFeasibleError,
        match=r"failure_counts=.*invalid_recipe",
    ):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "random",
            "internal-analytical",
            1,
            2,
            tmp_path,
            seed=7,
            evaluator=_evaluator(invalid_recipe={0, 1}),
        )

    summary = json.loads((tmp_path / "pareto.json").read_text())
    assert summary["failure_counts"] == {"invalid_recipe": 2}
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_all_nonfinite_payload_results_fail_loud_with_counts(tmp_path) -> None:
    with pytest.raises(
        study.StudyNoFeasibleError,
        match=r"all candidates failed with non_finite_payload.*failure_counts",
    ):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "random",
            "internal-analytical",
            1,
            2,
            tmp_path,
            seed=7,
            evaluator=_evaluator(non_finite_payload={0, 1}),
        )

    summary = json.loads((tmp_path / "pareto.json").read_text())
    assert summary["failure_counts"] == {"non_finite_payload": 2}
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_feasible_nonfinite_margin_aborts_without_pareto(tmp_path) -> None:
    def bad_margin(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **_: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile)
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 1.0, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
                )
            ),
            feasibility_margins={
                "delivered_stream_purity": _margin(margin=math.nan),
            },
        )

    with pytest.raises(study.StudyAbort, match="margin.*NaN"):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 1, tmp_path, evaluator=bad_margin)

    assert not (tmp_path / "pareto.json").exists()
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_infeasible_nonfinite_margin_aborts_without_pareto(tmp_path) -> None:
    def bad_margin(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **_: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile)
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=False,
            failure_category=FailureCategory.INFEASIBLE_RECIPE,
            feasibility_margins={
                "delivered_stream_purity": _margin(feasible=False, observed=math.nan),
            },
            failing_gates=("delivered_stream_purity",),
        )

    with pytest.raises(study.StudyAbort, match="observed.*NaN"):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 1, tmp_path, evaluator=bad_margin)

    assert not (tmp_path / "pareto.json").exists()
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_infeasible_missing_metadata_aborts_before_ok_artifacts(tmp_path) -> None:
    produced_status = tmp_path / "produced-status.txt"

    def unmarked_infeasible(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **_: Any,
    ) -> ScoredResult:
        result = ScoredResult(
            candidate_id=candidate_id,
            eval_spec=None,
            cache_key=None,
            feasible=False,
            failure_category=None,
            feasibility_margins={},
            run_reference=_run_reference(status="ok"),
        )
        produced_status.write_text(study._status(result), encoding="utf-8")
        return result

    with pytest.raises(study.StudyAbort, match="eval_spec/cache_key"):
        study.run(
            PROFILE,
            FEEDSTOCK,
            "random",
            "internal-analytical",
            1,
            1,
            tmp_path,
            evaluator=unmarked_infeasible,
        )

    assert produced_status.read_text(encoding="utf-8") == "ok"
    assert not (tmp_path / "pareto.json").exists()
    assert not _read_provenance(tmp_path)
    assert not _stored_rows(tmp_path)


def test_nonfinite_objective_aborts_without_pareto(tmp_path) -> None:
    def bad_objective(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **_: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile)
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives={"oxygen_kg": math.nan, "energy_kWh": 1.0},
            feasibility_margins={"delivered_stream_purity": _margin()},
            run_reference=_run_reference(
                status="ok",
                trace={"backend_status": "diagnostic_stub"},
            ),
        )

    with pytest.raises(study.StudyAbort, match="oxygen_kg is non-finite"):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 1, tmp_path, evaluator=bad_objective)

    assert not (tmp_path / "pareto.json").exists()
    assert not (tmp_path / "winner.recipe.yaml").exists()


def test_feasible_nonfinite_or_unmarked_result_is_rejected(tmp_path) -> None:
    def unmarked(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **_: Any,
    ) -> ScoredResult:
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=None,
            cache_key=None,
            feasible=True,
            objectives=ObjectiveVector(
                (
                    ObjectiveValue("oxygen_kg", "maximize", 1.0, "kg", ordinal=0),
                    ObjectiveValue("energy_kWh", "minimize", 1.0, "kWh", ordinal=1),
                )
            ),
        )

    with pytest.raises(study.StudyAbort, match="eval_spec/cache_key"):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 1, tmp_path, evaluator=unmarked)


def test_study_result_records_are_light_no_trace_or_snapshots(tmp_path) -> None:
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        2,
        tmp_path,
        seed=7,
        evaluator=_evaluator(),
    )

    assert not hasattr(result.leaderboard[0], "run_reference")
    assert not hasattr(result.leaderboard[0], "snapshots")
    assert not _contains_key(result, "snapshots")


def test_cli_folds_legacy_fidelity_before_choices_validation() -> None:
    args = optimizer_cli._parser().parse_args(
        [
            "--feedstock",
            FEEDSTOCK,
            "--strategy",
            "random",
            "--fidelity",
            LEGACY_ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            "--budget",
            "1",
        ]
    )

    assert args.fidelity == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN


def test_cli_help_unknowns_and_budget_one_stub_run(tmp_path) -> None:
    help_run = subprocess.run(
        [sys.executable, "-m", "simulator.optimize", "--help"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert help_run.returncode == 0
    assert "--strategy" in help_run.stdout

    bad_strategy = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "bogus",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_strategy.returncode != 0
    assert "invalid choice" in bad_strategy.stderr

    bad_feedstock = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            "not_a_feedstock",
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_feedstock.returncode != 0
    assert "unknown feedstock" in bad_feedstock.stderr

    bad_profile = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "not_a_profile",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_profile.returncode != 0
    assert "invalid choice" in bad_profile.stderr

    bad_fidelity = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "bogus",
            "--budget",
            "1",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_fidelity.returncode != 0
    assert "invalid choice" in bad_fidelity.stderr

    bad_budget = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "0",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_budget.returncode != 0
    assert "must be positive" in bad_budget.stderr

    bad_pin = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--pin",
            "C2A_staged.stages.sio_window.not_a_knob",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_pin.returncode != 0
    assert "pin path matches no optimizer knob" in bad_pin.stderr

    existing_file = tmp_path / "not-a-directory"
    existing_file.write_text("occupied", encoding="utf-8")
    bad_out = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(existing_file),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_out.returncode != 0
    assert "error: output path exists and is not a directory" in bad_out.stderr
    assert "Traceback" not in bad_out.stderr

    cli_profile = _write_cli_physics_smoke_profile(tmp_path)
    staged = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            str(cli_profile),
            "--strategy",
            "staged",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(tmp_path / "staged"),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert "strategy: staged->StagedStrategy" in staged.stdout

    out_dir = tmp_path / "cli-run"
    instrumentation_dir = tmp_path / "perf-instrumentation"
    instrumentation_dir.mkdir()
    event_log = tmp_path / "perf-events.tsv"
    (instrumentation_dir / "sitecustomize.py").write_text(
        """
import os

def _record_perf_event(event):
    path = os.environ.get("REGOLITH_PERF_EVENT_LOG")
    if not path:
        return
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, f"{os.getpid()}\\t{event}\\n".encode("utf-8"))
    finally:
        os.close(fd)

from simulator.vapour_rail.catalog import VapourRailCatalog
_legacy_view = VapourRailCatalog.legacy_view
def _count_legacy_view(self):
    _record_perf_event("legacy_view")
    return _legacy_view(self)
VapourRailCatalog.legacy_view = _count_legacy_view

from simulator.engine_pool import WarmEngineWorker
_own_launch = WarmEngineWorker._own_launch
def _count_launch(self, launch):
    _record_perf_event("engine_launch")
    return _own_launch(self, launch)
WarmEngineWorker._own_launch = _count_launch

from simulator.melt_backend.magemin import MAGEMinBackend
_magemin_initialize = MAGEMinBackend.initialize
def _count_magemin_initialize(self, *args, **kwargs):
    _record_perf_event("magemin_initialize")
    return _magemin_initialize(self, *args, **kwargs)
MAGEMinBackend.initialize = _count_magemin_initialize
_magemin_equilibrate = MAGEMinBackend.equilibrate
def _count_magemin_equilibrate(self, *args, **kwargs):
    _record_perf_event("magemin_equilibrate")
    return _magemin_equilibrate(self, *args, **kwargs)
MAGEMinBackend.equilibrate = _count_magemin_equilibrate
""",
        encoding="utf-8",
    )
    instrumented_env = os.environ.copy()
    instrumented_env["REGOLITH_PERF_EVENT_LOG"] = str(event_log)
    repo_root = str(Path(__file__).resolve().parents[1])
    pythonpath = [str(instrumentation_dir), repo_root]
    if instrumented_env.get("PYTHONPATH"):
        pythonpath.append(instrumented_env["PYTHONPATH"])
    instrumented_env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    good = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.optimize",
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            str(cli_profile),
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(out_dir),
            "--seed",
            "7",
            # c3 adds four substage route dimensions. Keep this C0 artifact
            # smoke test on its original sampler subspace and shipped routes.
            *[
                argument
                for spec in RecipeSchema().search_allowlist
                if spec.path[-1] == "stage3_route"
                for argument in ("--pin", ".".join(spec.path))
            ],
        ],
        text=True,
        capture_output=True,
        check=False,
        env=instrumented_env,
    )
    assert good.returncode == 0, good.stderr
    events_by_pid: dict[int, dict[str, int]] = {}
    for line in event_log.read_text(encoding="utf-8").splitlines():
        raw_pid, event = line.split("\t", maxsplit=1)
        events = events_by_pid.setdefault(int(raw_pid), {})
        events[event] = events.get(event, 0) + 1
    # The merged smoke runs one hour of C2A_continuous, so it does not enter
    # b-080's C0 AUTO_APPLY sequence. Its one simulator initialization, four
    # compatibility projections, and one legacy adapter lookup account for
    # six legacy_view calls. The single MAGEMin liquidus scan samples 37 grid
    # points from 400-2200 C, then 11 midpoint samples across the two 50 C
    # brackets to reach 2 C, for 48 equilibrates and one initialization.
    # Pin those code-derived work units and the single engine launch.
    evaluator_pids = [
        pid
        for pid, events in events_by_pid.items()
        if events.get("legacy_view", 0) == 6
    ]
    assert len(evaluator_pids) == 1, events_by_pid
    assert events_by_pid[evaluator_pids[0]].get("engine_launch", 0) == 1
    assert events_by_pid[evaluator_pids[0]].get("magemin_initialize", 0) == 1
    assert events_by_pid[evaluator_pids[0]].get("magemin_equilibrate", 0) == 48
    assert (out_dir / "pareto.json").exists()
    # d-367/d-412: a refused wall figure leaves furnace cost unpriced;
    # the candidate still ranks on its available physical objectives.
    # This profile evaluates its one-hour C2A_continuous campaign. It does
    # not enter the C0 AUTO_APPLY sequence or encounter a C6 refusal. The
    # available physical objectives make the single feasible candidate rankable.
    assert (out_dir / "winner.recipe.yaml").is_file()
    status = json.loads((out_dir / "job_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "SUCCEEDED"
    assert status["study_status"] == "completed"
    assert status["success"] is True
    winner_id = status["winner_candidate_id"]
    pareto = json.loads((out_dir / "pareto.json").read_text(encoding="utf-8"))
    assert pareto["status"] == "completed"
    assert pareto["winner_candidate_id"] == winner_id
    assert winner_id == "random-7-000000"
    with (out_dir / "leaderboard.csv").open() as handle:
        leaderboard = list(csv.DictReader(handle))
    assert leaderboard[0]["candidate_id"] == winner_id
    assert leaderboard[0]["furnace_cost_comparison_flag"] == "furnace cost excluded: 1 of 1 unpriced"
    assert leaderboard[0]["furnace_cost_penalty_applied"] == "False"
    winner_rows = [
        row for row in pareto["pareto"] if row.get("candidate_id") == winner_id
    ]
    assert winner_rows
    summary = winner_rows[0].get("product_summary") or {}
    assert summary["lifespan_cost_status"] == "wall_deposit_unavailable"
    assert summary["furnace_amortization_status"] == "batch_cost_unavailable"
    assert summary["furnace_amortization_batch_cost_equivalents"] is None
    authority = summary["wall_deposit_sticking_authority"]
    bookings = {item["species"]: item for item in summary["wall_supply_bound_bookings"]}
    # d-424/d-367: this cold hour did not evaluate a transport pO2.
    # CrO2's oxygen-dependent activity-1 law cannot price a zero bound.
    assert "CrO2" not in bookings
    assert authority["supply_unavailable"]["CrO2"] == ["missing_recorded_pO2"]
    assert authority["output_status"] == "status_bearing"
    assert authority.get("wall_saturation_pressure_refused_species") in (None, [])
    assert (
        authority["vapour_carrier_authority_status_by_species"]["CrO2"]
        == "refused"
    )
    assert (
        authority["vapour_carrier_authority_by_species"]["CrO2"]["pressure"][
            "code"
        ]
        == "missing_evidence"
    )
    provenance = _read_provenance(out_dir)
    assert len(provenance) == 1
    assert provenance[0]["candidate_id"] == "random-7-000000"
    assert provenance[0]["feasible"] is True
    assert provenance[0]["failing_gates"] == []
    provenance_summary = provenance[0]["product_summary"]
    assert provenance_summary["lifespan_cost_status"] == "wall_deposit_unavailable"
    assert provenance_summary["furnace_amortization_status"] == "batch_cost_unavailable"
    assert any(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in provenance[0]["objectives"].values()
    )


def test_cli_forwards_repeatable_pin_to_optimizer_run(tmp_path, monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            out_dir=kwargs["out_dir"],
            winner=SimpleNamespace(candidate_id="winner"),
        )

    monkeypatch.setattr(optimizer_cli, "run", fake_run)

    result = optimizer_cli.main(
        [
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(tmp_path),
            "--warm-start-from",
            str(tmp_path / "prior-run"),
            "--pin",
            "C2A_staged.stages.alkali_early_fe.target_C",
            "--pin",
            "C2A_staged.stages.sio_window.target_C",
        ]
    )

    assert result == 0
    assert captured["pinned_paths"] == [
        "C2A_staged.stages.alkali_early_fe.target_C",
        "C2A_staged.stages.sio_window.target_C",
    ]
    assert captured["warm_start_from"] == str(tmp_path / "prior-run")


def test_cli_constrained_max_overlay_forwards_hardware_caps(tmp_path, monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            out_dir=kwargs["out_dir"],
            winner=SimpleNamespace(candidate_id="winner"),
        )

    monkeypatch.setattr(optimizer_cli, "run", fake_run)

    result = optimizer_cli.main(
        [
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(tmp_path),
            "--constrained-max",
            "--furnace-temp-cap-C",
            "1300",
            "--cycle-time-cap-h",
            "12",
        ]
    )

    assert result == 0
    profile = captured["profile"]
    metrics = {objective["metric"] for objective in profile["objectives"]}
    assert profile["profile_id"].endswith("-constrained-max")
    assert "coating" in profile["constraints"]["gates"]
    assert "furnace_temperature" in profile["constraints"]["gates"]
    assert "cycle_time" in profile["constraints"]["gates"]
    assert profile["constraints"]["furnace_T_max_C"] == pytest.approx(1300.0)
    assert profile["constraints"]["cycle_time_max_h"] == pytest.approx(12.0)
    assert "solar_thermal_flux_h" in metrics
    assert "furnace_lifespan_consumed_fraction" in metrics


@pytest.mark.parametrize(
    ("extra_args", "message"),
    [
        (["--constrained-max"], "--constrained-max requires at least one hardware cap"),
        (["--furnace-temp-cap-C", "1300"], "require --constrained-max"),
        (["--cycle-time-cap-h", "12"], "require --constrained-max"),
    ],
)
def test_cli_rejects_incoherent_constrained_max_args(
    tmp_path,
    capsys,
    extra_args: list[str],
    message: str,
) -> None:
    with pytest.raises(SystemExit) as exc:
        optimizer_cli.main(
            [
                "--feedstock",
                FEEDSTOCK,
                "--profile",
                "default",
                "--strategy",
                "random",
                "--fidelity",
                "internal-analytical",
                "--budget",
                "1",
                "--out",
                str(tmp_path),
                *extra_args,
            ]
        )

    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_constrained_max_furnace_cap_e2e_writes_leaderboard(tmp_path) -> None:
    # One-hour C2A_continuous smoke. d-424 requires committed pO2 for
    # elemental/suboxide supply bounds, even in this cold window.
    # A C0 start would continue through later steps. The live
    # continuation pin is test_lunar_highland_c0_horizon_changes_extracted_metals.
    out_dir = tmp_path / "constrained-max"
    cli_profile = _write_cli_physics_smoke_profile(tmp_path)

    result = optimizer_cli.main(
        [
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            str(cli_profile),
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(out_dir),
            "--constrained-max",
            "--furnace-temp-cap-C",
            "1300",
        ]
    )

    assert result == 0
    leaderboard_path = out_dir / "leaderboard.csv"
    assert leaderboard_path.exists()
    rows = list(csv.DictReader(leaderboard_path.open()))
    assert rows
    assert rows[0]["rank"] == "1"
    assert rows[0]["is_winner"] == "False"
    assert rows[0]["furnace_cost_comparison_flag"] == "furnace cost excluded: 1 of 1 unpriced"
    assert "furnace_lifespan_consumed_fraction" in rows[0]
    assert rows[0]["furnace_lifespan_consumed_fraction"] == ""
    # Seed 0 starts at 40 C (313.15 K), without committed pO2. d-424 leaves
    # reductive carrier supply bounds unavailable; d-367 keeps that typed
    # refusal from becoming zero. d-429 excludes only the furnace-cost term,
    # so the hard coating gate still rejects this candidate while other
    # objectives keep it rankable.
    assert rows[0]["lifespan_cost_status"] == "wall_deposit_unavailable"
    provenance = _read_provenance(out_dir)
    assert len(provenance) == 1
    summary = provenance[0]["product_summary"]
    assert summary["lifespan_cost_status"] == "wall_deposit_unavailable"
    assert summary["wall_deposit_refusal"]
    assert provenance[0]["feasible"] is False
    assert provenance[0]["failing_gates"] == ["coating"]
    authority = summary["wall_deposit_sticking_authority"]
    assert authority["code"] == "wall_deposit_vapour_carrier_non_authoritative"
    assert authority["output_status"] == "status_bearing"
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["authoritative_for_resinter"] is False
    assert "wall_deposit_saturation_pressure_refused" not in authority["codes"]
    assert not authority.get("wall_saturation_pressure_refusals_by_species")
    bookings = {item["species"]: item for item in summary["wall_supply_bound_bookings"]}
    for species in ("Na", "K", "Mg", "SiO"):
        assert species in authority["refused_carrier_species"]
        carrier = authority["vapour_carrier_authority_by_species"][species]
        assert carrier["is_refused"] is True
        assert carrier["is_flux_active"] is False
        assert authority["supply_unavailable"][species] == ["missing_recorded_pO2"]
        assert species not in bookings
    # Congruent oxide bounds need no oxygen pressure. Their tiny supplies
    # remain booked; they cannot fill the missing elemental/suboxide bounds.
    for species in ("Al2O3_gas", "CaO_gas", "K2O_gas", "MgO_gas", "MnO_gas", "Na2O_gas", "SiO2_gas", "TiO2_gas"):
        booking = bookings[species]
        assert booking["reason"] == "below_wall_supply_upper_bound"
        assert booking["supply_upper_bound_kg"] == pytest.approx(0.0, abs=1e-12)
        assert booking["deposit_kg"] == 0.0
        assert booking["supply_interval_upper_bound_used"] == 1
        assert summary["supply_interval_upper_bound_used"][species] == 1
    assert summary["wall_deposit_total_kg"] is None
    assert summary["wall_deposit_kg_by_segment_species"] == {}
    assert summary["resinter_threshold_kg"] is None
    assert summary["has_positive_qualified_fouling"] is None
    assert summary["furnace_amortization_status"] == "not_evaluated_infeasible"
    assert summary["furnace_amortization_cost_per_run_usd"] is None


def test_constrained_max_nullable_lifespan_persists_and_round_trips(
    tmp_path,
) -> None:
    metric = "furnace_lifespan_consumed_fraction"
    base_profile = copy.deepcopy(
        dict(study.resolve_profile("default", expected_feedstock=FEEDSTOCK))
    )
    profile = constrained_max_profile(
        base_profile,
        furnace_T_max_C=1300.0,
        include_throughput_cost=True,
    )

    def evaluate_lifespan_null(
        patch: RecipePatch,
        feedstock: str,
        fidelity: str,
        *,
        profile: Mapping[str, Any],
        candidate_id: str | None = None,
        **kwargs: Any,
    ) -> ScoredResult:
        spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
        values: list[ObjectiveValue] = []
        evidence: dict[str, Mapping[str, Any]] = {}
        for definition in study.objective_definitions(profile):
            if definition.metric == metric:
                value = None
                evidence[metric] = {
                    "reader": metric,
                    "lifespan_cost_status": "threshold_unavailable",
                    "lifespan_cost_status_reason": "resinter_threshold_kg is null",
                    "resinter_threshold_kg": None,
                    "wall_deposit_total_kg": 0.0,
                }
            elif definition.metric == "solar_thermal_flux_h":
                value = 12.0
            elif definition.sense == "maximize":
                value = 1.0
            else:
                value = 1.0
            values.append(
                ObjectiveValue(
                    definition.metric,
                    definition.sense,
                    value,
                    definition.units,
                    ordinal=definition.ordinal,
                )
            )
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=True,
            objectives=ObjectiveVector(tuple(values), evidence=evidence),
            feasibility_margins={"delivered_stream_purity": _margin()},
            failing_gates=(),
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "mass_closure": {
                        "status": "closed",
                        "mass_balance_error_pct": 0.0,
                    },
                    "lifespan_cost_status": "threshold_unavailable",
                    "lifespan_cost_status_reason": "resinter_threshold_kg is null",
                    "furnace_lifespan_consumed_fraction": None,
                    "wall_deposit_total_kg": 0.0,
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )

    out_dir = tmp_path / "constrained-max-store"
    result = study.run(
        profile,
        FEEDSTOCK,
        _SingleCandidateStrategy(),
        "fast",
        parallel=1,
        budget=1,
        out_dir=out_dir,
        evaluator=evaluate_lifespan_null,
    )

    rows = list(csv.DictReader((out_dir / "leaderboard.csv").open()))
    with sqlite3.connect(result.store_path) as conn:
        stored = conn.execute(
            """
            SELECT r.cache_key, r.objectives, ov.value, ov.value_status
            FROM results r
            JOIN objective_values ov ON ov.cache_key = r.cache_key
            WHERE ov.metric = ?
            """,
            (metric,),
        ).fetchone()
    assert stored is not None
    payload = json.loads(stored[1])
    lifespan_payload = next(item for item in payload if item["metric"] == metric)
    loaded = ResultStore(result.store_path).fetch(stored[0])

    assert result.leaderboard[0].objectives[metric] is None
    assert rows[0]["rank"] == "1"
    assert rows[0][metric] == ""
    assert rows[0]["lifespan_cost_status"] == "threshold_unavailable"
    assert stored[2] is None
    assert stored[3] == "threshold_unavailable"
    assert lifespan_payload["value"] is None
    assert lifespan_payload["value_status"] == "threshold_unavailable"
    assert loaded is not None and loaded.objectives is not None
    assert loaded.objectives.as_mapping()[metric] is None
    assert loaded.objectives.evidence[metric]["lifespan_cost_status"] == "threshold_unavailable"


def test_cli_writes_success_job_status_marker_for_completed_no_feasible_winner(
    tmp_path,
    monkeypatch,
) -> None:
    out_dir = tmp_path / "cli-no-winner"

    def complete_without_winner(**kwargs):
        out = Path(kwargs["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        store_path = out / "cache.sqlite"
        store_path.write_text("partial", encoding="utf-8")
        return study.StudyResult(
            out_dir=out,
            store_path=store_path,
            artifacts={"store": store_path},
            records=(),
            leaderboard=(),
            pareto=(),
            winner=None,
            status="completed-no-feasible-winner",
            reason="completed-no-feasible-winner",
        )

    monkeypatch.setattr(optimizer_cli, "run", complete_without_winner)

    exit_code = optimizer_cli.main(
        [
            "--feedstock",
            FEEDSTOCK,
            "--profile",
            "default",
            "--strategy",
            "random",
            "--fidelity",
            "internal-analytical",
            "--budget",
            "1",
            "--out",
            str(out_dir),
        ]
    )

    assert exit_code == 0
    status = json.loads((out_dir / "job_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "completed-no-feasible-winner"
    assert status["success"] is True
    assert status["reason"] == "completed-no-feasible-winner"
    assert status["study_status"] == "completed-no-feasible-winner"
    assert "winner_candidate_id" not in status


def test_cli_writes_failure_job_status_marker_for_no_feasible_config_error(
    tmp_path,
    monkeypatch,
) -> None:
    out_dir = tmp_path / "cli-failed"

    def fail_after_partial_artifacts(**kwargs):
        Path(kwargs["out_dir"]).mkdir(parents=True, exist_ok=True)
        (Path(kwargs["out_dir"]) / "cache.sqlite").write_text("partial", encoding="utf-8")
        raise study.StudyNoFeasibleError(
            "no feasible candidates; winner.recipe.yaml not written"
        )

    monkeypatch.setattr(optimizer_cli, "run", fail_after_partial_artifacts)

    with pytest.raises(SystemExit) as exc_info:
        optimizer_cli.main(
            [
                "--feedstock",
                FEEDSTOCK,
                "--profile",
                "default",
                "--strategy",
                "random",
                "--fidelity",
                "internal-analytical",
                "--budget",
                "1",
                "--out",
                str(out_dir),
            ]
        )

    assert exc_info.value.code == 2
    status = json.loads((out_dir / "job_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "FAILED"
    assert status["success"] is False
    assert status["reason"] == "StudyNoFeasibleError"
    assert "no feasible candidates" in status["message"]


def _two_phase_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    index = _sequence(candidate_id)
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    fid_opts = profile.get("fidelities", {}).get(fidelity, {})
    tier_ceiling = fid_opts.get("cache_tier_ceiling", "cached_interpolated")
    if tier_ceiling == "cached_interpolated":
        oxygen = 100.0 + index
        cache_state = "cached_interpolated"
    else:
        oxygen = 10.0 + index
        cache_state = "cached_exact"
    objectives = ObjectiveVector(
        (
            ObjectiveValue("oxygen_kg", "maximize", oxygen, "kg", ordinal=0),
            ObjectiveValue("energy_kWh", "minimize", 5.0 + index, "kWh", ordinal=1),
        )
    )
    return ScoredResult(
        candidate_id=candidate_id,
        eval_spec=spec,
        cache_key=cache_key(spec),
        feasible=True,
        objectives=objectives,
        feasibility_margins={"delivered_stream_purity": _margin()},
        run_reference=_run_reference(
            status="ok",
            trace={
                "backend_status": "ok",
                "backend_authoritative": True,
                "per_hour_summary": [{"reduced_real_cache_state": cache_state}],
                "snapshots": [{"mass_balance_error_pct": 0.0}],
            },
            product_summary={
                "mass_closure": {
                    "status": "closed",
                    "mass_balance_error_pct": 0.0,
                }
            },
            backend_status="ok",
            backend_authoritative=True,
        ),
    )


def _two_phase_exact_flip_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    index = _sequence(candidate_id)
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    fid_opts = profile.get("fidelities", {}).get(fidelity, {})
    tier_ceiling = fid_opts.get("cache_tier_ceiling", "cached_interpolated")
    if tier_ceiling != "cached_interpolated" and index == 4:
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=False,
            failure_category=FailureCategory.INFEASIBLE_RECIPE,
            feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
            failing_gates=("delivered_stream_purity",),
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "per_hour_summary": [{"reduced_real_cache_state": "cached_exact"}],
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "mass_closure": {
                        "status": "closed",
                        "mass_balance_error_pct": 0.0,
                    }
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )
    return _two_phase_evaluate_patch(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        **kwargs,
    )


def _two_phase_exact_all_infeasible_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    spec = _spec(patch, feedstock, fidelity, profile, kwargs.get("constraints"))
    fid_opts = profile.get("fidelities", {}).get(fidelity, {})
    tier_ceiling = fid_opts.get("cache_tier_ceiling", "cached_interpolated")
    if tier_ceiling != "cached_interpolated":
        return ScoredResult(
            candidate_id=candidate_id,
            eval_spec=spec,
            cache_key=cache_key(spec),
            feasible=False,
            failure_category=FailureCategory.INFEASIBLE_RECIPE,
            feasibility_margins={"delivered_stream_purity": _margin(feasible=False)},
            failing_gates=("delivered_stream_purity",),
            run_reference=_run_reference(
                status="ok",
                trace={
                    "backend_status": "ok",
                    "backend_authoritative": True,
                    "per_hour_summary": [{"reduced_real_cache_state": "cached_exact"}],
                    "snapshots": [{"mass_balance_error_pct": 0.0}],
                },
                product_summary={
                    "mass_closure": {
                        "status": "closed",
                        "mass_balance_error_pct": 0.0,
                    }
                },
                backend_status="ok",
                backend_authoritative=True,
            ),
        )
    return _two_phase_evaluate_patch(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        **kwargs,
    )


def _with_furnace_status(
    scored: ScoredResult,
    status: str,
) -> ScoredResult:
    assert scored.run_reference is not None
    product_summary = dict(scored.run_reference.product_summary)
    product_summary["furnace_amortization_status"] = status
    return replace(
        scored,
        run_reference=replace(
            scored.run_reference,
            product_summary=product_summary,
        ),
    )


def _two_phase_exact_all_degraded_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    scored = _two_phase_evaluate_patch(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        **kwargs,
    )
    tier_ceiling = profile.get("fidelities", {}).get(fidelity, {}).get(
        "cache_tier_ceiling",
        "cached_interpolated",
    )
    if tier_ceiling == "cached_interpolated":
        return scored
    return _with_furnace_status(scored, "batch_cost_unavailable")


def _all_degraded_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    return _with_furnace_status(
        _two_phase_evaluate_patch(
            patch,
            feedstock,
            fidelity,
            profile=profile,
            candidate_id=candidate_id,
            **kwargs,
        ),
        "batch_cost_unavailable",
    )


def _two_phase_exact_best_raw_candidate_degraded_evaluate_patch(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile: Mapping[str, Any],
    candidate_id: str | None = None,
    **kwargs: Any,
) -> ScoredResult:
    scored = _two_phase_evaluate_patch(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        **kwargs,
    )
    tier_ceiling = profile.get("fidelities", {}).get(fidelity, {}).get(
        "cache_tier_ceiling",
        "cached_interpolated",
    )
    if tier_ceiling != "cached_interpolated" and candidate_id == "random-7-000004":
        return _with_furnace_status(scored, "batch_cost_unavailable")
    return scored


def test_certification_abort_reports_final_gaps(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(["ok", "ok", "gap", "abort"]))
    with pytest.raises(study.StudyAbort):
        study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 2, tmp_path,
                  seed=7, two_phase_certify={"enabled": True, "top_k": 2})
    summary = json.loads((tmp_path / "study.summary.json").read_text())
    assert summary["verdict_counts"] == {
        "feasible": 0, "infeasible": 0, "not_evaluated": 1, "proposed": 1, "not_attempted": 1,
    }
    assert summary["evaluation_coverage"]["coarse"]["evaluated"] == 2
    # No certification report exists yet; the summary still carries the final gap.
    assert not (tmp_path / "two_phase_certification.json").exists()
    assert "coarse ranking: " + summary["evaluation_coverage"]["text"] in study.replay_study(tmp_path).warnings
    for broken in (b'{"evaluation_coverage": {"coa', b'{"evaluation_coverage": "text"}', b"[]", b'{"a": "\xc3',
                   b'{"evaluation_coverage": {"coarse": {}, "text": 1}}'):
        (tmp_path / "study.summary.json").write_bytes(broken)
        assert len(study.replay_study(tmp_path).records) == 2


@pytest.mark.parametrize("final_gap", [False, True])
def test_two_phase_coverage_keeps_phase_populations_distinct(tmp_path, monkeypatch, final_gap):
    outcomes = ["ok", "ok", "gap", "ok"] if final_gap else ["gap", "ok", "ok", "ok", "ok"]
    monkeypatch.setattr(study, "_evaluate_candidates", _script_attempts(outcomes))
    result = study.run(
        PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 2 if final_gap else 3, tmp_path,
        seed=7, two_phase_certify={"enabled": True, "top_k": 2},
    )
    summary = json.loads((tmp_path / "study.summary.json").read_text())
    coverage = summary["evaluation_coverage"]
    assert coverage["text"] == result.reason
    assert coverage["coarse"]["not_evaluated"] == int(not final_gap)
    assert coverage["not_evaluated"] == int(final_gap)
    assert "coarse phase" in result.reason and "final phase" in result.reason
    assert "coarse ranking: " + result.reason in study.replay_study(tmp_path).warnings
    for name in ("search_provenance.json", "pareto.json", "two_phase_certification.json"):
        assert json.loads((tmp_path / name).read_text())["evaluation_coverage"] == coverage
    with (tmp_path / "leaderboard.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0])[-1] == "evaluation_coverage"
    assert summary["budget"] == summary["verdict_counts"]["proposed"] == 2
    assert summary["verdict_counts"]["not_attempted"] == 0
    assert coverage["coarse"]["budget"] == (2 if final_gap else 3)
    assert coverage["coarse"]["not_attempted"] == 0
    expected = ("1 evaluated, 1 not evaluated (final); 2 evaluated, 0 not evaluated (coarse)"
                if final_gap else
                "2 evaluated, 0 not evaluated (final); 2 evaluated, 1 not evaluated (coarse)")
    assert len(rows) == 2 - int(final_gap)
    for row in rows:
        assert row["evaluation_coverage"] == ("best of " if row["is_winner"] == "True" else "") + expected


def test_two_phase_loop_certifies_top_k_and_reports_certified_winner(tmp_path) -> None:
    out = tmp_path / "two-phase"
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        5,
        out,
        seed=7,
        evaluator=_two_phase_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 3},
    )

    explore_states = {
        record.trace_summary.get("reduced_real_cache_state")
        for record in result.records
        if record.feasible
    }
    assert "cached_interpolated" in explore_states

    certification_path = out / "two_phase_certification.json"
    assert certification_path.exists()
    certification = json.loads(certification_path.read_text())
    assert certification["candidates"]
    assert "evaluation_coverage" not in certification and "failure_counts" not in certification
    assert all("wall_seconds" not in row for row in certification["candidates"])
    assert "aggregate_disagreement" in certification
    assert certification["aggregate_disagreement"]["max"] > 0.0
    assert "replay_metadata" in certification
    metadata = certification["replay_metadata"]
    for key in (
        "seed",
        "strategy",
        "parallel",
        "sampler",
        "objective_names",
        "code_version",
        "data_digests",
    ):
        assert key in metadata
    assert metadata["seed"] == 7
    assert metadata["parallel"] == 1

    winner_index = int(result.winner.candidate_id.rsplit("-", 1)[1])
    assert result.winner.objectives["oxygen_kg"] == pytest.approx(10.0 + winner_index)
    explore_by_id = {record.candidate_id: record for record in result.records}
    explore_winner = explore_by_id[result.winner.candidate_id]
    assert explore_winner.objectives["oxygen_kg"] == pytest.approx(100.0 + winner_index)
    assert (
        certification["aggregate_disagreement"]["max"]
        == pytest.approx(abs(explore_winner.objectives["oxygen_kg"] - result.winner.objectives["oxygen_kg"]))
    )


def test_two_phase_certification_scores_legacy_energy_alias_as_primary_metric(
    tmp_path,
) -> None:
    profile = copy.deepcopy(PROFILE)
    profile["objectives"] = [copy.deepcopy(PROFILE["objectives"][1])]
    out = tmp_path / "two-phase-legacy-energy-primary"

    result = study.run(
        profile,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        5,
        out,
        seed=7,
        evaluator=_two_phase_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 3},
    )

    assert result.winner is not None
    assert ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC in result.winner.objectives
    assert LEGACY_ENERGY_KWH_METRIC not in result.winner.objectives
    certification = json.loads((out / "two_phase_certification.json").read_text())
    assert certification["candidates"]
    assert all(row["certified_objective"] is not None for row in certification["candidates"])


def test_two_phase_certification_filters_exact_infeasible_before_objective(tmp_path) -> None:
    out = tmp_path / "two-phase-exact-flip"
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        5,
        out,
        seed=7,
        evaluator=_two_phase_exact_flip_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 3},
    )

    assert result.winner.candidate_id == "random-7-000003"
    assert all(record.feasible for record in result.leaderboard)
    certification = json.loads((out / "two_phase_certification.json").read_text())
    flipped = next(
        row
        for row in certification["candidates"]
        if row["candidate_id"] == "random-7-000004"
    )
    assert flipped["certified_objective"] is None
    assert flipped["disagreement"] is None
    assert certification["aggregate_disagreement"]["max"] > 0.0


def test_two_phase_certification_all_infeasible_completes_no_winner(tmp_path) -> None:
    out = tmp_path / "two-phase-exact-all-infeasible"
    # budget 1 / top_k 1 (was 5/3): every candidate has the SAME outcome
    # here, so one proves the no-winner contract; multi-candidate pool
    # size, ordering, disagreement, and top-k behavior are exercised by
    # the mixed/ordering/Pareto/tie tests (CI-audit 2026-07-24 finding 5;
    # 13.7 s -> 1.3 s).
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        1,
        out,
        seed=7,
        evaluator=_two_phase_exact_all_infeasible_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 1},
    )

    pareto_payload = json.loads((out / "pareto.json").read_text())
    certification = json.loads((out / "two_phase_certification.json").read_text())
    leaderboard_rows = list(csv.DictReader((out / "leaderboard.csv").open()))

    assert result.status == "completed-no-feasible-winner"
    assert result.reason == "completed-no-feasible-winner"
    assert result.winner is None
    assert result.pareto == ()
    assert len(result.leaderboard) == certification["certification_pool_size"]
    assert {record.feasible for record in result.leaderboard} == {False}
    assert pareto_payload["status"] == "completed-no-feasible-winner"
    assert pareto_payload["pareto"] == []
    assert pareto_payload["winner_candidate_id"] is None
    assert len(certification["candidates"]) == certification["certification_pool_size"]
    assert all(row["certified_objective"] is None for row in certification["candidates"])
    assert [row["is_winner"] for row in leaderboard_rows] == [
        "False" for _ in range(certification["certification_pool_size"])
    ]
    assert not (out / "winner.recipe.yaml").exists()


def test_two_phase_certification_all_degraded_completes_no_winner(tmp_path) -> None:
    out = tmp_path / "two-phase-exact-all-degraded"
    out.mkdir()
    (out / "winner.recipe.yaml").write_text("stale: winner\n", encoding="utf-8")
    (out / "winner.tap-truncated.json").write_text(
        '{"stale": "tap"}\n',
        encoding="utf-8",
    )

    # budget 1 / top_k 1 (was 5/3): homogeneous all-degraded outcome —
    # same rationale as the all-infeasible test above (CI-audit
    # 2026-07-24 finding 5; 14.1 s -> 0.5 s).
    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        1,
        out,
        seed=7,
        evaluator=_two_phase_exact_all_degraded_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 1},
    )

    assert result.status == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.reason == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.winner is None
    assert result.pareto == ()
    assert result.leaderboard
    assert {record.feasible for record in result.leaderboard} == {True}
    assert {
        record.product_summary["furnace_amortization_status"]
        for record in result.leaderboard
    } == {"batch_cost_unavailable"}
    pareto_payload = json.loads((out / "pareto.json").read_text())
    leaderboard_rows = list(csv.DictReader((out / "leaderboard.csv").open()))
    assert pareto_payload["status"] == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert pareto_payload["pareto"] == []
    assert pareto_payload["winner_candidate_id"] is None
    assert [row["is_winner"] for row in leaderboard_rows] == [
        "False" for _ in result.leaderboard
    ]
    assert not (out / "winner.recipe.yaml").exists()
    assert not (out / "winner.tap-truncated.json").exists()


def test_two_phase_certification_excludes_degraded_raw_leader(tmp_path) -> None:
    out = tmp_path / "two-phase-exact-mixed-furnace-evidence"

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        5,
        out,
        seed=7,
        evaluator=_two_phase_exact_best_raw_candidate_degraded_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 3},
    )

    assert result.winner is not None
    assert result.winner.candidate_id != "random-7-000004"
    assert result.winner.product_summary["furnace_amortization_status"] == "available"
    degraded = next(
        record
        for record in result.leaderboard
        if record.candidate_id == "random-7-000004"
    )
    assert (
        degraded.product_summary["furnace_amortization_status"]
        == "batch_cost_unavailable"
    )
    assert all(
        record.candidate_id != "random-7-000004" for record in result.pareto
    )


def test_run_certify_degraded_result_completes_no_winner(
    tmp_path,
    monkeypatch,
) -> None:
    source = tmp_path / "certify-source"
    out = tmp_path / "certify-degraded"
    out.mkdir()
    (out / "winner.recipe.yaml").write_text("stale: winner\n", encoding="utf-8")
    (out / "winner.tap-truncated.json").write_text(
        '{"stale": "tap"}\n',
        encoding="utf-8",
    )
    stored = _write_prior_warm_start_run(source, RecipePatch({}))
    assert stored.eval_spec is not None
    key = cache_key(stored.eval_spec)
    degraded = _with_furnace_status(stored, "batch_cost_unavailable")
    monkeypatch.setattr(
        study,
        "_evaluate_one_supervised",
        lambda *args, **kwargs: degraded,
    )
    monkeypatch.setattr(
        study,
        "_materialized_record_patch",
        lambda *args, **kwargs: {},
    )

    result = study.run_certify(
        PROFILE,
        FEEDSTOCK,
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        source / "cache.sqlite",
        key,
        out,
    )

    assert result.status == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.reason == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.winner is None
    assert result.pareto == ()
    assert result.leaderboard[0].product_summary[
        "furnace_amortization_status"
    ] == "batch_cost_unavailable"
    assert not (out / "winner.recipe.yaml").exists()
    assert not (out / "winner.tap-truncated.json").exists()


def test_main_run_all_degraded_completes_no_winner(tmp_path) -> None:
    out = tmp_path / "main-all-degraded"

    result = study.run(
        PROFILE,
        FEEDSTOCK,
        "random",
        "internal-analytical",
        1,
        3,
        out,
        seed=7,
        evaluator=_all_degraded_evaluate_patch,
    )

    assert result.status == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.reason == study.COMPLETED_NO_FEASIBLE_WINNER_STATUS
    assert result.winner is None
    assert result.pareto == ()
    assert result.leaderboard
    assert not (out / "winner.recipe.yaml").exists()


def test_two_phase_disabled_matches_single_pass_output(tmp_path) -> None:
    single = tmp_path / "single"
    disabled = tmp_path / "disabled"
    kwargs = dict(
        profile=PROFILE,
        feedstock=FEEDSTOCK,
        strategy="random",
        fidelity="internal-analytical",
        parallel=1,
        budget=3,
        seed=7,
        evaluator=_evaluator(),
    )
    study.run(**kwargs, out_dir=single)
    study.run(**kwargs, out_dir=disabled, two_phase_certify={"enabled": False})

    assert (single / "pareto.json").read_text() == (disabled / "pareto.json").read_text()
    assert (single / "winner.recipe.yaml").read_text() == (
        disabled / "winner.recipe.yaml"
    ).read_text()
    assert not (disabled / "two_phase_certification.json").exists()


def test_two_phase_override_rejects_string_false() -> None:
    with pytest.raises(study.StudyError, match="enabled must be a bool"):
        study._resolve_two_phase_config({}, {"enabled": "false"})


def test_two_phase_certification_records_parallel_for_adaptive_strategy(tmp_path) -> None:
    out = tmp_path / "adaptive-two-phase"
    study.run(
        PROFILE,
        FEEDSTOCK,
        "bayes",
        "internal-analytical",
        2,
        4,
        out,
        seed=3,
        evaluator=_two_phase_evaluate_patch,
        two_phase_certify={"enabled": True, "top_k": 2},
    )
    certification = json.loads((out / "two_phase_certification.json").read_text())
    assert certification["replay_metadata"]["parallel"] == 2


def test_determinism_same_seed_same_pareto_and_winner(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"

    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, first, seed=11, evaluator=_evaluator())
    study.run(PROFILE, FEEDSTOCK, "random", "internal-analytical", 1, 3, second, seed=11, evaluator=_evaluator())

    assert (first / "pareto.json").read_text() == (second / "pareto.json").read_text()
    assert (first / "winner.recipe.yaml").read_text() == (second / "winner.recipe.yaml").read_text()


def _contains_key(value: Any, key: str) -> bool:
    if isinstance(value, Mapping):
        return any(item == key or _contains_key(child, key) for item, child in value.items())
    if isinstance(value, (str, bytes, Path)):
        return False
    if isinstance(value, tuple | list):
        return any(_contains_key(item, key) for item in value)
    if is_dataclass(value) and not isinstance(value, type):
        return any(_contains_key(getattr(value, field.name), key) for field in fields(value))
    return False


@pytest.mark.parametrize("scale", ("log", "log10", "zero-inflated"))
def test_suggest_value_uses_only_declared_log_scale(scale: str) -> None:
    """Both Optuna strategies share this suggester; only `log` is logarithmic."""
    from simulator.optimize.recipe import GuardSpec, KnobSpec
    from simulator.optimize.strategy.bayesian import _suggest_value

    calls: list[tuple[str, float, float, bool]] = []

    class Trial:
        def suggest_float(self, name, low, high, *, log):
            calls.append((name, low, high, log))
            return (low + high) / 2.0

    spec = KnobSpec(
        path=("deferred",),
        kind="float",
        low=1.0,
        high=100.0,
        scale=scale,
        guard=GuardSpec(parent_paths=(("parent",),), canonicalizer_id="test"),
    )
    assert _suggest_value(Trial(), spec) == pytest.approx(50.5)
    assert calls == [("deferred", 1.0, 100.0, spec.scale == "log")]


def test_log_scale_sampling_is_uniform_in_log_bins() -> None:
    optuna = pytest.importorskip("optuna")
    from simulator.optimize.recipe import KnobSpec
    from simulator.optimize.strategy.bayesian import _suggest_value

    low, high = 1.0, 10.0
    draw_count = 500
    bin_count = 10
    log_spec = KnobSpec(
        path=("log_sample",),
        kind="float",
        low=low,
        high=high,
        scale="log",
    )
    linear_spec = KnobSpec(
        path=("linear_sample",),
        kind="float",
        low=low,
        high=high,
        scale="linear",
    )

    def draw_samples(spec: KnobSpec) -> list[float]:
        samples: list[float] = []
        study = optuna.create_study(
            direction="minimize",
            sampler=optuna.samplers.RandomSampler(seed=12012),
        )

        def objective(trial) -> float:
            sample = _suggest_value(trial, spec)
            samples.append(sample)
            return sample

        study.optimize(objective, n_trials=draw_count, show_progress_bar=False)
        return samples

    def log_bin_counts(samples: list[float]) -> list[int]:
        counts = [0] * bin_count
        for sample in samples:
            # Bounds 1–10 map to log10 interval [0, 1]; equal bins test
            # uniformity in log space instead of in the original values.
            log_sample = math.log10(sample)
            assert 0.0 <= log_sample <= 1.0
            bin_index = min(int(log_sample * bin_count), bin_count - 1)
            counts[bin_index] += 1
        return counts

    log_counts = log_bin_counts(draw_samples(log_spec))
    linear_counts = log_bin_counts(draw_samples(linear_spec))
    expected_uniform_count = draw_count / bin_count

    # A 1.5x allowance separates the near-uniform bins from the linear
    # sampler's upper-decade pile-up while tolerating ordinary sample variance.
    assert max(log_counts) < 1.5 * expected_uniform_count
    assert linear_counts[-1] > 1.5 * expected_uniform_count


def test_t155_search_provenance_round_trips_conditional_context() -> None:
    from simulator.optimize.recipe import (
        c5_sampler_context,
        conditional_context_from_metadata,
        conditional_context_metadata,
    )

    context = c5_sampler_context(RecipeSchema(), active=False)
    candidate = Candidate(
        id="conditional-off",
        patch=RecipePatch({}),
        metadata={
            "strategy": "random",
            "proposal_source": "sobol",
            **conditional_context_metadata(context),
        },
    )
    provenance = study._search_provenance_from_candidate(candidate)
    json.dumps(dict(provenance))
    assert conditional_context_from_metadata(provenance) == context


def test_t155_two_stream_sampler_evaluate_evalspec_study_identity_matrix() -> None:
    schema = RecipeSchema()
    sampled_streams = sample_recipe_candidates(
        schema,
        n_samples=2,
        seed=19,
        sampler_name=SCIPY_SOBOL_SAMPLER,
    )

    for index, (stream, sampled) in enumerate(
        zip(("no-mre", "mre-on"), sampled_streams, strict=True)
    ):
        context = sampled.conditional_context
        scored = evaluate(
            sampled.patch,
            FEEDSTOCK,
            ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
            profile=PROFILE,
            candidate_id=f"conditional-{index}",
            executor=_StudyFakeExecutor(
                exc=CampaignPressureSetpointRefusal(
                    {"status": "refused", "detail": "matrix sentinel"}
                )
            ),
            schema=schema,
            conditional_context=context,
        )
        assert scored.eval_spec is not None
        candidate = Candidate(
            id=f"conditional-{index}",
            patch=sampled.patch,
            metadata={
                "strategy": "random",
                "proposal_source": "sobol",
                **conditional_context_metadata(context),
            },
        )
        record = study._to_record(candidate, scored, cache_hit=False)

        expected_active = stream == "mre-on"
        assert dict(sampled.conditional_mask) == {
            "mre-cap-v1": "active" if expected_active else "inactive"
        }
        assert (
            C5_ALLOW_MRE_VOLTAGE_CAP_PATH in sampled.patch.values
        ) is expected_active
        assert dict(sampled.effective_pins) == (
            {} if expected_active else {C5_ALLOW_MRE_VOLTAGE_CAP_PATH: 0.0}
        )
        assert scored.eval_spec.conditional_subspace_digest == (
            sampled.conditional_subspace_digest
        )
        assert scored.eval_spec.c5_enabled is expected_active
        assert (scored.eval_spec.mre_max_voltage_V > 0.0) is expected_active
        assert record.patch.canonical_json() == sampled.patch.canonical_json()
        assert record.eval_spec == scored.eval_spec
        assert record.cache_key == cache_key(scored.eval_spec)
        assert record.eval_spec.recipe_id == scored.eval_spec.recipe_id
        assert conditional_context_from_metadata(record.search_provenance) == context
