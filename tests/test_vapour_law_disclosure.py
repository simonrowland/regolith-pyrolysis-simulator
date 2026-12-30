"""Run-scoped disclosure of an admitted diagnostic or extrapolated vapour law.

Invariant: a vapour-law computation is never detached. ``open_computation``
raises before the law runs unless a durable run registry is already bound.
The session owns that registry. A simulator that is itself the run keeps one
via ``bind_simulation_run``, and the snapshot is published on that owner.
A stored disclosure with any malformed or incomplete entry is unknown, never
a measured empty and never an empty authority. A physics cache hit binds the
owning run before it returns, so a known disclosure is re-registered even
when no session was already active. A new ``SimSession.start`` owns a fresh
registry. Projection after a
committed step poisons the session. Every public session verb that runs
the simulator binds that registry, including adjust and decide. A detached
C0 forecast shares the parent's run registry, and ``_predict_c0_exit``
publishes it onto the parent. Metadata overrides are applied before the
measured disclosure is installed, on every run-metadata publisher. A cache or memo hit with no stored
disclosure field is unknown and is a miss. The held curve, the local slot,
and the shared slot are one gate, ``accept_stored_memo``: unknown
recomputes, and a known disclosure is re-registered before the record is
returned. Upper-case ``_CACHE`` stores are in that same inventory. The melt
pressure cache, the KEMS surface cache, the residue pressure closures, and
the Sossi, Hashimoto, and Knudsen rows of the residue-prediction cache are
read only through that gate.
Registration of a new row is ``register_executed_law``. Compiled laws call
it from ``CompiledPressureEvaluator.evaluate``. Every other published
extrapolation is one chokepoint, ``PUBLISHED_EXTRAPOLATION_CLASSES``: the
temperature band and the Ellingham fit band (``species:ellingham``,
including a gas-fugacity pressure past the fit). Antoine is only the
direct coefficient continuation, including out-of-band SiO. A compiled
evaluator executed in that dispatch keeps its own family and temperature
band; an extrapolated source-activity floor does not rename it to Antoine.
Parent-oxide basis is ``a(parent) = a(single)**cations`` in
``thermodynamic_parent_activity``. A representable power is that power.
When the power underflows, the result is 0.0, never the single-cation
activity. K2O and Na2O have two cations: ``(1e-200)**2`` and ``(1e-310)**2``
are both 0.0 in float64, and 1e-200 is above the 1e-300 evaluator floor.
The vapour law then uses that floor and discloses
``source_activity_floor_notice``. K2 and Na2 have activity exponent 1 and
pO2 exponent -0.5, so at the request melt pO2 of 1e-9 bar the floor
pressure sits ``-295.5`` dex from the unit-activity reference:
``log10(1e-300) + (-0.5)*log10(1e-9/1)``. K2O_gas and Na2O_gas have no
oxygen exponent, so the same floor is ``-300`` dex.
A compiled neighbour does not name the Ellingham
law. A non-diagnostic law is registered when the evaluation leaves a
certified domain: the temperature band, the Ellingham fit, the oxygen
evaluator band, or the oxygen mass-action floor. An in-domain
non-diagnostic evaluation registers nothing. A publisher of a run reads
that run's registry via ``owning_run_disclosures``. ``published_run_disclosures``
uses that read for the session or the simulator. The bound registry is
not a substitute, and a measured empty stays empty. A Hashimoto cohort
stores each arm's own disclosure and replays only the arms the prediction
consumes. An unreadable selected arm registers none of those arms. A hit does not execute
the law; it
re-registers the disclosures stored with that computation, and evaluation
counts add. An empty disclosure is a measured zero only when the computation
recorded one. Attribution is per computation, never the ambient run registry.
A typed extrapolation publication keeps its primary dict and plural list.
Other notice keys keep their publisher's established shape. Evaluation
attributes and the physics-metadata digest use ``notice_attribute``. A
measured empty disclosure removes a metadata override of ``law_disclosures``.
Distinct notices are kept; exact duplicates are dropped. Bare-float helpers do
not carry notices.

The Fe pseudo law is ``log10(P/Pa) = A - B / (T + C)`` with
A=9.408547, B=23312.312336, C=1000. At the 1750 K anchor, T+C=2750 and
``10 ** (9.408547 - 23312.312336/2750) = 8.537731922030234`` Pa. The anchor
rail is 0.6585350200427053 Pa (gap 1.1127636390496998 dex, 1.113 dex at
3 d.p.) and the VapoRock comparator is 0.3004593572618527 Pa (gap
1.4535567803078235 dex, 1.454 dex at 3 d.p.).
"""

from __future__ import annotations

import csv
import functools
import hashlib
import inspect
import math
import os
import sqlite3
import subprocess
import threading
import warnings
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from simulator import engine_cache
from simulator.chemistry.ellingham_graph import effective_equilibrium_pressure_Pa
from simulator.corpus_version import current_corpus_version
from simulator.optimize.evalspec import cache_key
from simulator.optimize.objective import ObjectiveDefinition
from simulator.optimize.results_store import SCHEMA_VERSION, ResultStore
from simulator.optimize.strategy.protocol import Candidate
from simulator.optimize.study import (
    StudyRecord,
    StudyReplayError,
    _flagged_law_leaderboard_row,
    _rank_key,
    _scored_result_from_journal_payload,
    _scored_result_journal_payload,
    _to_record,
    _write_leaderboard,
)
from simulator.recipe import RecipePatch, RecipeSchema
from simulator.physical_constants import PA_PER_BAR
from simulator.reduced_real_determinism import (
    PT0CacheMiss,
    PT0DeterminismStore,
    PT1PersistentEquilibriumStore,
    PT1_EQUILIBRIUM_TABLE,
    _curve_payload,
    canonical_json_bytes,
    canonical_physics_bucket_key_from_replay_key,
)
from simulator.vapour_rail.catalog import CompiledPressureEvaluator
from engines.builtin.vapor_pressure import PUBLISHED_EXTRAPOLATION_CLASSES
from simulator.vapour_rail.run_disclosure import (
    LawDisclosureParentError,
    RunDisclosure,
    active_snapshot,
    bind_run_registry,
    bind_simulation_run,
    computation_disclosure,
    disclosure_metadata,
    accept_stored_memo,
    disclosure_scope,
    open_computation,
    parse_stored_disclosure_field,
    publish_stored_disclosures,
    published_run_disclosures,
    stored_disclosures_known,
)
from tests.test_optimizer_results_store import _base_spec, _scored

_ROOT = Path(__file__).resolve().parents[1]
_RAIL_GAP = 1.1127636390496998
_VAPOROCK_GAP = 1.4535567803078235
_FE_ASSOCIATION_LAW_ID = "Fe:nasa_cea_9"
_FE_ANTOINE_LAW_ID = "Fe:antoine"


def _live_vapor() -> dict:
    path = _ROOT / "data" / "vapor_pressures.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _fe_pressure(species: str) -> float:
    pressure = effective_equilibrium_pressure_Pa(
        species,
        1800.0,
        1.0e-9,
        vapor_pressure_data=_live_vapor(),
    )
    assert isinstance(pressure, float)
    assert math.isfinite(pressure)
    assert pressure > 0.0
    return pressure


def _assert_fe_disclosure(row: dict, *, law_id: str, count: int) -> None:
    assert row["law_id"] == law_id
    assert row["provenance"] == (
        "diagnostic_only: backsolved from VapoRock, no coefficients fitted"
    )
    assert row["authority"] == "diagnostic/extrapolated"
    assert row["closer"] == "t-1723"
    assert row["certification_route"] == ["d-383", "d-381"]
    assert row["evaluation_count"] == count
    assert isinstance(row["certified_band_K"], list)
    assert len(row["certified_band_K"]) == 2
    gaps = row["anchor_gaps_dex"]
    assert gaps["gap_dex_law_vs_rail"] == pytest.approx(_RAIL_GAP, rel=0, abs=1e-12)
    assert gaps["gap_dex_law_vs_vaporock"] == pytest.approx(
        _VAPOROCK_GAP, rel=0, abs=1e-12
    )
    assert round(gaps["gap_dex_law_vs_rail"], 3) == 1.113
    assert round(gaps["gap_dex_law_vs_vaporock"], 3) == 1.454


def test_stored_disclosure_band_indexing_error_propagates() -> None:
    class RaisesOnIndex(list):
        def __getitem__(self, index):
            raise TypeError("band index failed")

    record = {
        "law_id": "law",
        "provenance": "fixture",
        "authority": "diagnostic/extrapolated",
        "certified_band_K": RaisesOnIndex((1000.0, 2000.0)),
        "anchor_gaps_dex": {},
        "closer": "",
        "certification_route": [],
        "evaluation_count": 1,
    }
    with pytest.raises(TypeError, match="band index failed"):
        parse_stored_disclosure_field([record], present=True)


def test_stored_disclosure_converts_band_endpoints_independently() -> None:
    class BadFloat(float):
        def __float__(self):
            raise TypeError("bad float conversion")

    record = {
        "law_id": "law",
        "provenance": "fixture",
        "authority": "diagnostic/extrapolated",
        "certified_band_K": None,
        "anchor_gaps_dex": {},
        "closer": "",
        "certification_route": [],
        "evaluation_count": 1,
    }
    for band in ([BadFloat(1.0), 10**400], [10**400, BadFloat(1.0)]):
        record["certified_band_K"] = band
        with pytest.raises(OverflowError):
            parse_stored_disclosure_field([record], present=True)


def test_ellingham_float_registers_fe_law_once() -> None:
    """The bare-float helper publishes no notice. The run disclosure does."""

    with disclosure_scope(inherit=False) as registry:
        _fe_pressure("FeO_association_gas")
        snapshot = registry.snapshot()
    assert active_snapshot() == ()
    assert len(snapshot) == 1
    _assert_fe_disclosure(snapshot[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1)

    with disclosure_scope(inherit=False) as registry:
        _fe_pressure("FeO_association_gas")
        _fe_pressure("FeO_association_gas")
        snapshot = registry.snapshot()
    assert len(snapshot) == 1
    _assert_fe_disclosure(snapshot[0], law_id=_FE_ASSOCIATION_LAW_ID, count=2)


def test_direct_fe_evaluate_and_sio_use_the_same_registry() -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    provider = BuiltinVaporPressureProvider(_live_vapor())
    catalog = provider._vapour_rail_catalog
    fe = catalog.species["Fe"].evaluator
    sio = catalog.species["SiO"].evaluator
    assert fe is not None and sio is not None

    with disclosure_scope(inherit=False) as registry:
        evaluation = fe.evaluate(1750.0)
        assert math.isfinite(evaluation.pressure_pa)
        snapshot = registry.snapshot()
    assert len(snapshot) == 1
    _assert_fe_disclosure(snapshot[0], law_id=_FE_ANTOINE_LAW_ID, count=1)
    assert snapshot[0]["certified_band_K"] == [1400.0, 1900.0]

    with disclosure_scope(inherit=False) as registry:
        sio_evaluation = sio.evaluate(1800.0, source_activity=0.35, pO2_bar=1.0e-9)
        assert math.isfinite(sio_evaluation.pressure_pa)
        assert registry.snapshot() == ()


def test_concurrent_scopes_do_not_share_disclosures() -> None:
    results: dict[str, tuple] = {}

    def use_fe() -> None:
        with disclosure_scope(inherit=False) as registry:
            _fe_pressure("FeO_association_gas")
            results["fe"] = registry.snapshot()

    def use_sio() -> None:
        with disclosure_scope(inherit=False) as registry:
            _fe_pressure("SiO")
            results["sio"] = registry.snapshot()

    with disclosure_scope(inherit=False) as parent:
        threads = [
            threading.Thread(target=use_fe),
            threading.Thread(target=use_sio),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        parent_snapshot = parent.snapshot()

    assert parent_snapshot == ()
    assert len(results["fe"]) == 1
    _assert_fe_disclosure(results["fe"][0], law_id=_FE_ASSOCIATION_LAW_ID, count=1)
    assert results["sio"] == ()


def test_register_executed_law_has_one_production_call() -> None:
    """Two executions, one writer.

    A compiled law registers inside evaluate(). A direct Antoine continuation
    registers at the provider's publication of that pressure. A third call
    site is a new execution path that has not been named.
    """

    files = subprocess.check_output(
        ["git", "ls-files", "simulator", "engines", "tools", "scripts"],
        cwd=_ROOT,
        text=True,
    ).splitlines()
    calls: list[str] = []
    for relative in files:
        if not relative.endswith(".py"):
            continue
        for lineno, line in enumerate(
            (_ROOT / relative).read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            stripped = line.strip()
            if "register_executed_law(" not in stripped:
                continue
            if stripped.startswith("def "):
                continue
            calls.append(f"{relative}:{lineno}:{stripped}")
    assert len(calls) == 2
    catalog_calls = [item for item in calls if item.startswith("simulator/vapour_rail/catalog.py:")]
    provider_calls = [
        item for item in calls if item.startswith("engines/builtin/vapor_pressure.py:")
    ]
    assert len(catalog_calls) == 1
    assert catalog_calls[0].endswith("register_executed_law(self, evaluation)")
    assert len(provider_calls) == 1
    assert provider_calls[0].endswith("register_executed_law(evaluator, evaluation)")
    provider = (_ROOT / "engines/builtin/vapor_pressure.py").read_text(encoding="utf-8")
    assert provider.count("def _register_direct_flagged_continuations(") == 1
    assert provider.count("_register_direct_flagged_continuations(") == 2
    evaluate = inspect.getsource(CompiledPressureEvaluator.evaluate)
    shadow = inspect.getsource(CompiledPressureEvaluator.evaluate_typed_shadow)
    assert evaluate.count("register_executed_law(") == 1
    assert "register_executed_law(" not in shadow


def _cache_key() -> tuple[dict, dict]:
    key = {
        "artifact": "freeze_gate_curve",
        "schema_version": "test",
        "tag": "law-disclosure",
        "namespace_id": "test:law-disclosure",
        "vapor_pressure_provider_selection": "test-vapor-provider",
        "sulfur_side": {},
        "model": {},
    }
    curve = {
        "source": "gate_liquid_fraction:authoritative:test-vapor-provider",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1300.0,
        "path": ((1000.0, 0.0), (1300.0, 1.0)),
        "is_liquidus_floor": False,
    }
    return key, {"curve": _curve_payload(curve)}


def test_pt0_cache_hit_reregisters_without_executing(tmp_path: Path) -> None:
    key, payload = _cache_key()
    memory = PT0DeterminismStore("capture")
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure():
            _fe_pressure("FeO_association_gas")
            memory._store("freeze_gate_curve", key, payload)
        cold_snapshot = cold.snapshot()
    assert cold_snapshot[0]["evaluation_count"] == 1
    with disclosure_scope(inherit=False) as warm:
        assert warm.snapshot() == ()
        memory._lookup("freeze_gate_curve", key)
        assert warm.snapshot() == cold_snapshot

    db_path = tmp_path / "pt1-disclosure.sqlite"
    persistent = PT0DeterminismStore("capture", db_path=db_path)
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure():
            _fe_pressure("FeO_association_gas")
            persistent._store("freeze_gate_curve", key, payload)
        cold_snapshot = cold.snapshot()
    replay = PT0DeterminismStore("replay", db_path=db_path)
    with disclosure_scope(inherit=False) as warm:
        replay._lookup("freeze_gate_curve", key)
        assert warm.snapshot() == cold_snapshot


def test_optimizer_cache_and_journal_reregister_metadata(tmp_path: Path) -> None:
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure():
            _fe_pressure("FeO_association_gas")
        cold_snapshot = cold.snapshot()
    spec = _base_spec()
    stored = replace(_scored(spec), law_disclosures=cold_snapshot)
    assert stored.cache_key == cache_key(spec)
    other = replace(
        stored,
        law_disclosures=(
            {
                "law_id": "SiO:antoine",
                "provenance": "fitted",
                "authority": "cited",
                "certified_band_K": [1400.0, 2273.15],
                "anchor_gaps_dex": {},
                "closer": "",
                "certification_route": [],
                "evaluation_count": 1,
            },
        ),
    )
    assert other.cache_key == stored.cache_key

    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    store.store(spec, stored, created_at="2026-11-10T00:00:00Z")
    with disclosure_scope(inherit=False) as warm:
        loaded = store.lookup(spec)
        assert loaded is not None
        assert loaded.law_disclosures == cold_snapshot
        assert warm.snapshot() == cold_snapshot

    empty_payload = _scored_result_journal_payload(_scored(spec))
    assert empty_payload["law_disclosures"] == []
    flagged_payload = _scored_result_journal_payload(stored)
    assert flagged_payload["law_disclosures"] == [dict(item) for item in cold_snapshot]
    with disclosure_scope(inherit=False) as replayed:
        restored = _scored_result_from_journal_payload(flagged_payload)
        assert restored.law_disclosures == cold_snapshot
        assert replayed.snapshot() == cold_snapshot
    with disclosure_scope(inherit=False) as untouched:
        restored_empty = _scored_result_from_journal_payload(empty_payload)
        assert restored_empty.law_disclosures == ()
        assert untouched.snapshot() == ()
    missing = dict(empty_payload)
    del missing["law_disclosures"]
    with disclosure_scope(inherit=False) as refused:
        with pytest.raises(StudyReplayError, match="no law_disclosures"):
            _scored_result_from_journal_payload(missing)
        assert refused.snapshot() == ()


def test_ranked_output_shows_flagged_law_without_dropping_the_metric(
    tmp_path: Path,
) -> None:
    disclosure = {
        "law_id": _FE_ASSOCIATION_LAW_ID,
        "provenance": (
            "diagnostic_only: backsolved from VapoRock, no coefficients fitted"
        ),
        "authority": "diagnostic/extrapolated",
        "certified_band_K": [1400.0, 2500.0],
        "anchor_gaps_dex": {
            "gap_dex_law_vs_rail": _RAIL_GAP,
            "gap_dex_law_vs_vaporock": _VAPOROCK_GAP,
        },
        "closer": "t-1723",
        "certification_route": ["d-383", "d-381"],
        "evaluation_count": 1,
    }
    definitions = (
        ObjectiveDefinition(metric="oxygen_kg", sense="maximize", units="kg"),
    )
    flagged = StudyRecord(
        candidate_id="candidate-flagged",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"oxygen_kg": 10.0},
        feasibility_margins={},
        cache_key="same-cache-key",
        law_disclosures=(disclosure,),
    )
    clean = StudyRecord(
        candidate_id="candidate-clean",
        patch=RecipePatch({}),
        feasible=True,
        status="ok",
        objectives={"oxygen_kg": 10.0},
        feasibility_margins={},
        cache_key="same-cache-key",
        law_disclosures=(),
    )
    assert _rank_key(flagged, definitions)[:-1] == _rank_key(clean, definitions)[:-1]
    assert _flagged_law_leaderboard_row(flagged) == {
        "flagged_law_ids": _FE_ASSOCIATION_LAW_ID,
        "flagged_law_authority": "diagnostic/extrapolated",
    }
    assert _flagged_law_leaderboard_row(clean) == {
        "flagged_law_ids": "",
        "flagged_law_authority": "",
    }
    path = tmp_path / "leaderboard.csv"
    _write_leaderboard(
        path,
        (flagged, clean),
        (flagged, clean),
        flagged,
        definitions,
        RecipeSchema(),
    )
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    by_id = {row["candidate_id"]: row for row in rows}
    assert by_id["candidate-flagged"]["oxygen_kg"] == "10.0"
    assert by_id["candidate-flagged"]["flagged_law_ids"] == _FE_ASSOCIATION_LAW_ID
    assert (
        by_id["candidate-flagged"]["flagged_law_authority"]
        == "diagnostic/extrapolated"
    )
    assert by_id["candidate-clean"]["oxygen_kg"] == "10.0"
    assert by_id["candidate-clean"]["flagged_law_ids"] == ""
    assert by_id["candidate-clean"]["flagged_law_authority"] == ""


def test_battery_rows_stamp_the_active_disclosure() -> None:
    import json

    from simulator.battery.residue import _stamp_law_disclosure_metadata

    source = (_ROOT / "simulator" / "battery" / "residue.py").read_text(
        encoding="utf-8"
    )
    for name in (
        "predict_knudsen_residue_composition",
        "predict_mass_loss_fraction",
    ):
        assert f"@_isolated_law_disclosure\ndef {name}(" in source
    assert source.count("_stamp_law_disclosure_metadata(") == 3

    unmeasured: dict[str, str] = {}
    _stamp_law_disclosure_metadata(unmeasured)
    assert "law_disclosures" not in unmeasured

    with disclosure_scope(inherit=False):
        empty: dict[str, str] = {}
        _stamp_law_disclosure_metadata(empty)
        assert json.loads(empty["law_disclosures"]) == []
        _fe_pressure("FeO_association_gas")
        stamped: dict[str, str] = {}
        _stamp_law_disclosure_metadata(stamped)
    assert _FE_ASSOCIATION_LAW_ID in stamped["law_disclosures"]
    assert "t-1723" in stamped["law_disclosures"]
    assert "1.1127636390496998" in stamped["law_disclosures"]


def test_source_provenance_collision_keeps_both_diagnostic_notices() -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.vapour_rail.batch import (
        FLUX_ACTIVATION_EPOCH_RG_MANIFEST,
        FluxActivationContext,
    )
    from simulator.vapour_rail.instrumentation import serialize_vapour_answer

    source_marker = {
        "authority": "diagnostic/extrapolated",
        "reason": "source-provenance marker",
        "marker": "source-only",
        "closes_with": "not-the-executed-law",
        "executed_species_id": "Fe",
        "law_provenance": "source marker, not the executed pseudo law",
        "provenance_status": "diagnostic_only",
        "comparators": {
            "gap_dex_law_vs_rail": 9.0,
            "gap_dex_law_vs_vaporock": 9.0,
        },
    }
    provider = BuiltinVaporPressureProvider(_live_vapor())
    catalog = provider._vapour_rail_catalog
    batch = catalog.resolve_batch(
        {"process.cleaned_melt": {"FeO": 1.0}},
        {
            "temperature_K": 1750.0,
            "process_phase": "hot_train",
            "stage": "evaporation",
            "fO2_bar": 1.0e-9,
            "source_reaction_fO2_bar": 1.0e-9,
            "source_reaction_activity_provenance": {
                "Fe": {"diagnostic_admission_notice": source_marker},
            },
        },
        flux_activation_context=FluxActivationContext(
            epoch=FLUX_ACTIVATION_EPOCH_RG_MANIFEST
        ),
    )
    answer = batch.channel("Fe")
    assert answer.refusal_code is None
    published = serialize_vapour_answer(answer)["extra"]["diagnostic_admission_notice"]
    assert isinstance(published, list)
    markers = {item.get("marker") for item in published}
    closers = {item.get("closes_with") for item in published}
    assert "source-only" in markers
    assert "t-1723" in closers
    executed = next(item for item in published if item.get("closes_with") == "t-1723")
    assert executed["comparators"]["gap_dex_law_vs_rail"] == pytest.approx(
        _RAIL_GAP, rel=0, abs=1e-12
    )
    assert executed["comparators"]["gap_dex_law_vs_vaporock"] == pytest.approx(
        _VAPOROCK_GAP, rel=0, abs=1e-12
    )


def test_source_activity_floor_disclosure_registers_and_replays() -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.vapour_rail.batch import (
        FLUX_ACTIVATION_EPOCH_RG_MANIFEST,
        FluxActivationContext,
    )

    provider = BuiltinVaporPressureProvider(_live_vapor())
    catalog = provider._vapour_rail_catalog
    declaration = catalog.species["TiO"].source_reaction_activity
    assert declaration is not None
    state = {
        "temperature_K": 2100.0,
        "process_phase": "hot_train",
        "stage": "evaporation",
        "fO2_bar": 1.0e-9,
        "source_reaction_fO2_bar": 1.0e-9,
        "source_reaction_activities": {"TiO": 1.0e-300},
        "source_reaction_activity_provider": "review-b119-source-floor",
        "source_reaction_activity_evidence_refs": {
            "TiO": "tests/test_vapour_law_disclosure.py:source-floor"
        },
        "source_reaction_activity_standard_states": {
            "TiO": declaration.standard_state
        },
        "source_reaction_activity_provenance": {
            "TiO": {
                "source_activity_floor_notice": {
                    "authority_level": "extrapolated",
                    "reason": "source_activity_floored",
                    "certified_band": {"source_activity": (1.0e-300, 1.0)},
                    "source_activity_used": 1.0e-300,
                }
            }
        },
    }
    activation = FluxActivationContext(epoch=FLUX_ACTIVATION_EPOCH_RG_MANIFEST)
    with disclosure_scope(inherit=False) as run_a:
        with computation_disclosure() as computation:
            batch = catalog.resolve_batch(
                {"process.cleaned_melt": {"TiO2": 1.0}},
                state,
                flux_activation_context=activation,
            )
            answer = batch.channel("TiO")
            assert answer.refusal_code is None
            assert isinstance(answer.extra["source_activity_floor_notice"], list)
        cached = computation.snapshot()
        assert run_a.snapshot() == cached

    law = next(item for item in cached if item["law_id"] == "TiO:nasa_cea_9")
    assert law["authority"] == "extrapolated"
    assert law["provenance"] == "source_activity_floored"
    assert law["evaluation_count"] == 1
    cached_record = {"law_disclosures": [dict(item) for item in cached]}
    with disclosure_scope(inherit=False) as run_b:
        assert accept_stored_memo(cached_record) == cached_record["law_disclosures"]
        replayed = run_b.snapshot()
    assert replayed == cached


def test_plural_notice_key_reaches_diagnostics() -> None:
    from types import SimpleNamespace

    from simulator.diagnostics import pressure_coating_pareto_diagnostic

    first = {
        "authority": "diagnostic/extrapolated",
        "closes_with": "t-1723",
        "executed_species_id": "Fe",
        "law_provenance": "backsolved from VapoRock, no coefficients fitted",
        "provenance_status": "diagnostic_only",
        "comparators": {
            "gap_dex_law_vs_rail": _RAIL_GAP,
            "gap_dex_law_vs_vaporock": _VAPOROCK_GAP,
        },
    }
    second = {
        "authority": "diagnostic/extrapolated",
        "closes_with": "t-1723",
        "executed_species_id": "Fe",
        "marker": "additional",
        "law_provenance": "backsolved from VapoRock, no coefficients fitted",
        "provenance_status": "diagnostic_only",
        "comparators": {
            "gap_dex_law_vs_rail": 2.25,
            "gap_dex_law_vs_vaporock": 3.5,
        },
    }
    published = pressure_coating_pareto_diagnostic(
        SimpleNamespace(
            condensation_model=SimpleNamespace(
                last_sticking_alpha_provenance_notice={
                    "vapour_carrier_authority_by_species": {
                        "Fe": {
                            "extra": {
                                "diagnostic_admission_notices": [first, second],
                            }
                        }
                    }
                }
            )
        ),
        target_species=("Fe",),
    )
    notices = published["by_species"]["Fe"]["diagnostic_admission_notice"]
    assert isinstance(notices, list)
    assert len(notices) == 2
    assert sorted(
        item["comparators"]["gap_dex_law_vs_rail"] for item in notices
    ) == pytest.approx([_RAIL_GAP, 2.25], rel=0, abs=1e-12)
    assert any(item.get("marker") == "additional" for item in notices)
    assert any(item.get("closes_with") == "t-1723" for item in notices)


def _tagged_curve(tag: str) -> tuple[dict, dict]:
    key, payload = _cache_key()
    return {**key, "tag": tag}, payload


def _key_hash(key: dict) -> str:
    return hashlib.sha256(canonical_json_bytes(key)).hexdigest()


def test_live_evaluation_plus_cache_hit_adds_counts() -> None:
    key, payload = _tagged_curve("live-then-hit")
    memory = PT0DeterminismStore("capture")
    with disclosure_scope(inherit=False) as run:
        with computation_disclosure():
            _fe_pressure("FeO_association_gas")
            memory._store("freeze_gate_curve", key, payload)
        assert run.snapshot()[0]["evaluation_count"] == 1
        memory._lookup("freeze_gate_curve", key)
        assert run.snapshot()[0]["evaluation_count"] == 2
        assert run.snapshot()[0]["law_id"] == _FE_ASSOCIATION_LAW_ID


def test_out_of_band_sio_registers_extrapolated_on_the_ranked_candidate() -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    provider = BuiltinVaporPressureProvider(_live_vapor())
    sio = provider._vapour_rail_catalog.species["SiO"].evaluator
    assert sio is not None
    with disclosure_scope(inherit=False) as registry:
        evaluation = sio.evaluate(2500.0, source_activity=0.35, pO2_bar=1.0e-9)
        assert evaluation.out_of_range is True
        assert math.isfinite(evaluation.pressure_pa)
        assert evaluation.pressure_pa > 0.0
        snapshot = registry.snapshot()
    assert len(snapshot) == 1
    row = snapshot[0]
    assert row["law_id"] == "SiO:standard_reaction_term"
    assert row["authority"] == "extrapolated"
    assert row["provenance"] == "out_of_range_conservative_continuation"
    assert row["certified_band_K"] == [1400.0, 2273.15]
    assert row["evaluation_count"] == 1
    assert row["closer"] == ""
    scored = replace(_scored(_base_spec()), law_disclosures=snapshot)
    record = _to_record(
        Candidate("sio-oob", RecipePatch({})),
        scored,
        cache_hit=False,
    )
    assert record.objectives["oxygen_kg"] == 10.0
    assert _flagged_law_leaderboard_row(record) == {
        "flagged_law_ids": "SiO:standard_reaction_term",
        "flagged_law_authority": "extrapolated",
    }


# Domain classes for one oxygen-dependent law. Expectations come from the
# inputs, not from reading the evaluation notice back.
# in_band: midpoint temperature, pO2 = 1e-9 bar (inside 1e-30..100).
# below / above: same temperature, pO2 outside that evaluator band.
# floor: pO2 = 1e-30 bar. Negative exponents invert through the mass-action
# floor; non-negative exponents stay inside the evaluator band and do not flag.
# temperature: one kelvin above the certified band, pO2 inside the band.
# temperature_and_below: both domains on one evaluation, one registration.
_OOR_PROVENANCE = "out_of_range_conservative_continuation"
_OXYGEN_BAND_REASON = "pO2_outside_evaluator_band"
_OXYGEN_FLOOR_REASON = "melt_dissociation_pO2_floor_inverted_through_mass_action"
_DOMAIN_PO2 = {
    "in_band": 1.0e-9,
    "below": 1.0e-31,
    "above": 101.0,
    "temperature": 1.0e-9,
    "temperature_and_below": 1.0e-31,
}
# Hand product for the reviewer point. SiO exponent is -1/2 and p_ref is
# 1e-9 bar, so pO2 = 1e-31 bar is 22 decades below the reference and +11 dex
# on the pressure. The in-band value at 1873.15 K, a=0.35, pO2=1e-9 bar is
# 0.9840768670106081 Pa. 0.9840768670106081 * 10**11 = 98407686701.06081 Pa.
_SIO_IN_BAND_PA = 0.9840768670106081
_SIO_OXYGEN_EXTRAPOLATED_PA = 98407686701.06081


@functools.lru_cache(maxsize=1)
def _compiled_catalog():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    return BuiltinVaporPressureProvider(_live_vapor())._vapour_rail_catalog


def _non_diagnostic_oxygen_laws() -> list:
    laws = []
    for species in _compiled_catalog().species.values():
        evaluator = species.evaluator
        if evaluator is None:
            continue
        if getattr(evaluator, "diagnostic_admission_notice", None):
            continue
        needs_oxygen = (
            abs(float(evaluator.pO2_exponent)) > 0.0
            or evaluator.o2_channel_term is not None
        )
        if needs_oxygen:
            laws.append(evaluator)
    return laws


def _expected_domain_provenance(exponent: float, domain: str) -> str | None:
    if domain in {"below", "above"}:
        return _OXYGEN_BAND_REASON
    if domain == "floor":
        return _OXYGEN_FLOOR_REASON if exponent < 0.0 else None
    if domain == "temperature":
        return _OOR_PROVENANCE
    if domain == "temperature_and_below":
        return f"{_OOR_PROVENANCE}; {_OXYGEN_BAND_REASON}"
    if domain == "in_band":
        return None
    raise AssertionError(domain)


def _evaluate_oxygen(evaluator, temperature: float, pO2_bar: float, channel: str):
    from simulator.vapour_rail.channels import (
        CHANNEL_O2,
        LEGACY_FO2_PLANE,
        REACTION_PLANE_TRANSPORT_HEADSPACE,
        ReactionThermoInputs,
        o2_potential_from_pO2_bar,
    )

    kwargs: dict = {}
    if evaluator.activity_exponent:
        kwargs["source_activity"] = 0.35
    if channel == "kwargs":
        kwargs["pO2_bar"] = pO2_bar
    elif channel == "typed":
        plane = (
            LEGACY_FO2_PLANE.get(evaluator.oxygen_fugacity_channel or "")
            or REACTION_PLANE_TRANSPORT_HEADSPACE
        )
        potential = o2_potential_from_pO2_bar(
            pO2_bar=pO2_bar,
            temperature_K=temperature,
            reaction_plane=plane,
            pO2_reference_bar=evaluator.pO2_reference_bar or 1.0,
        )
        kwargs["reaction_inputs"] = ReactionThermoInputs(
            reaction_id=None,
            state_fingerprint=None,
            channels={CHANNEL_O2: potential},
        )
    else:
        raise AssertionError(channel)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return evaluator.evaluate(temperature, **kwargs)


@pytest.mark.parametrize("channel", ["kwargs", "typed"])
@pytest.mark.parametrize(
    "domain",
    [
        "in_band",
        "below",
        "above",
        "floor",
        "temperature",
        "temperature_and_below",
    ],
)
def test_every_oxygen_law_registers_its_domain_extrapolation(
    domain: str,
    channel: str,
) -> None:
    """Invariant: an extrapolated domain is disclosed once, on every channel.

    The classes are the temperature band, the oxygen evaluator band, and the
    oxygen mass-action floor. In-domain evaluations of a non-diagnostic law
    register nothing. Deleting the extrapolated-notice arm leaves below, above,
    and the negative-exponent floor unregistered, and drops the oxygen reason
    from temperature_and_below.
    """

    from simulator.vapour_rail.run_disclosure import resolve_law_id
    from simulator.physical_constants import MELT_DISSOCIATION_PO2_MIN_BAR

    laws = _non_diagnostic_oxygen_laws()
    assert {evaluator.species_id for evaluator in laws} >= {"SiO", "Na", "AlO2"}
    pO2_bar = (
        MELT_DISSOCIATION_PO2_MIN_BAR
        if domain == "floor"
        else _DOMAIN_PO2[domain]
    )
    mismatches: list[str] = []
    for evaluator in laws:
        low, high = evaluator.valid_temperature_K
        temperature = (
            high + 1.0
            if domain.startswith("temperature")
            else (low + high) / 2.0
        )
        expected = _expected_domain_provenance(float(evaluator.pO2_exponent), domain)
        with disclosure_scope(inherit=False) as registry:
            evaluation = _evaluate_oxygen(evaluator, temperature, pO2_bar, channel)
            snapshot = registry.snapshot()
        if not math.isfinite(evaluation.pressure_pa) or evaluation.pressure_pa <= 0.0:
            mismatches.append(
                f"{evaluator.species_id}: non-positive pressure {evaluation.pressure_pa}"
            )
            continue
        if expected is None:
            if snapshot:
                mismatches.append(
                    f"{evaluator.species_id}: expected no disclosure, got {snapshot}"
                )
            continue
        if len(snapshot) != 1:
            mismatches.append(
                f"{evaluator.species_id}: expected one row, got {snapshot!r}"
            )
            continue
        row = snapshot[0]
        law_id = resolve_law_id(evaluator)
        problems = []
        if row["law_id"] != law_id:
            problems.append(f"law_id {row['law_id']}")
        if row["authority"] != "extrapolated":
            problems.append(f"authority {row['authority']}")
        if row["provenance"] != expected:
            problems.append(f"provenance {row['provenance']!r} != {expected!r}")
        if row["evaluation_count"] != 1:
            problems.append(f"count {row['evaluation_count']}")
        if row["certified_band_K"] != [float(low), float(high)]:
            problems.append(f"band {row['certified_band_K']}")
        if row["closer"] != "":
            problems.append(f"closer {row['closer']}")
        if problems:
            mismatches.append(f"{evaluator.species_id}: {', '.join(problems)}")
    assert mismatches == []


def test_diagnostic_admission_stays_one_row_when_oxygen_is_outside_the_band() -> None:
    evaluator = _compiled_catalog().species["FeO_association_gas"].evaluator
    assert evaluator is not None
    assert getattr(evaluator, "diagnostic_admission_notice", None)
    with disclosure_scope(inherit=False) as registry:
        evaluation = _evaluate_oxygen(evaluator, 1800.0, 1.0e-31, "kwargs")
        assert math.isfinite(evaluation.pressure_pa)
        assert evaluation.pressure_pa > 0.0
        snapshot = registry.snapshot()
    assert len(snapshot) == 1
    _assert_fe_disclosure(snapshot[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1)


def test_sio_oxygen_extrapolation_survives_cache_hit_and_ranking() -> None:
    """Reviewer point: 1873.15 K, a=0.35, pO2=1e-31 bar. Cold and warm match."""

    evaluator = _compiled_catalog().species["SiO"].evaluator
    assert evaluator is not None
    assert evaluator.pO2_exponent == -0.5
    assert evaluator.pO2_reference_bar == 1.0e-9
    low, high = evaluator.valid_temperature_K
    assert low <= 1873.15 <= high

    def evaluate(pO2_bar: float):
        return _evaluate_oxygen(evaluator, 1873.15, pO2_bar, "kwargs")

    memory = PT0DeterminismStore("capture")
    key_a, payload_a = _tagged_curve("sio-oxygen-a")
    key_b, payload_b = _tagged_curve("sio-oxygen-b")
    key_clean, payload_clean = _tagged_curve("sio-oxygen-clean")
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure() as first:
            evaluation = evaluate(1.0e-31)
            assert evaluation.out_of_range is False
            assert evaluation.pressure_pa == pytest.approx(
                _SIO_OXYGEN_EXTRAPOLATED_PA, rel=0, abs=1e-2
            )
            notice = evaluation.extrapolation_notice
            assert isinstance(notice, dict)
            assert notice["reason"] == _OXYGEN_BAND_REASON
            assert notice["authority_level"] == "extrapolated"
            memory._store("freeze_gate_curve", key_a, payload_a)
            one = first.snapshot()
        with computation_disclosure() as second:
            evaluate(1.0e-31)
            memory._store("freeze_gate_curve", key_b, payload_b)
            assert second.snapshot()[0]["evaluation_count"] == 1
        with computation_disclosure() as clean:
            in_band = evaluate(1.0e-9)
            assert in_band.out_of_range is False
            assert in_band.pressure_pa == pytest.approx(_SIO_IN_BAND_PA, rel=0, abs=1e-12)
            assert getattr(in_band, "extrapolation_notice", None) is None
            memory._store("freeze_gate_curve", key_clean, payload_clean)
            assert clean.snapshot() == ()
        cold_snapshot = cold.snapshot()
    assert one[0]["evaluation_count"] == 1
    assert one[0]["law_id"] == "SiO:standard_reaction_term"
    assert one[0]["authority"] == "extrapolated"
    assert one[0]["provenance"] == _OXYGEN_BAND_REASON
    assert one[0]["certified_band_K"] == [1400.0, 2273.15]
    assert cold_snapshot == (
        {**one[0], "evaluation_count": 2},
    )
    stored = memory._entries[_key_hash(key_a)]["law_disclosures"]
    assert stored[0]["provenance"] == _OXYGEN_BAND_REASON
    assert stored[0]["evaluation_count"] == 1
    assert memory._entries[_key_hash(key_clean)]["law_disclosures"] == ()
    with disclosure_scope(inherit=False) as warm:
        memory._lookup("freeze_gate_curve", key_a)
        memory._lookup("freeze_gate_curve", key_b)
        assert warm.snapshot() == cold_snapshot
        memory._lookup("freeze_gate_curve", key_clean)
        assert warm.snapshot() == cold_snapshot
    scored = replace(_scored(_base_spec()), law_disclosures=one)
    record = _to_record(
        Candidate("sio-oxygen", RecipePatch({})),
        scored,
        cache_hit=False,
    )
    assert record.objectives["oxygen_kg"] == 10.0
    assert _flagged_law_leaderboard_row(record) == {
        "flagged_law_ids": "SiO:standard_reaction_term",
        "flagged_law_authority": "extrapolated",
    }


def _antoine_block_selects_compiled_evaluator(data: dict) -> bool:
    """Same gate as the oxide loop: unreadable Antoine, or A <= 0."""

    from engines.antoine import (
        _AntoineCoefficientRefusal,
        _read_antoine_coefficients,
    )

    antoine = data.get("antoine") or {}
    try:
        coefficients = _read_antoine_coefficients(antoine)
    except _AntoineCoefficientRefusal:
        return True
    return coefficients[0] <= 0.0


def _compiled_floor_species(provider):
    """Parent-oxide laws whose provider path executes a compiled evaluator.

    Diagnostic admissions register inside evaluate() even in band, so they
    are not this defect. Hot-train skips never publish the pressure.
    """

    from simulator.vapour_rail.catalog import CatalogCompileError

    catalog = provider._vapour_rail_catalog
    oxides = provider._vapor_pressure_data.get("oxide_vapors") or {}
    selected = []
    for name, data in oxides.items():
        if not isinstance(data, dict) or not data.get("parent_oxide"):
            continue
        if not _antoine_block_selects_compiled_evaluator(data):
            continue
        try:
            evaluator = catalog.evaluator_for(str(name))
        except (KeyError, ValueError):
            continue
        if evaluator is None:
            continue
        if getattr(evaluator, "diagnostic_admission_notice", None):
            continue
        try:
            catalog.assert_hot_train_applicable(str(name), process_phase=None)
        except CatalogCompileError:
            continue
        selected.append((str(name), str(data["parent_oxide"]), evaluator))
    return selected


def _parent_power(activity: float, cations: float) -> float:
    """Float result of a(single)**cations. Underflow is 0.0, not a(single)."""

    powered = float(activity) ** float(cations)
    if powered > 0.0 and math.isfinite(powered):
        return powered
    return 0.0


def _hand_compiled_log10_pressure(
    *,
    p_reference_pa: float,
    activity_exponent: float,
    activity_used: float,
    pO2_exponent: float,
    pO2_bar: float,
    pO2_reference_bar: float,
) -> float:
    """log10(P/Pa) from the published unit-activity reference.

    This is the evaluator's mass-action arithmetic, written out so the
    expected pressure is not ``evaluate()``'s return value. ``P_ref`` is
    the dispatch's unit-activity pressure at ``pO2_ref``, where both the
    activity term and the oxygen term are zero. Algebra:

        log10(P) = log10(P_ref) + e_a*log10(a) + e_O2*log10(pO2/pO2_ref)

    A zero exponent omits that term, matching ``if self.activity_exponent``
    and ``if pO2_exponent``. Units: the log is log10(Pa). Sanity: a = 1 and
    pO2 = pO2_ref leaves log10(P_ref).
    """

    log_p = math.log10(p_reference_pa)
    if activity_exponent:
        log_p += float(activity_exponent) * math.log10(activity_used)
    if pO2_exponent:
        log_p += float(pO2_exponent) * (
            math.log10(pO2_bar) - math.log10(pO2_reference_bar)
        )
    return log_p


def _pressure_versus_hand_log(published: float, log_expected: float) -> str | None:
    """Compare a published pressure with the hand log, including the IEEE ends.

    The ends are the evaluator's documented numerical clamp
    (``nextafter`` of 0 and of the float maximum). The activity scaling
    inside ``log_expected`` is the hand literal.
    """

    import sys

    minimum_positive_pa = math.nextafter(0.0, math.inf)
    maximum_finite_pa = math.nextafter(sys.float_info.max, 0.0)
    if log_expected < math.log10(minimum_positive_pa):
        if published != minimum_positive_pa:
            return (
                f"pressure {published!r} != numerical floor "
                f"{minimum_positive_pa!r} for hand log {log_expected}"
            )
        return None
    if log_expected > math.log10(maximum_finite_pa):
        if published != maximum_finite_pa:
            return (
                f"pressure {published!r} != numerical ceiling "
                f"for hand log {log_expected}"
            )
        return None
    try:
        published_log = math.log10(float(published))
    except (TypeError, ValueError):
        return f"pressure {published!r} is not a positive float"
    # 1e-6 dex is the log10(P_ref) round trip. A substituted activity is
    # tens to hundreds of dex away.
    if abs(published_log - log_expected) > 1.0e-6:
        return f"pressure log10 {published_log} != hand {log_expected}"
    return None


# Request melt pO2 is 10**(-9) = 1e-9 bar. K2 and Na2: e_a = 1, e_O2 = -0.5,
# pO2_ref = 1, a = 1e-300.
#   log10(P/P_ref) = log10(1e-300) + (-0.5)*log10(1e-9/1) = -300 + 4.5
# K2O_gas and Na2O_gas: e_O2 = 0, so the oxygen term is absent and the
# ratio is log10(1e-300) = -300.
_HAND_LOG10_RATIO_AT_FLOOR = {
    "K2": -295.5,
    "Na2": -295.5,
    "K2O_gas": -300.0,
    "Na2O_gas": -300.0,
}
_FLOOR_LAW_EXPONENTS = {
    "K2": (1.0, -0.5, 1.0),
    "Na2": (1.0, -0.5, 1.0),
    "K2O_gas": (1.0, 0.0, 1.0),
    "Na2O_gas": (1.0, 0.0, 1.0),
}
# Absolute log10(P/Pa) at those floor conditions. The equilibrium log is
# the pressure expectation. It is not evaluate()'s reference pressure.
#
# Form, P° = 1e5 Pa. The composite reference is unit activity at pO2_ref.
#   log10(P_base/Pa) = A - B/(T+C)
#   log10(r_base) = log10(P_base/Pa) - 5
#   G/(RT) is the NASA-9 Glenn ratio on the 1000–6000 K segment
#   log10 K_ex = -(Σ ν_i G_i/(RT)) / ln(10)
#   log10(r_v) = log10 K_ex + m log10(r_base) + n log10(pO2_ref/P°)
#   log10(P_ref/Pa) = log10(r_v) + 5
#   log10(P/Pa) = log10(P_ref/Pa) + e_a log10(1e-300) + e_O2 log10(1e-9/1)
# At pO2_ref = 1 bar, log10(pO2_ref/P°) = 0, so an exchange oxygen
# stoichiometry does not move the reference ratio.
#
# K2 and K2O_gas at 1400 K. Base K Antoine A 10.641294, B 9965.408779,
# C -123.001. T+C = 1276.999.
#   log10(P_K/Pa) = 10.641294 - 9965.408779/1276.999 = 2.8375222045639825
#   log10(r_K) = -2.1624777954360175
# NASA-9 G/(RT) at 1400 K: K -13.538042257969181, K2 -22.67512110311594,
# O2 -27.562042873308478, K2O -45.98113213831271.
# K2 is 2 K -> K2. ΔG/RT = 4.400963412822421, log10 K_ex = -1.91131412524688,
# log10(P_ref/Pa) = -1.2362697161189153, and the floor subtracts 295.5 dex:
#   log10(P/Pa) = -296.7362697161189
#   P = 1.8353981257509323e-297 Pa
# K2O_gas is 2 K + 0.5 O2 -> K2O, with e_O2 = 0.
# ΔG/RT = -5.124026185720105, log10 K_ex = 2.2253362975860083,
# log10(P_ref/Pa) = 2.9003807067139733, and the floor subtracts 300 dex:
#   log10(P/Pa) = -297.099619293286
#   P = 7.950248557716283e-298 Pa
#
# Na2 and Na2O_gas at 1500 K. Base Na Antoine A 11.342243, B 12140.316409,
# C -163.701. T+C = 1336.299.
#   log10(P_Na/Pa) = 11.342243 - 12140.316409/1336.299 = 2.2572130710694243
#   log10(r_Na) = -2.7427869289305757
# NASA-9 G/(RT) at 1500 K: Na -11.904381387346385, Na2 -20.043545482131663,
# O2 -27.78396208243536, Na2O -39.82357750900803.
# Na2 is 2 Na -> Na2. ΔG/RT = 3.7652172925611076,
# log10 K_ex = -1.6352130933259907, log10(P_ref/Pa) = -2.120786951187142:
#   log10(P/Pa) = -297.62078695118714
#   P = 2.3944901166373193e-298 Pa
# Na2O_gas is 2 Na + 0.5 O2 -> Na2O, with e_O2 = 0.
# ΔG/RT = -2.122833693097583, log10 K_ex = 0.9219349589105813,
# log10(P_ref/Pa) = 0.43636110104942993:
#   log10(P/Pa) = -299.56363889895056
#   P = 2.731247778339748e-300 Pa
#
# Tuple: (T_K, log10(P_ref/Pa), log10(P/Pa)).
_HAND_ABSOLUTE_LOG10_PA_AT_FLOOR = {
    "K2": (1400.0, -1.2362697161189153, -296.7362697161189),
    "Na2": (1500.0, -2.120786951187142, -297.62078695118714),
    "K2O_gas": (1400.0, 2.9003807067139733, -297.099619293286),
    "Na2O_gas": (1500.0, 0.43636110104942993, -299.56363889895056),
}


def _absolute_floor_pressure_problems(
    name: str,
    temperature_K: float,
    published: float,
    reference_pa,
) -> list[str] | None:
    """Compare one floor pin with its hand absolute logs.

    Returns None when ``name`` has no absolute literal, so the caller
    keeps the mass-action ratio check. The equilibrium expectation is
    the hand log. ``reference_pa`` is the actual unit-activity pressure
    and is compared with the hand reference; it does not build the
    equilibrium expectation.
    """

    pin = _HAND_ABSOLUTE_LOG10_PA_AT_FLOOR.get(name)
    if pin is None:
        return None
    temperature, log_ref, log_eq = pin
    problems: list[str] = []
    if temperature_K != temperature:
        problems.append(f"temperature {temperature_K} != pin {temperature}")
    ratio = _HAND_LOG10_RATIO_AT_FLOOR[name]
    # The two hand logs are the dex offset. This does not read evaluate().
    if log_eq - log_ref != ratio:
        problems.append(f"hand logs differ by {log_eq - log_ref}, not {ratio}")
    try:
        reference = float(reference_pa)
    except (TypeError, ValueError):
        problems.append(f"reference pressure {reference_pa!r}")
    else:
        reference_problem = _pressure_versus_hand_log(reference, log_ref)
        if reference_problem:
            problems.append(f"reference {reference_problem}")
    pressure_problem = _pressure_versus_hand_log(published, log_eq)
    if pressure_problem:
        problems.append(pressure_problem)
    return problems


def _floor_activity_dispatch(
    provider,
    parent: str,
    temperature_K: float,
    *,
    activity: float = 1.0e-310,
):
    """Production dispatch with one injected single-cation activity."""

    import warnings

    from engines.builtin import vapor_pressure as vapor_pressure_module
    from simulator.chemistry.kernel.capabilities import ChemistryIntent
    from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView
    from simulator.chemistry.melt_activity import MeltOxideActivity

    def with_activity(*args, **kwargs):
        del kwargs
        oxide = args[0]
        # Other parents stay inactive. The oxide loop continues on None, so
        # an unrelated Antoine species cannot raise out of its band and hide
        # this parent's compiled law.
        if oxide != parent:
            return None
        return MeltOxideActivity(
            parent_oxide=oxide,
            single_cation_component=oxide,
            gamma=1.0,
            x_single_cation=activity,
            activity=activity,
            citation="test activity injection",
            effective_gamma=1.0,
        )

    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {parent: 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        fO2_log=math.log10(1.0e-9),
        control_inputs={
            "pO2_bar": 1.0e-9,
            "intrinsic_fO2_log": math.log10(1.0e-9),
            "pO2_admission": "observation",
        },
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        original = vapor_pressure_module._high_t_activity_for_parent
        vapor_pressure_module._high_t_activity_for_parent = with_activity
        try:
            result = provider.dispatch(request)
        finally:
            vapor_pressure_module._high_t_activity_for_parent = original
    return result


def test_source_activity_floor_discloses_the_executed_compiled_law() -> None:
    """In-band compiled laws keep their family when activity is floored.

    Invariant: an extrapolated notice discloses the evaluator that produced
    the pressure. ``authority_level == "extrapolated"`` does not select
    Antoine. TiO at 2100 K is the reviewer point: oxygen is inside the
    evaluator band, TiO2 activity is below the floor, and the executed law
    is nasa_cea_9 on [1923.15, 2273.15] K. Every other compiled parent-oxide
    law is the same arm at its own band midpoint. K2, Na2, K2O_gas and
    Na2O_gas are evaluated at the temperatures of their hand absolute
    pressure literals. Cold dispatch and cache replay publish the same law
    id, band, and count. Those four pressures match the literals. The other
    species still check the mass-action ratio against the published reference.
    """

    from engines.builtin.vapor_pressure import (
        COMPILED_SOURCE_ACTIVITY_FLOOR,
        BuiltinVaporPressureProvider,
    )
    from simulator.chemistry.melt_activity import MELT_OXIDE_CATIONS_PER_FORMULA
    from simulator.vapour_rail.run_disclosure import resolve_law_id
    from simulator.physical_constants import (
        MELT_DISSOCIATION_PO2_MAX_BAR,
        MELT_DISSOCIATION_PO2_MIN_BAR,
    )

    provider = BuiltinVaporPressureProvider(_live_vapor())
    oxides = provider._vapor_pressure_data.get("oxide_vapors") or {}
    species_rows = _compiled_floor_species(provider)
    names = {name for name, _parent, _evaluator in species_rows}
    assert "TiO" in names
    mismatches: list[str] = []
    checked: set[str] = set()
    memory = PT0DeterminismStore("capture")
    for name, parent, evaluator in species_rows:
        low, high = evaluator.valid_temperature_K
        band = [float(low), float(high)]
        pin = _HAND_ABSOLUTE_LOG10_PA_AT_FLOOR.get(name)
        if pin is not None:
            temperature_K = pin[0]
        elif name == "TiO":
            assert evaluator.evaluator_family == "nasa_cea_9"
            assert band == [1923.15, 2273.15]
            temperature_K = 2100.0
        else:
            temperature_K = (float(low) + float(high)) / 2.0
        # Below 400 K the provider returns before the oxide loop.
        if temperature_K < 400.0:
            continue
        if pin is not None and not (float(low) <= temperature_K <= float(high)):
            mismatches.append(
                f"{name}: pin temperature {temperature_K} outside {band}"
            )
            continue
        checked.add(name)
        law_id = resolve_law_id(evaluator)
        key, payload = _tagged_curve(f"activity-floor-{name}")
        with disclosure_scope(inherit=False) as cold:
            with computation_disclosure() as computation:
                try:
                    result = _floor_activity_dispatch(
                        provider, parent, temperature_K
                    )
                except Exception as exc:
                    mismatches.append(
                        f"{name}: dispatch {type(exc).__name__}: {exc}"
                    )
                    continue
                memory._store("freeze_gate_curve", key, payload)
                one = computation.snapshot()
            cold_snapshot = cold.snapshot()
        if result.status != "ok":
            mismatches.append(f"{name}: status {result.status}")
            continue
        diagnostic = result.diagnostic or {}
        pressures = diagnostic.get("vapor_pressures_Pa") or {}
        if name not in pressures:
            mismatches.append(f"{name}: unpublished")
            continue
        provenance = (
            diagnostic.get("vapor_pressure_numerator_provenance") or {}
        ).get(name) or {}
        # Match green's publisher: the disclosure records the reported source
        # activity while its certified band identifies the evaluator floor.
        # Parent-oxide basis publishes a(single)**cations, which is 0.0 when
        # two cations square a 1e-310 input.
        species_row = oxides.get(name) or {}
        parent_basis = species_row.get("source_activity_basis") == "parent_oxide"
        if parent_basis:
            expected_reported = _parent_power(
                1.0e-310,
                MELT_OXIDE_CATIONS_PER_FORMULA.get(parent, 1.0),
            )
        else:
            expected_reported = 1.0e-310
        floor = provenance.get("source_activity_floor_notice")
        if floor != {
            "authority_level": "extrapolated",
            "reason": "source_activity_floored",
            "certified_band": {
                "source_activity": (COMPILED_SOURCE_ACTIVITY_FLOOR, 1.0)
            },
            "source_activity_used": expected_reported,
        }:
            mismatches.append(f"{name}: floor notice {floor!r}")
            continue
        published_activity = (diagnostic.get("activities") or {}).get(name)
        if published_activity != expected_reported:
            mismatches.append(
                f"{name}: published activity {published_activity!r}"
            )
            continue
        equivalent = provenance.get("equivalent_parent_oxide_activity")
        if parent_basis:
            if equivalent != expected_reported:
                mismatches.append(
                    f"{name}: equivalent parent activity {equivalent!r}"
                )
                continue
        elif equivalent == 0.0:
            mismatches.append(f"{name}: equivalent parent activity 0.0")
            continue
        used = provenance.get("pO2_bar")
        try:
            oxygen = float(used)
        except (TypeError, ValueError):
            mismatches.append(f"{name}: pO2 {used!r}")
            continue
        if not (
            MELT_DISSOCIATION_PO2_MIN_BAR
            <= oxygen
            <= MELT_DISSOCIATION_PO2_MAX_BAR
        ):
            mismatches.append(f"{name}: oxygen {oxygen} outside the evaluator band")
            continue
        if name in (diagnostic.get("extrapolated_beyond_valid_range_K") or {}):
            mismatches.append(f"{name}: temperature extrapolation at {temperature_K}")
            continue
        rows = [item for item in one if item.get("law_id") == law_id]
        if len(rows) != 1:
            present = [item.get("law_id") for item in one if str(item.get("law_id") or "").startswith(name + ":")]
            mismatches.append(f"{name}: laws {present}")
            continue
        row = rows[0]
        problems = []
        if row.get("law_id") != law_id:
            problems.append(f"law {row.get('law_id')}")
        if (
            str(row.get("law_id")).endswith(":antoine")
            and evaluator.evaluator_family != "antoine"
        ):
            problems.append("antoine stand-in")
        if row.get("authority") != "extrapolated":
            problems.append(f"authority {row.get('authority')}")
        if row.get("provenance") != "source_activity_floored":
            problems.append(f"provenance {row.get('provenance')!r}")
        if row.get("certified_band_K") != band:
            problems.append(f"band {row.get('certified_band_K')}")
        if row.get("evaluation_count") != 1:
            problems.append(f"count {row.get('evaluation_count')}")
        # The law receives the floor, not the reported parent activity.
        # K2/Na2: -295.5 dex. K2O_gas/Na2O_gas: -300 dex. Other species
        # use the same algebra with their own exponents.
        literal_exponents = _FLOOR_LAW_EXPONENTS.get(name)
        if literal_exponents is not None:
            activity_exponent, pO2_exponent, pO2_reference_bar = literal_exponents
            if float(evaluator.activity_exponent) != activity_exponent:
                problems.append(
                    f"activity exponent {evaluator.activity_exponent}"
                )
            if float(evaluator.pO2_exponent) != pO2_exponent:
                problems.append(f"pO2 exponent {evaluator.pO2_exponent}")
            if float(evaluator.pO2_reference_bar) != pO2_reference_bar:
                problems.append(
                    f"pO2 reference {evaluator.pO2_reference_bar}"
                )
        else:
            activity_exponent = float(evaluator.activity_exponent)
            pO2_exponent = float(evaluator.pO2_exponent)
            pO2_reference_bar = float(evaluator.pO2_reference_bar)
        p_reference = provenance.get("P_reference_Antoine_Pa")
        absolute = _absolute_floor_pressure_problems(
            name,
            temperature_K,
            pressures[name],
            p_reference,
        )
        if absolute is not None:
            # Equilibrium expectation is the hand log, not P_reference.
            if oxygen != 1.0e-9:
                problems.append(f"request pO2 {oxygen} != 1e-9")
            problems.extend(absolute)
        else:
            try:
                p_reference_pa = float(p_reference)
            except (TypeError, ValueError):
                problems.append(f"reference pressure {p_reference!r}")
            else:
                if not (p_reference_pa > 0.0 and math.isfinite(p_reference_pa)):
                    problems.append(f"reference pressure {p_reference_pa!r}")
                elif oxygen != 1.0e-9:
                    problems.append(f"request pO2 {oxygen} != 1e-9")
                else:
                    # No hand absolute pressure for this species. The check
                    # is the mass-action ratio against the published reference.
                    log_expected = _hand_compiled_log10_pressure(
                        p_reference_pa=p_reference_pa,
                        activity_exponent=activity_exponent,
                        activity_used=COMPILED_SOURCE_ACTIVITY_FLOOR,
                        pO2_exponent=pO2_exponent,
                        pO2_bar=1.0e-9,
                        pO2_reference_bar=pO2_reference_bar,
                    )
                    pressure_problem = _pressure_versus_hand_log(
                        pressures[name], log_expected
                    )
                    if pressure_problem:
                        problems.append(pressure_problem)
        if cold_snapshot != one:
            problems.append("run snapshot is not the computation")
        with disclosure_scope(inherit=False) as warm:
            memory._lookup("freeze_gate_curve", key)
            if warm.snapshot() != cold_snapshot:
                problems.append("cache replay diverged")
        if problems:
            mismatches.append(f"{name}: {', '.join(problems)}")
    # Same 400 K gate as the loop. A parent-oxide law the provider can
    # publish has to be in the checked set, including K2 and Na2.
    hot_parent_basis: set[str] = set()
    for name, _parent, evaluator in species_rows:
        row = oxides.get(name) or {}
        if row.get("source_activity_basis") != "parent_oxide":
            continue
        low, high = evaluator.valid_temperature_K
        if (float(low) + float(high)) / 2.0 < 400.0:
            continue
        hot_parent_basis.add(name)
    assert {"K2", "Na2"} <= hot_parent_basis
    assert hot_parent_basis <= checked
    assert "TiO" in checked
    assert set(_HAND_ABSOLUTE_LOG10_PA_AT_FLOOR) == set(_HAND_LOG10_RATIO_AT_FLOOR)
    assert set(_HAND_ABSOLUTE_LOG10_PA_AT_FLOOR) <= checked
    assert mismatches == []


def test_parent_oxide_power_never_substitutes_single_cation_activity() -> None:
    """Every parent oxide keeps a(parent) = a(single)**cations.

    Invariant: ``thermodynamic_parent_activity`` is the only parent-oxide
    power, and it never returns the single-cation activity in place of an
    underflowed power. The input class is every oxide in
    ``MELT_OXIDE_CATIONS_PER_FORMULA``. A representable power stays that
    power. ``(1e-200)**2`` and ``(1e-310)**2`` are 0.0 in float64; 1e-200
    is above the 1e-300 evaluator floor, so substituting it would change
    physics. A true zero provider activity stays 0.0.
    """

    import inspect

    from simulator.chemistry.melt_activity import (
        MELT_OXIDE_CATIONS_PER_FORMULA,
        MeltOxideActivity,
    )

    source = inspect.getsource(MeltOxideActivity.thermodynamic_parent_activity)
    assert "return self.activity\n" not in source
    assert "return self.activity ** float(cations)" in source
    # Sol's interval: the square underflows, the cation activity does not.
    assert (1.0e-200) ** 2.0 == 0.0
    assert 1.0e-200 > 1.0e-300
    assert (1.0e-310) ** 2.0 == 0.0
    assert MELT_OXIDE_CATIONS_PER_FORMULA["K2O"] == 2.0
    assert MELT_OXIDE_CATIONS_PER_FORMULA["Na2O"] == 2.0
    di_cation = {
        parent
        for parent, cations in MELT_OXIDE_CATIONS_PER_FORMULA.items()
        if float(cations) >= 2.0
    }
    assert {"K2O", "Na2O", "Al2O3", "Fe2O3", "Cr2O3", "P2O5"} <= di_cation
    mismatches: list[str] = []
    saw_underflow = False
    for parent, cations in sorted(MELT_OXIDE_CATIONS_PER_FORMULA.items()):
        cations_f = float(cations)
        for activity in (1.0e-200, 1.0e-310, 0.25, 1.0e-100, 1.0, 0.0):
            row = MeltOxideActivity(
                parent_oxide=parent,
                single_cation_component=parent,
                gamma=1.0,
                x_single_cation=activity,
                activity=activity,
                citation="parent basis",
            )
            published = row.thermodynamic_parent_activity()
            expected = 0.0 if activity <= 0.0 else _parent_power(activity, cations_f)
            if activity > 0.0 and expected == 0.0:
                saw_underflow = True
                if published == activity:
                    mismatches.append(
                        f"{parent}: substituted single-cation {activity}"
                    )
                    continue
            if published != expected:
                mismatches.append(
                    f"{parent}: activity {activity} published {published!r} "
                    f"!= {expected!r}"
                )
    assert saw_underflow
    assert mismatches == []


def test_parent_oxide_underflow_above_the_floor_uses_the_evaluator_floor() -> None:
    """A parent power that underflows still publishes the 1e-300 floor.

    Invariant: a(parent) = a(single)**n. When that power is 0.0 and
    a(single) is above 1e-300, the vapour law evaluates at the floor and
    discloses the reported parent in ``source_activity_floor_notice``.
    The input class is every hot compiled parent-oxide species. K2 and Na2
    are the pressure pin: activity exponent 1, so 1e-200 versus the floor
    is 100 dex. Their expected pressures are the hand absolute logs at
    1400 K and 1500 K, not ``evaluate()`` and not its reference pressure.
    """

    from engines.builtin.vapor_pressure import (
        COMPILED_SOURCE_ACTIVITY_FLOOR,
        BuiltinVaporPressureProvider,
    )
    from simulator.chemistry.melt_activity import MELT_OXIDE_CATIONS_PER_FORMULA

    injected = 1.0e-200
    provider = BuiltinVaporPressureProvider(_live_vapor())
    oxides = provider._vapor_pressure_data.get("oxide_vapors") or {}
    species_rows = _compiled_floor_species(provider)
    mismatches: list[str] = []
    checked: set[str] = set()
    for name, parent, evaluator in species_rows:
        row = oxides.get(name) or {}
        if row.get("source_activity_basis") != "parent_oxide":
            continue
        low, high = evaluator.valid_temperature_K
        pin = _HAND_ABSOLUTE_LOG10_PA_AT_FLOOR.get(name)
        if pin is not None:
            temperature_K = pin[0]
        else:
            temperature_K = (float(low) + float(high)) / 2.0
        if temperature_K < 400.0:
            continue
        if pin is not None and not (float(low) <= temperature_K <= float(high)):
            mismatches.append(
                f"{name}: pin temperature {temperature_K} outside "
                f"[{low}, {high}]"
            )
            continue
        cations = float(MELT_OXIDE_CATIONS_PER_FORMULA.get(parent, 1.0))
        expected_parent = _parent_power(injected, cations)
        checked.add(name)
        try:
            result = _floor_activity_dispatch(
                provider,
                parent,
                temperature_K,
                activity=injected,
            )
        except Exception as exc:
            mismatches.append(f"{name}: dispatch {type(exc).__name__}: {exc}")
            continue
        if result.status != "ok":
            mismatches.append(f"{name}: status {result.status}")
            continue
        diagnostic = result.diagnostic or {}
        pressures = diagnostic.get("vapor_pressures_Pa") or {}
        if name not in pressures:
            mismatches.append(f"{name}: unpublished")
            continue
        provenance = (
            diagnostic.get("vapor_pressure_numerator_provenance") or {}
        ).get(name) or {}
        published_activity = (diagnostic.get("activities") or {}).get(name)
        if published_activity != expected_parent:
            mismatches.append(
                f"{name}: published activity {published_activity!r} "
                f"!= parent {expected_parent!r}"
            )
            continue
        if provenance.get("equivalent_parent_oxide_activity") != expected_parent:
            mismatches.append(
                f"{name}: equivalent "
                f"{provenance.get('equivalent_parent_oxide_activity')!r}"
            )
            continue
        literal_exponents = _FLOOR_LAW_EXPONENTS.get(name)
        if literal_exponents is not None:
            activity_exponent, pO2_exponent, pO2_reference_bar = literal_exponents
            if (
                float(evaluator.activity_exponent) != activity_exponent
                or float(evaluator.pO2_exponent) != pO2_exponent
                or float(evaluator.pO2_reference_bar) != pO2_reference_bar
            ):
                mismatches.append(
                    f"{name}: exponents "
                    f"{evaluator.activity_exponent}, {evaluator.pO2_exponent}, "
                    f"{evaluator.pO2_reference_bar}"
                )
                continue
        else:
            activity_exponent = float(evaluator.activity_exponent)
            pO2_exponent = float(evaluator.pO2_exponent)
            pO2_reference_bar = float(evaluator.pO2_reference_bar)
        if expected_parent < COMPILED_SOURCE_ACTIVITY_FLOOR:
            floor = provenance.get("source_activity_floor_notice")
            if floor != {
                "authority_level": "extrapolated",
                "reason": "source_activity_floored",
                "certified_band": {
                    "source_activity": (COMPILED_SOURCE_ACTIVITY_FLOOR, 1.0)
                },
                "source_activity_used": expected_parent,
            }:
                mismatches.append(f"{name}: floor notice {floor!r}")
                continue
            activity_used = COMPILED_SOURCE_ACTIVITY_FLOOR
        else:
            if "source_activity_floor_notice" in provenance:
                mismatches.append(f"{name}: floored a representable parent")
                continue
            activity_used = expected_parent
        p_reference = provenance.get("P_reference_Antoine_Pa")
        absolute = _absolute_floor_pressure_problems(
            name,
            temperature_K,
            pressures[name],
            p_reference,
        )
        if absolute is not None:
            oxygen = provenance.get("pO2_bar")
            if oxygen != 1.0e-9:
                mismatches.append(f"{name}: request pO2 {oxygen!r} != 1e-9")
            if absolute:
                mismatches.append(f"{name}: {', '.join(absolute)}")
            continue
        try:
            p_reference_pa = float(p_reference)
        except (TypeError, ValueError):
            mismatches.append(f"{name}: reference pressure {p_reference!r}")
            continue
        oxygen = provenance.get("pO2_bar")
        if oxygen != 1.0e-9 or not (
            p_reference_pa > 0.0 and math.isfinite(p_reference_pa)
        ):
            mismatches.append(
                f"{name}: pO2 {oxygen!r} reference {p_reference_pa!r}"
            )
            continue
        # No hand absolute pressure for this species. The check is the
        # mass-action ratio against the published reference.
        log_expected = _hand_compiled_log10_pressure(
            p_reference_pa=p_reference_pa,
            activity_exponent=activity_exponent,
            activity_used=activity_used,
            pO2_exponent=pO2_exponent,
            pO2_bar=1.0e-9,
            pO2_reference_bar=pO2_reference_bar,
        )
        pressure_problem = _pressure_versus_hand_log(
            pressures[name], log_expected
        )
        if pressure_problem:
            mismatches.append(f"{name}: {pressure_problem}")
    assert {"K2", "Na2", "K2O_gas", "Na2O_gas"} <= checked
    assert set(_HAND_ABSOLUTE_LOG10_PA_AT_FLOOR) == set(_HAND_LOG10_RATIO_AT_FLOOR)
    assert set(_HAND_ABSOLUTE_LOG10_PA_AT_FLOOR) <= checked
    assert mismatches == []


def test_cache_publication_paths_use_the_disclosure_chokepoint() -> None:
    reduced = (_ROOT / "simulator/reduced_real_determinism.py").read_text(encoding="utf-8")
    assert reduced.count('return copy.deepcopy(entry["payload"])') == 1
    assert 'return copy.deepcopy(attempt["payload"])' not in reduced
    accept = reduced.split("def _accept_cached_hit", 1)[1].split("\n    def ", 1)[0]
    assert 'return copy.deepcopy(entry["payload"])' in accept
    assert "accept_stored_memo(" in accept
    assert "reregister_cached_disclosures(" not in accept
    assert "self._accepted_hit_disclosures = published" in accept
    assert "def _active_law_disclosures" not in reduced
    assert "self.entries" not in reduced
    assert "self._entries" in reduced

    core = (_ROOT / "simulator/core.py").read_text(encoding="utf-8")
    head = core.split("    def _get_equilibrium(", 1)[1].split(
        "    def _get_equilibrium_live(", 1
    )[0]
    bind = "with bind_simulation_run(self):"
    live_open = "with open_computation():"
    assert bind in head
    assert live_open in head
    assert "computation_disclosure()" not in head
    assert head.index(bind) < head.index("replay_enabled")
    assert head.index("replay_enabled") < head.index("cached_equilibrium")
    assert head.index("cached_equilibrium") < head.index(live_open)
    assert "capture_equilibrium" not in head

    evaporation = (_ROOT / "simulator/evaporation.py").read_text(encoding="utf-8")
    body = evaporation.split("    def _freeze_gate_curve_record(", 1)[1].split(
        "    def _freeze_gate_liquidus_fO2_log(", 1
    )[0]
    live_open = "with bind_simulation_run(self), open_computation()"
    # Held, local, and shared are the stored-memo returns. Each goes through
    # _accept_stored_gate_memo. A raw deepcopy of the hold is the bypass this pins.
    assert "return copy.deepcopy(held" not in body
    assert "publish_stored_disclosures(" not in body
    assert "stored_disclosures_known(" not in body
    assert "recorded_law_disclosures(" not in body
    assert body.count("_accept_stored_gate_memo(") == 3
    held_accept = body.index("_accept_stored_gate_memo(")
    local_accept = body.index("_accept_stored_gate_memo(", held_accept + 1)
    shared_accept = body.index("_accept_stored_gate_memo(", local_accept + 1)
    assert held_accept < body.index("replay_gate_curve(")
    assert body.index(bind) < body.index("replay_gate_curve(")
    assert body.index("replay_gate_curve(") < local_accept < shared_accept
    assert shared_accept < body.index(live_open)
    # One writer serves the live, local and shared paths. The live call must
    # come after the computation that records its laws.
    assert body.count("store.capture_gate_curve(") == 1
    assert body.count("capture_gate_record(") == 4
    assert body.index(live_open) < body.rindex("capture_gate_record(")
    liquidus = core.split("    def _melt_redox_liquidus_gate_record(", 1)[1].split(
        "    def _melt_redox_liquid_fraction_factor(", 1
    )[0]
    # The core local cache and curve memo use the gate wrapper, which keeps
    # legacy rows as hits and delegates measured rows to accept_stored_memo.
    assert liquidus.count("_accept_stored_gate_memo(") == 2
    first_accept = liquidus.index("_accept_stored_gate_memo(")
    second_accept = liquidus.index(
        "_accept_stored_gate_memo(", first_accept + 1
    )
    live_record = liquidus.index("self._freeze_gate_curve_record(")
    assert first_accept < second_accept < live_record
    memo_write = liquidus.split("memo[key] = gate_curve_memo_record(", 1)[1]
    assert "_carried_disclosures(normalized_record)" in memo_write.split(
        "self._record_composition_projected_liquidus_notice_from_curve",
        1,
    )[0]
    assert "with open_computation()" not in body
    assert "with computation_disclosure()" not in body
    disclosure = (_ROOT / "simulator/vapour_rail/run_disclosure.py").read_text(
        encoding="utf-8"
    )
    gate = disclosure.split("def accept_stored_memo(", 1)[1].split("\ndef ", 1)[0]
    assert gate.index("stored_disclosures_known(") < gate.index(
        "publish_stored_disclosures("
    )
    assert gate.count("def accept_stored_memo(") == 0
    hit_calls: list[str] = []
    reduced_lines = reduced.splitlines()
    for index, line in enumerate(reduced_lines):
        if "_accept_cached_hit(" in line and "def " not in line:
            hit_calls.append("\n".join(reduced_lines[index:index + 8]))
    assert len(hit_calls) == 3
    assert all("owner=sim" in call for call in hit_calls)

    results = (_ROOT / "simulator/optimize/results_store.py").read_text(encoding="utf-8")
    assert "law_disclosures TEXT NOT NULL" not in results
    assert "ADD COLUMN law_disclosures TEXT NOT NULL" not in results
    assert SCHEMA_VERSION == 6


def test_preexisting_optimizer_row_without_disclosure_is_not_a_hit(tmp_path: Path) -> None:
    spec = _base_spec()
    path = tmp_path / "v5.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO store_meta(key, value) VALUES ('schema_version', '5')"
        )
        conn.execute(
            """
            CREATE TABLE results (
                cache_key TEXT PRIMARY KEY,
                feedstock_id TEXT NOT NULL,
                recipe_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                fidelity TEXT NOT NULL,
                code_version TEXT NOT NULL,
                corpus_version TEXT,
                data_digests TEXT NOT NULL,
                result_scope TEXT NOT NULL DEFAULT '{}',
                feasible INTEGER NOT NULL CHECK (feasible IN (0, 1)),
                failure_category TEXT,
                objectives TEXT NOT NULL,
                feasibility_margins TEXT NOT NULL,
                failing_gates TEXT NOT NULL,
                candidate_id TEXT,
                result_blob TEXT NOT NULL,
                run_reference TEXT NOT NULL,
                eval_spec TEXT NOT NULL,
                notes TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO results (
                cache_key, feedstock_id, recipe_id, profile_id, fidelity,
                code_version, corpus_version, data_digests, result_scope,
                feasible, objectives, feasibility_margins, failing_gates,
                result_blob, run_reference, eval_spec, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cache_key(spec),
                spec.feedstock_id,
                spec.recipe_id,
                spec.profile_id,
                spec.fidelity,
                spec.code_version,
                current_corpus_version(),
                "{}",
                "{}",
                1,
                "[]",
                "{}",
                "[]",
                "{}",
                "{}",
                "{}",
                "[]",
                "2026-11-10T00:00:00Z",
            ),
        )
    store = ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    assert store.schema_version == 6
    with sqlite3.connect(path) as conn:
        raw = conn.execute("SELECT law_disclosures FROM results").fetchone()[0]
    assert raw is None
    assert store.lookup(spec) is None
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE results SET law_disclosures = '[]'")
    with pytest.raises((TypeError, ValueError, KeyError)):
        store.lookup(spec)


def _capture_two_fe_and_one_clean(store: PT0DeterminismStore):
    fe_a_key, fe_a_payload = _tagged_curve("fe-a")
    fe_b_key, fe_b_payload = _tagged_curve("fe-b")
    clean_key, clean_payload = _tagged_curve("clean")
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure() as first:
            _fe_pressure("FeO_association_gas")
            store._store("freeze_gate_curve", fe_a_key, fe_a_payload)
            assert first.snapshot()[0]["evaluation_count"] == 1
        with computation_disclosure() as second:
            _fe_pressure("FeO_association_gas")
            store._store("freeze_gate_curve", fe_b_key, fe_b_payload)
            assert second.snapshot()[0]["evaluation_count"] == 1
        with computation_disclosure() as clean:
            store._store("freeze_gate_curve", clean_key, clean_payload)
            assert clean.snapshot() == ()
        cold_snapshot = cold.snapshot()
    assert cold_snapshot[0]["evaluation_count"] == 2
    assert store._entries[_key_hash(fe_a_key)]["law_disclosures"][0]["evaluation_count"] == 1
    assert store._entries[_key_hash(clean_key)]["law_disclosures"] == ()
    return fe_a_key, fe_b_key, clean_key, cold_snapshot


def _replay_exact(store, fe_a_key, fe_b_key, clean_key, cold_snapshot) -> None:
    with disclosure_scope(inherit=False) as warm:
        store._lookup("freeze_gate_curve", fe_a_key)
        store._lookup("freeze_gate_curve", fe_b_key)
        assert warm.snapshot() == cold_snapshot
        store._lookup("freeze_gate_curve", clean_key)
        assert warm.snapshot() == cold_snapshot


def _put_equilibrium(db_path: Path, key: dict, payload: dict) -> None:
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )


def _lookup_interpolated(db_path: Path, query: dict):
    store = PT0DeterminismStore("replay", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )
    return store, payload


@pytest.mark.parametrize(
    "kind",
    [
        "memory_exact",
        "persistent_exact",
        "interpolated",
        "optimizer",
        "journal",
        "memo",
    ],
)
def test_published_cache_classes_obey_disclosure_invariant(kind: str, tmp_path: Path) -> None:
    """Explicit null disclosure data refuses publication without re-registration."""

    if kind in {"memory_exact", "persistent_exact"}:
        db_path = tmp_path / "exact.sqlite"
        capture = PT0DeterminismStore(
            "capture",
            db_path=db_path if kind == "persistent_exact" else None,
        )
        fe_a_key, fe_b_key, clean_key, cold_snapshot = _capture_two_fe_and_one_clean(
            capture
        )
        replay = (
            PT0DeterminismStore("replay", db_path=db_path)
            if kind == "persistent_exact"
            else capture
        )
        _replay_exact(replay, fe_a_key, fe_b_key, clean_key, cold_snapshot)
        if kind == "memory_exact":
            capture._entries[_key_hash(fe_a_key)]["law_disclosures"] = None
            with disclosure_scope(inherit=False) as refused:
                with pytest.raises(PT0CacheMiss):
                    capture._lookup("freeze_gate_curve", fe_a_key)
                assert refused.snapshot() == ()
            return
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET law_disclosures_json = 'null' "
                "WHERE key_hash = ?",
                (_key_hash(fe_a_key),),
            )
        fresh = PT0DeterminismStore("replay", db_path=db_path)
        with disclosure_scope(inherit=False) as refused:
            with pytest.raises(PT0CacheMiss):
                fresh._lookup("freeze_gate_curve", fe_a_key)
            assert refused.snapshot() == ()
            assert fresh.hits == 0
        return

    if kind == "interpolated":
        from tests.test_reduced_real_cache_interpolation import (
            _interpolation_key,
            _interpolation_payload,
        )

        low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
        high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
        query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
        low_payload = _interpolation_payload(liquid_fraction=0.70, sio_pa=7.0)
        high_payload = _interpolation_payload(liquid_fraction=0.71, sio_pa=7.05)
        db_path = tmp_path / "interp.sqlite"
        with disclosure_scope(inherit=False) as cold:
            with computation_disclosure():
                _fe_pressure("FeO_association_gas")
                _put_equilibrium(db_path, low, low_payload)
            with computation_disclosure():
                _fe_pressure("FeO_association_gas")
                _put_equilibrium(db_path, high, high_payload)
            cold_snapshot = cold.snapshot()
        assert cold_snapshot[0]["evaluation_count"] == 2
        with disclosure_scope(inherit=False) as warm:
            store, payload = _lookup_interpolated(db_path, query)
            assert payload is not None
            assert store.last_cache_state == "cached_interpolated"
            assert warm.snapshot() == cold_snapshot
        clean_db = tmp_path / "interp-clean.sqlite"
        with disclosure_scope(inherit=False):
            with computation_disclosure():
                _fe_pressure("FeO_association_gas")
            with computation_disclosure():
                _put_equilibrium(clean_db, low, low_payload)
            with computation_disclosure():
                _put_equilibrium(clean_db, high, high_payload)
        with disclosure_scope(inherit=False) as warm:
            _store, payload = _lookup_interpolated(clean_db, query)
            assert payload is not None
            assert warm.snapshot() == ()
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET law_disclosures_json = NULL "
                "WHERE key_hash = ?",
                (_key_hash(low),),
            )
        with disclosure_scope(inherit=False) as refused:
            store, payload = _lookup_interpolated(db_path, query)
            assert payload is None
            assert store.hits == 0
            assert refused.snapshot() == ()
        return

    if kind == "optimizer":
        spec_a = _base_spec(campaign="fe-a")
        spec_b = _base_spec(campaign="fe-b")
        spec_clean = _base_spec(campaign="clean")
        assert len({cache_key(spec_a), cache_key(spec_b), cache_key(spec_clean)}) == 3
        path = tmp_path / "optimizer.sqlite"
        store = ResultStore(
            path,
            current_code_version=spec_a.code_version,
            current_data_digests=spec_a.data_digests,
        )
        with disclosure_scope(inherit=False) as cold:
            with computation_disclosure() as first:
                _fe_pressure("FeO_association_gas")
                one = first.snapshot()
            with computation_disclosure() as second:
                _fe_pressure("FeO_association_gas")
                two = second.snapshot()
            cold_snapshot = cold.snapshot()
        assert one[0]["evaluation_count"] == 1
        assert cold_snapshot[0]["evaluation_count"] == 2
        store.store(
            spec_a,
            replace(_scored(spec_a), law_disclosures=one),
            created_at="2026-11-10T00:00:00Z",
        )
        store.store(
            spec_b,
            replace(_scored(spec_b), law_disclosures=two),
            created_at="2026-11-10T00:00:01Z",
        )
        store.store(spec_clean, _scored(spec_clean), created_at="2026-11-10T00:00:02Z")
        with disclosure_scope(inherit=False) as warm:
            assert store.lookup(spec_a) is not None
            assert store.lookup(spec_b) is not None
            clean = store.lookup(spec_clean)
            assert clean is not None and clean.law_disclosures == ()
            assert warm.snapshot() == cold_snapshot
        with sqlite3.connect(path) as conn:
            conn.execute(
                "UPDATE results SET law_disclosures = NULL WHERE cache_key = ?",
                (cache_key(spec_a),),
            )
        assert store.lookup(spec_a) is None
        queried = store.query(spec_a.feedstock_id)
        assert cache_key(spec_a) not in {item.cache_key for item in queried}
        best = store.best(spec_a.feedstock_id, objective_metric="oxygen_kg")
        assert best is not None
        assert best.cache_key != cache_key(spec_a)
        return

    if kind == "memo":
        with disclosure_scope(inherit=False) as cold:
            with computation_disclosure() as first:
                _fe_pressure("FeO_association_gas")
                one = first.snapshot()
            with computation_disclosure() as second:
                _fe_pressure("FeO_association_gas")
                two = second.snapshot()
            cold_snapshot = cold.snapshot()
        memo_a = {"law_disclosures": one}
        memo_b = {"law_disclosures": two}
        memo_clean = {"law_disclosures": []}
        memo_unknown = {"curve": {"status": "in_range"}}
        with disclosure_scope(inherit=False) as warm:
            assert publish_stored_disclosures(memo_a) == [dict(item) for item in one]
            assert publish_stored_disclosures(memo_b) == [dict(item) for item in two]
            assert warm.snapshot() == cold_snapshot
            assert publish_stored_disclosures(memo_clean) == []
            assert warm.snapshot() == cold_snapshot
            assert publish_stored_disclosures(memo_unknown) is None
            assert warm.snapshot() == cold_snapshot
        return

    spec_a = _base_spec(campaign="journal-fe-a")
    spec_b = _base_spec(campaign="journal-fe-b")
    spec_clean = _base_spec(campaign="journal-clean")
    with disclosure_scope(inherit=False) as cold:
        with computation_disclosure() as first:
            _fe_pressure("FeO_association_gas")
            one = first.snapshot()
        with computation_disclosure() as second:
            _fe_pressure("FeO_association_gas")
            two = second.snapshot()
        cold_snapshot = cold.snapshot()
    payload_a = _scored_result_journal_payload(
        replace(_scored(spec_a), law_disclosures=one)
    )
    payload_b = _scored_result_journal_payload(
        replace(_scored(spec_b), law_disclosures=two)
    )
    payload_clean = _scored_result_journal_payload(_scored(spec_clean))
    assert payload_clean["law_disclosures"] == []
    with disclosure_scope(inherit=False) as warm:
        _scored_result_from_journal_payload(payload_a)
        _scored_result_from_journal_payload(payload_b)
        _scored_result_from_journal_payload(payload_clean)
        assert warm.snapshot() == cold_snapshot
    missing = dict(payload_a)
    del missing["law_disclosures"]
    with disclosure_scope(inherit=False) as refused:
        with pytest.raises(StudyReplayError, match="no law_disclosures"):
            _scored_result_from_journal_payload(missing)
        assert refused.snapshot() == ()
    unreadable = dict(payload_a)
    unreadable["law_disclosures"] = None
    with pytest.raises(StudyReplayError, match="unreadable"):
        _scored_result_from_journal_payload(unreadable)


@pytest.mark.parametrize("opener", [computation_disclosure, open_computation])
def test_parentless_computation_raises_before_the_law_runs(opener) -> None:
    """A computation with no durable parent raises before Fe executes.

    The body must not run. A detached registry that recorded Fe and then
    reset without publishing is the drop this pin forbids.
    """

    ran = False
    with pytest.raises(LawDisclosureParentError):
        with opener():
            ran = True
            _fe_pressure("FeO_association_gas")
    assert ran is False
    assert active_snapshot() == ()


def test_simulator_owned_run_publishes_every_computation() -> None:
    """No session: the simulator registry keeps both Fe counts."""

    from types import SimpleNamespace

    owner = SimpleNamespace()
    with bind_simulation_run(owner):
        with open_computation() as first:
            _fe_pressure("FeO_association_gas")
            assert first.snapshot()[0]["evaluation_count"] == 1
        with open_computation() as second:
            _fe_pressure("FeO_association_gas")
            assert second.snapshot()[0]["evaluation_count"] == 1
    assert active_snapshot() == ()
    _assert_fe_disclosure(
        owner.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=2,
    )
    with bind_simulation_run(owner):
        with open_computation():
            _fe_pressure("FeO_association_gas")
    _assert_fe_disclosure(
        owner.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=3,
    )


def test_bound_session_is_the_parent_of_a_simulation_computation() -> None:
    from types import SimpleNamespace

    owner = SimpleNamespace()
    with disclosure_scope(inherit=False) as session:
        with bind_simulation_run(owner):
            with open_computation():
                _fe_pressure("FeO_association_gas")
        _assert_fe_disclosure(
            session.snapshot()[0],
            law_id=_FE_ASSOCIATION_LAW_ID,
            count=1,
        )
    assert not hasattr(owner, "law_disclosures")
    assert active_snapshot() == ()


def test_every_production_open_computation_binds_a_durable_run() -> None:
    """Every production ``open_computation`` call sits inside a durable bind."""

    import re

    opener = "open_computation("
    offenders: list[str] = []
    disclosure = (_ROOT / "simulator/vapour_rail/run_disclosure.py").read_text(
        encoding="utf-8"
    )
    body = disclosure.split("def open_computation", 1)[1].split("\ndef ", 1)[0]
    assert "LawDisclosureParentError" in body
    assert "RunDisclosure(computation=True)" not in body
    for path in sorted((_ROOT / "simulator").rglob("*.py")):
        if path.name == "run_disclosure.py":
            continue
        func = "<module>"
        bound = False
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.match(r"(?:    )?def ", line) or line.startswith("class "):
                func = line.strip()
                bound = False
            if "bind_simulation_run(" in line:
                bound = True
            if opener in line and "def open_computation" not in line and not bound:
                offenders.append(f"{path.relative_to(_ROOT)}:{lineno} {func}")
    assert offenders == []


def _complete_disclosure_row() -> dict:
    """One public Fe disclosure. Every required field is present."""

    return {
        "law_id": _FE_ASSOCIATION_LAW_ID,
        "provenance": (
            "diagnostic_only: backsolved from VapoRock, no coefficients fitted"
        ),
        "authority": "diagnostic/extrapolated",
        "certified_band_K": [1400.0, 2500.0],
        "anchor_gaps_dex": {
            "gap_dex_law_vs_rail": _RAIL_GAP,
            "gap_dex_law_vs_vaporock": _VAPOROCK_GAP,
        },
        "closer": "t-1723",
        "certification_route": ["d-383", "d-381"],
        "evaluation_count": 1,
    }


_REQUIRED_DISCLOSURE_FIELDS = (
    "law_id",
    "provenance",
    "authority",
    "certified_band_K",
    "anchor_gaps_dex",
    "closer",
    "certification_route",
    "evaluation_count",
)


def _incomplete_disclosure_rows() -> list:
    """Each arm drops or breaks one required field, plus the law-id-only row."""

    rows: list = [
        [{"law_id": "Fe:nasa_cea_9", "evaluation_count": 1}],
        '[{"law_id": "Fe:nasa_cea_9", "evaluation_count": 1}]',
    ]
    complete = _complete_disclosure_row()
    for field in _REQUIRED_DISCLOSURE_FIELDS:
        rows.append([{key: value for key, value in complete.items() if key != field}])
    for field, value in (
        ("authority", ""),
        ("provenance", ""),
        ("certified_band_K", [1400.0]),
        ("anchor_gaps_dex", {"gap_dex_law_vs_rail": "nope"}),
        ("closer", None),
        ("certification_route", "d-383"),
        ("evaluation_count", 0),
        ("evaluation_count", True),
    ):
        broken = dict(complete)
        broken[field] = value
        rows.append([broken])
    return rows


_MALFORMED_DISCLOSURES = (
    None,
    [None],
    [{}],
    [{"law_id": ""}],
    [{"not_a_law": "Fe:nasa_cea_9"}],
    [{"law_id": "Fe:nasa_cea_9"}, None],
    [{"law_id": "Fe:nasa_cea_9"}, {}],
    "null",
    "[null]",
    "[{}]",
    1,
    "not-json",
    *_incomplete_disclosure_rows(),
)


@pytest.mark.parametrize("raw", _MALFORMED_DISCLOSURES)
def test_malformed_stored_disclosure_is_unknown(raw) -> None:
    """One bad entry is unknown on every reader. It is not dropped to ()."""

    from simulator.optimize.study import _journal_law_disclosures
    from simulator.reduced_real_determinism import _disclosures_known

    record = {"law_disclosures": raw}
    assert stored_disclosures_known(record) is False
    assert _disclosures_known(record) is False
    assert disclosure_metadata(raw) is None
    with disclosure_scope(inherit=False) as registry:
        assert publish_stored_disclosures(record) is None
        assert registry.snapshot() == ()
    with pytest.raises(StudyReplayError, match="unreadable"):
        _journal_law_disclosures(record)


@pytest.mark.parametrize(
    "raw",
    [
        [],
        "[]",
        [_complete_disclosure_row()],
    ],
)
def test_well_formed_stored_disclosure_stays_measured(raw) -> None:
    from simulator.optimize.study import _journal_law_disclosures
    from simulator.reduced_real_determinism import _disclosures_known

    record = {"law_disclosures": raw}
    assert stored_disclosures_known(record) is True
    assert _disclosures_known(record) is True
    assert disclosure_metadata(raw) is not None
    measured = _journal_law_disclosures(record)
    assert isinstance(measured, tuple)
    with disclosure_scope(inherit=False) as registry:
        published = publish_stored_disclosures(record)
        assert published is not None
        if published:
            _assert_fe_disclosure(
                registry.snapshot()[0],
                law_id=_FE_ASSOCIATION_LAW_ID,
                count=1,
            )
            assert published[0]["authority"] == "diagnostic/extrapolated"
        else:
            assert registry.snapshot() == ()


def test_session_start_forgets_the_previous_run_disclosure(monkeypatch) -> None:
    from simulator.session import SimSession

    session = SimSession()

    def _start(config, backend=None):
        _fe_pressure("FeO_association_gas")
        return session

    monkeypatch.setattr(session, "_start_impl", _start)
    session.start(object())
    _assert_fe_disclosure(
        session.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    session.start(object())
    _assert_fe_disclosure(
        session.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )


def test_projection_failure_poisons_the_session_before_another_advance() -> None:
    session = _probe_session(use_fe=False)
    calls: list[int] = []
    sim = session._sim
    original_step = sim.step

    def counting_step():
        calls.append(len(calls) + 1)
        return original_step()

    sim.step = counting_step

    def broken_summary(*_args):
        raise ValueError("projection broke")

    session._build_per_hour_summary = broken_summary
    with pytest.raises(RuntimeError, match="projection failed"):
        session.advance()
    assert calls == [1]
    with pytest.raises(RuntimeError, match="session is poisoned"):
        session.advance()
    assert calls == [1]


def _probe_simulator(*, use_fe: bool):
    from types import SimpleNamespace

    class _Ledger:
        pass

    sim = SimpleNamespace(
        atom_ledger=_Ledger(),
        melt=SimpleNamespace(hour=1),
        record=SimpleNamespace(snapshots=()),
        _condensation_model=None,
        paused_for_decision=False,
        pending_decision=None,
        _last_campaign_summary=None,
        _last_backend_error="",
        _last_c6_refusal_diagnostic={},
    )

    def step():
        if use_fe:
            _fe_pressure("FeO_association_gas")
        return SimpleNamespace(
            o2_bubbler_diagnostic={
                "status": "refused",
                "reason": "disclosure-probe",
            }
        )

    sim.is_complete = lambda: False
    sim.step = step
    return sim


def _probe_session(*, use_fe: bool):
    from simulator.session import SimSession

    session = SimSession()
    session._sim = _probe_simulator(use_fe=use_fe)
    return session


def test_session_per_hour_disclosures_are_first_raised_this_step(monkeypatch) -> None:
    from simulator.session import SimSession
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    summary_hour = 0
    step_number = 0

    def build_summary(_sim, _snapshot):
        nonlocal summary_hour
        summary_hour += 1
        return {"hour": summary_hour}

    monkeypatch.setattr(
        SimSession,
        "_build_per_hour_summary",
        staticmethod(build_summary),
    )
    session = _probe_session(use_fe=True)
    original_step = session.simulator.step

    def step_with_antoine_on_hour_two():
        nonlocal step_number
        result = original_step()
        step_number += 1
        if step_number == 2:
            provider = BuiltinVaporPressureProvider(_live_vapor())
            evaluator = provider._vapour_rail_catalog.species["Fe"].evaluator
            assert evaluator is not None
            evaluation = evaluator.evaluate(1750.0)
            assert math.isfinite(evaluation.pressure_pa)
        return result

    session.simulator.step = step_with_antoine_on_hour_two

    first = session.advance()
    second = session.advance()

    assert first.per_hour_summary["hour"] == 1
    assert second.per_hour_summary["hour"] == 2
    first_disclosures = first.per_hour_summary["law_disclosures"]
    second_disclosures = second.per_hour_summary["law_disclosures"]
    assert [item["law_id"] for item in first_disclosures] == [
        _FE_ASSOCIATION_LAW_ID
    ]
    assert [item["law_id"] for item in second_disclosures] == [_FE_ANTOINE_LAW_ID]
    _assert_fe_disclosure(
        first_disclosures[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1
    )
    _assert_fe_disclosure(
        second_disclosures[0], law_id=_FE_ANTOINE_LAW_ID, count=1
    )
    terminal_disclosures = {
        item["law_id"]: item["evaluation_count"]
        for item in session.law_disclosures
    }
    assert terminal_disclosures == {
        _FE_ASSOCIATION_LAW_ID: 2,
        _FE_ANTOINE_LAW_ID: 1,
    }


def test_disclosure_preserves_execute_session_signature():
    from simulator.run_executor import RunExecutor

    assert tuple(inspect.signature(RunExecutor.execute_session).parameters) == (
        "self",
        "session",
        "hours",
        "project_only",
        "stop_at_stage0_exit",
        "initial_refusal",
    )


def test_disclosure_survives_every_publication_point(
    monkeypatch, tmp_path: Path
) -> None:
    """Exercise every named publisher through its real production entry point.

    The law is executed only by ``effective_equilibrium_pressure_Pa``. Each
    run-level arm calls a real entry point; the battery arms use the real
    scoring and catalog prediction paths. A session that does not execute the
    law publishes no disclosure.
    """

    import json
    import sys
    import types
    from decimal import Decimal
    from types import SimpleNamespace

    from simulator.battery.enums import (
        Engine,
        EvidenceClass,
        ExecutionState,
        MethodToken,
        Phase,
        Polymorph,
        Quantity,
    )
    from simulator.battery.records import (
        Apparatus,
        ApparatusGeometry,
        Species,
    )
    from simulator.battery.identity import Identity
    from simulator.state_types import State
    from simulator.battery.score import (
        ScoreContext,
        compile_residual,
        predict_with_engine,
        residual_to_plain,
    )
    from simulator.run_executor import RunExecutor
    from simulator.runner import RunnerError, _runner_failure_result
    from simulator.session import SimSession
    from simulator.session_cli import SessionScriptRunner
    from tests.battery import factories as F

    publications: dict[str, tuple[dict, ...]] = {}

    monkeypatch.setattr(
        SimSession,
        "_build_per_hour_summary",
        staticmethod(lambda sim, snapshot: {"hour": 1}),
    )

    clean = _probe_session(use_fe=False)
    clean_step = clean.advance()
    assert clean.law_disclosures == ()
    assert "law_disclosures" not in clean_step.per_hour_summary

    session_run = _probe_session(use_fe=True)
    execution = RunExecutor().execute_session(session_run, hours=1)
    assert len(execution.per_hour) == 1
    _assert_fe_disclosure(
        execution.session.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    _assert_fe_disclosure(
        execution.per_hour[0]["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    assert execution.simulator.law_disclosures == execution.session.law_disclosures

    cli = SessionScriptRunner()
    cli.session = _probe_session(use_fe=True)
    cli.started = True
    frame = cli._advance(["1"])
    cli_disclosure_bytes = json.dumps(
        frame["law_disclosures"], separators=(",", ":")
    ).encode("utf-8")
    _assert_fe_disclosure(
        frame["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    _assert_fe_disclosure(
        frame["step"]["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    failed = _probe_session(use_fe=True)
    failed_step = failed.advance()
    payload = _runner_failure_result(
        error=RunnerError("disclosure probe"),
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        mass_kg=1.0,
        additives_kg={},
        track="pyrolysis",
        backend_name="internal-analytical",
        engines={},
        metadata_overrides={"law_disclosures": []},
        execution=SimpleNamespace(
            session=failed,
            simulator=None,
            per_hour=(failed_step.per_hour_summary,),
            backend_status="unavailable",
            backend_authoritative=False,
            refusal_diagnostic={},
            campaigns_elapsed=1.0,
            shadow_trace=(),
        ),
    )
    _assert_fe_disclosure(
        payload["run_metadata"]["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    runner_disclosure_bytes = json.dumps(
        payload["run_metadata"]["law_disclosures"], separators=(",", ":")
    ).encode("utf-8")
    assert cli_disclosure_bytes == runner_disclosure_bytes
    publications["runner report"] = tuple(
        dict(item) for item in payload["run_metadata"]["law_disclosures"]
    )
    _assert_fe_disclosure(
        payload["per_hour_summary"][0]["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    from simulator.optimize.evaluate import evaluate
    from simulator.optimize.recipe import RecipePatch as OptimizerRecipePatch
    from tests.test_optimizer_evaluate import PROFILE, _execution

    class _FeExecutor:
        def execute(self, config):
            self.session = _probe_session(use_fe=True)
            self.session.advance()
            return _execution()

    executor = _FeExecutor()
    ranked = evaluate(
        OptimizerRecipePatch(
            {("campaigns", "C0", "temp_range_C"): [20.0, 950.0]}
        ),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=executor,
    )
    assert ranked.feasible
    _assert_fe_disclosure(
        dict(ranked.law_disclosures[0]),
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    publications["optimizer ranking"] = tuple(
        dict(item) for item in ranked.law_disclosures
    )
    _assert_fe_disclosure(
        executor.session.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    from simulator.battery.residue import predict_mass_loss_fraction
    from simulator.diagnostic_helpers import binary_pot_battery

    def _point(number: float):
        return SimpleNamespace(
            state=SimpleNamespace(
                is_value=True,
                value=SimpleNamespace(
                    kind=SimpleNamespace(value="point"),
                    point=number,
                ),
            )
        )

    experiment = SimpleNamespace(
        experiment_id="disclosure-probe",
        sample=SimpleNamespace(
            mass_kg=_point(0.001),
            initial_composition=SimpleNamespace(
                state=SimpleNamespace(
                    is_value=True,
                    value=SimpleNamespace(
                        basis="printed_oxides",
                        components=(("SiO2", 1.0),),
                        amount_basis="mole_fraction",
                    ),
                )
            ),
        ),
        thermal_schedule=SimpleNamespace(total_duration_s=_point(3600.0)),
        apparatus=SimpleNamespace(
            geometry=SimpleNamespace(exposed_area_m2=_point(1.0e-4))
        ),
        method=SimpleNamespace(
            is_value=True,
            value="langmuir_free_evaporation",
        ),
        pressure_environment=SimpleNamespace(total_pressure_Pa=_point(0.0)),
    )
    observation = SimpleNamespace(
        uncertainty=SimpleNamespace(kind=SimpleNamespace(value="none"))
    )
    fake_openimcc = types.ModuleType("openimcc")
    fake_openimcc.load_gas_datapack = lambda: object()
    monkeypatch.setitem(sys.modules, "openimcc", fake_openimcc)
    monkeypatch.setattr(
        binary_pot_battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args, **_kwargs: (
            (
                ("SiO", ("SiO2", 1.0, -0.5)),
                ("O2", (None, 0.0, 1.0)),
            ),
            (),
        ),
    )
    import simulator.battery.residue as residue

    monkeypatch.setattr(residue, "_mass_loss_sourced_alphas", lambda *_a, **_k: {})
    monkeypatch.setattr(
        residue,
        "_mass_loss_area_inputs",
        lambda *_a, **_k: (1.0e-4, 1.0e-4, 0.0, None),
    )
    monkeypatch.setattr(
        residue,
        "_mass_loss_thermal_segments",
        lambda *_a, **_k: (300.0, 1.0, ((1800.0, 60.0),)),
    )
    monkeypatch.setattr(
        residue,
        "_make_residue_pressure_model",
        lambda *_a, **_k: (lambda _inventory, _logp: {}),
    )
    evaluations = {"n": 0}
    execute_flagged_law = {"enabled": True}

    def _integrate(inventory, *_args, **_kwargs):
        evaluations["n"] += 1
        if execute_flagged_law["enabled"]:
            _fe_pressure("FeO_association_gas")
        return SimpleNamespace(
            refusal=None,
            evaporated_mol={},
            inventory_mol=dict(inventory),
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", _integrate)
    prediction = predict_mass_loss_fraction(
        "internal-analytical",
        experiment,
        temperature_K=1800.0,
        observation=observation,
    )
    assert evaluations["n"] >= 1
    assert prediction.mass_loss_fraction == 0.0
    battery_rows = json.loads(prediction.engine_metadata["law_disclosures"])
    _assert_fe_disclosure(
        battery_rows[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=evaluations["n"],
    )

    score_experiment = F.tabulation_experiment(
        experiment_id="disclosure-probe",
        work_id="disclosure-score-work",
        method=MethodToken.LANGMUIR_FREE_EVAPORATION,
        T_K=Decimal("1800"),
    )
    score_experiment = replace(
        score_experiment,
        apparatus=Apparatus(
            geometry=ApparatusGeometry(
                exposed_area_m2=F.located(Decimal("1e-4"))
            )
        ),
    )
    score_identity = Identity(
        quantity=Quantity.MASS_LOSS_FRACTION,
        species=Species("Fe", Phase.G),
        temperature_K=State.of(Decimal("1800")),
    )
    score_observation = F.observation(
        "disclosure-score-reference",
        score_experiment.experiment_id,
        score_identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="scoring-disclosure-probe",
    )
    work = F.work(score_experiment.work_id or "disclosure-score-work")
    score_context = ScoreContext(
        works={work.work_id: work},
        experiments={score_experiment.experiment_id: score_experiment},
        observations={score_observation.observation_id: score_observation},
        extract_review={score_observation.source_id: "reviewed"},
        hostname="test",
    )
    before_scoring = evaluations["n"]
    score_prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        score_observation,
        experiment=experiment,
    )
    scored, scored_candidate = compile_residual(
        score_observation,
        Engine.INTERNAL_ANALYTICAL,
        context=score_context,
        prediction=score_prediction,
    )
    assert scored_candidate is not None
    score_row = residual_to_plain(scored, scored_candidate)
    score_provenance = score_row["candidate_observation"]["provenance"]
    score_disclosures = score_provenance["law_disclosures"]
    scoring_count = evaluations["n"] - before_scoring
    _assert_fe_disclosure(
        score_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=scoring_count,
    )
    publications["battery score row"] = tuple(
        dict(item) for item in score_disclosures
    )

    execute_flagged_law["enabled"] = False
    empty_result = predict_mass_loss_fraction(
        "internal-analytical",
        experiment,
        temperature_K=1800.0,
        observation=observation,
    )
    assert json.loads(empty_result.engine_metadata["law_disclosures"]) == []
    empty_score_prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        score_observation,
        experiment=experiment,
    )
    assert empty_score_prediction.execution.state is ExecutionState.PRODUCED
    assert empty_score_prediction.value == Decimal(
        str(empty_result.mass_loss_fraction)
    )
    assert empty_score_prediction.law_disclosures == ()

    catalog_experiment = F.tabulation_experiment(
        experiment_id="catalog-disclosure-probe",
        work_id="catalog-disclosure-work",
        T_K=Decimal("300"),
    )
    catalog_identity = F.psat_identity(
        "H2O", T_K=Decimal("300"), reservoir_phase=Phase.CR
    )
    catalog_identity = replace(
        catalog_identity,
        reservoir=State.of(Species(
            "H2O", Phase.CR, polymorph=State.of(Polymorph.I)
        )),
    )
    catalog_observation = F.observation(
        "catalog-disclosure-reference",
        catalog_experiment.experiment_id,
        catalog_identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="catalog-disclosure-probe",
    )
    catalog_prediction = predict_with_engine(
        Engine.CATALOG_EVALUATOR,
        catalog_observation,
        experiment=catalog_experiment,
    )
    catalog_disclosures = tuple(
        dict(item) for item in catalog_prediction.law_disclosures
    )
    assert len(catalog_disclosures) == 1
    assert catalog_disclosures[0]["law_id"].startswith("H2O:")
    assert catalog_disclosures[0]["authority"] == "extrapolated"
    publications["catalog engine row"] = catalog_disclosures

    cache_spec = _base_spec(campaign="publication-cache-replay")
    with disclosure_scope(inherit=False):
        with computation_disclosure() as computation:
            _fe_pressure("FeO_association_gas")
            cached_disclosures = computation.snapshot()
    cache_store = ResultStore(
        tmp_path / "publication-cache.sqlite",
        current_code_version=cache_spec.code_version,
        current_data_digests=cache_spec.data_digests,
    )
    cache_store.store(
        cache_spec,
        replace(_scored(cache_spec), law_disclosures=cached_disclosures),
        created_at="2026-11-14T00:00:00Z",
    )
    with disclosure_scope(inherit=False) as replay_run:
        replayed = cache_store.lookup(cache_spec)
        assert replayed is not None
        replayed_run = replay_run.snapshot()
    _assert_fe_disclosure(
        replayed.law_disclosures[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1
    )
    _assert_fe_disclosure(
        replayed_run[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1
    )
    publications["cache replay"] = tuple(
        dict(item) for item in replayed.law_disclosures
    )

    expected_publication_points = {
        "battery score row",
        "catalog engine row",
        "runner report",
        "cache replay",
        "optimizer ranking",
    }
    assert set(publications) == expected_publication_points
    for point in expected_publication_points - {"catalog engine row"}:
        rows = publications[point]
        assert len(rows) == 1, point
        _assert_fe_disclosure(
            rows[0], law_id=_FE_ASSOCIATION_LAW_ID, count=rows[0]["evaluation_count"]
        )
    residue_rows = _serialized_residue_route_publications(monkeypatch)
    expected_residue_publications = {
        (route, quantity)
        for route in ("hashimoto", "knudsen", "sossi")
        for quantity in (
            Quantity.RESIDUE_COMPONENT_COMPOSITION,
            Quantity.ELEMENT_RETENTION_RATIO,
        )
    }
    assert set(residue_rows) == expected_residue_publications
    for row in residue_rows.values():
        assert row["provenance"]["law_disclosures"][0]["law_id"] == (
            _FE_ASSOCIATION_LAW_ID
        )


@pytest.mark.parametrize(
    "raw_disclosures",
    (None, [{}], [{"law_id": _FE_ASSOCIATION_LAW_ID}]),
)
def test_scoring_refuses_incomplete_residue_disclosures(
    monkeypatch, raw_disclosures
) -> None:
    """The public scorer refuses malformed stored laws with a typed result."""

    from decimal import Decimal
    import json
    from types import SimpleNamespace

    from simulator.battery.enums import (
        Engine,
        EvidenceClass,
        ExecutionState,
        MethodToken,
        Phase,
        Quantity,
        RefusalReason,
    )
    from simulator.battery.identity import Identity
    from simulator.battery.records import Species
    from simulator.state_types import State
    from simulator.battery.score import predict_with_engine
    from tests.battery import factories as F
    import simulator.battery.residue as residue

    experiment = F.tabulation_experiment(
        experiment_id="malformed-disclosure",
        work_id="malformed-disclosure-work",
        method=MethodToken.LANGMUIR_FREE_EVAPORATION,
        T_K=Decimal("1800"),
    )
    identity = Identity(
        quantity=Quantity.MASS_LOSS_FRACTION,
        species=Species("Fe", Phase.G),
        temperature_K=State.of(Decimal("1800")),
    )
    observation = F.observation(
        "malformed-disclosure-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="no-extract-for-malformed-disclosure-test",
    )
    metadata = {"alpha_sources": "[]"}
    if raw_disclosures is not None:
        metadata["law_disclosures"] = json.dumps(raw_disclosures)
    monkeypatch.setattr(
        residue,
        "predict_mass_loss_fraction",
        lambda *_args, **_kwargs: SimpleNamespace(
            mass_loss_fraction=0.25,
            engine_flags=(),
            engine_metadata=metadata,
        ),
    )

    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, observation, experiment=experiment
    )

    assert prediction.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == "law_disclosures_unknown"
    assert prediction.value is None


def _memo_host(calls: list[str]):
    from types import SimpleNamespace

    from simulator.evaporation import EvaporationMixin

    host = object.__new__(EvaporationMixin)
    host.atom_ledger = _in_domain_freeze_gate_ledger()
    host.inventory = SimpleNamespace(inert_melt_components_kg={})
    host.species_formula_registry = {}
    host._liquid_fraction_provider = "declared"
    host._freeze_gate_held_curve_record = None
    host._pt0_store = None
    host.melt = SimpleNamespace(hour=1, p_total_mbar=1000.0)
    host._current_melt_redox_fO2_log = lambda: -8.0
    host._freeze_gate_redox_key_fO2_log = lambda **_kwargs: _kwargs["fO2_log"]
    host._freeze_gate_curve_in_progress = False
    host._invalid_projected_liquidus_notice = None
    host._freeze_gate_last_good_curve = None
    host._freeze_gate_provider_outcome = None
    host._record_composition_projected_liquidus_notice_from_curve = (
        lambda _curve: None
    )
    host._freeze_gate_shared_curve_cache = None

    def dispatch(_reasons, **_kwargs):
        calls.append("recompute")
        host._freeze_gate_provider_outcome = "produced"
        return {"tag": "recomputed", "status": "in_range", "source": "stub"}

    host._freeze_gate_curve_from_gate_dispatch = dispatch
    return host


def _production_freeze_gate_memo_key(host):
    """Use the live key owner for pre-seeded cache rows in these fixtures."""

    from simulator.fe_redox import (
        _non_absolute_redox_state_kwargs,
        normalize_redox_state,
    )

    fO2_log = host._freeze_gate_liquidus_fO2_log(
        float(host._current_melt_redox_fO2_log())
    )
    fO2_log, redox_state = normalize_redox_state(fO2_log)
    return host._freeze_gate_cache_key(
        pressure_bar=float(host.melt.p_total_mbar) / 1000.0,
        fO2_log=host._freeze_gate_redox_key_fO2_log(fO2_log=fO2_log),
        **_non_absolute_redox_state_kwargs(redox_state),
    )


def _known_magemin_gate_curve_evidence():
    from simulator.engine_binding_admission import (
        BindingIdentity,
        GateCurveEvidence,
        admission_fingerprint,
    )

    identity = BindingIdentity(
        "magemin",
        "magemin-shadow-fixture",
        "fixture-r1",
        "native",
    )
    provenance = {
        "binding_provenance_verifiable": True,
        "runtime_version": {
            "tag": "value",
            "value": "MAGEMin fixture runtime",
            "reason": None,
        },
        "runtime_artifacts": {
            "magemin_selected_binary": {"sha256": "a" * 64},
        },
    }
    return GateCurveEvidence(
        admission_fingerprint(identity, provenance),
        False,
        identity,
        provenance,
    )


def _known_magemin_gate_curve_origin():
    return {
        "producer_pid": 1,
        "producer_evidence": _known_magemin_gate_curve_evidence().producer_evidence,
    }


def _in_domain_freeze_gate_ledger():
    from simulator.accounting.ledger import AtomLedger
    from simulator.evaporation import _FREEZE_GATE_ACCOUNT

    ledger = AtomLedger()
    ledger.load_external_mol(
        _FREEZE_GATE_ACCOUNT,
        {
            "SiO2": 0.5,
            "MgO": 0.1,
            "FeO": 0.2,
            "CaO": 0.15,
            "Al2O3": 0.05,
        },
        material_origin="feedstock",
    )
    return ledger


def _memo_record(host, *, disclosures):
    record = {
        "key": _production_freeze_gate_memo_key(host),
        "curve": {"tag": "cached", "status": "ok"},
        "repair_notices": [],
        "disposition": "live",
        "provider_outcome": "produced",
        "origin": _known_magemin_gate_curve_origin(),
    }
    if disclosures is not None:
        record["law_disclosures"] = disclosures
    return record


def test_preseeded_freeze_gate_memo_without_disclosure_is_reused(
    monkeypatch,
) -> None:
    import simulator.engine_binding_admission as admission
    import simulator.reduced_real_determinism as determinism
    from simulator.evaporation import EvaporationMixin
    from simulator.session import SimSession
    from simulator.vapour_rail.run_disclosure import bind_run_registry

    monkeypatch.setattr(
        determinism, "gate_curve_memo_is_cacheable", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission, "gate_curve_memo_origin_matches", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission,
        "gate_curve_memo_evidence",
        lambda *_a, **_k: _known_magemin_gate_curve_evidence(),
    )
    monkeypatch.setattr(
        admission,
        "write_gate_curve_memo_record",
        lambda _self, curve, repair_notices=None, *, evidence=None, redox_state=None,
        provider_outcome=None, provider_diagnostic=None: {
            "curve": dict(curve),
            "origin": _known_magemin_gate_curve_origin(),
            "repair_notices": list(repair_notices or ()),
            "disposition": "live",
            "provider_outcome": provider_outcome,
        },
    )
    with disclosure_scope(inherit=False) as cold:
        _fe_pressure("FeO_association_gas")
        stored = [dict(item) for item in cold.snapshot()]
    calls: list[str] = []
    host = _memo_host(calls)

    def _call():
        session = SimSession()
        with bind_run_registry(session._law_disclosure):
            record = EvaporationMixin._freeze_gate_curve_record(host)
        return session, record

    host._freeze_gate_liquid_fraction_cache = _memo_record(
        host,
        disclosures=None,
    )
    unrecorded, unrecorded_record = _call()
    assert calls == []
    assert unrecorded_record["curve"]["tag"] == "cached"
    assert "law_disclosures" not in unrecorded_record
    assert unrecorded.law_disclosures == ()

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_liquid_fraction_cache = _memo_record(
        host,
        disclosures=stored,
    )
    hit, hit_record = _call()
    assert calls == []
    assert hit_record["curve"]["tag"] == "cached"
    _assert_fe_disclosure(
        hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_liquid_fraction_cache = _memo_record(
        host,
        disclosures=[],
    )
    zero, zero_record = _call()
    assert calls == []
    assert zero_record["curve"]["tag"] == "cached"
    assert zero.law_disclosures == ()

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_liquid_fraction_cache = None
    key = _production_freeze_gate_memo_key(host)
    host._freeze_gate_shared_curve_cache = {
        key: _memo_record(host, disclosures=None),
    }
    shared_unrecorded, shared_unrecorded_record = _call()
    assert calls == []
    assert shared_unrecorded_record["curve"]["tag"] == "cached"
    assert "law_disclosures" not in shared_unrecorded_record
    assert shared_unrecorded.law_disclosures == ()

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_liquid_fraction_cache = None
    key = _production_freeze_gate_memo_key(host)
    host._freeze_gate_shared_curve_cache = {
        key: _memo_record(host, disclosures=stored),
    }
    shared_hit, shared_hit_record = _call()
    assert calls == []
    assert shared_hit_record["curve"]["tag"] == "cached"
    _assert_fe_disclosure(
        shared_hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_held_curve_record = {
        "hour": 1,
        "provider": "declared",
        "record": _memo_record(host, disclosures=None),
    }
    held_unrecorded, held_unrecorded_record = _call()
    assert calls == []
    assert held_unrecorded_record["curve"]["tag"] == "cached"
    assert "law_disclosures" not in held_unrecorded_record
    assert held_unrecorded.law_disclosures == ()
    assert host._freeze_gate_held_curve_record is not None

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_held_curve_record = {
        "hour": 1,
        "provider": "declared",
        "record": _memo_record(host, disclosures=stored),
    }
    held_hit, held_hit_record = _call()
    assert calls == []
    assert held_hit_record["curve"]["tag"] == "cached"
    _assert_fe_disclosure(
        held_hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    assert host._freeze_gate_held_curve_record is not None

    calls.clear()
    host = _memo_host(calls)
    host._freeze_gate_held_curve_record = {
        "hour": 1,
        "provider": "declared",
        "record": _memo_record(host, disclosures=[]),
    }
    held_zero, held_zero_record = _call()
    assert calls == []
    assert held_zero_record["curve"]["tag"] == "cached"
    assert held_zero.law_disclosures == ()


def _core_gate_curve(tag: str) -> dict:
    return {
        "tag": tag,
        "source": "unit-test",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1300.0,
        "path": ((1000.0, 0.0), (1300.0, 1.0)),
    }


def _core_memo_record(host, *, disclosures, tag: str = "cached") -> dict:
    record = {
        "key": _production_freeze_gate_memo_key(host),
        "curve": _core_gate_curve(tag),
        "repair_notices": [],
        "disposition": "live",
        "provider_outcome": "produced",
        "origin": _known_magemin_gate_curve_origin(),
    }
    if disclosures is not None:
        record["law_disclosures"] = disclosures
    return record


def _core_gate_host(calls: list[str], recomputed_disclosures):
    from types import SimpleNamespace

    from simulator.core import PyrolysisSimulator

    host = object.__new__(PyrolysisSimulator)
    host.atom_ledger = _in_domain_freeze_gate_ledger()
    host.inventory = SimpleNamespace(inert_melt_components_kg={})
    host.species_formula_registry = {}
    host._liquid_fraction_provider = "declared"
    host.melt = SimpleNamespace(
        hour=1,
        p_total_mbar=1000.0,
        campaign_hour=1,
        campaign=SimpleNamespace(name="C0"),
    )
    host._current_melt_redox_fO2_log = lambda: -8.0
    host._freeze_gate_redox_key_fO2_log = lambda **kwargs: kwargs["fO2_log"]
    host._freeze_gate_curve_in_progress = False
    host._freeze_gate_liquid_fraction_cache = None
    host._freeze_gate_liquid_fraction_curve_memo = {}
    host._last_reduced_real_replay_notices = None

    def _recompute(**_kwargs):
        calls.append("recompute")
        return _core_memo_record(
            host,
            disclosures=recomputed_disclosures,
            tag="recomputed",
        )

    host._freeze_gate_curve_record = _recompute
    return host


def test_core_liquidus_memo_without_disclosure_hits_and_replays_known(
    monkeypatch,
) -> None:
    """An unrecorded gate memo hits without claiming measured zero.

    Both core memo layers preserve the curve when disclosure provenance was
    never recorded, and mark that gap in the run's redox diagnostic. Measured
    lists, including an empty list, still replay through the disclosure owner.
    """

    import simulator.engine_binding_admission as admission
    import simulator.reduced_real_determinism as determinism
    from simulator.core import PyrolysisSimulator
    from simulator.session import SimSession
    from simulator.vapour_rail.run_disclosure import bind_run_registry

    monkeypatch.setattr(
        determinism, "gate_curve_memo_is_cacheable", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission, "gate_curve_memo_origin_matches", lambda *_a, **_k: True
    )
    stored = [dict(item) for item in _fe_disclosure_rows()]

    def _call(host):
        session = SimSession()
        with bind_run_registry(session._law_disclosure):
            record = PyrolysisSimulator._melt_redox_liquidus_gate_record(host)
        return session, record

    calls: list[str] = []
    writer = _core_gate_host(calls, [])
    written, written_record = _call(writer)
    key = _production_freeze_gate_memo_key(writer)
    assert calls == ["recompute"]
    assert written_record["law_disclosures"] == []
    assert writer._freeze_gate_liquid_fraction_curve_memo[key][
        "law_disclosures"
    ] == []

    reader = _core_gate_host(calls, stored)
    reader._freeze_gate_liquid_fraction_curve_memo = dict(
        writer._freeze_gate_liquid_fraction_curve_memo
    )
    replayed, replayed_record = _call(reader)
    assert calls == ["recompute"]
    assert replayed_record["disposition"] == "memo-hit"
    assert replayed_record["law_disclosures"] == []
    assert replayed.law_disclosures == ()

    calls: list[str] = []
    host = _core_gate_host(calls, [])
    key = _production_freeze_gate_memo_key(host)
    missing_disclosure = _core_memo_record(host, disclosures=None)
    missing_disclosure["origin"]["producer_pid"] = os.getpid()
    host._freeze_gate_liquid_fraction_cache = missing_disclosure
    unrecorded, unrecorded_record = _call(host)
    assert calls == []
    assert unrecorded_record["curve"]["tag"] == "cached"
    assert "law_disclosures" not in unrecorded_record
    assert unrecorded.law_disclosures == ()
    assert host._last_melt_redox_liquidus_gate_diagnostic[
        "law_disclosure_provenance"
    ] == {
        "kind": "law_disclosures_unrecorded",
        "source": "gate_curve_memo",
        "status": "unrecorded",
    }
    assert "law_disclosures" not in host._freeze_gate_liquid_fraction_cache
    assert "law_disclosures" not in (
        host._freeze_gate_liquid_fraction_curve_memo[key]
    )

    calls = []
    host = _core_gate_host(calls, [])
    host._freeze_gate_liquid_fraction_cache = _core_memo_record(
        host,
        disclosures=stored,
    )
    hit, hit_record = _call(host)
    assert calls == []
    assert hit_record["curve"]["tag"] == "cached"
    assert "law_disclosure_provenance" not in (
        host._last_melt_redox_liquidus_gate_diagnostic
    )
    assert hit_record["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    _assert_fe_disclosure(
        hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )

    calls = []
    host = _core_gate_host(calls, [])
    host._freeze_gate_liquid_fraction_cache = _core_memo_record(
        host,
        disclosures=[],
    )
    zero, zero_record = _call(host)
    assert calls == []
    assert zero_record["curve"]["tag"] == "cached"
    assert zero.law_disclosures == ()
    assert "law_disclosure_provenance" not in (
        host._last_melt_redox_liquidus_gate_diagnostic
    )

    calls = []
    host = _core_gate_host(calls, stored)
    key = _production_freeze_gate_memo_key(host)
    host._freeze_gate_liquid_fraction_curve_memo[key] = _core_memo_record(
        host,
        disclosures=None,
    )
    memo_unrecorded, memo_unrecorded_record = _call(host)
    assert calls == []
    assert memo_unrecorded_record["curve"]["tag"] == "cached"
    assert "law_disclosures" not in memo_unrecorded_record
    assert memo_unrecorded.law_disclosures == ()
    assert host._last_melt_redox_liquidus_gate_diagnostic[
        "law_disclosure_provenance"
    ]["status"] == "unrecorded"
    assert "law_disclosures" not in (
        host._freeze_gate_liquid_fraction_curve_memo[key]
    )

    calls = []
    memo_host = _core_gate_host(calls, stored)
    memo_key = _production_freeze_gate_memo_key(memo_host)
    memo_host._freeze_gate_liquid_fraction_curve_memo[memo_key] = (
        _core_memo_record(memo_host, disclosures=stored)
    )
    memo_hit, memo_hit_record = _call(memo_host)
    assert calls == []
    assert memo_hit_record["curve"]["tag"] == "cached"
    _assert_fe_disclosure(
        memo_hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    with bind_run_registry(memo_hit._law_disclosure):
        PyrolysisSimulator._melt_redox_liquidus_gate_record(memo_host)
    _assert_fe_disclosure(
        memo_hit.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=2,
    )

    calls = []
    host = _core_gate_host(calls, stored)
    key = _production_freeze_gate_memo_key(host)
    host._freeze_gate_liquid_fraction_curve_memo[key] = _core_memo_record(
        host, disclosures=[]
    )
    memo_zero, memo_zero_record = _call(host)
    assert calls == []
    assert memo_zero_record["curve"]["tag"] == "cached"
    assert memo_zero.law_disclosures == ()


_STANDALONE_HIT_CLASSES = (
    "equilibrium_replay",
    "equilibrium_write_through",
    "gate_replay",
    "held_memo",
    "local_memo",
    "shared_memo",
    "store_exact",
)


class _DisclosureHitStore:
    """Stand-in store. Re-registration uses the production chokepoint."""

    def __init__(self, *, replay: bool, write_through: bool, disclosures) -> None:
        self.replay_enabled = replay
        self.write_through_enabled = write_through
        self.capture_enabled = False
        self.disclosures = disclosures
        self.calls: list[str] = []

    def replay_equilibrium(self, _sim):
        self.calls.append("replay_equilibrium")
        accept_stored_memo({"law_disclosures": self.disclosures})
        return {"status": "replayed"}

    def cached_equilibrium(self, _sim):
        self.calls.append("cached_equilibrium")
        accept_stored_memo({"law_disclosures": self.disclosures})
        return {"status": "cached"}

    def replay_gate_curve(self, _sim, **_kwargs):
        self.calls.append("replay_gate_curve")
        self._accepted_hit_disclosures = accept_stored_memo(
            {"law_disclosures": self.disclosures}
        )
        return {"status": "in_range", "tag": "replayed"}


def _patch_gate_memo_live(monkeypatch) -> None:
    import simulator.engine_binding_admission as admission
    import simulator.reduced_real_determinism as determinism

    monkeypatch.setattr(
        determinism, "gate_curve_memo_is_cacheable", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission, "gate_curve_memo_origin_matches", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission,
        "gate_curve_memo_evidence",
        lambda *_a, **_k: _known_magemin_gate_curve_evidence(),
    )
    monkeypatch.setattr(
        admission,
        "write_gate_curve_memo_record",
        lambda _self, curve, repair_notices=None, *, evidence=None, redox_state=None,
        provider_outcome=None, provider_diagnostic=None: {
            "curve": dict(curve),
            "origin": _known_magemin_gate_curve_origin(),
            "repair_notices": list(repair_notices or ()),
            "disposition": "live",
            "provider_outcome": provider_outcome,
        },
    )


def _fe_disclosure_rows() -> tuple[dict, ...]:
    with disclosure_scope(inherit=False) as cold:
        _fe_pressure("FeO_association_gas")
        return tuple(dict(item) for item in cold.snapshot())


def _standalone_hit(kind: str, disclosures, monkeypatch):
    """One production hit with no session registry already bound."""

    from types import SimpleNamespace

    from simulator.core import PyrolysisSimulator
    from simulator.evaporation import EvaporationMixin
    from simulator.reduced_real_determinism import PT0DeterminismStore

    assert active_snapshot() == ()
    if kind in {"gate_replay", "held_memo", "local_memo", "shared_memo"}:
        _patch_gate_memo_live(monkeypatch)
    if kind == "equilibrium_replay":
        store = _DisclosureHitStore(
            replay=True, write_through=False, disclosures=disclosures
        )
        owner = SimpleNamespace(_pt0_store=lambda: store)
        return owner, store.calls, PyrolysisSimulator._get_equilibrium(owner)
    if kind == "equilibrium_write_through":
        store = _DisclosureHitStore(
            replay=False, write_through=True, disclosures=disclosures
        )
        owner = SimpleNamespace(_pt0_store=lambda: store)
        return owner, store.calls, PyrolysisSimulator._get_equilibrium(owner)
    if kind == "gate_replay":
        store = _DisclosureHitStore(
            replay=True, write_through=False, disclosures=disclosures
        )
        calls: list[str] = []
        host = _memo_host(calls)
        host._pt0_store = lambda: store
        return host, store.calls, EvaporationMixin._freeze_gate_curve_record(host)
    if kind == "held_memo":
        calls = []
        host = _memo_host(calls)
        host._freeze_gate_held_curve_record = {
            "hour": 1,
            "provider": "declared",
            "record": _memo_record(host, disclosures=disclosures),
        }
        return host, calls, EvaporationMixin._freeze_gate_curve_record(host)
    if kind == "local_memo":
        calls = []
        host = _memo_host(calls)
        host._freeze_gate_liquid_fraction_cache = _memo_record(
            host,
            disclosures=disclosures
        )
        return host, calls, EvaporationMixin._freeze_gate_curve_record(host)
    if kind == "shared_memo":
        calls = []
        host = _memo_host(calls)
        host._freeze_gate_liquid_fraction_cache = None
        key = _production_freeze_gate_memo_key(host)
        host._freeze_gate_shared_curve_cache = {
            key: _memo_record(host, disclosures=disclosures),
        }
        return host, calls, EvaporationMixin._freeze_gate_curve_record(host)
    store = PT0DeterminismStore("capture")
    owner = SimpleNamespace()
    payload = store._accept_cached_hit(
        {"payload": {"tag": "stored"}, "law_disclosures": disclosures},
        owner=owner,
    )
    return owner, [], payload


@pytest.mark.parametrize("kind", _STANDALONE_HIT_CLASSES)
def test_standalone_hit_publishes_a_known_disclosure(kind: str, monkeypatch) -> None:
    """Every physics hit class publishes the stored Fe law on its own owner.

    No session registry is active before the call. A hit must not return the
    value and leave the owner's disclosure empty.
    """

    stored = _fe_disclosure_rows()
    owner, calls, payload = _standalone_hit(kind, stored, monkeypatch)
    assert payload is not None
    if kind in {"held_memo", "local_memo", "shared_memo"}:
        assert calls == []
        assert payload["curve"]["tag"] == "cached"
    elif kind == "gate_replay":
        assert calls == ["replay_gate_curve"]
        assert payload["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    elif kind == "equilibrium_replay":
        assert calls == ["replay_equilibrium"]
        assert payload["status"] == "replayed"
    elif kind == "equilibrium_write_through":
        assert calls == ["cached_equilibrium"]
        assert payload["status"] == "cached"
    else:
        assert payload["tag"] == "stored"
    assert active_snapshot() == ()
    _assert_fe_disclosure(
        owner.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    other, _, other_payload = _standalone_hit("store_exact", (), monkeypatch)
    assert other_payload is not None
    assert tuple(getattr(other, "law_disclosures", ()) or ()) == ()
    assert owner.law_disclosures[0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    assert active_snapshot() == ()


@pytest.mark.parametrize("kind", _STANDALONE_HIT_CLASSES)
def test_standalone_hit_leaves_an_incomplete_disclosure_unknown(
    kind: str, monkeypatch
) -> None:
    """A law id and a count are not a known disclosure on any hit class."""

    incomplete = [{"law_id": "Fe:nasa_cea_9", "evaluation_count": 1}]
    owner, calls, payload = _standalone_hit(kind, incomplete, monkeypatch)
    published = tuple(getattr(owner, "law_disclosures", ()) or ())
    assert published == ()
    assert active_snapshot() == ()
    if kind in {"held_memo", "local_memo", "shared_memo"}:
        assert calls == ["recompute"]
        assert payload["curve"]["tag"] == "recomputed"
    elif kind == "store_exact":
        assert payload is None


def test_receipt_and_evaluator_diagnostic_notices_both_survive() -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.vapour_rail.channels import (
        CHANNEL_O2,
        LEGACY_FO2_PLANE,
        REACTION_PLANE_TRANSPORT_HEADSPACE,
        ReactionThermoInputs,
        o2_potential_from_pO2_bar,
    )

    provider = BuiltinVaporPressureProvider(_live_vapor())
    evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train(
        "FeO_association_gas"
    )
    plane = (
        LEGACY_FO2_PLANE.get(evaluator.oxygen_fugacity_channel or "")
        or REACTION_PLANE_TRANSPORT_HEADSPACE
    )
    potential = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-9,
        temperature_K=1800.0,
        reaction_plane=plane,
        pO2_reference_bar=evaluator.pO2_reference_bar or 1.0,
    )
    receipt_notice = {
        "authority": "diagnostic/extrapolated",
        "reason": "oxygen receipt marker",
        "marker": "oxygen-receipt",
        "closes_with": "t-1723",
        "executed_species_id": "Fe",
        "law_provenance": "receipt marker, not the executed pseudo law",
        "provenance_status": "diagnostic_only",
        "comparators": {
            "gap_dex_law_vs_rail": 4.0,
            "gap_dex_law_vs_vaporock": 5.0,
        },
    }
    potential = replace(
        potential,
        observation_or_setpoint_receipt={
            "diagnostic_admission_notice": receipt_notice,
        },
    )
    evaluation = evaluator.evaluate(
        1800.0,
        source_activity=1.0,
        reaction_inputs=ReactionThermoInputs(
            reaction_id=None,
            state_fingerprint=None,
            channels={CHANNEL_O2: potential},
        ),
    )
    assert math.isfinite(evaluation.pressure_pa)
    assert evaluation.pressure_pa > 0.0
    published = evaluation.diagnostic_admission_notice
    assert isinstance(published, list)
    assert len(published) == 2
    by_marker = {item.get("marker"): item for item in published}
    assert "oxygen-receipt" in by_marker
    executed = next(item for item in published if item.get("marker") != "oxygen-receipt")
    assert executed.get("closes_with") == "t-1723"
    duplicate = replace(
        potential,
        observation_or_setpoint_receipt={
            "diagnostic_admission_notice": dict(executed),
        },
    )
    collapsed = evaluator.evaluate(
        1800.0,
        source_activity=1.0,
        reaction_inputs=ReactionThermoInputs(
            reaction_id=None,
            state_fingerprint=None,
            channels={CHANNEL_O2: duplicate},
        ),
    )
    notice = collapsed.diagnostic_admission_notice
    assert isinstance(notice, dict)
    assert notice.get("closes_with") == "t-1723"
    assert notice.get("marker") is None


# Session verbs that execute the simulator. A new public verb must be added
# here or to the read-only set. Executing verbs bind the session registry.
_SESSION_VERBS_THAT_EXECUTE = frozenset({"start", "advance", "decide", "adjust"})
_SESSION_VERBS_THAT_ONLY_READ = frozenset({
    "law_disclosures",
    "simulator",
    "pause",
    "resume",
    "is_complete",
    "snapshot",
    "pending_decision",
    "result_document",
    "per_hour_summaries",
    "operator_decisions",
})


def test_every_public_session_verb_binds_or_is_read_only() -> None:
    """Every session entry is classified. Executing verbs bind the registry."""

    import ast

    from simulator.session import SimSession

    source = inspect.getsource(SimSession)
    tree = ast.parse(source)
    class_node = tree.body[0]
    public: set[str] = set()
    binders: set[str] = set()
    for node in class_node.body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        public.add(node.name)
        for child in ast.walk(node):
            if not isinstance(child, ast.With):
                continue
            for item in child.items:
                expr = item.context_expr
                func = expr.func if isinstance(expr, ast.Call) else expr
                if isinstance(func, ast.Attribute) and func.attr == "_bound_law_disclosure":
                    binders.add(node.name)
    assert public == _SESSION_VERBS_THAT_EXECUTE | _SESSION_VERBS_THAT_ONLY_READ
    assert binders == _SESSION_VERBS_THAT_EXECUTE


def _evaluate_fe_on_private_registry() -> None:
    """The forecast pattern: a detached owner with its own registry."""

    from types import SimpleNamespace

    from simulator.vapour_rail.run_disclosure import RunDisclosure

    private = RunDisclosure()
    context = SimpleNamespace(
        _law_disclosure_registry=private,
        law_disclosures=(),
    )
    with bind_simulation_run(context):
        _fe_pressure("FeO_association_gas")


def _session_for_detached_verb():
    from types import SimpleNamespace

    from simulator.core import CampaignPhase
    from simulator.session import SimSession
    from simulator.state import DecisionPoint, DecisionType

    session = SimSession()
    calls: list[str] = []

    def forecast(field: str) -> None:
        calls.append(field)
        _evaluate_fe_on_private_registry()

    melt = SimpleNamespace(
        campaign=CampaignPhase.C0,
        pO2_mbar=0.0,
        p_total_mbar=1.0,
        atmosphere=None,
        validate_melt_pressures=lambda: None,
    )
    sim = SimpleNamespace(
        melt=melt,
        campaign_mgr=SimpleNamespace(
            overrides={},
            _refuse_unknown_override_fields=lambda *_a, **_k: None,
            runtime_po2_ceiling_mbar=lambda *_a, **_k: 10.0,
            _validate_runtime_pressure_overrides=lambda *_a, **_k: None,
        ),
        _handle_c0_forecast_adjustment=forecast,
        campaign_endpoint_refused=lambda: False,
        pending_decision=DecisionPoint(
            decision_type=DecisionType.TI_RETENTION,
            options=["keep"],
        ),
        apply_decision=lambda *_a, **_k: forecast("decide"),
    )
    session._sim = sim
    return session, calls


@pytest.mark.parametrize(
    "verb",
    ["adjust_pO2", "adjust_campaign_override", "decide"],
)
def test_detached_session_verb_registers_on_the_session(verb: str) -> None:
    """A law evaluated on a private registry still reaches the session.

    adjust and decide are the session verbs that run a forecast outside
    advance. Each arm executes Fe only inside ``bind_simulation_run`` on a
    detached owner. Deleting ``_bound_law_disclosure`` around that verb
    leaves the session snapshot empty.
    """

    session, calls = _session_for_detached_verb()
    if verb == "adjust_pO2":
        session.adjust("pO2_mbar", 0.1)
        assert calls == ["C0.pO2_mbar"]
    elif verb == "adjust_campaign_override":
        session.adjust(
            "campaign_override",
            0.2,
            campaign="C0",
            field="pO2_mbar",
        )
        assert calls == ["C0.pO2_mbar"]
    else:
        session.decide("keep")
        assert calls == ["decide"]
    assert len(session.law_disclosures) == 1
    _assert_fe_disclosure(
        session.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    assert session.simulator.law_disclosures == session.law_disclosures


def test_c0_forecast_context_shares_the_parent_registry() -> None:
    """The detached forecast writes the parent's registry, not a copy.

    Deleting the share in ``_build_c0_forecast_context`` leaves the parent
    snapshot empty after the context evaluates Fe.
    """

    from simulator.vapour_rail.run_disclosure import RunDisclosure
    from tests.chemistry.conftest import _build_sim, _load_yaml

    sim = _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
    )
    registry = RunDisclosure()
    sim._law_disclosure_registry = registry
    sim.law_disclosures = ()

    context, status = sim._build_c0_forecast_context()
    assert status == ""
    assert context is not None
    assert context is not sim
    assert context._law_disclosure_registry is registry
    with bind_simulation_run(context):
        _fe_pressure("FeO_association_gas")
    assert len(registry.snapshot()) == 1
    _assert_fe_disclosure(
        registry.snapshot()[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )


def test_predict_c0_exit_publishes_the_parent_registry() -> None:
    """Dropping the forecast context does not drop its disclosures.

    Deleting the publish at the end of ``_predict_c0_exit`` leaves
    ``sim.law_disclosures`` empty while the registry holds Fe.
    """

    from types import SimpleNamespace

    from simulator.core import PyrolysisSimulator
    from simulator.vapour_rail.run_disclosure import RunDisclosure

    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    registry = RunDisclosure()
    sim._law_disclosure_registry = registry
    sim.law_disclosures = ()
    context = SimpleNamespace(_law_disclosure_registry=registry)

    def evaluate(**_kwargs):
        with bind_simulation_run(context):
            _fe_pressure("FeO_association_gas")
        return {"prediction_status": "ok"}

    context._evaluate_c0_exit_forecast = evaluate
    sim._build_c0_forecast_context = lambda: (context, "")
    prediction = sim._predict_c0_exit()
    assert prediction["prediction_status"] == "ok"
    _assert_fe_disclosure(
        registry.snapshot()[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )
    _assert_fe_disclosure(
        sim.law_disclosures[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )


def test_every_metadata_override_installs_the_measured_disclosure() -> None:
    """Each override writer installs the measurement after the override."""

    import ast

    path = _ROOT / "simulator" / "runner" / "__init__.py"
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    override_markers = (
        "metadata_overrides.items()",
        "overrides.items()",
        ".update(metadata_overrides)",
    )
    offenders: list[str] = []
    writers: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name == "_install_measured_law_disclosures":
            continue
        start = node.lineno
        end = node.end_lineno or start
        body = lines[start - 1:end]
        hits = [
            start + offset
            for offset, line in enumerate(body)
            if any(marker in line for marker in override_markers)
        ]
        if not hits:
            continue
        writers.append(node.name)
        installs = [
            start + offset
            for offset, line in enumerate(body)
            if "_install_measured_law_disclosures" in line
        ]
        if not any(install > hits[0] for install in installs):
            offenders.append(node.name)
    assert set(writers) == {
        "_build_output_detail",
        "_runner_failure_result",
        "main",
    }
    assert len(writers) == 3
    assert offenders == []


@pytest.mark.parametrize("publisher", ["detail", "failure"])
def test_publishers_keep_measured_disclosures_over_overrides(
    publisher: str,
) -> None:
    """An override of law_disclosures cannot erase Fe.

    ``detail`` calls ``PyrolysisRun._build_output_detail``. ``failure`` calls
    ``_runner_failure_result``. Deleting the installer in either function
    leaves that arm's run_metadata disclosure empty.
    """

    from types import SimpleNamespace

    from simulator.runner import PyrolysisRun, RunnerError, _runner_failure_result
    from simulator.session import SimSession

    session = SimSession()
    session._sim = SimpleNamespace(
        record=SimpleNamespace(
            liquid_fraction_provider="analytical",
            snapshots=(),
        ),
        melt=SimpleNamespace(hour=1),
    )
    with session._bound_law_disclosure():
        _fe_pressure("FeO_association_gas")
    execution = SimpleNamespace(
        session=session,
        simulator=session.simulator,
        per_hour=(),
        snapshots=(),
        backend_status="unavailable",
        backend_authoritative=False,
        refusal_diagnostic={},
        campaigns_elapsed=1.0,
        shadow_trace=(),
        status="failed",
        reason="",
        error_message="",
        reduced_real_cache={},
        envelope_detail_unavailable="",
    )
    if publisher == "failure":
        payload = _runner_failure_result(
            error=RunnerError("disclosure probe"),
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            mass_kg=1.0,
            additives_kg={},
            track="pyrolysis",
            backend_name="internal-analytical",
            engines={},
            metadata_overrides={"law_disclosures": []},
            execution=execution,
        )
    else:
        run = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            run_metadata_overrides={
                "started_at_utc": "2026-01-01T00:00:00Z",
                "kernel_commit_sha": "disclosure-fixture",
                "law_disclosures": [],
            },
        )
        execution.session._config = SimpleNamespace(
            additives_kg={},
            setpoints={},
        )
        execution.simulator.record = SimpleNamespace(
            liquid_fraction_provider="analytical",
            snapshots=(),
        )
        execution.simulator.melt = SimpleNamespace(hour=1)
        payload = run._build_output_detail(execution)
    _assert_fe_disclosure(
        payload["run_metadata"]["law_disclosures"][0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=1,
    )


_FOREIGN_DISCLOSURE = {
    "law_id": "Fe:foreign-override",
    "authority": "diagnostic/extrapolated",
    "evaluation_count": 9,
}


@pytest.mark.parametrize("publisher", ["detail", "failure", "prior", "prior_missing"])
def test_empty_measurement_removes_foreign_disclosure(publisher: str) -> None:
    """A measured empty replaces another run's supplied disclosure.

    ``detail`` and ``failure`` are the execution publishers. ``prior`` is
    the document captured before the override, including an empty list.
    ``prior_missing`` is a document that had no key. Leaving the
    ``if measured`` pop out keeps ``Fe:foreign-override`` on every arm.
    """

    from types import SimpleNamespace

    from simulator.runner import PyrolysisRun, RunnerError, _runner_failure_result
    from simulator.runner import _install_measured_law_disclosures
    from simulator.session import SimSession

    if publisher in {"prior", "prior_missing"}:
        metadata = {"law_disclosures": [dict(_FOREIGN_DISCLOSURE)]}
        _install_measured_law_disclosures(
            metadata,
            prior=() if publisher == "prior" else None,
        )
        assert "law_disclosures" not in metadata
        kept = {"law_disclosures": [dict(_FOREIGN_DISCLOSURE)]}
        _install_measured_law_disclosures(
            kept,
            prior=({"law_id": "Fe:measured", "evaluation_count": 1},),
        )
        assert kept["law_disclosures"] == [
            {"law_id": "Fe:measured", "evaluation_count": 1}
        ]
        return

    session = SimSession()
    session._sim = SimpleNamespace(
        record=SimpleNamespace(
            liquid_fraction_provider="analytical",
            snapshots=(),
        ),
        melt=SimpleNamespace(hour=1),
    )
    execution = SimpleNamespace(
        session=session,
        simulator=session.simulator,
        per_hour=(),
        snapshots=(),
        backend_status="unavailable",
        backend_authoritative=False,
        refusal_diagnostic={},
        campaigns_elapsed=1.0,
        shadow_trace=(),
        status="failed",
        reason="",
        error_message="",
        reduced_real_cache={},
        envelope_detail_unavailable="",
    )
    override = [dict(_FOREIGN_DISCLOSURE)]
    if publisher == "failure":
        payload = _runner_failure_result(
            error=RunnerError("empty disclosure probe"),
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            mass_kg=1.0,
            additives_kg={},
            track="pyrolysis",
            backend_name="internal-analytical",
            engines={},
            metadata_overrides={"law_disclosures": override},
            execution=execution,
        )
    else:
        run = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            run_metadata_overrides={
                "started_at_utc": "2026-01-01T00:00:00Z",
                "kernel_commit_sha": "disclosure-fixture",
                "law_disclosures": override,
            },
        )
        execution.session._config = SimpleNamespace(
            additives_kg={},
            setpoints={},
        )
        execution.simulator.record = SimpleNamespace(
            liquid_fraction_provider="analytical",
            snapshots=(),
        )
        execution.simulator.melt = SimpleNamespace(hour=1)
        payload = run._build_output_detail(execution)
    assert "law_disclosures" not in payload["run_metadata"]
    assert "Fe:foreign-override" not in str(payload["run_metadata"])


def test_public_notice_copy_pickles_nested_mapping_proxy() -> None:
    """A singleton is plain data; a plural field appears when notices stack.

    The gate pickled a MappingProxyType inside certified_band and inside
    comparators. A singleton stays under the primary key; a plural list is
    published only after a distinct sibling arrives.
    """

    import copy
    import pickle
    from types import MappingProxyType

    from simulator.vapour_rail.instrumentation import (
        merge_public_notice,
        notice_attribute,
        public_carrier_notices,
    )

    notice = MappingProxyType({
        "reason": "pO2_outside_evaluator_band",
        "certified_band": MappingProxyType({
            "pO2_bar": (1e-12, 100.0),
        }),
        "comparators": MappingProxyType({
            "rail_pressure_Pa": 1.0,
            "gap_dex_law_vs_rail": 0.5,
            "vaporock_pressure_Pa": 0.4,
            "gap_dex_law_vs_vaporock": 0.6,
        }),
    })
    target: dict = {}
    merge_public_notice(target, "extrapolation_notice", notice)
    body = target["extrapolation_notice"]
    assert isinstance(body, dict)
    assert "extrapolation_notices" not in target
    assert body["certified_band"]["pO2_bar"] == (1e-12, 100.0)
    assert isinstance(body["certified_band"]["pO2_bar"], tuple)
    assert isinstance(body["comparators"], dict)
    assert not isinstance(body["comparators"], MappingProxyType)
    copy.deepcopy(body)
    pickle.dumps(body)
    merge_public_notice(target, "extrapolation_notice", dict(body))
    assert isinstance(target["extrapolation_notice"], dict)
    assert "extrapolation_notices" not in target
    merge_public_notice(
        target,
        "extrapolation_notice",
        {"reason": "distinct_sibling"},
    )
    assert isinstance(target["extrapolation_notice"], dict)
    assert target["extrapolation_notice"] == body
    assert len(target["extrapolation_notices"]) == 2
    copy.deepcopy(target["extrapolation_notices"])
    pickle.dumps(target["extrapolation_notices"])
    legacy = notice_attribute(target["extrapolation_notices"][:1])
    assert isinstance(legacy, dict)
    assert legacy["reason"] == "pO2_outside_evaluator_band"

    collected = public_carrier_notices(
        {"extra": {"extrapolation_notice": notice}}
    )
    collected_body = collected["extrapolation_notice"][0]
    assert collected_body["certified_band"]["pO2_bar"] == (1e-12, 100.0)
    copy.deepcopy(collected_body)
    pickle.dumps(collected_body)


@pytest.mark.parametrize("count", [1, 2])
def test_extrapolation_publication_uses_surface_plural_contracts(
    count: int,
) -> None:
    """Vapour surfaces pluralize stacks; coating keeps its green shape."""

    from types import SimpleNamespace

    from simulator.coating_lifespan import _distinct_public_notices
    from simulator.vapour_rail.instrumentation import (
        apply_public_carrier_notices,
        merge_public_notice,
    )

    key = "extrapolation_notice"
    notices = [
        {"reason": f"{key}-{index}", "authority": "diagnostic/extrapolated"}
        for index in range(count)
    ]
    published: dict = {}
    for notice in notices:
        merge_public_notice(published, key, notice)
    assert isinstance(published[key], dict)
    if count == 1:
        assert "extrapolation_notices" not in published
    else:
        assert isinstance(published["extrapolation_notices"], list)
        assert len(published["extrapolation_notices"]) == count

    carrier = SimpleNamespace(**{key: notices[0]})
    request_extra: dict = {}
    apply_public_carrier_notices(request_extra, carrier)
    for notice in notices[1:]:
        merge_public_notice(request_extra, key, notice)
    assert isinstance(request_extra[key], dict)
    if count == 1:
        assert "extrapolation_notices" not in request_extra
        request_items = [request_extra[key]]
    else:
        request_items = request_extra["extrapolation_notices"]
    assert [item["reason"] for item in request_items] == [
        item["reason"] for item in notices
    ]

    coating = _distinct_public_notices(
        ({"extra": {key: notice}} for notice in notices)
    )
    coating_items = coating["extrapolation_notices"]
    assert isinstance(coating[key], dict)
    assert len(coating_items) == count


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize(
    "notice_key",
    (
        "diagnostic_admission_notice",
        "floor_inversion_notice",
        "source_activity_floor_notice",
        "arbitrary_carrier_notice",
    ),
)
def test_carrier_notice_publication_keeps_one_and_two_notices(
    notice_key: str,
    count: int,
) -> None:
    from types import SimpleNamespace

    from simulator.coating_lifespan import _distinct_public_notices
    from simulator.vapour_rail.instrumentation import (
        apply_public_carrier_notices,
        notice_attribute,
        public_carrier_notices,
    )

    notices = [
        {"reason": f"{notice_key}-{index}", "marker": index}
        for index in range(count)
    ]
    plural_key = f"{notice_key}s"
    carrier = SimpleNamespace(**{plural_key: notices})
    collected = public_carrier_notices(carrier)
    assert collected[notice_key] == tuple(notices)

    request_extra: dict = {}
    apply_public_carrier_notices(request_extra, carrier)
    assert request_extra[notice_key] == notices
    assert notice_attribute(request_extra[notice_key]) == (
        notices[0] if count == 1 else notices
    )

    coating = _distinct_public_notices(
        ({"extra": {plural_key: notices}},)
    )
    assert coating[notice_key] == notices


def test_published_law_disclosures_follow_the_run_registry() -> None:
    """Ranking disclosure is the registry snapshot, not a second merger.

    Fe is counted by hand: one computation recorded 2 and the next recorded
    3, so the published row is 5. ``nope`` and 0 are not positive counts, so
    each becomes 1. An empty law id, a bare mapping, and a string are not
    rows. Order is law id.
    """

    from simulator.diagnostic_helpers.extract_reproduction import (
        _published_law_disclosures,
    )

    fe = {
        "law_id": "Fe:pseudo",
        "provenance": "backsolved from VapoRock, no coefficients fitted",
        "authority": "diagnostic/extrapolated",
        "certified_band_K": [1400.0, 1900.0],
        "anchor_gaps_dex": {
            "rail": 1.1127636390496998,
            "vaporock": 1.4535567803078235,
        },
        "closer": "t-1723",
        "certification_route": ["d-383", "d-381"],
        "evaluation_count": 2,
    }
    fe_again = dict(fe)
    fe_again["evaluation_count"] = 3
    fe_again["provenance"] = "ignored-on-merge"
    blank = {
        "provenance": "fit",
        "authority": "extrapolated",
        "certified_band_K": None,
        "anchor_gaps_dex": {},
        "closer": "",
        "certification_route": [],
    }

    def row(law_id: str, count: object) -> dict[str, object]:
        return {"law_id": law_id, "evaluation_count": count, **blank}

    published = _published_law_disclosures(
        [fe, {"law_id": ""}, "not-a-row"],
        {"law_id": "dict-group"},
        "string-group",
        [row("SiO:antoine", 1), fe_again, row("bad", "nope"), row("zero", 0)],
        None,
    )
    assert published == [
        {
            "law_id": "Fe:pseudo",
            "provenance": "backsolved from VapoRock, no coefficients fitted",
            "authority": "diagnostic/extrapolated",
            "certified_band_K": [1400.0, 1900.0],
            "anchor_gaps_dex": {
                "rail": 1.1127636390496998,
                "vaporock": 1.4535567803078235,
            },
            "closer": "t-1723",
            "certification_route": ["d-383", "d-381"],
            "evaluation_count": 5,
        },
        {**row("SiO:antoine", 1)},
        {**row("bad", 1)},
        {**row("zero", 1)},
    ]


def test_pt0_entries_are_private() -> None:
    """The public reader is a snapshot. It is not the live cache."""

    store = PT0DeterminismStore("capture")
    snapshot = store.entries
    assert snapshot == {}
    assert snapshot is not store._entries
    snapshot["mutated"] = {"payload": {}}
    assert "mutated" not in store._entries
    assert store.entries == {}
    assert isinstance(store._entries, dict)


def test_cached_reads_reregister_only_through_accept_stored_memo() -> None:
    """No production reader calls reregister_cached_disclosures itself."""

    import subprocess

    listed = subprocess.check_output(
        ["git", "ls-files", "simulator", "engines"],
        cwd=_ROOT,
        text=True,
    )
    offenders: list[str] = []
    definition = 0
    for line in listed.splitlines():
        if not line.endswith(".py"):
            continue
        text = (_ROOT / line).read_text(encoding="utf-8")
        count = text.count("reregister_cached_disclosures(")
        if line.endswith("simulator/vapour_rail/run_disclosure.py"):
            definition = count
            continue
        if count:
            offenders.append(f"{line}:{count}")
    assert offenders == []
    # The definition plus the one call inside publish_stored_disclosures.
    assert definition == 2


def test_cache_inventory_matches_the_production_scan() -> None:
    """A new lru_cache or memo dict fails until CACHE_SITES names it."""

    from simulator.vapour_rail.disclosure_cache_inventory import (
        CACHE_SITES,
        DISCLOSURE_CARRYING,
        scan_cache_sites,
    )

    scanned = scan_cache_sites(_ROOT)
    unregistered = sorted(set(scanned) - set(CACHE_SITES))
    stale = sorted(set(CACHE_SITES) - set(scanned))
    assert not unregistered and not stale, {
        "unregistered": unregistered,
        "stale": stale,
    }
    for site_id, row in CACHE_SITES.items():
        assert row["line"] == scanned[site_id]["line"], site_id
        assert row["path"] == scanned[site_id]["path"], site_id
        assert row["kind"] == scanned[site_id]["kind"], site_id
        assert row["how"]
        assert row["carries_disclosure"] is (site_id in DISCLOSURE_CARRYING)
        if row["carries_disclosure"]:
            assert site_id in _DISCLOSURE_EXERCISERS
    residue = (_ROOT / "simulator/battery/residue.py").read_text(encoding="utf-8")
    assert residue.count("_cached_pressure_hit(") == 3
    assert residue.count("_remember_cached_pressures(") == 3
    score = (_ROOT / "simulator/battery/score.py").read_text(encoding="utf-8")
    assert "row.experiment_id: row for row in rows" in score
    assert "refusal_detail=provenance" in score
    sossi = score.split("def _sossi_residue_prediction(", 1)[1].split("\ndef ", 1)[0]
    assert sossi.count("_cached_sossi_prediction(") == 2
    assert "cache[cache_key].get(" not in sossi
    sossi_read = score.split("def _cached_sossi_prediction(", 1)[1].split("\ndef ", 1)[0]
    assert "_accept_cached_sossi_row(" in sossi_read
    assert "accept_stored_memo(" in score.split("def _accept_cached_sossi_row(", 1)[1].split(
        "\ndef ", 1
    )[0]
    melt = (_ROOT / "simulator/diagnostic_helpers/extract_reproduction.py").read_text(
        encoding="utf-8"
    )
    assert melt.count("_MELT_PSAT_CACHE.get(") == 1
    assert melt.count("_MELT_PSAT_CACHE[") == 1
    melt_read = melt.split("def _read_melt_psat_cache(", 1)[1].split("\ndef ", 1)[0]
    assert "_MELT_PSAT_CACHE.get(" in melt_read
    assert "accept_stored_memo(" in melt_read
    melt_body = melt.split("def _engine_melt_psat_pa(", 1)[1].split("\ndef ", 1)[0]
    assert "_MELT_PSAT_CACHE" not in melt_body
    kems = (_ROOT / "simulator/diagnostic_helpers/kems.py").read_text(encoding="utf-8")
    assert kems.count("_surface_cache.get(") == 0
    assert kems.count("_surface_cache[") == 0
    kems_read = kems.split("def _read_kems_surface_cache(", 1)[1].split("\ndef ", 1)[0]
    assert "cache.get(" in kems_read
    assert "accept_stored_memo(" in kems_read
    kems_store = kems.split("def _store_kems_surface_cache(", 1)[1].split(
        "\ndef ", 1
    )[0]
    assert "cache[key]" in kems_store
    kems_eval = kems.split("def evaluate(", 1)[1].split("\ndef ", 1)[0]
    assert "_surface_cache[" not in kems_eval
    assert "_surface_cache.get(" not in kems_eval
    assert kems_eval.count("_read_kems_surface_cache(") == 1
    assert kems_eval.count("_store_kems_surface_cache(") == 1
    hashimoto = score.split("def _hashimoto_residue_prediction(", 1)[1].split(
        "\ndef ", 1
    )[0]
    assert "rows_by_key = cache[cache_key]" not in hashimoto
    assert hashimoto.count("_cached_hashimoto_cohort(") == 2
    assert "cohort_disclosure" not in hashimoto
    assert "_with_law_disclosures" not in hashimoto
    assert "primary_key, production_key" in hashimoto
    hashimoto_read = score.split("def _cached_hashimoto_cohort(", 1)[1].split(
        "\ndef ", 1
    )[0]
    assert "selected_keys" in hashimoto_read
    assert hashimoto_read.count("accept_stored_memo(") == 1
    assert hashimoto_read.count("stored_disclosures_known(") == 1
    assert hashimoto_read.index("for row in cohort.values()") < hashimoto_read.index(
        "for key in selected_keys"
    )
    assert hashimoto_read.index("stored_disclosures_known(") < hashimoto_read.index(
        "accept_stored_memo("
    )
    arm = residue.split(
        "for alpha_arm, channels, alpha_records, row_key in arm_channels:", 1
    )[1].split("prediction_rows.sort", 1)[0]
    assert arm.count("with disclosure_scope(inherit=False):") == 1
    assert '"law_disclosures"' in arm
    assert "active_snapshot()" in arm
    knudsen = score.split("def _knudsen_residue_prediction(", 1)[1].split(
        "\ndef ", 1
    )[0]
    assert "result = cache[cache_key]" not in knudsen
    assert "_cached_knudsen_result(" in knudsen
    for reader in ("_cached_hashimoto_cohort", "_cached_knudsen_result"):
        body = score.split(f"def {reader}(", 1)[1].split("\ndef ", 1)[0]
        assert "accept_stored_memo(" in body
        assert ".pop(" in body
    from simulator.vapour_rail.disclosure_cache_inventory import (
        classify_controller_cache_line,
        scan_controller_cache_lines,
        unclassified_controller_cache_lines,
    )

    assert unclassified_controller_cache_lines(_ROOT) == []
    for path, lineno, text in scan_controller_cache_lines(_ROOT):
        classified = classify_controller_cache_line(path, lineno, text)
        assert classified is not None, f"{path}:{lineno}:{text.strip()}"
        kind, reason, site_id = classified
        assert reason
        if kind == "carrying":
            assert site_id in DISCLOSURE_CARRYING
            assert site_id in _DISCLOSURE_EXERCISERS
        else:
            assert kind == "inert"
            assert site_id is None


def test_shared_coating_cache_alias_is_limited_to_owning_helpers() -> None:
    from simulator.vapour_rail.disclosure_cache_inventory import (
        CACHE_SITES,
        classify_controller_cache_line,
    )

    site_id = "store:simulator/optimize/physics.py:shared_authority_cache"
    for function in (
        "_coating_authority_values",
        "_coating_dew_point_warnings",
        "_coating_violation_reasons",
    ):
        lines = [
            f"def {function}():",
            "    shared_cache: dict[",
            "        int, tuple[object, ...]",
            "    ] | None = None",
            "    return shared_cache",
        ]
        assert classify_controller_cache_line(
            "simulator/optimize/physics.py", 2, lines[1], lines=lines
        ) == ("inert", CACHE_SITES[site_id]["how"], None)

    unrelated = [
        "def unrelated_helper():",
        "    shared_cache: dict[",
        "        int, tuple[object, ...]",
        "    ] | None = None",
        "    return shared_cache",
    ]
    assert classify_controller_cache_line(
        "simulator/optimize/physics.py", 2, unrelated[1], lines=unrelated
    ) is None


def _assert_replayed_fe(snapshot) -> None:
    match = [item for item in snapshot if item["law_id"] == _FE_ASSOCIATION_LAW_ID]
    assert match
    _assert_fe_disclosure(
        match[0],
        law_id=_FE_ASSOCIATION_LAW_ID,
        count=match[0]["evaluation_count"],
    )
    assert match[0]["evaluation_count"] >= 1


def _exercise_pt0_memory(_tmp_path, _monkeypatch) -> None:
    store = PT0DeterminismStore("capture")
    fe_a_key, _fe_b, _clean, _cold = _capture_two_fe_and_one_clean(store)
    with disclosure_scope(inherit=False) as run_b:
        store._lookup("freeze_gate_curve", fe_a_key)
        _assert_replayed_fe(run_b.snapshot())


def _exercise_pt1(tmp_path, _monkeypatch) -> None:
    db_path = tmp_path / "inventory-pt1.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    fe_a_key, _fe_b, _clean, _cold = _capture_two_fe_and_one_clean(capture)
    replay = PT0DeterminismStore("replay", db_path=db_path)
    with disclosure_scope(inherit=False) as run_b:
        replay._lookup("freeze_gate_curve", fe_a_key)
        _assert_replayed_fe(run_b.snapshot())


def _exercise_result_store(tmp_path, _monkeypatch) -> None:
    spec = _base_spec(campaign="inventory-fe")
    path = tmp_path / "inventory-optimizer.sqlite"
    store = ResultStore(
        path,
        current_code_version=spec.code_version,
        current_data_digests=spec.data_digests,
    )
    with disclosure_scope(inherit=False):
        with computation_disclosure() as first:
            _fe_pressure("FeO_association_gas")
            one = first.snapshot()
    store.store(
        spec,
        replace(_scored(spec), law_disclosures=one),
        created_at="2026-11-11T00:00:00Z",
    )
    with disclosure_scope(inherit=False) as run_b:
        loaded = store.lookup(spec)
        assert loaded is not None
        _assert_replayed_fe(run_b.snapshot())


def _exercise_journal(_tmp_path, _monkeypatch) -> None:
    spec = _base_spec(campaign="inventory-journal")
    with disclosure_scope(inherit=False):
        with computation_disclosure() as first:
            _fe_pressure("FeO_association_gas")
            one = first.snapshot()
    payload = _scored_result_journal_payload(
        replace(_scored(spec), law_disclosures=one)
    )
    with disclosure_scope(inherit=False) as run_b:
        _scored_result_from_journal_payload(payload)
        _assert_replayed_fe(run_b.snapshot())


def _exercise_held(_tmp_path, monkeypatch) -> None:
    stored = _fe_disclosure_rows()
    owner, _calls, payload = _standalone_hit("held_memo", stored, monkeypatch)
    assert payload["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    _assert_replayed_fe(owner.law_disclosures)


def _exercise_local(_tmp_path, monkeypatch) -> None:
    stored = _fe_disclosure_rows()
    owner, _calls, payload = _standalone_hit("local_memo", stored, monkeypatch)
    assert payload["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    _assert_replayed_fe(owner.law_disclosures)


def _exercise_shared(_tmp_path, monkeypatch) -> None:
    stored = _fe_disclosure_rows()
    owner, _calls, payload = _standalone_hit("shared_memo", stored, monkeypatch)
    assert payload["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    _assert_replayed_fe(owner.law_disclosures)


def _exercise_gate_replay(_tmp_path, monkeypatch) -> None:
    stored = _fe_disclosure_rows()
    owner, _calls, payload = _standalone_hit("gate_replay", stored, monkeypatch)
    assert payload["law_disclosures"][0]["law_id"] == _FE_ASSOCIATION_LAW_ID
    _assert_replayed_fe(owner.law_disclosures)


def _exercise_core_slot(monkeypatch, *, memo: bool) -> None:
    import simulator.engine_binding_admission as admission
    import simulator.reduced_real_determinism as determinism
    from simulator.core import PyrolysisSimulator
    from simulator.session import SimSession
    from simulator.vapour_rail.run_disclosure import bind_run_registry

    monkeypatch.setattr(
        determinism, "gate_curve_memo_is_cacheable", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        admission, "gate_curve_memo_origin_matches", lambda *_a, **_k: True
    )
    stored = [dict(item) for item in _fe_disclosure_rows()]
    host = _core_gate_host([], [])
    key = _production_freeze_gate_memo_key(host)
    record = _core_memo_record(host, disclosures=stored)
    if memo:
        host._freeze_gate_liquid_fraction_curve_memo[key] = record
    else:
        host._freeze_gate_liquid_fraction_cache = record
    session = SimSession()
    with bind_run_registry(session._law_disclosure):
        PyrolysisSimulator._melt_redox_liquidus_gate_record(host)
    _assert_replayed_fe(session.law_disclosures)


def _exercise_core_cache(_tmp_path, monkeypatch) -> None:
    _exercise_core_slot(monkeypatch, memo=False)


def _exercise_core_memo(_tmp_path, monkeypatch) -> None:
    _exercise_core_slot(monkeypatch, memo=True)


def _openimcc_activity_state() -> object:
    from types import SimpleNamespace

    from simulator.melt_backend.openimcc_bridge import OpenImccBridgeResult

    labels = SimpleNamespace(
        identity={},
        coverage={},
        trust="test fixture",
        envelope_status="in_envelope",
        flags=(),
        notices=(),
        acid_sink_ratio=None,
    )
    return OpenImccBridgeResult(
        parent_oxide_activities={"FeO": 1.0},
        parent_oxides=("FeO",),
        flags=(),
        notices=(),
        acid_sink_ratio=None,
        extrapolated=False,
        pack_model_id="b119-disclosure",
        pack_version="b119-disclosure",
        pack_digest="b119-disclosure",
        openimcc_version="b119-disclosure",
        envelope_status="in_envelope",
        labels=labels,
        coverage={},
    )


def _counting_openimcc_eval(monkeypatch, calls: dict[str, int]):
    """Replace the worker-pool eval so the production closure stays in-process."""

    import simulator.battery.residue as residue

    def fake_evaluate(_evaluate, *, timeout_s, **_kwargs):
        del timeout_s
        calls["n"] += 1
        _fe_pressure("FeO_association_gas")
        return _openimcc_activity_state()

    monkeypatch.setattr(residue, "_evaluate_openimcc_isolated", fake_evaluate)


def _stored_pressure_record(cache: dict) -> dict:
    record = next(iter(cache.values()))
    assert isinstance(record, dict)
    assert "law_disclosures" in record
    assert "pressures" in record
    return record


def _replay_pressure_closure(model, composition, cache, calls) -> None:
    """Cold run A stores the disclosure. Fresh run B replays it. A stripped row recomputes."""

    with disclosure_scope(inherit=False) as run_a:
        first = model(composition, -10.0)
        assert isinstance(first, dict) and first
        assert calls["n"] == 1
        _assert_replayed_fe(run_a.snapshot())
    stored = _stored_pressure_record(cache)
    with disclosure_scope(inherit=False) as run_b:
        second = model(composition, -10.0)
        assert second == first
        assert calls["n"] == 1
        _assert_replayed_fe(run_b.snapshot())
    stored.pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        third = model(composition, -10.0)
        assert third == first
        assert calls["n"] == 2
        _assert_replayed_fe(run_c.snapshot())


def _pressure_cache_dict(model) -> dict:
    """The production closure's private pressure store, not a test-owned dict."""

    for cell in model.__closure__ or ():
        value = cell.cell_contents
        if not isinstance(value, dict) or not value:
            continue
        sample = next(iter(value.values()))
        if isinstance(sample, dict) and "pressures" in sample:
            return value
    raise AssertionError("production pressure closure did not store a disclosure")


def _exercise_pressure_cache(_tmp_path, monkeypatch) -> None:
    """Warm ``pressure_cache`` through the Sossi OpenIMCC production closure."""

    from types import SimpleNamespace

    from simulator.battery.residue import _sossi_openimcc_pressure_model

    calls = {"n": 0}
    _counting_openimcc_eval(monkeypatch, calls)
    cache: dict = {}
    bridge = SimpleNamespace(
        _cleaned_melt_policy=lambda composition: (dict(composition), {"policy": "test"}),
        _evaluate_request_vector=lambda **kwargs: kwargs,
        _evaluate_uncached=lambda **_kwargs: None,
        evaluate_gas=lambda *_args, **_kwargs: {"Fe": 1.0},
        DEFAULT_GAS_PACK_SELECTION="published-core",
    )
    model = _sossi_openimcc_pressure_model(
        cache,
        temperature_K=1750.0,
        gas_channels=(("Fe", "FeO", 1.0, 0.5),),
        gas_pack=object(),
        pO2_exponents={"Fe": -0.5},
        mno_channel_active=False,
        melt_pack_identity={},
        melt_activity_input_policy={},
        melt_activity_extensions={},
        openimcc_bridge=bridge,
        nonconvergence_error=RuntimeError,
    )
    _replay_pressure_closure(model, {"FeO": 1.0}, cache, calls)


def _exercise_engine_cache(
    tmp_path: Path, monkeypatch, *, persistent: bool
) -> None:
    """Replay engine-owned disclosures for both internal cache request shapes."""

    from simulator import engine_cache
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.vapour_rail import run_disclosure as disclosure_runtime

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    requests = (
        (
            "residue-pressure",
            {"call": "residue_pressure", "temperature_C": 526.85},
        ),
        (
            "cell-equilibrate",
            {
                "kwargs": {
                    "temperature_K": 800.0,
                    "po2_request": {"mode": "engine_default", "po2_bar": None},
                },
                "engine_settings": {"mode": "internal-analytical"},
            },
        ),
    )

    def solve_scoped(calls: dict[str, int]):
        def solve():
            calls["n"] += 1
            with computation_disclosure():
                pressure = _fe_pressure("FeO_association_gas")
            return {"pressure_Pa": pressure}

        return solve

    for label, request in requests:
        calls = {"n": 0}
        path = tmp_path / f"engine-cache-disclosure-{label}.sqlite"
        with _engine_cache_path_scope(path):
            with disclosure_scope(inherit=False) as cold:
                cold_value = engine_cache.cached_engine_call(
                    "internal-analytical",
                    request,
                    solve_scoped(calls),
                    disclosure_runtime=disclosure_runtime,
                )
                cold_disclosures = cold.snapshot()
            assert cold_disclosures
            assert calls["n"] == 1

            if persistent:
                engine_cache._MEMORY_CACHE.clear()
            with disclosure_scope(inherit=False) as warm:
                warm_value = engine_cache.cached_engine_call(
                    "internal-analytical",
                    request,
                    lambda: pytest.fail(f"warm {label} cache call recomputed"),
                    disclosure_runtime=disclosure_runtime,
                )
                assert warm.snapshot() == cold_disclosures
            assert warm_value == cold_value
            assert calls["n"] == 1

        # An unscoped cold write has unknown disclosures. A later scoped lookup
        # must recompute rather than treating that unknown as a measured empty.
        unknown_path = tmp_path / f"engine-cache-unknown-{label}.sqlite"
        unknown_calls = {"n": 0}

        def solve_unscoped():
            unknown_calls["n"] += 1
            return {"pressure_Pa": 123.0}

        with _engine_cache_path_scope(unknown_path):
            unscoped_value = engine_cache.cached_engine_call(
                "internal-analytical",
                request,
                solve_unscoped,
                disclosure_runtime=disclosure_runtime,
            )
            assert unscoped_value == {"pressure_Pa": 123.0}
            assert unknown_calls["n"] == 1

            if persistent:
                engine_cache._MEMORY_CACHE.clear()
            with disclosure_scope(inherit=False) as recomputed:
                scoped_value = engine_cache.cached_engine_call(
                    "internal-analytical",
                    request,
                    solve_scoped(unknown_calls),
                    disclosure_runtime=disclosure_runtime,
                )
                scoped_disclosures = recomputed.snapshot()
            assert unknown_calls["n"] == 2
            assert scoped_disclosures
            assert scoped_value["pressure_Pa"] > 0.0
            assert scoped_value != unscoped_value

            if persistent:
                engine_cache._MEMORY_CACHE.clear()
            with disclosure_scope(inherit=False) as replayed:
                replayed_value = engine_cache.cached_engine_call(
                    "internal-analytical",
                    request,
                    lambda: pytest.fail(f"measured {label} cache row recomputed"),
                    disclosure_runtime=disclosure_runtime,
                )
                assert replayed.snapshot() == scoped_disclosures
            assert replayed_value == scoped_value
            assert unknown_calls["n"] == 2


def _exercise_engine_cache_memory(tmp_path, monkeypatch) -> None:
    _exercise_engine_cache(tmp_path, monkeypatch, persistent=False)


def _exercise_engine_cache_sqlite(tmp_path, monkeypatch) -> None:
    _exercise_engine_cache(tmp_path, monkeypatch, persistent=True)


def test_every_engine_cache_engine_has_a_law_disclosure_classification() -> None:
    from simulator.engine_cache import (
        ENGINE_CACHE_DISCLOSURE_ENGINES,
        ENGINE_CACHE_NO_DISCLOSURE_ENGINES,
        ENGINE_CHEMISTRY_VERSION,
    )

    carrying = set(ENGINE_CACHE_DISCLOSURE_ENGINES)
    non_carrying = set(ENGINE_CACHE_NO_DISCLOSURE_ENGINES)
    assert carrying.isdisjoint(non_carrying)
    assert carrying | non_carrying == set(ENGINE_CHEMISTRY_VERSION)
    assert all(ENGINE_CACHE_NO_DISCLOSURE_ENGINES.values())


@pytest.mark.parametrize(
    "engine",
    sorted(engine_cache.ENGINE_CACHE_DISCLOSURE_ENGINES),
)
@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "sqlite"))
def test_engine_equilibrate_disclosures_replay_for_every_carrying_engine(
    engine: str,
    persistent: bool,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Stub equilibrates execute the production law and the cache replays it."""

    from types import SimpleNamespace

    from simulator import engine_cache
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.melt_backend.base import EquilibriumResult

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    settings = battery.normalize_engine_settings(engine, {})
    backend = SimpleNamespace(
        _core=SimpleNamespace(_high_t_melt_activity="openimcc")
    )
    handle = SimpleNamespace(
        name=engine,
        backend=backend,
        engine_settings=settings,
    )
    kwargs = {
        "temperature_C": 1526.85,
        "composition_mol": {"FeO": 1.0},
        "composition_kg": None,
        "pressure_bar": 1.0e-6,
        "fO2_log": -9.0,
    }
    calls = {"n": 0}

    def equilibrate() -> EquilibriumResult:
        calls["n"] += 1
        pressure = _fe_pressure("FeO_association_gas")
        return EquilibriumResult(
            status="ok",
            liquid_fraction=0.5,
            activity_coefficients={"FeO": pressure},
            vapor_pressures_Pa={"FeO(g)": pressure},
        )

    backend.equilibrate = equilibrate

    def cached(solve=None):
        return battery._call_cached_backend_equilibrate(
            handle, kwargs, backend.equilibrate if solve is None else solve
        )

    path = tmp_path / f"{engine}-measured.sqlite"
    with _engine_cache_path_scope(path):
        with disclosure_scope(inherit=False) as cold:
            cold_value = cached()
            cold_disclosures = cold.snapshot()
        assert cold_disclosures
        assert calls["n"] == 1

        if persistent:
            engine_cache._MEMORY_CACHE.clear()
        with disclosure_scope(inherit=False) as warm:
            warm_value = cached(
                lambda: pytest.fail(f"warm {engine} cache call recomputed")
            )
            assert warm.snapshot() == cold_disclosures
        assert warm_value.liquid_fraction == cold_value.liquid_fraction
        assert warm_value.vapor_pressures_Pa == cold_value.vapor_pressures_Pa
        assert calls["n"] == 1

    engine_cache._MEMORY_CACHE.clear()
    calls["n"] = 0
    unknown_path = tmp_path / f"{engine}-unknown.sqlite"
    with _engine_cache_path_scope(unknown_path):
        unscoped_value = cached()
        assert calls["n"] == 1

        if persistent:
            engine_cache._MEMORY_CACHE.clear()
        with disclosure_scope(inherit=False) as recomputed:
            scoped_value = cached()
            scoped_disclosures = recomputed.snapshot()
        assert calls["n"] == 2
        assert scoped_disclosures
        assert scoped_value.vapor_pressures_Pa == unscoped_value.vapor_pressures_Pa

        if persistent:
            engine_cache._MEMORY_CACHE.clear()
        with disclosure_scope(inherit=False) as replayed:
            replayed_value = cached(
                lambda: pytest.fail(f"measured {engine} cache row recomputed")
            )
            assert replayed.snapshot() == scoped_disclosures
        assert replayed_value.vapor_pressures_Pa == scoped_value.vapor_pressures_Pa
        assert calls["n"] == 2


def _exercise_pressure_state_cache(_tmp_path, monkeypatch) -> None:
    """Warm ``pressure_state_cache`` through ``_make_residue_pressure_model``."""

    import sys
    from types import SimpleNamespace

    import simulator.battery.residue as residue

    calls = {"n": 0}
    _counting_openimcc_eval(monkeypatch, calls)
    monkeypatch.setitem(
        sys.modules,
        "openimcc",
        SimpleNamespace(evaluate_gas=lambda *_args, **_kwargs: {"Fe": 1.0}),
    )
    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=RuntimeError),
    )
    model = residue._make_residue_pressure_model(
        "openimcc",
        (("Fe", ("FeO", 1.0, 0.5)),),
        object(),
        temperature_K=1750.0,
        total_pressure_Pa=0.0,
        engine_metadata={},
        engine_flags=set(),
        missing_channels_reason="residue_pressure_channels_missing",
        caller="Knudsen residue prediction",
    )
    cache = _pressure_cache_dict  # bound after the cold call fills it
    composition = {"FeO": 1.0}
    with disclosure_scope(inherit=False) as run_a:
        first = model(composition, -10.0)
        assert isinstance(first, dict) and math.isfinite(first["Fe"])
        assert calls["n"] == 1
        _assert_replayed_fe(run_a.snapshot())
    store = cache(model)
    with disclosure_scope(inherit=False) as run_b:
        second = model(composition, -10.0)
        assert second == first
        assert calls["n"] == 1
        _assert_replayed_fe(run_b.snapshot())
    _stored_pressure_record(store).pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        third = model(composition, -10.0)
        assert third == first
        assert calls["n"] == 2
        _assert_replayed_fe(run_c.snapshot())


def _one_internal_analytical_sossi_row(monkeypatch):
    from types import SimpleNamespace

    import yaml

    import simulator.battery.residue as residue

    def no_evaporation(inventory, *_args, **_kwargs):
        return SimpleNamespace(
            residue_mol=dict(inventory),
            buffer_oxygen_exchange_mol=0.0,
        )

    monkeypatch.setattr(residue, "integrate_residue_inventory", no_evaporation)
    source = yaml.safe_load(
        (_ROOT / "data/literature/extracts/kems-012-sossi-2019.yaml").read_text(
            encoding="utf-8"
        )
    )
    experiment = source["experiments"][0]
    experiment_id = experiment["experiment_id"]
    starting_trace = {
        element: source["species"][element]["observations"][0]["values"][
            "starting_measured_ppm"
        ]
        for element in residue._SOSSI_TRACE_PARENTS
    }
    catalog = yaml.safe_load(
        (_ROOT / "data/vapor_pressures.yaml").read_text(encoding="utf-8")
    )
    return residue._predict_sossi_residue_cohort(
        [experiment],
        catalog,
        starting_trace_ppm_by_experiment={experiment_id: starting_trace},
        buffered_fO2_log_by_experiment={experiment_id: -10.0},
        engine="internal-analytical",
    )[0]


def _sossi_reference(experiment_id: str):
    from types import SimpleNamespace

    return SimpleNamespace(
        experiment_id=experiment_id,
        observation_id="b119-sossi-disclosure",
        source_id="kems-012-sossi-2019",
        locator={"table": "1"},
        read_from="b119-sossi-disclosure",
        identity=SimpleNamespace(
            species=SimpleNamespace(formula="Mn"),
            quantity=None,
        ),
    )


def _exercise_sossi_row(_tmp_path, monkeypatch) -> None:
    """Warm the scorer cache in run A and read it through the production scorer."""

    from simulator.battery.enums import Engine, ExecutionState
    from simulator.battery.score import (
        _SOSSI_SOURCE_ID,
        _residue_prediction_cache_key,
        _sossi_residue_prediction,
    )

    row = _one_internal_analytical_sossi_row(monkeypatch)
    assert "run_refusal" not in row.provenance
    raw = row.provenance["law_disclosures"]
    assert isinstance(raw, list) and raw
    cache_key = _residue_prediction_cache_key(
        _SOSSI_SOURCE_ID, Engine.INTERNAL_ANALYTICAL
    )
    cache = {cache_key: {row.experiment_id: row}}
    reference = _sossi_reference(row.experiment_id)
    with disclosure_scope(inherit=False) as run_b:
        prediction = _sossi_residue_prediction(
            None, reference, Engine.INTERNAL_ANALYTICAL, cache
        )
        assert prediction.execution.state is ExecutionState.PRODUCED
        assert float(prediction.value) > 0.0
        _assert_replayed_fe(run_b.snapshot())
        assert prediction.refusal_detail["law_disclosures"]
    # A cached row with no disclosure field is unknown. The scorer must not
    # publish it. Recompute refuses immediately: this context has no cohort.
    from types import SimpleNamespace

    stripped = replace(
        row,
        provenance={
            key: value
            for key, value in row.provenance.items()
            if key != "law_disclosures"
        },
    )
    unknown_cache = {cache_key: {row.experiment_id: stripped}}
    with disclosure_scope(inherit=False) as run_unknown:
        refused = _sossi_residue_prediction(
            SimpleNamespace(observations={}),
            reference,
            Engine.INTERNAL_ANALYTICAL,
            unknown_cache,
        )
        assert refused.execution.state is not ExecutionState.PRODUCED
        assert run_unknown.snapshot() == ()


def _diagnostic_fe_rows(snapshot) -> list[dict]:
    return [
        item
        for item in snapshot
        if str(item.get("law_id") or "").startswith("Fe:")
        and item.get("provenance")
        == "diagnostic_only: backsolved from VapoRock, no coefficients fitted"
    ]


def _exercise_melt_psat(_tmp_path, monkeypatch) -> None:
    """Warm the melt-pressure cache with flagged Fe, then read it in run B."""

    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    import simulator.diagnostic_helpers.extract_reproduction as extract_reproduction

    monkeypatch.setattr(extract_reproduction, "_MELT_PSAT_CACHE", {})
    vapor = _live_vapor()
    calls = {"n": 0}
    dispatch = BuiltinVaporPressureProvider.dispatch

    def counting(provider, request):
        calls["n"] += 1
        return dispatch(provider, request)

    monkeypatch.setattr(BuiltinVaporPressureProvider, "dispatch", counting)
    def _assert_runtime_fe(runtime: dict) -> None:
        published = _diagnostic_fe_rows(runtime["law_disclosures"])
        assert published
        assert {item["law_id"] for item in published} == {
            item["law_id"] for item in fe_rows
        }
        for item in published:
            _assert_fe_disclosure(
                item,
                law_id=item["law_id"],
                count=item["evaluation_count"],
            )

    with disclosure_scope(inherit=False) as run_a:
        pressure_a, reason_a, runtime_a = extract_reproduction._engine_melt_psat_pa(
            "Fe", 1750.0, 1.0e-9, vapor
        )
        assert reason_a is None
        assert isinstance(pressure_a, float) and math.isfinite(pressure_a)
        assert pressure_a > 0.0
        assert calls["n"] == 1
        stored = next(iter(extract_reproduction._MELT_PSAT_CACHE.values()))
        fe_rows = _diagnostic_fe_rows(stored["law_disclosures"])
        assert fe_rows
        for item in fe_rows:
            _assert_fe_disclosure(
                item,
                law_id=item["law_id"],
                count=item["evaluation_count"],
            )
        _assert_runtime_fe(runtime_a)
        run_a_fe = _diagnostic_fe_rows(run_a.snapshot())
        assert {item["law_id"] for item in run_a_fe} == {
            item["law_id"] for item in fe_rows
        }
    with disclosure_scope(inherit=False) as run_b:
        pressure_b, reason_b, runtime_b = extract_reproduction._engine_melt_psat_pa(
            "Fe", 1750.0, 1.0e-9, vapor
        )
        assert reason_b is None
        assert pressure_b == pressure_a
        assert calls["n"] == 1
        _assert_runtime_fe(runtime_b)
        replayed = _diagnostic_fe_rows(run_b.snapshot())
        assert {item["law_id"]: item["evaluation_count"] for item in replayed} == {
            item["law_id"]: item["evaluation_count"] for item in fe_rows
        }
        for item in replayed:
            _assert_fe_disclosure(
                item,
                law_id=item["law_id"],
                count=item["evaluation_count"],
            )
    stored = next(iter(extract_reproduction._MELT_PSAT_CACHE.values()))
    stored.pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        pressure_c, reason_c, runtime_c = extract_reproduction._engine_melt_psat_pa(
            "Fe", 1750.0, 1.0e-9, vapor
        )
        assert reason_c is None
        assert pressure_c == pressure_a
        assert calls["n"] == 2
        assert _diagnostic_fe_rows(runtime_c["law_disclosures"])
        assert _diagnostic_fe_rows(run_c.snapshot())


def test_standalone_melt_and_rank_publish_fe_without_a_run_scope(monkeypatch) -> None:
    """The reproduction path has no session. The returned runtime is the disclosure.

    An outer scope that is then ignored would hide this. The cold call, the
    warm cache hit, and the ranking metric each publish the Fe law on their
    own runtime. A later run replays the stored row.
    """

    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    import simulator.diagnostic_helpers.extract_reproduction as extract_reproduction

    monkeypatch.setattr(extract_reproduction, "_MELT_PSAT_CACHE", {})
    vapor = _live_vapor()
    calls = {"n": 0}
    dispatch = BuiltinVaporPressureProvider.dispatch

    def counting(provider, request):
        calls["n"] += 1
        return dispatch(provider, request)

    monkeypatch.setattr(BuiltinVaporPressureProvider, "dispatch", counting)
    pressure, reason, runtime = extract_reproduction._engine_melt_psat_pa(
        "Fe", 1750.0, 1.0e-9, vapor
    )
    assert reason is None
    assert isinstance(pressure, float) and pressure > 0.0
    assert calls["n"] == 1
    assert active_snapshot() == ()
    cold = _diagnostic_fe_rows(runtime["law_disclosures"])
    assert cold
    for item in cold:
        _assert_fe_disclosure(
            item,
            law_id=item["law_id"],
            count=item["evaluation_count"],
        )

    again, again_reason, again_runtime = extract_reproduction._engine_melt_psat_pa(
        "Fe", 1750.0, 1.0e-9, vapor
    )
    assert again_reason is None
    assert again == pressure
    assert calls["n"] == 1
    assert active_snapshot() == ()
    warm = _diagnostic_fe_rows(again_runtime["law_disclosures"])
    assert {item["law_id"]: item["evaluation_count"] for item in warm} == {
        item["law_id"]: item["evaluation_count"] for item in cold
    }

    ranked, rank_refusal, rank_runtime = extract_reproduction._engine_species_rank_metric(
        "Fe", 1750.0, 1.0e-9, vapor, None
    )
    assert rank_refusal is None
    assert isinstance(ranked, float) and ranked > 0.0
    assert calls["n"] == 1
    ranked_fe = _diagnostic_fe_rows(rank_runtime["law_disclosures"])
    assert {item["law_id"] for item in ranked_fe} == {item["law_id"] for item in cold}

    with disclosure_scope(inherit=False) as run:
        replayed, replay_reason, replay_runtime = extract_reproduction._engine_melt_psat_pa(
            "Fe", 1750.0, 1.0e-9, vapor
        )
        assert replay_reason is None
        assert replayed == pressure
        assert calls["n"] == 1
        assert _diagnostic_fe_rows(replay_runtime["law_disclosures"])
        snapshot = _diagnostic_fe_rows(run.snapshot())
        assert {item["law_id"]: item["evaluation_count"] for item in snapshot} == {
            item["law_id"]: item["evaluation_count"] for item in cold
        }


def test_ordering_publishes_one_disclosure_per_rank_evaluation(monkeypatch) -> None:
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    import simulator.diagnostic_helpers.extract_reproduction as extract_reproduction

    observation = extract_reproduction.AdoptedObservation(
        species_id="Fe",
        source_id="test-ordering",
        observation_id="one-count-per-rank",
        obs_type="qualitative_bound",
        review_status="accepted",
        phase="gas",
        regime="gas_standard_state_thermo",
        standard_state="CEA/JANAF P°=100000 Pa",
        T_range_K=(1800.0, 1800.0),
        units=None,
        uncertainty=None,
        locator={},
        values={
            "source_reported_sequence": ["Fe", "Mg"],
            "composition_wt_pct": {
                "SiO2": 50.0,
                "MgO": 30.0,
                "FeO": 20.0,
            },
        },
        equipment={},
        disagreement_dex=None,
        is_priority_winner=True,
        geometry_assumption="",
    )
    monkeypatch.setattr(extract_reproduction, "_MELT_PSAT_CACHE", {})
    monkeypatch.setattr(
        extract_reproduction,
        "rail_alpha_comparability",
        lambda _obs, *, T_K=None, point_T_is_measured=False: (True, None, {}),
    )
    vapor = _live_vapor()
    dispatch_calls = []
    original_dispatch = BuiltinVaporPressureProvider.dispatch

    def count_dispatch(provider, request):
        dispatch_calls.append(request)
        return original_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinVaporPressureProvider, "dispatch", count_dispatch,
    )
    rank_runtimes = []
    original_rank_metric = extract_reproduction._engine_species_rank_metric

    def capture_rank_runtime(*args, **kwargs):
        ranked = original_rank_metric(*args, **kwargs)
        rank_runtimes.append(ranked[2])
        return ranked

    monkeypatch.setattr(
        extract_reproduction,
        "_engine_species_rank_metric",
        capture_rank_runtime,
    )
    compared_runtimes = []
    compare_point = extract_reproduction._compare_point

    def capture_compare_point(**kwargs):
        compared_runtimes.append(dict(kwargs["runtime"]))
        return compare_point(**kwargs)

    monkeypatch.setattr(
        extract_reproduction, "_compare_point", capture_compare_point,
    )

    evaluation = extract_reproduction.ObservationEvaluation(observation)
    extract_reproduction._evaluate_ordering(
        observation,
        evaluation,
        vp_data=vapor,
        pO2=1.0e-8,
    )

    published = compared_runtimes[0]["law_disclosures"]
    assert len(dispatch_calls) == 1
    assert len(rank_runtimes) == 2
    first_rows = rank_runtimes[0]["law_disclosures"]
    second_rows = rank_runtimes[1]["law_disclosures"]
    assert first_rows == second_rows
    assert first_rows[0] is not second_rows[0]
    assert {
        row["law_id"]: row["evaluation_count"] for row in published
    } == {
        row["law_id"]: row["evaluation_count"] for row in first_rows
    }


# Table-3 runs whose (temperature, duration) pair is unique, so the
# integration stub can tell them apart. The cohort does not pass experiment
# id into ``_hashimoto_integrate_geometry``. 17c5-1 and 17c5-3 share a pair
# and would be the wrong pins.
_HASHIMOTO_SCORED_EXPERIMENT = "hashimoto-1983-run-17c3-2"
_HASHIMOTO_OTHER_EXPERIMENT = "hashimoto-1983-run-20b6"
_HASHIMOTO_PRIMARY_ARM = "alpha_common_unity_sensitivity"
_HASHIMOTO_PRODUCTION_ARM = "alpha_runtime_catalog"


def _hashimoto_table3_experiments() -> list[dict]:
    """The 24 physical runs the scorer sends to the cohort builder."""

    source = yaml.safe_load(
        (_ROOT / "data/literature/extracts/kems-015-hashimoto-1983.yaml").read_text(
            encoding="utf-8"
        )
    )
    store = yaml.safe_load(
        (
            _ROOT / "data/literature/extracts-v2/kems-015-hashimoto-1983.yaml"
        ).read_text(encoding="utf-8")
    )
    prefix = "::hashimoto_1983_table3_residue_composition_series::"
    experiment_ids = sorted(
        {
            str(observation["experiment_id"]).split("::experiment::")[-1]
            for observation in store["observations"]
            if prefix in str(observation.get("observation_id") or "")
            and (observation.get("value") or {}).get("kind") == "point"
        }
    )
    by_id = {
        str(experiment["experiment_id"]): experiment
        for experiment in source["experiments"]
    }
    experiments = [by_id[experiment_id] for experiment_id in experiment_ids]
    assert len(experiments) == 24
    return experiments


def _hashimoto_run_point(experiment: dict) -> tuple[float, float]:
    from simulator.battery.residue import _hashimoto_point_value

    return (
        _hashimoto_point_value(experiment["conditions"]["temperature_K"]),
        _hashimoto_point_value(experiment["thermal_schedule"]["total_duration_s"]),
    )


def _hashimoto_same_point(
    temperature_K: float,
    duration_s: float,
    point: tuple[float, float],
) -> bool:
    return math.isclose(
        temperature_K, point[0], rel_tol=0.0, abs_tol=1e-9
    ) and math.isclose(duration_s, point[1], rel_tol=0.0, abs_tol=1e-9)


def _hashimoto_integrated_arm(channels) -> str:
    """Which alpha arm this integration call belongs to.

    The common-unity source text also contains the words "runtime catalog",
    so that marker is not an arm id.
    """

    sources = [str(getattr(channel, "alpha_source", "")) for channel in channels]
    if any("declared alpha=1 sensitivity" in source for source in sources):
        return _HASHIMOTO_PRIMARY_ARM
    if any(source.startswith("runtime catalog") for source in sources):
        return _HASHIMOTO_PRODUCTION_ARM
    raise AssertionError(sources)


def _hashimoto_score_context():
    from decimal import Decimal

    from simulator.battery.enums import EvidenceClass, Phase, Quantity
    from simulator.battery.records import Species, State
    from simulator.battery.score import ScoreContext
    from tests.battery import factories as factories

    identity = replace(
        factories.psat_identity("FeO"),
        quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION,
        species=Species("FeO", Phase.L),
        subtype=State.of("oxide_wt_percent"),
    )
    source = "kems-015-hashimoto-1983"
    experiments = {
        str(experiment["experiment_id"]): experiment
        for experiment in _hashimoto_table3_experiments()
    }
    assert _HASHIMOTO_SCORED_EXPERIMENT in experiments
    assert _HASHIMOTO_OTHER_EXPERIMENT in experiments
    observations = {}
    for experiment_id in experiments:
        observation_id = f"{source}::{experiment_id}"
        observations[observation_id] = factories.observation(
            observation_id,
            experiment_id,
            identity,
            Decimal("10"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=source,
        )
    reference = observations[f"{source}::{_HASHIMOTO_SCORED_EXPERIMENT}"]
    return ScoreContext({}, experiments, observations), reference


def _hashimoto_arm_row(experiment_id, arm, oxides, disclosures):
    from types import SimpleNamespace

    band = {name: (value - 1.0, value + 1.0) for name, value in oxides.items()}
    return SimpleNamespace(
        experiment_id=experiment_id,
        alpha_arm=arm,
        primary_geometry_policy_id="sphere_shrinking",
        primary_oxide_wt_pct=dict(oxides),
        geometry_oxide_wt_pct={"sphere_shrinking": dict(oxides)},
        sensitivity_band_wt_pct=band,
        provenance={
            "geometry_refusal_by_geometry": {},
            "law_disclosures": [dict(item) for item in disclosures],
        },
    )


def _hashimoto_law_counts(rows) -> dict[str, int]:
    return {item["law_id"]: item["evaluation_count"] for item in rows}


def _assert_selected_hashimoto_disclosure(run, prediction) -> None:
    """Scored primary is the association law. Production is the Antoine law.

    The other experiment's count-3 association row must stay off this run.
    """

    counts = _hashimoto_law_counts(run.snapshot())
    assert counts == {
        _FE_ASSOCIATION_LAW_ID: 1,
        _FE_ANTOINE_LAW_ID: 1,
    }
    association = next(
        item
        for item in run.snapshot()
        if item["law_id"] == _FE_ASSOCIATION_LAW_ID
    )
    _assert_fe_disclosure(
        association, law_id=_FE_ASSOCIATION_LAW_ID, count=1
    )
    antoine = next(
        item for item in run.snapshot() if item["law_id"] == _FE_ANTOINE_LAW_ID
    )
    _assert_fe_disclosure(antoine, law_id=_FE_ANTOINE_LAW_ID, count=1)
    assert antoine["certified_band_K"] == [1400.0, 1900.0]
    detail = prediction.refusal_detail["law_disclosures"]
    assert _hashimoto_law_counts(detail) == {_FE_ASSOCIATION_LAW_ID: 1}
    nested = prediction.refusal_detail["production_alpha_arm"]["provenance"][
        "law_disclosures"
    ]
    assert _hashimoto_law_counts(nested) == {_FE_ANTOINE_LAW_ID: 1}


def _assert_hashimoto_rows_are_per_arm(stored) -> None:
    """Each production row holds only the laws that arm executed."""

    def counts(experiment_id: str, arm: str) -> dict[str, int]:
        row = stored[f"{experiment_id}::{arm}"]
        return _hashimoto_law_counts(row.provenance["law_disclosures"])

    assert counts(_HASHIMOTO_SCORED_EXPERIMENT, _HASHIMOTO_PRIMARY_ARM) == {
        _FE_ASSOCIATION_LAW_ID: 1
    }
    assert counts(_HASHIMOTO_SCORED_EXPERIMENT, _HASHIMOTO_PRODUCTION_ARM) == {
        _FE_ANTOINE_LAW_ID: 1
    }
    assert counts(_HASHIMOTO_OTHER_EXPERIMENT, _HASHIMOTO_PRIMARY_ARM) == {
        _FE_ASSOCIATION_LAW_ID: 3
    }
    assert counts(_HASHIMOTO_OTHER_EXPERIMENT, _HASHIMOTO_PRODUCTION_ARM) == {}
    for key, row in stored.items():
        if key.startswith(_HASHIMOTO_SCORED_EXPERIMENT + "::"):
            continue
        if key == f"{_HASHIMOTO_OTHER_EXPERIMENT}::{_HASHIMOTO_PRIMARY_ARM}":
            continue
        assert row.provenance["law_disclosures"] == []


def test_malformed_hashimoto_arm_registers_no_selected_disclosure() -> None:
    """Reject the cohort before registering any selected arm.

    Valid Fe metadata on the primary and a malformed production arm used to
    publish the primary, then the recompute published both. The run count
    was 3. The rejected hit must leave the run empty, so the recompute
    publishes 2.
    """

    from simulator.battery.enums import Engine
    from simulator.battery.score import _cached_hashimoto_cohort

    with disclosure_scope(inherit=False) as source:
        _fe_pressure("FeO_association_gas")
        fe_rows = source.snapshot()
    assert len(fe_rows) == 1
    _assert_fe_disclosure(fe_rows[0], law_id=_FE_ASSOCIATION_LAW_ID, count=1)
    oxides = {"FeO": 11.0, "MgO": 20.0}
    primary = _hashimoto_arm_row(
        "run", _HASHIMOTO_PRIMARY_ARM, oxides, fe_rows
    )
    production = _hashimoto_arm_row(
        "run", _HASHIMOTO_PRODUCTION_ARM, {"FeO": 12.0, "MgO": 20.0}, fe_rows
    )
    production.provenance["law_disclosures"] = [None]
    cache_key = ("kems-015-hashimoto-1983", Engine.INTERNAL_ANALYTICAL)
    primary_key = f"run::{_HASHIMOTO_PRIMARY_ARM}"
    production_key = f"run::{_HASHIMOTO_PRODUCTION_ARM}"
    rejected = {
        cache_key: {
            primary_key: primary,
            production_key: production,
        }
    }
    fresh_primary = _hashimoto_arm_row(
        "run", _HASHIMOTO_PRIMARY_ARM, oxides, fe_rows
    )
    fresh_production = _hashimoto_arm_row(
        "run", _HASHIMOTO_PRODUCTION_ARM, {"FeO": 12.0, "MgO": 20.0}, fe_rows
    )
    recomputed = {
        cache_key: {
            primary_key: fresh_primary,
            production_key: fresh_production,
        }
    }
    with disclosure_scope(inherit=False) as run:
        missed = _cached_hashimoto_cohort(
            rejected, cache_key, primary_key, production_key
        )
        assert missed is None
        assert rejected == {}
        assert run.snapshot() == ()
        hit = _cached_hashimoto_cohort(
            recomputed, cache_key, primary_key, production_key
        )
        assert hit is not None
        assert _hashimoto_law_counts(run.snapshot()) == {
            _FE_ASSOCIATION_LAW_ID: 2
        }
        _assert_fe_disclosure(
            run.snapshot()[0], law_id=_FE_ASSOCIATION_LAW_ID, count=2
        )


def _exercise_hashimoto_cohort(_tmp_path, monkeypatch) -> None:
    """Score one Hashimoto run through the real cohort builder.

    The integration boundary is stubbed. Each arm's disclosure scope is the
    production one. The scored run's primary arm executes the Fe association
    law once. Its production arm executes the Fe Antoine law once. Another
    run's primary arm executes the association law three times. Scoring the
    first run replays only that run's two laws. A cohort-wide snapshot, or
    one arm's disclosure copied onto the other, cannot pass.
    """

    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    import simulator.battery.residue as residue
    from simulator.battery.enums import Engine, ExecutionState
    from simulator.battery.score import _hashimoto_residue_prediction
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(
        openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core"
    )
    experiments = _hashimoto_table3_experiments()
    by_id = {str(experiment["experiment_id"]): experiment for experiment in experiments}
    scored_point = _hashimoto_run_point(by_id[_HASHIMOTO_SCORED_EXPERIMENT])
    other_point = _hashimoto_run_point(by_id[_HASHIMOTO_OTHER_EXPERIMENT])
    assert scored_point != other_point
    fe_antoine = BuiltinVaporPressureProvider(
        _live_vapor()
    )._vapour_rail_catalog.species["Fe"].evaluator
    assert fe_antoine is not None
    calls = {"cohort": 0, "integrate": 0}
    seen_arms: set[str] = set()
    real_cohort = residue._predict_hashimoto_residue_cohort

    def counting_cohort(*args, **kwargs):
        calls["cohort"] += 1
        return real_cohort(*args, **kwargs)

    def _arm_count(law_id: str) -> int:
        return sum(
            item["evaluation_count"]
            for item in active_snapshot()
            if item["law_id"] == law_id
        )

    def integrate(
        inventory,
        channels,
        _pressure_model,
        *,
        temperature_K,
        duration_s,
        steps,
        geometry_policy_id,
        initial_area_m2,
        **_ignored,
    ):
        del steps, geometry_policy_id, initial_area_m2
        calls["integrate"] += 1
        arm = _hashimoto_integrated_arm(channels)
        seen_arms.add(arm)
        # The arm scope starts empty on every cohort build. Later geometries
        # of the same arm see the law and do not count it again.
        if _hashimoto_same_point(temperature_K, duration_s, scored_point):
            if arm == _HASHIMOTO_PRIMARY_ARM:
                if _arm_count(_FE_ASSOCIATION_LAW_ID) < 1:
                    _fe_pressure("FeO_association_gas")
            elif _arm_count(_FE_ANTOINE_LAW_ID) < 1:
                evaluation = fe_antoine.evaluate(1750.0)
                assert math.isfinite(evaluation.pressure_pa)
        elif (
            _hashimoto_same_point(temperature_K, duration_s, other_point)
            and arm == _HASHIMOTO_PRIMARY_ARM
            and _arm_count(_FE_ASSOCIATION_LAW_ID) < 3
        ):
            for _ in range(3 - _arm_count(_FE_ASSOCIATION_LAW_ID)):
                _fe_pressure("FeO_association_gas")
        values = residue._hashimoto_project_oxide_wt_pct(inventory)
        return (
            values,
            (0.1,),
            (),
            None,
            {},
            {
                "steps_at_floor": 0,
                "first_step": None,
                "fraction_of_time_at_floor": 0.0,
                "time_at_floor_s": 0.0,
                "pO2_bar": None,
            },
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate)
    monkeypatch.setattr(
        residue, "_predict_hashimoto_residue_cohort", counting_cohort
    )
    context, reference = _hashimoto_score_context()
    engine = Engine.OPENIMCC
    cache: dict = {}
    with disclosure_scope(inherit=False) as run_a:
        prediction = _hashimoto_residue_prediction(
            context, reference, engine, cache
        )
        assert prediction.execution.state is ExecutionState.PRODUCED, (
            prediction.refusal_detail
        )
        assert calls["cohort"] == 1
        assert calls["integrate"] > 0
        assert seen_arms == {_HASHIMOTO_PRIMARY_ARM, _HASHIMOTO_PRODUCTION_ARM}
        stored = next(iter(cache.values()))
        _assert_hashimoto_rows_are_per_arm(stored)
        _assert_selected_hashimoto_disclosure(run_a, prediction)
    with disclosure_scope(inherit=False) as run_b:
        again = _hashimoto_residue_prediction(context, reference, engine, cache)
        assert again.execution.state is ExecutionState.PRODUCED, again.refusal_detail
        assert calls["cohort"] == 1
        _assert_selected_hashimoto_disclosure(run_b, again)
    stored = next(iter(cache.values()))
    stored[
        f"{_HASHIMOTO_SCORED_EXPERIMENT}::{_HASHIMOTO_PRODUCTION_ARM}"
    ].provenance["law_disclosures"] = [None]
    with disclosure_scope(inherit=False) as run_rejected:
        rejected = _hashimoto_residue_prediction(
            context, reference, engine, cache
        )
        assert rejected.execution.state is ExecutionState.PRODUCED, (
            rejected.refusal_detail
        )
        assert calls["cohort"] == 2
        _assert_selected_hashimoto_disclosure(run_rejected, rejected)
        _assert_hashimoto_rows_are_per_arm(next(iter(cache.values())))
    for row in next(iter(cache.values())).values():
        row.provenance.pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        recomputed = _hashimoto_residue_prediction(
            context, reference, engine, cache
        )
        assert recomputed.execution.state is ExecutionState.PRODUCED, (
            recomputed.refusal_detail
        )
        assert calls["cohort"] == 3
        _assert_selected_hashimoto_disclosure(run_c, recomputed)


def _knudsen_extent_inputs():
    from decimal import Decimal

    from simulator.battery.enums import (
        AdmissionStatus,
        AmountBasis,
        EvidenceClass,
        ExperimentKind,
        MethodToken,
        Phase,
        Quantity,
        UncertaintyKind,
    )
    from simulator.battery.identity import Identity
    from simulator.battery.records import (
        Admission,
        Composition,
        Evidence,
        Experiment,
        FlowRegime,
        Located,
        Locator,
        Observation,
        PressureEnvironment,
        Sample,
        Species,
        State,
        ThermalSchedule,
        Uncertainty,
        Value,
    )
    from simulator.battery.score import ScoreContext

    composition = Composition(
        "synthetic",
        (("FeO", Decimal("0.5")), ("MgO", Decimal("0.5"))),
        AmountBasis.MOLE_FRACTION,
    )
    locator = Locator(table="2", published_page=510)
    reference = Observation(
        "residue",
        "experiment",
        Identity(
            Quantity.RESIDUE_COMPONENT_COMPOSITION,
            Species("FeO", Phase.L),
            subtype=State.of("oxide_wt_percent"),
            temperature_K=State.of(Decimal(2100)),
            composition=State.of(composition),
        ),
        Value.point_of(99),
        Uncertainty(UncertaintyKind.NONE),
        Evidence(State.of(EvidenceClass.MEASURED_DIRECT)),
        Admission(AdmissionStatus.ADMITTED, "synthetic anchor"),
        (),
        source_id="synthetic",
        locator=locator,
    )
    rows = tuple(
        replace(
            reference,
            observation_id=f"mass-{temperature}",
            identity=replace(
                reference.identity,
                quantity=Quantity.MASS_LOSS_FRACTION,
                temperature_K=State.of(Decimal(temperature)),
            ),
            value=Value.point_of(loss),
        )
        for temperature, loss in ((2000, "0.1"), (2100, "0.2"))
    )
    experiment = Experiment(
        "experiment",
        ExperimentKind.LITERATURE,
        State.of(MethodToken.KNUDSEN_EFFUSION),
        Sample(initial_composition=Located(State.of(composition), locator)),
        {
            "temperature_K": Located(
                State.unknown("point temperatures are printed per row"), locator
            )
        },
        PressureEnvironment(
            Located(State.unknown("not published")),
            Located(State.unknown("no sweep")),
            FlowRegime(State.unknown("not published")),
        ),
        thermal_schedule=ThermalSchedule(
            method=Located(State.of("70 K steps, 15 minutes each"), locator)
        ),
    )
    observations = {reference.observation_id: reference}
    observations.update({row.observation_id: row for row in rows})
    context = ScoreContext({}, {experiment.experiment_id: experiment}, observations)
    return context, reference


def _serialized_residue_route_publications(monkeypatch):
    """Exercise both quantities through each residue prediction serializer."""

    from dataclasses import replace
    from decimal import Decimal
    from types import SimpleNamespace

    from simulator.battery.enums import (
        Engine,
        EvidenceClass,
        ExecutionState,
        Phase,
        Quantity,
    )
    from simulator.battery.identity import Identity
    from simulator.battery.records import Located, Locator, Species
    from simulator.state_types import State
    from simulator.battery.score import (
        _HASHIMOTO_SOURCE_ID,
        _SOSSI_SOURCE_ID,
        _hashimoto_residue_prediction,
        _knudsen_residue_prediction,
        _residue_prediction_cache_key,
        _sossi_residue_prediction,
        candidate_observation,
        to_plain,
    )
    from tests.battery import factories as F
    import simulator.battery.residue as residue

    engine = Engine.INTERNAL_ANALYTICAL
    disclosure = _owner_law(_FE_ASSOCIATION_LAW_ID, count=1)
    definition = Located(
        State.of(
            {
                "definition": "mass_retention",
                "quote": "synthetic printed retention definition",
                "page": 1,
            }
        ),
        locator=Locator(page=1, section="test"),
    )
    quantity_kinds = (
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
        Quantity.ELEMENT_RETENTION_RATIO,
    )

    def reference(route, quantity, formula, source_id, experiment_id):
        identity = Identity(
            quantity=quantity,
            species=Species(formula, Phase.L),
            subtype=State.of(
                "concentration_retention"
                if quantity is Quantity.ELEMENT_RETENTION_RATIO
                else "oxide_wt_percent"
            ),
            temperature_K=State.of(Decimal("2100")),
        )
        row = F.observation(
            f"{route}-{quantity.value}",
            experiment_id,
            identity,
            Decimal("0.5"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=source_id,
        )
        if quantity is Quantity.ELEMENT_RETENTION_RATIO:
            row = replace(
                row,
                point_conditions={
                    "fm_definition": definition,
                    "sample_area_or_geometry": "synthetic exposed area",
                    "fO2_log": -10.0,
                },
            )
        return row

    rows = {}

    def publish(route, quantity, row, prediction):
        assert prediction.execution.state is ExecutionState.PRODUCED, (
            prediction.refusal_detail
        )
        assert prediction.law_disclosures
        candidate = candidate_observation(row, prediction)
        serialized = to_plain(candidate)
        assert serialized["provenance"]["law_disclosures"] == [
            dict(item) for item in prediction.law_disclosures
        ]
        rows[(route, quantity)] = serialized

    for quantity in quantity_kinds:
        hashimoto_formula = (
            "Fe"
            if quantity is Quantity.ELEMENT_RETENTION_RATIO
            else "FeO"
        )
        hashimoto_reference = reference(
            "hashimoto",
            quantity,
            hashimoto_formula,
            _HASHIMOTO_SOURCE_ID,
            "run",
        )
        primary = _hashimoto_arm_row(
            "run",
            _HASHIMOTO_PRIMARY_ARM,
            {"FeO": 10.0, "MgO": 20.0},
            (disclosure,),
        )
        primary.initial_inventory_mol = {"FeO": 1.0, "MgO": 1.0}
        primary.primary_inventory_mol = {"FeO": 0.5, "MgO": 1.0}
        primary.provenance.update(
            {
                "duration_s": 60.0,
                "temperature_K": 2100.0,
                "oxygen_boundary": -10.0,
                "starting_preform_mm": {
                    "length": 1.0,
                    "width": 1.0,
                    "thickness": 1.0,
                },
                "total_pressure_Pa": 101325.0,
            }
        )
        production = _hashimoto_arm_row(
            "run",
            _HASHIMOTO_PRODUCTION_ARM,
            {"FeO": 10.0, "MgO": 20.0},
            (),
        )
        cache_key = _residue_prediction_cache_key(
            _HASHIMOTO_SOURCE_ID, engine
        )
        hashimoto_cache = {
            cache_key: {
                f"run::{_HASHIMOTO_PRIMARY_ARM}": primary,
                f"run::{_HASHIMOTO_PRODUCTION_ARM}": production,
            }
        }
        with disclosure_scope(inherit=False):
            prediction = _hashimoto_residue_prediction(
                None, hashimoto_reference, engine, hashimoto_cache
            )
        publish("hashimoto", quantity, hashimoto_reference, prediction)

        knudsen_quantity_formula = (
            "Fe"
            if quantity is Quantity.ELEMENT_RETENTION_RATIO
            else "FeO"
        )
        knudsen_context, base_knudsen_reference = _knudsen_extent_inputs()
        knudsen_reference = reference(
            "knudsen",
            quantity,
            knudsen_quantity_formula,
            "synthetic-knudsen",
            base_knudsen_reference.experiment_id,
        )
        locator = base_knudsen_reference.locator
        experiment = knudsen_context.experiments[
            base_knudsen_reference.experiment_id
        ]
        experiment = replace(
            experiment,
            thermal_schedule=replace(
                experiment.thermal_schedule,
                total_duration_s=Located(State.of(Decimal("60")), locator),
            ),
            pressure_environment=replace(
                experiment.pressure_environment,
                total_pressure_Pa=Located(State.of(Decimal("1")), locator),
                sweep_gas=Located(State.of("argon"), locator),
            ),
        )
        knudsen_context = replace(
            knudsen_context,
            experiments={base_knudsen_reference.experiment_id: experiment},
        )
        monkeypatch.setattr(
            residue,
            "predict_knudsen_residue_composition",
            lambda *_args, **_kwargs: {
                "law_disclosures": [dict(disclosure)],
                "notices": (),
                "initial_inventory_mol": {"FeO": 1.0, "MgO": 1.0},
                "final_inventory_mol": {"FeO": 0.5, "MgO": 1.0},
                "composition_wt_pct": {"FeO": 10.0},
                "final_bulk_mass_adjustment_kg": 0.0,
            },
        )
        with disclosure_scope(inherit=False):
            prediction = _knudsen_residue_prediction(
                knudsen_context, knudsen_reference, engine
            )
        publish("knudsen", quantity, knudsen_reference, prediction)

        sossi_reference = reference(
            "sossi",
            quantity,
            "Mn",
            _SOSSI_SOURCE_ID,
            "sossi-source::run",
        )
        sossi_row = SimpleNamespace(
            experiment_id=sossi_reference.experiment_id,
            primary_element_ppm={"Mn": 50.0},
            sensitivity_band_ppm={"Mn": (40.0, 60.0)},
            channel_missing_elements=(),
            provenance={
                "law_disclosures": [dict(disclosure)],
                "code_revision": "test",
                "duration_s": 60.0,
                "temperature_K": 2100.0,
                "buffered_fO2_log": -10.0,
                "initial_inventory_mol": {"MnO": 1.0},
                "integrated_inventory_mol": {"MnO": 0.5},
                "total_pressure_Pa": 101325.0,
                "geometry_policy_id": "test-geometry",
                "buffer_oxygen_exchange_mol_by_geometry": {},
            },
        )
        sossi_key = _residue_prediction_cache_key(_SOSSI_SOURCE_ID, engine)
        with disclosure_scope(inherit=False):
            prediction = _sossi_residue_prediction(
                None,
                sossi_reference,
                engine,
                {sossi_key: {"run": sossi_row}},
            )
        publish("sossi", quantity, sossi_reference, prediction)

    return rows


def _exercise_knudsen_result(_tmp_path, monkeypatch) -> None:
    """Warm the Knudsen result through ``_knudsen_residue_prediction``."""

    import sys
    from types import SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.battery.enums import Engine, ExecutionState
    from simulator.battery.score import _knudsen_residue_prediction
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    calls = {"predict": 0, "fe": 0}
    real = residue.predict_knudsen_residue_composition

    def counting(*args, **kwargs):
        calls["predict"] += 1
        return real(*args, **kwargs)

    def pressure(_inventory, logp):
        if calls["fe"] < calls["predict"]:
            _fe_pressure("FeO_association_gas")
            calls["fe"] += 1
        return {"Fe": 1e-8 * 10 ** (-logp / 2), "O2": PA_PER_BAR * 10**logp}

    monkeypatch.setattr(residue, "predict_knudsen_residue_composition", counting)
    monkeypatch.setattr(residue, "_make_residue_pressure_model", lambda *_a, **_k: pressure)
    monkeypatch.setitem(
        sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object())
    )
    monkeypatch.setattr(
        battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: ([("Fe", ("FeO", 1, 0.5)), ("O2", (None, 1, -1))], ()),
    )
    context, reference = _knudsen_extent_inputs()
    engine = Engine.INTERNAL_ANALYTICAL
    cache: dict = {}
    with disclosure_scope(inherit=False) as run_a:
        prediction = _knudsen_residue_prediction(context, reference, engine, cache)
        assert prediction.execution.state is ExecutionState.PRODUCED, prediction.refusal_detail
        assert calls["predict"] == 1
        assert prediction.refusal_detail["law_disclosures"]
        _assert_replayed_fe(run_a.snapshot())
    with disclosure_scope(inherit=False) as run_b:
        again = _knudsen_residue_prediction(context, reference, engine, cache)
        assert again.execution.state is ExecutionState.PRODUCED, again.refusal_detail
        assert calls["predict"] == 1
        assert again.refusal_detail["law_disclosures"]
        _assert_replayed_fe(run_b.snapshot())
    next(iter(cache.values())).pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        recomputed = _knudsen_residue_prediction(context, reference, engine, cache)
        assert recomputed.execution.state is ExecutionState.PRODUCED, recomputed.refusal_detail
        assert calls["predict"] == 2
        _assert_replayed_fe(run_c.snapshot())


def _exercise_residue_prediction_cache(tmp_path, monkeypatch) -> None:
    """Every production reader of ``residue_prediction_cache`` replays its disclosure."""

    _exercise_sossi_row(tmp_path, monkeypatch)
    _exercise_hashimoto_cohort(tmp_path, monkeypatch)
    _exercise_knudsen_result(tmp_path, monkeypatch)


# 2300 K is above the shared [1400.0, 2273.15] K band. The provider's SiO
# pressure at that point is the Antoine continuation
# log10(P/Pa) = A - B/(T+C), which does not call catalog evaluate().
# The published law is SiO:antoine. A compiled neighbour such as
# SiO2_gas:nasa_cea_9 does not disclose that pressure.
_SIO_OOB_K = 2300.0
_SIO_PUBLISHED_LAW_ID = "SiO:antoine"
_SIO_PUBLISHED_PROVENANCE = "oxide_vapor_pressure_out_of_validated_range"
_SIO_CERTIFIED_BAND_K = [1400.0, 2273.15]


def _published_sio_rows(rows) -> list[dict]:
    return [
        item
        for item in rows
        if item.get("law_id") == _SIO_PUBLISHED_LAW_ID
        and item.get("authority") == "extrapolated"
    ]


def _assert_published_sio(row: dict) -> None:
    assert row["law_id"] == _SIO_PUBLISHED_LAW_ID
    assert row["authority"] == "extrapolated"
    assert row["provenance"] == _SIO_PUBLISHED_PROVENANCE
    assert row["certified_band_K"] == _SIO_CERTIFIED_BAND_K
    assert row["closer"] == ""
    assert isinstance(row["evaluation_count"], int)
    assert row["evaluation_count"] >= 1
    assert "SiO2_gas" not in row["law_id"]


def _assert_sio_extrapolation_notice(runtime: dict) -> None:
    notice = runtime["extrapolated_beyond_valid_range_K"]["SiO"]
    assert notice["authority_level"] == "extrapolated"
    assert notice["reason"] == "oxide_vapor_pressure_out_of_validated_range"
    assert tuple(notice["valid_range_K"]) == (1400.0, 2273.15)


def _sio_oob_kems_inputs() -> tuple[dict, dict]:
    """A valid KEMS program with two observations at one out-of-band temperature."""

    from simulator.diagnostic_helpers.kems import load_kems_case

    case = load_kems_case(_ROOT / "data/presets/kems/halwax_2024_mgo.yaml")
    case["case_id"] = "sio_oob_disclosure"
    case["oxide"] = {
        "formula": "SiO2",
        "identity": "synthetic silica for the disclosure probe",
        "purity_fraction": case["oxide"]["purity_fraction"],
        "purity_source": case["oxide"]["purity_source"],
    }
    program = case["temperature_program"]
    program["start_K"] = 2200.0
    program["end_K"] = 2400.0
    program["isothermal_hold"]["temperature_K"] = _SIO_OOB_K
    case["measurement_selectors"] = [
        {
            "observable_id": "sio_p",
            "observable": "partial_pressure_pa",
            "species": "SiO",
            "evidence_scope": "species-resolved-clean-oxide-kems",
        }
    ]
    point = {
        "observable_id": "sio_p",
        "species": "SiO",
        "allow_total_pressure_fallback": False,
        "coordinate": {"temperature_K": _SIO_OOB_K},
        "partial_pressure_pa": None,
        "uncertainty": {
            "temperature_K": 5.0,
            "observable_pa": None,
            "observable_status": "not_reported",
        },
        "status": "absent",
        "source_locator": {"figure": 1, "published_page": 1},
        "extraction_method": "synthetic",
        "note": "repeated observation at one out-of-band temperature",
    }
    observations = {
        "schema_version": 1,
        "sources": {
            case["source_id"]: {
                "citation": "synthetic disclosure probe",
                "doi": "10.0000/synthetic",
                "url": "https://example.invalid/sio",
                "extraction_note": "two observations at one out-of-band temperature",
            }
        },
        "cases": {
            case["case_id"]: {
                "case_id": case["case_id"],
                "source_id": case["source_id"],
                "points": [dict(point), dict(point)],
            }
        },
    }
    return case, observations


def _exercise_kems_surface_cache(_tmp_path, monkeypatch) -> None:
    """Warm the KEMS surface in run A and replay it in fresh run B.

    The program's two observations share one out-of-band SiO temperature.
    The first publication is the cold dispatch. The second is the cache hit.
    Both carry SiO:antoine, the Antoine continuation that produced the
    published SiO pressure. Run B reads the stored row and does not dispatch
    again. A row with the disclosure field removed recomputes.
    """

    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    from simulator.diagnostic_helpers.kems import KEMSAdapter

    case, observations = _sio_oob_kems_inputs()
    adapter = KEMSAdapter(_live_vapor())
    calls = {"n": 0}
    dispatch = BuiltinVaporPressureProvider.dispatch

    def counting(provider, request):
        calls["n"] += 1
        return dispatch(provider, request)

    monkeypatch.setattr(BuiltinVaporPressureProvider, "dispatch", counting)

    def published_sio(run):
        found = []
        for runtime in run.runtime_rows:
            match = _published_sio_rows(runtime["law_disclosures"])
            assert match, runtime["law_disclosures"]
            for item in match:
                _assert_published_sio(item)
            found.append(match[0])
            _assert_sio_extrapolation_notice(runtime)
            assert runtime["vapor_pressures_Pa"]["SiO"] > 0.0
        return found

    with disclosure_scope(inherit=False) as run_a:
        first = adapter.evaluate(case, observations)
        assert calls["n"] == 1
        published = published_sio(first)
        assert len(published) == 2
        assert published[0]["law_id"] == published[1]["law_id"]
        stored = next(iter(adapter._surface_cache.values()))
        stored_law = _published_sio_rows(stored["law_disclosures"])
        assert stored_law
        _assert_published_sio(stored_law[0])
        run_a_law = _published_sio_rows(run_a.snapshot())
        assert run_a_law
        # The cold dispatch registers once. The repeated observation replays it.
        assert run_a_law[0]["evaluation_count"] == (
            2 * stored_law[0]["evaluation_count"]
        )

    with disclosure_scope(inherit=False) as run_b:
        second = adapter.evaluate(case, observations)
        assert calls["n"] == 1
        published_sio(second)
        replayed = _published_sio_rows(run_b.snapshot())
        assert replayed[0]["evaluation_count"] == (
            2 * stored_law[0]["evaluation_count"]
        )
        _assert_published_sio(replayed[0])
        assert (
            second.runtime_rows[0]["vapor_pressures_Pa"]
            == first.runtime_rows[0]["vapor_pressures_Pa"]
        )

    stored.pop("law_disclosures")
    with disclosure_scope(inherit=False) as run_c:
        third = adapter.evaluate(case, observations)
        assert calls["n"] == 2
        published_sio(third)
        assert _published_sio_rows(run_c.snapshot())


def test_standalone_kems_publishes_the_sio_antoine_law() -> None:
    """KEMS with no session still publishes the SiO continuation it ranked."""

    from simulator.diagnostic_helpers.kems import KEMSAdapter

    case, observations = _sio_oob_kems_inputs()
    result = KEMSAdapter(_live_vapor()).evaluate(case, observations)
    assert active_snapshot() == ()
    assert result.runtime_rows
    for runtime in result.runtime_rows:
        match = _published_sio_rows(runtime["law_disclosures"])
        assert match, runtime["law_disclosures"]
        for item in match:
            _assert_published_sio(item)
        assert runtime["vapor_pressures_Pa"]["SiO"] > 0.0


def _mixed_extrapolation_dispatch():
    """One dispatch that publishes both extrapolation classes.

    2700 K is past the Ellingham fit (1100, 2600) K and past the SiO
    Antoine band. Mg and Ca are gas-fugacity pressures from that fit.
    Fe's compiled carrier is a different law from Fe:ellingham. SiO is
    the direct Antoine continuation.
    """

    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel.capabilities import ChemistryIntent
    from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

    provider = BuiltinVaporPressureProvider(_live_vapor())
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {
                    "MgO": 1.0,
                    "CaO": 1.0,
                    "FeO": 1.0,
                    "SiO2": 1.0,
                }
            },
            species_formula_registry={},
        ),
        temperature_C=2700.0 - 273.15,
        pressure_bar=1e-6,
        fO2_log=math.log10(1e-9),
        control_inputs={"pO2_bar": 1e-9, "pO2_admission": "observation"},
    )
    with disclosure_scope(inherit=False) as registry:
        result = provider.dispatch(request)
        snapshot = registry.snapshot()
    return result, snapshot


def test_extrapolation_publication_maps_are_the_registrar_table() -> None:
    """A new ``extrapolated_beyond`` publication map is undisclosed until listed."""

    import re

    source = (_ROOT / "engines/builtin/vapor_pressure.py").read_text(encoding="utf-8")
    # Diagnostic-map assignments only. Source-label fragments such as
    # ``extrapolated_beyond_ellingham_fit_range_K`` are not maps.
    keys = set(
        re.findall(
            r'"([^"]*extrapolated_beyond[^"]*)"\s*:',
            source,
        )
    )
    table = dict(PUBLISHED_EXTRAPOLATION_CLASSES)
    assert set(table.values()) == keys
    assert set(table) == {"temperature_band", "ellingham_fit_band"}
    registrar = source.split("def _register_direct_flagged_continuations(", 1)[1]
    registrar = registrar.split("\ndef ", 1)[0]
    for class_name, diagnostic_key in PUBLISHED_EXTRAPOLATION_CLASSES:
        assert class_name in registrar
        assert diagnostic_key in source


@pytest.mark.parametrize(
    "publication_class",
    [name for name, _key in PUBLISHED_EXTRAPOLATION_CLASSES],
)
def test_every_published_extrapolation_class_is_disclosed(
    publication_class: str,
) -> None:
    """Each publication class discloses the law that produced the pressure.

    Deleting the temperature reader drops SiO:antoine. Deleting the
    Ellingham reader drops Mg:ellingham and Ca:ellingham while Mg2 and
    Fe:nasa_cea_9 can still be present. Those neighbours do not name the
    Ellingham law.
    """

    diagnostic_key = dict(PUBLISHED_EXTRAPOLATION_CLASSES)[publication_class]
    from simulator.vapour_rail.run_disclosure import resolve_law_id

    result, snapshot = _mixed_extrapolation_dispatch()
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}
    pressures = diagnostic.get("vapor_pressures_Pa") or {}
    records = diagnostic.get(diagnostic_key) or {}
    provenance = diagnostic.get("vapor_pressure_numerator_provenance") or {}
    published = [
        species
        for species, notice in records.items()
        if species in pressures and isinstance(notice, dict)
    ]
    assert published, publication_class
    problems: list[str] = []
    if publication_class == "temperature_band":
        assert "SiO" in published
        assert pressures["SiO"] > 0.0
        for species in published:
            notice = records[species]
            expected_law_id = {
                "FeO_association_gas": _FE_ASSOCIATION_LAW_ID,
                "SiO": _SIO_PUBLISHED_LAW_ID,
            }.get(species)
            law_species = (
                expected_law_id.split(":", 1)[0]
                if expected_law_id is not None
                else species
            )
            rows = [
                item
                for item in snapshot
                if str(item.get("law_id") or "").split(":", 1)[0] == law_species
            ]
            if not rows:
                problems.append(f"{species}: no disclosure")
                continue
            row = rows[0]
            if expected_law_id is not None:
                chosen = next(
                    (
                        item
                        for item in rows
                        if item.get("law_id") == expected_law_id
                    ),
                    None,
                )
                if chosen is None:
                    problems.append(
                        f"{species} laws {[item.get('law_id') for item in rows]}"
                    )
                    continue
                row = chosen
            if expected_law_id == _FE_ASSOCIATION_LAW_ID:
                # One dispatch evaluates the compiled law for reference and live pressure.
                assert row["evaluation_count"] == 2
            expected_authority = (
                "diagnostic/extrapolated"
                if row.get("law_id") == _FE_ASSOCIATION_LAW_ID
                else "extrapolated"
            )
            if row.get("authority") != expected_authority:
                problems.append(f"{species}: authority {row.get('authority')}")
            reason = str(notice.get("reason") or "")
            row_provenance = str(row.get("provenance") or "")
            if str(row.get("law_id") or "").endswith(":antoine"):
                if reason and reason not in row_provenance:
                    problems.append(
                        f"{species}: provenance {row_provenance!r} lacks {reason!r}"
                    )
            elif not row_provenance:
                problems.append(f"{species}: empty provenance")
            band = notice.get("valid_range_K")
            if (
                isinstance(band, (list, tuple))
                and len(band) == 2
                and row.get("certified_band_K")
                != [float(band[0]), float(band[1])]
            ):
                problems.append(f"{species}: band {row.get('certified_band_K')}")
        assert problems == []
        sio = next(
            item for item in snapshot if item["law_id"] == _SIO_PUBLISHED_LAW_ID
        )
        _assert_published_sio(sio)
        return
    if publication_class != "ellingham_fit_band":
        raise AssertionError(publication_class)
    gas_species = [
        species
        for species in published
        if (provenance.get(species) or {}).get("pressure_rail") == "gas_fugacity"
    ]
    assert "Mg" in gas_species
    assert "Ca" in gas_species
    for species in published:
        law_id = resolve_law_id(species_id=species, family="ellingham")
        rows = [item for item in snapshot if item.get("law_id") == law_id]
        if len(rows) != 1:
            problems.append(
                f"{species}: laws {[item.get('law_id') for item in snapshot]}"
            )
            continue
        row = rows[0]
        if row.get("authority") != "extrapolated":
            problems.append(f"{species}: authority {row.get('authority')}")
        row_provenance = str(row.get("provenance") or "")
        if "extrapolation_limited" not in row_provenance:
            problems.append(f"{species}: provenance {row_provenance!r}")
        rail = str((provenance.get(species) or {}).get("pressure_rail") or "")
        if rail and rail not in row_provenance:
            problems.append(f"{species}: provenance lacks {rail}")
        fit = records[species].get("fit_range_K")
        if row.get("certified_band_K") != [float(fit[0]), float(fit[1])]:
            problems.append(f"{species}: band {row.get('certified_band_K')}")
        if row.get("evaluation_count") != 1:
            problems.append(f"{species}: count {row.get('evaluation_count')}")
    assert problems == []
    # Fe's compiled carrier remains a different law. It does not disclose
    # the Ellingham fit that produced the published Fe pressure.
    assert any(item["law_id"] == "Fe:nasa_cea_9" for item in snapshot)
    assert any(item["law_id"] == "Fe:ellingham" for item in snapshot)
    law_ids = {item["law_id"] for item in snapshot}
    fe_association = [
        item for item in snapshot if item["law_id"] == _FE_ASSOCIATION_LAW_ID
    ]
    assert len(fe_association) == 1
    # One dispatch evaluates the compiled law for reference and live pressure.
    _assert_fe_disclosure(
        fe_association[0], law_id=_FE_ASSOCIATION_LAW_ID, count=2
    )
    assert "Mg:ellingham" in law_ids
    assert "Mg2:nasa_cea_9" in law_ids
    assert "Ca:ellingham" in law_ids


def _owner_law(law_id: str, *, count: int = 2) -> dict:
    return {
        "law_id": law_id,
        "provenance": "owner-registry probe",
        "authority": "extrapolated",
        "certified_band_K": [1100.0, 2600.0],
        "anchor_gaps_dex": {},
        "closer": "",
        "certification_route": [],
        "evaluation_count": count,
    }


def _disclosure_owner(rows: tuple[dict, ...] | None, *, registry: bool):
    """A simulator whose disclosure is its own, not the bound registry."""

    from types import SimpleNamespace

    stored = RunDisclosure()
    if rows:
        stored.reregister_public(rows)
    ledger = SimpleNamespace(
        close_report=lambda: {"balanced": True},
        balance_tolerance_kg=1.0e-12,
        balance_relative_tolerance=1.0e-12,
        balance_absolute_floor_kg=1.0e-15,
        mol_by_account=lambda: {},
        origin_atom_moles_by_account=lambda: {},
        unresolved_origin_atom_moles_by_account=lambda: {},
        origin_attribution_methods_by_account=lambda: {},
        gross_account_flows=lambda: {},
        gross_account_flow_events=lambda: [],
    )
    owner = SimpleNamespace(atom_ledger=ledger, law_disclosures=stored.snapshot())
    if registry:
        owner._law_disclosure_registry = stored
    return owner


def _published_owner_disclosures(publisher: str, owner) -> tuple[dict, ...]:
    if publisher == "ledger_api":
        from simulator.accounting.ledger_api import LedgerAPI

        snapshot = LedgerAPI(owner).snapshot()
        raw = snapshot["provenance"].get("law_disclosures") or ()
        return tuple(raw)
    if publisher == "yield_disposition":
        from types import SimpleNamespace

        from simulator.accounting.yield_disposition import (
            capture_ledger_snapshot,
            ledger_snapshots_from_sim,
        )

        capture_ledger_snapshot(
            owner,
            SimpleNamespace(hour=1, campaign="C0", campaign_hour=1),
        )
        rows = ledger_snapshots_from_sim(owner)
        assert rows
        raw = rows[-1].get("law_disclosures") or ()
        return tuple(raw)
    if publisher == "runner_failure":
        from types import SimpleNamespace

        from simulator.runner import RunnerError, _runner_failure_result

        execution = SimpleNamespace(
            session=None,
            simulator=owner,
            per_hour=(),
            snapshots=(),
            backend_status="unavailable",
            backend_authoritative=False,
            refusal_diagnostic={},
            campaigns_elapsed=1.0,
            shadow_trace=(),
            status="failed",
            reason="",
            error_message="",
            reduced_real_cache={},
        )
        measured = published_run_disclosures(execution)
        payload = _runner_failure_result(
            error=RunnerError("disclosure probe"),
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=1,
            mass_kg=1.0,
            additives_kg={},
            track="pyrolysis",
            backend_name="internal-analytical",
            engines={},
            metadata_overrides={},
            execution=execution,
        )
        installed = tuple(
            item
            for item in payload["run_metadata"].get("law_disclosures") or ()
            if isinstance(item, dict)
        )
        if measured:
            assert installed == measured
        else:
            assert installed == ()
        return measured
    raise AssertionError(publisher)


_OWNER_PUBLISHERS = ("ledger_api", "yield_disposition", "runner_failure")
_OWNER_SCENARIOS = (
    "other_run_bound",
    "computation_partial",
    "measured_empty",
    "attribute_measured_empty",
    "registry_over_empty_attribute",
)


@pytest.mark.parametrize("publisher", _OWNER_PUBLISHERS)
@pytest.mark.parametrize("scenario", _OWNER_SCENARIOS)
def test_publisher_reads_the_owning_run_disclosure(
    publisher: str,
    scenario: str,
) -> None:
    """A publisher emits the owner's registry, including a measured empty.

    The bound registry in these arms is a different run or a computation
    sub-registry. Reading ``active_snapshot`` would publish that partial
    or foreign disclosure. The runner arm has no session: an empty
    simulator attribute must stay empty, and a durable registry on that
    simulator wins over the empty attribute. Deleting
    ``owning_run_disclosures`` from a publisher makes that publisher's arms
    fail.
    """

    owner_law = _owner_law("Fe:ellingham", count=2)
    foreign_law = _owner_law("SiO:antoine", count=1)
    if scenario == "other_run_bound":
        owner = _disclosure_owner((owner_law,), registry=True)
        with disclosure_scope(inherit=False) as foreign:
            foreign.reregister_public((foreign_law,))
            assert any(
                item["law_id"] == "SiO:antoine" for item in active_snapshot()
            )
            published = _published_owner_disclosures(publisher, owner)
        ids = {item["law_id"] for item in published}
        assert ids == {"Fe:ellingham"}
        assert published[0]["evaluation_count"] == 2
        return
    if scenario == "computation_partial":
        owner = _disclosure_owner((owner_law,), registry=True)
        with bind_run_registry(owner._law_disclosure_registry):
            with computation_disclosure() as child:
                child.reregister_public((foreign_law,))
                assert [item["law_id"] for item in active_snapshot()] == [
                    "SiO:antoine"
                ]
                published = _published_owner_disclosures(publisher, owner)
        ids = {item["law_id"] for item in published}
        assert ids == {"Fe:ellingham"}
        assert published[0]["evaluation_count"] == 2
        return
    if scenario == "measured_empty":
        owner = _disclosure_owner((), registry=True)
        with disclosure_scope(inherit=False) as foreign:
            foreign.reregister_public((foreign_law,))
            assert active_snapshot()
            published = _published_owner_disclosures(publisher, owner)
        assert published == ()
        return
    if scenario == "attribute_measured_empty":
        owner = _disclosure_owner((), registry=False)
        assert not hasattr(owner, "_law_disclosure_registry")
        assert owner.law_disclosures == ()
        with disclosure_scope(inherit=False) as foreign:
            foreign.reregister_public((foreign_law,))
            published = _published_owner_disclosures(publisher, owner)
        assert published == ()
        return
    if scenario == "registry_over_empty_attribute":
        owner = _disclosure_owner((), registry=False)
        owner.law_disclosures = ()
        registry = RunDisclosure()
        registry.reregister_public((owner_law,))
        owner._law_disclosure_registry = registry
        with disclosure_scope(inherit=False) as foreign:
            foreign.reregister_public((foreign_law,))
            assert any(
                item["law_id"] == "SiO:antoine" for item in active_snapshot()
            )
            published = _published_owner_disclosures(publisher, owner)
        ids = {item["law_id"] for item in published}
        assert ids == {"Fe:ellingham"}
        assert published[0]["evaluation_count"] == 2
        return
    raise AssertionError(scenario)


_DISCLOSURE_EXERCISERS = {
    "store:simulator/reduced_real_determinism.py:_entries": _exercise_pt0_memory,
    "class:simulator/reduced_real_determinism.py:PT1PersistentEquilibriumStore": _exercise_pt1,
    "class:simulator/optimize/results_store.py:ResultStore": _exercise_result_store,
    "fn:simulator/optimize/study.py:_scored_result_from_journal_payload": _exercise_journal,
    "store:simulator/core.py:_freeze_gate_liquid_fraction_cache": _exercise_core_cache,
    "store:simulator/core.py:_freeze_gate_held_curve_record": _exercise_held,
    "store:simulator/core.py:_freeze_gate_liquid_fraction_curve_memo": _exercise_core_memo,
    "store:simulator/evaporation.py:_freeze_gate_liquid_fraction_cache": _exercise_local,
    "store:simulator/evaporation.py:_freeze_gate_held_curve_record": _exercise_held,
    "attr:simulator/evaporation.py:_freeze_gate_shared_curve_cache": _exercise_shared,
    "store:simulator/battery/residue.py:pressure_cache": _exercise_pressure_cache,
    "store:simulator/battery/residue.py:pressure_state_cache": _exercise_pressure_state_cache,
    "store:simulator/battery/score.py:residue_prediction_cache": _exercise_residue_prediction_cache,
    "store:simulator/battery/score_run.py:residue_prediction_cache": _exercise_residue_prediction_cache,
    "store:simulator/diagnostic_helpers/extract_reproduction.py:_MELT_PSAT_CACHE": (
        _exercise_melt_psat
    ),
    "store:simulator/diagnostic_helpers/kems.py:_surface_cache": (
        _exercise_kems_surface_cache
    ),
    "store:simulator/engine_cache.py:_MEMORY_CACHE": _exercise_engine_cache_memory,
    "sqlite:simulator/engine_cache.py:engine_outputs": _exercise_engine_cache_sqlite,
}


@pytest.mark.parametrize("site_id", sorted(_DISCLOSURE_EXERCISERS))
def test_disclosure_cache_replays_into_a_fresh_run(
    site_id: str, tmp_path: Path, monkeypatch
) -> None:
    """Warm a disclosure-bearing cache in run A and read it in fresh run B."""

    _DISCLOSURE_EXERCISERS[site_id](tmp_path, monkeypatch)
