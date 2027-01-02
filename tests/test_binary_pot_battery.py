"""Laptop-runnable tests for the binary-pot engine arm. No melt engines."""

from __future__ import annotations

import json
import math
import os
import signal
import resource
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from simulator.engine_cache import ENGINE_CACHE_DISCLOSURE_ENGINES
from simulator.diagnostic_helpers.binary_pot_battery import (
    ARM_QUALIFICATION,
    AUTHORITY_EXTRAPOLATED,
    BATTERY_ENGINE_NAMES,
    DEFAULT_POTS_PATH,
    FINDING_CLASS_FALLBACK_VS_SPECIATION,
    OPENIMCC_ENGINE_NAMES,
    QUALIFICATION_SIO2_SWEEP_WT_PCT,
    QUANTITY_ACTIVITY,
    QUANTITY_PRESSURE,
    PO2_NOT_AN_INPUT,
    REFUSAL_COMPOSITION_PROJECTED,
    REFUSAL_DIAGNOSTIC_GAP,
    REFUSAL_ENGINE_CRASH,
    REFUSAL_GATE_REFUSED_IN_ADAPTER,
    REFUSAL_TIMEOUT,
    REFUSAL_UNAVAILABLE,
    REFUSAL_VALUE_IS_FLOOR,
    _FLOOR_INVERSION_REASON,
    _internal_analytical_vapor_pressure_adapter,
    BinaryPot,
    BatteryGrid,
    EngineHandle,
    EquilibrateCell,
    Po2Request,
    assess_qualification_gate,
    classify_equilibrate_outcome,
    classify_reported_value,
    cell_score_authority,
    collect_floor_refusals,
    equilibrate_cell,
    extract_reported_quantities,
    extract_vapor_authority,
    engine_flags_from_result,
    finding_class_for_pair,
    load_binary_pots,
    melts_certified_band,
    open_battery_engine,
    pairwise_residuals,
    run_engine_arm,
    qualification_sio2_sweep_pots,
    reclassify_projected_composition_cells,
    recompute_residuals_from_report,
    render_report_markdown,
    residual_log10,
    scale_feo_mgo_for_sio2,
    vapor_authority_kind,
    write_reports,
)
from simulator.physical_constants import (
    CATALOG_PHYSICAL_PRESSURE_CEILING_PA,
    MELT_DISSOCIATION_PO2_MIN_BAR,
)


FIXTURE_REPORT = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "binary_pot_battery"
    / "engine_arm_report.json"
)


@pytest.mark.parametrize("fail_cell", (False, True))
def test_run_engine_arm_closes_owned_handles_on_every_exit(
    monkeypatch: pytest.MonkeyPatch, fail_cell: bool
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    class FakeBackend:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    backend = FakeBackend()
    handle = EngineHandle(
        name="fake",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    monkeypatch.setattr(battery, "probe_battery_engines", lambda _names: {"fake": handle})
    monkeypatch.setattr(battery, "_emit_progress", lambda *_args: None)
    monkeypatch.setattr(
        battery,
        "build_report",
        lambda **_kwargs: {
            "ok": True,
            "hostname": "test",
            "n_cells": 1,
            "n_ok": 1,
            "n_refused": 0,
            "n_matched_residuals": 0,
            "n_qualification_cells": 0,
            "receipt": {"wall_s": 0.0, "cpu_s": 0.0},
        },
    )

    def equilibrate(_handle, pot, *, temperature_K, **_kwargs):
        if fail_cell:
            raise RuntimeError("fake cell failure")
        return SimpleNamespace(
            arm="headline",
            pot_id=pot.pot_id,
            engine="fake",
            temperature_K=temperature_K,
            status="ok",
            refusal_reason=None,
            melt_activities={},
            gas_partial_pressures_Pa={},
            wall_s=0.0,
        )

    monkeypatch.setattr(battery, "equilibrate_cell", equilibrate)
    pot = BinaryPot(
        pot_id="fake-pot",
        kato_1993_table4_system=None,
        why="test handle ownership",
        composition_wt_pct={"SiO2": 100.0},
    )
    grid = BatteryGrid(temperatures_K=(1500.0,), engine_default_po2=True, commanded_po2_bar=())

    if fail_cell:
        with pytest.raises(RuntimeError, match="fake cell failure"):
            run_engine_arm(engine_names=("fake",), pots=(pot,), grid=grid)
    else:
        assert run_engine_arm(engine_names=("fake",), pots=(pot,), grid=grid)["ok"]

    assert backend.close_calls == 1


def test_run_engine_arm_reopens_dead_backend_after_worker_death(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator.engine_pool import EngineWorkerDied
    from simulator.melt_backend.base import EquilibriumResult

    class FakeBackend:
        def __init__(self, *, dies: bool) -> None:
            self.live = True
            self.dies = dies
            self.closed = False
            self.close_calls = 0

        def is_available(self) -> bool:
            return self.live

        def equilibrate(self, **_kwargs) -> EquilibriumResult:
            if self.dies:
                self.dies = False
                self.live = False
                raise EngineWorkerDied("call", "fake worker exited")
            assert self.live
            return EquilibriumResult(
                liquid_fraction=1.0,
                phase_compositions={"liquid": {"SiO2": 10.0}},
            )

        def close(self) -> None:
            if not self.closed:
                self.closed = True
                self.close_calls += 1
            self.live = False

    opened: list[EngineHandle] = []
    backends: list[FakeBackend] = []

    def make_handle(name: str, *, dies: bool) -> EngineHandle:
        backend = FakeBackend(dies=dies)
        backends.append(backend)
        handle = EngineHandle(
            name=name,
            backend=backend,
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )
        opened.append(handle)
        return handle

    initial = make_handle("fake", dies=True)

    def open_fake_engine(name: str) -> EngineHandle:
        return make_handle(name, dies=False)

    monkeypatch.setattr(
        battery, "probe_battery_engines", lambda _names: {"fake": initial}
    )
    monkeypatch.setattr(battery, "open_battery_engine", open_fake_engine)
    monkeypatch.setattr(battery, "_emit_progress", lambda *_args: None)

    def build_report(**kwargs):
        cells = kwargs["cells"]
        n_ok = sum(cell.status == "ok" for cell in cells)
        return {
            "ok": True,
            "hostname": "test",
            "n_cells": len(cells),
            "n_ok": n_ok,
            "n_refused": len(cells) - n_ok,
            "n_matched_residuals": 0,
            "n_qualification_cells": 0,
            "receipt": {"wall_s": 0.0, "cpu_s": 0.0},
        }

    monkeypatch.setattr(battery, "build_report", build_report)
    pot = BinaryPot(
        pot_id="fake-pot",
        kato_1993_table4_system=None,
        why="test dead worker recovery",
        composition_wt_pct={"SiO2": 100.0},
    )
    grid = BatteryGrid(
        temperatures_K=(1500.0, 1550.0),
        engine_default_po2=True,
        commanded_po2_bar=(),
    )

    report = run_engine_arm(engine_names=("fake",), pots=(pot,), grid=grid)

    assert report["n_ok"] == 1
    assert report["n_refused"] == 1
    assert len(opened) == 2
    assert backends[0].close_calls == 1
    assert backends[1].close_calls == 1


def test_isolated_cell_request_reopens_dead_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    class FakeBackend:
        def __init__(self, *, live: bool) -> None:
            self.live = live
            self.closed = False

        def is_available(self) -> bool:
            return self.live

        def close(self) -> None:
            self.closed = True
            self.live = False

    def make_handle(name: str, *, live: bool) -> EngineHandle:
        return EngineHandle(
            name=name,
            backend=FakeBackend(live=live),
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )

    stale = make_handle("fake", live=False)
    stale_backend = stale.backend
    replacement = make_handle("fake", live=True)
    monkeypatch.setattr(battery, "open_battery_engine", lambda _name: replacement)

    def run_worker(_payload, *, handle):
        assert handle is replacement
        assert handle.backend.is_available()
        return {"status": "ok"}

    monkeypatch.setattr(battery, "run_isolated_cell_worker", run_worker)
    resource = battery._IsolatedCellEngine(stale)

    result = battery._handle_isolated_cell_request(
        resource, {"engine": "fake"}, None
    )

    assert result == {"status": "ok"}
    assert stale_backend.closed
    assert resource.handle is replacement


@pytest.mark.parametrize("raises", (False, True), ids=("success", "exception"))
def test_run_isolated_cell_worker_closes_acquired_handle(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    class FakeBackend:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    backend = FakeBackend()
    handle = EngineHandle(
        name="fake",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    monkeypatch.setattr(battery, "open_battery_engine", lambda _name: handle)

    def equilibrate(*_args, **_kwargs):
        if raises:
            raise RuntimeError("fake cell failure")
        return SimpleNamespace(as_payload=lambda: {"status": "ok"})

    monkeypatch.setattr(battery, "_equilibrate_cell_uncached", equilibrate)
    payload = {
        "pot_id": "isolated-worker-test",
        "composition_wt_pct": {"SiO2": 100.0},
        "why": "handle ownership test",
        "po2": {"mode": "engine_default"},
        "engine": "fake",
        "temperature_K": 1500.0,
    }

    if raises:
        with pytest.raises(RuntimeError, match="fake cell failure"):
            battery.run_isolated_cell_worker(payload)
    else:
        assert battery.run_isolated_cell_worker(payload) == {
            "status": "ok",
            "law_disclosures": [],
        }
    assert backend.close_calls == 1


def test_run_isolated_cell_worker_leaves_supplied_handle_to_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    class FakeBackend:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    backend = FakeBackend()
    handle = EngineHandle(
        name="fake",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    monkeypatch.setattr(
        battery,
        "_equilibrate_cell_uncached",
        lambda *_args, **_kwargs: SimpleNamespace(
            as_payload=lambda: {"status": "ok"}
        ),
    )
    payload = {
        "pot_id": "isolated-worker-test",
        "composition_wt_pct": {"SiO2": 100.0},
        "why": "handle ownership test",
        "po2": {"mode": "engine_default"},
        "engine": "fake",
        "temperature_K": 1500.0,
    }

    assert battery.run_isolated_cell_worker(payload, handle=handle) == {
        "status": "ok",
        "law_disclosures": [],
    }
    assert backend.close_calls == 0


def test_missing_internal_vapor_authority_status_stays_unknown_for_scoring() -> None:
    from simulator.state import MeltState

    class Core:
        def __init__(self) -> None:
            self.melt = MeltState()

        def _new_atom_ledger(self):
            return object()

        def _load_ledger_account(self, *args, **kwargs):
            pass

        def _build_chemistry_kernel(self):
            return None

        def _refresh_vapor_pressures_from_kernel(
            self,
            equilibrium,
            *,
            include_diagnostic_shadows: bool = True,
            observation_pO2_bar: float | None = None,
            residue_pressure: bool = False,
        ) -> None:
            # A plain observation keeps the shadows and is no residue request.
            assert include_diagnostic_shadows is True
            assert residue_pressure is False
            equilibrium.vapor_pressures_Pa = {"SiO": 1.0}
            equilibrium.vapor_pressures_source = {
                "SiO": "builtin_authoritative:test"
            }
            self._last_vapor_pressure_diagnostic = {
                "vapor_pressure_authority": {},
            }

    result = _internal_analytical_vapor_pressure_adapter(
        core=Core(),
        temperature_C=1500.0,
        pressure_bar=1.0,
        composition_kg={"SiO2": 1.0},
        composition_mol=None,
        fO2_log=None,
        po2_request=Po2Request(mode="commanded", po2_bar=1e-8),
    )

    assert (
        result.diagnostics["internal_analytical_provenance"]["authority"]
        == "unknown"
    )
    assert result.diagnostics["vapor_pressure_backend_status"] == "unknown"
    assert result.diagnostics["authoritative_for_requested_vapor_pressure"] is False
    _, authority, _ = engine_flags_from_result(result)
    assert authority == "unknown"
    assert (
        cell_score_authority(SimpleNamespace(authority=authority), refused=False)
        != "certified"
    )


def test_internal_analytical_observation_oxygen_reaches_transport_unchanged(monkeypatch):
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from engines.vaporock.provider import VapoRockProvider

    # This receipt concerns builtin transport, independent of native shadow boot.
    monkeypatch.setattr(VapoRockProvider, '_ensure_backend', lambda self: None)

    receipts = []
    dispatch = BuiltinVaporPressureProvider.dispatch

    def capture(provider, request):
        result = dispatch(provider, request)
        receipts.append((request, result))
        return result

    monkeypatch.setattr(BuiltinVaporPressureProvider, 'dispatch', capture)
    oxygen = 1.3e-12
    cell = equilibrate_cell(
        open_battery_engine('internal-analytical'),
        BinaryPot('observation', None, 'transport receipt', {'SiO2': 90., 'FeO': 10.}),
        temperature_K=1873.15,
        po2=Po2Request(mode='commanded', po2_bar=oxygen),
        isolated=False,
    )
    assert cell.status == 'ok', cell.engine_reason
    request, result = receipts[-1]
    assert request.control_inputs['pO2_bar'] == oxygen
    assert result.diagnostic['pO2_bar'] == oxygen
    assert request.fO2_log == math.log10(oxygen)
    assert request.control_inputs['intrinsic_fO2_log'] == math.log10(oxygen)
    assert request.control_inputs['vacuum_floor_bar'] == 1e-9


def test_internal_analytical_core_out_of_band_flag_reaches_cell_notices() -> None:
    pot = BinaryPot(
        pot_id="sio2_na2o_60_40",
        kato_1993_table4_system=None,
        why="core out-of-band notice probe",
        composition_wt_pct={"SiO2": 60.0, "Na2O": 40.0},
    )
    handle = open_battery_engine("internal-analytical")
    po2 = Po2Request(mode="commanded", po2_bar=1e-10)

    extrapolated = equilibrate_cell(
        handle,
        pot,
        temperature_K=4500.0,
        po2=po2,
        timeout_s=30.0,
        isolated=False,
    )
    assert extrapolated.authority == AUTHORITY_EXTRAPOLATED, (
        extrapolated.status,
        extrapolated.refusal_reason,
        extrapolated.engine_status,
        extrapolated.engine_reason,
    )
    notices = [
        notice
        for notice in extrapolated.notices
        if notice.get("kind") == "out_of_certified_band"
    ]
    assert notices
    notice = notices[0]
    assert notice["reason"]
    assert notice["authority"] == AUTHORITY_EXTRAPOLATED
    assert notice["band"]

    in_band = equilibrate_cell(
        handle,
        pot,
        temperature_K=1500.0,
        po2=po2,
        timeout_s=30.0,
        isolated=False,
    )
    assert not any(
        notice.get("kind") in {"out_of_certified_band", "floor_inversion"}
        for notice in in_band.notices
    )


def test_pots_load_and_sum_to_100_wt_pct() -> None:
    pots, grid = load_binary_pots(DEFAULT_POTS_PATH)
    assert len(pots) == 8
    ids = [pot.pot_id for pot in pots]
    assert ids == [
        "sio2_al2o3_50_50",
        "sio2_al2o3_80_20",
        "cao_sio2_40_60",
        "cao_al2o3_50_50",
        "mgo_sio2_40_60",
        "feo_sio2_40_60",
        "na2o_sio2_25_75",
        "feo_mgo_sio2_30_20_50",
    ]
    for pot in pots:
        total = sum(pot.composition_wt_pct.values())
        assert total == pytest.approx(100.0)
        assert len(pot.composition_wt_pct) >= 2
        assert pot.why
    assert grid.temperatures_K[0] == 1500.0
    assert grid.temperatures_K[-1] == 2300.0
    assert grid.temperatures_K == tuple(range(1500, 2301, 100))
    assert grid.engine_default_po2 is True
    assert grid.commanded_po2_bar == (1.0e-8,)
    kato = {
        pot.pot_id: pot.kato_1993_table4_system for pot in pots
    }
    assert kato["na2o_sio2_25_75"] is None
    assert kato["feo_mgo_sio2_30_20_50"] == "FeO-MgO-SiO2"
    assert kato["sio2_al2o3_50_50"] == "Al2O3-SiO2"


def test_refusing_engine_yields_typed_refusal_row_not_exception() -> None:
    pot = BinaryPot(
        pot_id="fixture_pot",
        kato_1993_table4_system="Al2O3-SiO2",
        why="fixture",
        composition_wt_pct={"SiO2": 50.0, "Al2O3": 50.0},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)

    missing = EngineHandle(
        name="alphamelts",
        backend=None,
        available=False,
        unavailable_reason="backend unavailable",
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    missing_cell = equilibrate_cell(
        missing, pot, temperature_K=1500.0, po2=po2
    )
    assert missing_cell.status == "refusal"
    assert missing_cell.refusal_reason == REFUSAL_UNAVAILABLE
    assert missing_cell.melt_activities == {}

    class _BoomBackend:
        def equilibrate(self, **kwargs):
            raise RuntimeError("spin forever")

    exploding = EngineHandle(
        name="thermoengine",
        backend=_BoomBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    boom_cell = equilibrate_cell(
        exploding, pot, temperature_K=1600.0, po2=po2, timeout_s=1.0
    )
    assert boom_cell.status == "refusal"
    assert boom_cell.refusal_reason == REFUSAL_UNAVAILABLE
    assert boom_cell.engine_status == "RuntimeError"

    class _TimeoutBackend:
        def equilibrate(self, **kwargs):
            raise TimeoutError("equilibrate exceeded hard timeout of 1s")

    timed = EngineHandle(
        name="thermoengine",
        backend=_TimeoutBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    timeout_cell = equilibrate_cell(
        timed, pot, temperature_K=1700.0, po2=po2, timeout_s=1.0
    )
    assert timeout_cell.status == "refusal"
    assert timeout_cell.refusal_reason == REFUSAL_TIMEOUT
    assert timeout_cell.backend_failure_disposition == "environment"

    from simulator.diagnostic_helpers import binary_pot_battery as battery

    cells = [boom_cell, timeout_cell]
    matrix = battery._refusal_matrix([pot], ["thermoengine"], cells)
    summary = battery._qualification_engine_summary(cells, ["thermoengine"])
    for row in (summary["thermoengine"], matrix[pot.pot_id]["thermoengine"]):
        assert row["n_refused"] == row["n_timed_out"] == 1
    assert matrix[pot.pot_id]["thermoengine"]["dominant_reason"] == REFUSAL_UNAVAILABLE


def test_battery_open_aborts_on_slot_failure(monkeypatch):
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.engine_pool import _EngineSlotUnavailable

    def stalled(name, engine_settings=None, *, normalized_settings=None):
        raise _EngineSlotUnavailable("stalled")

    monkeypatch.setattr(battery, "_open_resolved_backend", stalled)
    with pytest.raises(_EngineSlotUnavailable):
        open_battery_engine("magemin")


def test_internal_analytical_outer_cap_refuses_a_hung_call_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import simulator.diagnostic_helpers.binary_pot_battery as battery

    entered = threading.Event()
    release = threading.Event()
    real_thread = threading.Thread
    threads: list[threading.Thread] = []
    observed_join_timeouts: list[float] = []

    class _DeadlineExpiredThread(real_thread):
        def start(self) -> None:
            super().start()
            assert entered.wait(timeout=10.0)

        def join(self, timeout: float | None = None) -> None:
            if not observed_join_timeouts:
                assert timeout is not None
                observed_join_timeouts.append(float(timeout))
                assert self.is_alive()
                return
            super().join(timeout=timeout)

        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            threads.append(self)

    class _HungInternalAnalyticalBackend:
        def equilibrate(self, **_kwargs):
            entered.set()
            release.wait()

    monkeypatch.setattr(battery.threading, "Thread", _DeadlineExpiredThread)
    timeout_s = battery._ENGINE_OUTER_TIMEOUT_S["internal-analytical"]
    handle = EngineHandle(
        name="internal-analytical",
        backend=_HungInternalAnalyticalBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    pot = BinaryPot(
        pot_id="hung-internal-analytical",
        kato_1993_table4_system=None,
        why="deterministic timeout test",
        composition_wt_pct={"SiO2": 50.0, "Al2O3": 50.0},
    )

    try:
        cell = equilibrate_cell(
            handle,
            pot,
            temperature_K=1600.0,
            po2=Po2Request(mode="engine_default", po2_bar=None),
            isolated=False,
        )
        assert entered.is_set()
        assert threads[0].is_alive()
    finally:
        release.set()
        for thread in threads:
            thread.join()

    assert observed_join_timeouts == [timeout_s]
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_TIMEOUT
    assert cell.engine_status == "TimeoutError"
    assert cell.engine_reason == (
        f"equilibrate exceeded hard timeout of {timeout_s:g}s"
    )
    assert timeout_s == 120.0


def test_classify_out_of_domain_and_no_liquid() -> None:
    status, reason, engine_reason = classify_equilibrate_outcome(
        SimpleNamespace(
            status="out_of_domain",
            diagnostics={"backend_status_reason": "major_sum"},
            warnings=["DomainGate rejected: major oxide sum <= 95 wt%"],
            activity_coefficients={},
            vapor_pressures_Pa={},
            liquid_fraction=None,
        )
    )
    assert status == "refusal"
    assert reason == "sum_below_95_wt_pct"
    assert engine_reason

    status, reason, _ = classify_equilibrate_outcome(
        SimpleNamespace(
            status="ok",
            diagnostics={},
            warnings=[],
            activity_coefficients={"SiO2": 0.4},
            vapor_pressures_Pa={},
            liquid_fraction=0.0,
            phase_assemblage_available=True,
        )
    )
    assert status == "refusal"
    assert reason == "no_liquid"


@pytest.mark.parametrize(
    ("reason_code", "expected_refusal"),
    (
        ("missing_binary", REFUSAL_UNAVAILABLE),
        ("magemin_untyped_failure", REFUSAL_DIAGNOSTIC_GAP),
    ),
)
def test_classify_backend_reason_into_typed_refusal(
    reason_code: str,
    expected_refusal: str,
) -> None:
    diagnostics = {
        "backend_status": "not_converged",
        "backend_status_reason": reason_code,
    }
    status, reason, engine_reason = classify_equilibrate_outcome(
        SimpleNamespace(
            status="not_converged",
            diagnostics=diagnostics,
            warnings=[],
            activity_coefficients={},
            vapor_pressures_Pa={},
            liquid_fraction=None,
        )
    )

    assert status == "refusal"
    assert reason == expected_refusal
    assert engine_reason == reason_code


def test_magemin_untyped_failure_remains_visible_in_battery_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.base import EquilibriumResult
    from simulator.melt_backend.magemin import MAGEMinBackend

    backend = MAGEMinBackend()
    bare_failure = EquilibriumResult(status="not_converged", diagnostics={})
    monkeypatch.setattr(
        backend,
        "_equilibrate_body",
        lambda *_args, **_kwargs: bare_failure,
    )
    handle = EngineHandle(
        name="magemin",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    pot = BinaryPot(
        pot_id="untyped-failure",
        kato_1993_table4_system=None,
        why="diagnostic gap battery row",
        composition_wt_pct={"SiO2": 50.0, "Al2O3": 50.0},
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1500.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        isolated=False,
    )

    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_DIAGNOSTIC_GAP
    assert cell.engine_reason == "magemin_untyped_failure"
    notices = [
        notice for notice in cell.notices
        if notice.get("kind") == REFUSAL_DIAGNOSTIC_GAP
    ]
    assert notices == [
        {
            "kind": REFUSAL_DIAGNOSTIC_GAP,
            "reason": "magemin_untyped_failure",
            "magemin_untyped_failure_diagnostic_gap": True,
        }
    ]
    assert cell.as_payload()["notices"] == cell.notices


def test_classify_thermoengine_nonfinite_keeps_field_detail() -> None:
    class NonFiniteField(ValueError):
        backend_status_reason = "thermoengine_nonfinite_field"

    status, reason, engine_reason = classify_equilibrate_outcome(
        error=NonFiniteField(
            "ThermoEngine Liquid GibbsFreeEnergy is not finite: nan"
        )
    )

    assert status == "refusal"
    assert reason == REFUSAL_UNAVAILABLE
    assert engine_reason == (
        "thermoengine_nonfinite_field: "
        "ThermoEngine Liquid GibbsFreeEnergy is not finite: nan"
    )


@pytest.mark.parametrize(
    ("liquid_fraction", "expected"),
    [
        (None, ("refusal", "liquid_fraction_missing")),
        (math.nan, ("refusal", "liquid_fraction_invalid")),
        (math.inf, ("refusal", "liquid_fraction_invalid")),
        (-0.1, ("refusal", "liquid_fraction_invalid")),
        (1.2, ("refusal", "liquid_fraction_invalid")),
        (0.0, ("refusal", "no_liquid")),
        (1.0, ("ok", None)),
        (0.5, ("ok", None)),
    ],
)
def test_classify_legacy_liquid_fraction_boundary_values(liquid_fraction, expected):
    """b-870: missing/invalid fractions refuse; valid boundaries stay distinct."""
    result = SimpleNamespace(
        status="ok",
        diagnostics={},
        warnings=[],
        liquid_fraction=liquid_fraction,
        phase_assemblage_available=True,
    )

    status, reason, _ = classify_equilibrate_outcome(result)

    assert (status, reason) == expected


@pytest.mark.parametrize("liquid_fraction", [1.2, math.nan, -0.1])
def test_classify_invalid_supplied_fraction_without_assemblage_refuses(
    liquid_fraction,
):
    result = SimpleNamespace(
        status="non_authoritative",
        diagnostics={},
        warnings=[],
        liquid_fraction=liquid_fraction,
        phase_assemblage_available=False,
    )

    assert classify_equilibrate_outcome(result)[:2] == (
        "refusal",
        "liquid_fraction_invalid",
    )


def test_classify_missing_fraction_without_assemblage_remains_permitted():
    result = SimpleNamespace(
        status="non_authoritative",
        diagnostics={},
        warnings=[],
        liquid_fraction=None,
        phase_assemblage_available=False,
    )

    assert classify_equilibrate_outcome(result) == ("ok", None, None)


def test_equilibrate_cell_refuses_invalid_fraction_without_assemblage():
    class _Backend:
        def equilibrate(self, **_kwargs):
            return SimpleNamespace(
                status="non_authoritative",
                diagnostics={},
                warnings=[],
                activity_coefficients={},
                vapor_pressures_Pa={},
                liquid_fraction=1.2,
                phase_assemblage_available=False,
            )

    handle = EngineHandle(
        name="vaporock",
        backend=_Backend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    pot = BinaryPot(
        pot_id="invalid-fraction-no-assemblage",
        kato_1993_table4_system=None,
        why="invalid reported fraction",
        composition_wt_pct={"Na2O": 100.0},
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1600.0,
        po2=Po2Request(mode="commanded", po2_bar=1e-8),
    )

    assert cell.status == "refusal"
    assert cell.refusal_reason == "liquid_fraction_invalid"


@pytest.mark.parametrize("isolated", [False, True])
def test_magemin_cell_keeps_base_cache_key(monkeypatch, tmp_path, isolated):
    from simulator import engine_cache
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.engine_pool import _EngineSlotUnavailable

    class Backend:
        _bridge = "subprocess"

        def equilibrate(self, *, temperature_C, composition_kg, composition_mol,
                        pressure_bar, call_timeout_s=None):
            pytest.fail("unexpected cache miss")

    settings = battery.normalize_engine_settings("magemin", {})
    handle = EngineHandle("magemin", Backend(), True, None, False, False, engine_settings=settings)
    pot = BinaryPot("cache", None, "cache routing", {"MgO": 50.0, "SiO2": 50.0})
    po2 = Po2Request(mode="not_an_input", po2_bar=None)
    version = engine_cache.ENGINE_CHEMISTRY_VERSION["magemin"]
    if isolated:
        expected = {
            "composition_wt_pct": dict(pot.composition_wt_pct),
            "temperature_K": 1700.0, "physical_pressure_bar": 1.0, "po2": po2.as_payload(),
        }
    else:
        kg, mol = battery.composition_kg_and_mol(pot.composition_wt_pct)
        expected = {"kwargs": {
            "temperature_C": 1700.0 - battery.CELSIUS_TO_KELVIN_OFFSET,
            "composition_kg": kg, "composition_mol": mol, "pressure_bar": 1.0,
        }}
    expected["engine_settings"] = engine_cache.engine_cache_settings("magemin", settings)
    keys = []

    def capture(engine_id, request, solve, *, disclosure_runtime=None):
        keys.append(engine_cache.engine_cache_key(engine_id, version, request))
        raise _EngineSlotUnavailable("stop before solve")

    monkeypatch.setattr(engine_cache, "cached_engine_call", capture)
    with engine_cache._engine_cache_path_scope(tmp_path / "cache"), pytest.raises(_EngineSlotUnavailable):
        equilibrate_cell(
            handle, pot, temperature_K=1700.0, po2=po2, physical_pressure_bar=1.0,
            isolated=isolated, qualification=isolated,
        )
    assert keys == [engine_cache.engine_cache_key("magemin", version, expected)]


@pytest.mark.parametrize("bridge", ["subprocess", "julia", "pymagemin"])
def test_magemin_native_activity_uses_backend_fo2_default_when_uncommanded(
    monkeypatch, magemin_subprocess_lock_dir, caplog, bridge,
) -> None:
    from simulator.melt_backend import magemin
    from tests._plugins.time_isolation import patch_module_time

    monkeypatch.delenv("REGOLITH_ENGINE_CACHE", raising=False)
    monkeypatch.setattr(magemin, "_magemin_subprocess_slot_count", lambda: 1)
    now = 0
    captured = {}
    caller = threading.get_ident()
    magemin_subprocess_lock_dir.mkdir(exist_ok=True)
    lock = magemin._MAGEMIN_SUBPROCESS_LOCK
    record = f"{os.getpid()} 0 900"
    lock.write_text(record + "\n")

    def sleep(seconds):
        nonlocal now
        now += 300
        if now >= 1200:
            holder.close()

    patch_module_time(monkeypatch, magemin, monotonic=lambda: now, sleep=sleep)

    class _Backend:
        _bridge = bridge

        def equilibrate(
            self,
            *,
            temperature_C,
            composition_kg,
            composition_mol,
            pressure_bar,
            fO2_log=-9.0,
            call_timeout_s=None,
            native_activity_formula=None,
        ):
            assert (threading.get_ident() == caller) == (bridge == "subprocess")
            with magemin._magemin_subprocess_slot(call_timeout_s):
                assert now > call_timeout_s
            captured.update(
                {
                    "fO2_log": fO2_log,
                    "call_timeout_s": call_timeout_s,
                    "native_activity_formula": native_activity_formula,
                }
            )
            return SimpleNamespace(
                status="ok",
                diagnostics={},
                warnings=[],
                activity_coefficients={"MgO": 0.2},
                activity_coefficient_details={},
                vapor_pressures_Pa={},
                liquid_fraction=1.0,
                phase_assemblage_available=True,
            )

    handle = EngineHandle(
        name="magemin",
        backend=_Backend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    pot = BinaryPot(
        pot_id="magemin-uncommanded-fo2",
        kato_1993_table4_system=None,
        why="native activity uses MAGEMin's declared default redox seed",
        composition_wt_pct={"MgO": 50.0, "SiO2": 50.0},
    )

    with lock.open("a+b") as holder:
        magemin.fcntl.flock(holder.fileno(), magemin.fcntl.LOCK_EX)
        cell = equilibrate_cell(
            handle,
            pot,
            temperature_K=1800.0,
            po2=Po2Request(mode="not_an_input", po2_bar=None),
            native_activity_formula="MgO",
        )
    assert sum(record in message for message in caplog.messages) == 1
    assert cell.status == "ok"
    assert cell.melt_activities == {"MgO": 0.2}
    assert captured == {
        "fO2_log": -9.0,
        "call_timeout_s": 20.0,
        "native_activity_formula": "MgO",
    }


def test_classify_composition_projected_is_typed_refusal() -> None:
    status, reason, engine_reason = classify_equilibrate_outcome(
        SimpleNamespace(
            status="out_of_domain",
            diagnostics={
                "backend_status_reason": REFUSAL_COMPOSITION_PROJECTED,
                "input_composition_projection": {
                    "status": "projected",
                    "reason": "input_composition_projected",
                    "dropped_bulk_components": ["P2O5"],
                    "dropped_mass_fraction": 0.0154881,
                    "composition_projected": {
                        "dropped_components": ["P2O5"],
                        "dropped_mass_fraction": 0.0154881,
                    },
                },
            },
            warnings=["MAGEMin refused projected composition; dropped P2O5"],
            activity_coefficients={},
            vapor_pressures_Pa={},
            liquid_fraction=None,
        )
    )
    assert status == "refusal"
    assert reason == REFUSAL_COMPOSITION_PROJECTED
    assert "P2O5" in engine_reason
    assert "mass_fraction=" in engine_reason

    vaporock_status, vaporock_reason, _ = classify_equilibrate_outcome(
        SimpleNamespace(
            status="out_of_domain",
            diagnostics={
                "backend_status_reason": "forbidden_species",
                "input_composition_projection": {
                    "status": "projected",
                    "reason": "input_composition_projected",
                    "dropped_species": ["Fe", "FeS"],
                },
            },
            warnings=["VapoRock refused projected/dropped non-basis melt input"],
            activity_coefficients={},
            vapor_pressures_Pa={},
            liquid_fraction=None,
        )
    )
    assert vaporock_status == "refusal"
    assert vaporock_reason == "out_of_basis"


def test_reclassify_magemin_p2o5_ok_cell_is_composition_projected() -> None:
    pot = BinaryPot(
        pot_id="kambayashi_1985_feto_p2o5_s01",
        kato_1993_table4_system=None,
        why="fixture",
        composition_wt_pct={
            "P2O5": 1.548807826,
            "FeO": 88.19034033,
            "Fe2O3": 10.26085184,
        },
    )
    ok_cell = EquilibrateCell(
        pot_id=pot.pot_id,
        engine="magemin",
        temperature_K=1643.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        status="ok",
        refusal_reason=None,
        engine_status="ok",
        engine_reason=None,
        melt_activities={},
        gas_partial_pressures_Pa={},
        liquid_fraction=0.001,
        wall_s=0.2,
        cpu_s=0.0,
        hostname="test",
    )
    rewritten = reclassify_projected_composition_cells((ok_cell,), (pot,))
    assert len(rewritten) == 1
    cell = rewritten[0]
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_COMPOSITION_PROJECTED
    assert cell.engine_status == "out_of_domain"
    assert "P2O5" in (cell.engine_reason or "")
    assert cell.melt_activities == {}

    in_basis = BinaryPot(
        pot_id="feo_sio2_40_60",
        kato_1993_table4_system="FeO-SiO2",
        why="fixture",
        composition_wt_pct={"FeO": 40.0, "SiO2": 60.0},
    )
    kept = reclassify_projected_composition_cells(
        (
            EquilibrateCell(
                **{
                    **ok_cell.__dict__,
                    "pot_id": in_basis.pot_id,
                    "melt_activities": {"SiO2": 0.4},
                }
            ),
        ),
        (in_basis,),
    )
    assert kept[0].status == "ok"
    assert kept[0].refusal_reason is None
    assert kept[0].melt_activities == {"SiO2": 0.4}


def test_residual_function_is_antisymmetric() -> None:
    assert residual_log10(10.0, 1.0) == pytest.approx(1.0)
    assert residual_log10(1.0, 10.0) == pytest.approx(-1.0)
    assert residual_log10(1.0, 1.0) == pytest.approx(0.0)
    left = residual_log10(3.0, 2.0)
    right = residual_log10(2.0, 3.0)
    assert left == pytest.approx(-right)
    with pytest.raises(Exception):
        residual_log10(0.0, 1.0)

    cells = [
        EquilibrateCell(
            pot_id="p",
            engine="alphamelts",
            temperature_K=1500.0,
            po2=Po2Request(mode="engine_default", po2_bar=None),
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={"SiO2": 10.0},
            gas_partial_pressures_Pa={},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        ),
        EquilibrateCell(
            pot_id="p",
            engine="thermoengine",
            temperature_K=1500.0,
            po2=Po2Request(mode="engine_default", po2_bar=None),
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={"SiO2": 1.0},
            gas_partial_pressures_Pa={},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        ),
    ]
    rows = pairwise_residuals(cells)
    assert len(rows) == 1
    assert rows[0]["quantity"] == QUANTITY_ACTIVITY
    assert rows[0]["engine_a"] == "alphamelts"
    assert rows[0]["engine_b"] == "thermoengine"
    assert rows[0]["delta_log10_a_minus_b"] == pytest.approx(1.0)
    swapped_cells = [
        EquilibrateCell(
            **{**cells[0].__dict__, "melt_activities": {"SiO2": 1.0}}
        ),
        EquilibrateCell(
            **{**cells[1].__dict__, "melt_activities": {"SiO2": 10.0}}
        ),
    ]
    swapped = pairwise_residuals(swapped_cells)
    # Pair order is alphabetical; swapping values flips the signed dex.
    assert swapped[0]["engine_a"] == "alphamelts"
    assert swapped[0]["delta_log10_a_minus_b"] == pytest.approx(
        -rows[0]["delta_log10_a_minus_b"]
    )


def test_report_renders_from_fixture(tmp_path: Path) -> None:
    report = json.loads(FIXTURE_REPORT.read_text(encoding="utf-8"))
    markdown = render_report_markdown(report)
    assert markdown.startswith("# Binary-pot battery — engine arm")
    assert "cannot pass or fail" in markdown
    assert "descriptive magnitude band only" in markdown
    assert "## Refusal matrix (pot × engine)" in markdown
    assert "## Per-pot residual tables" in markdown
    assert "## Twenty largest in-envelope residuals" in markdown
    assert "`sio2_al2o3_50_50`" in markdown
    assert "large_1_to_2_dex" in markdown
    json_path, md_path = write_reports(report, tmp_path)
    assert json_path.name == "binary-pot-engine-arm.json"
    assert md_path.read_text(encoding="utf-8") == markdown


def test_extract_reads_vaporock_full_speciation_when_pressures_blank() -> None:
    activities, pressures, invalid_pressures = extract_reported_quantities(
        SimpleNamespace(
            activity_coefficients={"SiO2": 0.4},
            vapor_pressures_Pa={},
            vaporock_full_speciation_Pa={"Na": 12.0, "SiO": 0.0, "K": 3.5},
        )
    )
    assert activities == {"SiO2": 0.4}
    assert pressures == {"Na": 12.0, "K": 3.5}
    assert invalid_pressures == ()


def test_extract_preserves_valid_partial_pressures_and_reports_invalid_names() -> None:
    activities, pressures, invalid_pressures = extract_reported_quantities(
        SimpleNamespace(
            activity_coefficients={},
            vapor_pressures_Pa={"Na": 20000.0, "Na2": float("nan")},
        )
    )

    assert activities == {}
    assert pressures == {"Na": 20000.0}
    assert invalid_pressures == ("Na2",)


def test_alphamelts_cell_passes_isothermal_subprocess_run_mode() -> None:
    pot = BinaryPot(
        pot_id="fixture_pot",
        kato_1993_table4_system="CaO-Al2O3-SiO2",
        why="fixture",
        composition_wt_pct={"SiO2": 50.0, "CaO": 25.0, "Al2O3": 25.0},
    )
    po2 = Po2Request(mode=PO2_NOT_AN_INPUT, po2_bar=None)
    captured: dict[str, object] = {}

    class _SubprocessBackend:
        _mode = "subprocess"

        def equilibrate(self, fO2_log=None, redox_mode=None, **kwargs):
            captured.update(kwargs)
            captured["fO2_log"] = fO2_log
            captured["redox_mode"] = redox_mode
            return SimpleNamespace(
                status="ok",
                diagnostics={},
                warnings=[],
                activity_coefficients={"SiO2": 0.5},
                vapor_pressures_Pa={"Na": 1.0},
                liquid_fraction=1.0,
                phase_assemblage_available=True,
            )

    handle = EngineHandle(
        name="alphamelts",
        backend=_SubprocessBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    cell = equilibrate_cell(handle, pot, temperature_K=1500.0, po2=po2)
    assert cell.status == "ok"
    assert captured["subprocess_run_mode"] == "isothermal"
    assert captured["fO2_log"] is None
    assert captured["redox_mode"] == PO2_NOT_AN_INPUT
    assert captured["pressure_bar"] == 1.0
    assert cell.melt_activities == {"SiO2": 0.5}
    assert cell.gas_partial_pressures_Pa == {"Na": 1.0}
    assert handle.available is True


def test_psat_without_fo2_on_fe_melt_keeps_green_scorer_request() -> None:
    from decimal import Decimal

    from simulator.battery.enums import AmountBasis, Engine, Quantity
    from simulator.battery.records import Composition
    from simulator.battery.score import _oxygen_input_request
    from tests.battery.factories import psat_identity

    composition = Composition(
        "review pin",
        (("FeO", Decimal("0.2")), ("SiO2", Decimal("0.8"))),
        AmountBasis.MOLE_FRACTION,
    )
    notices = []
    request = _oxygen_input_request(
        engine=Engine.THERMOENGINE,
        channel="review pin",
        sources=(),
        identity=psat_identity("Na"),
        requested=None,
        quantity=Quantity.P_SAT,
        composition_value=composition,
        input_notices=notices,
    )

    assert isinstance(request, Po2Request)
    assert request.mode == PO2_NOT_AN_INPUT
    assert request.po2_bar is None


def test_multivalent_not_an_input_keeps_alphamelts_intrinsic_refusal() -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    omitted = object()
    received: list[tuple[float | None, object]] = []

    class _RecordingAlphaMELTSBackend(AlphaMELTSBackend):
        def equilibrate(
            self,
            temperature_C,
            composition_kg=None,
            fO2_log=None,
            pressure_bar=1.0e-6,
            *,
            composition_mol=None,
            composition_mol_by_account=None,
            species_formula_registry=None,
            redox_mode=omitted,
            subprocess_run_mode=None,
            **kwargs,
        ):
            received.append((fO2_log, redox_mode))
            forwarded = dict(kwargs)
            if redox_mode is not omitted:
                forwarded["redox_mode"] = redox_mode
            return super().equilibrate(
                temperature_C=temperature_C,
                composition_kg=composition_kg,
                composition_mol=composition_mol,
                composition_mol_by_account=composition_mol_by_account,
                species_formula_registry=species_formula_registry,
                fO2_log=fO2_log,
                pressure_bar=pressure_bar,
                subprocess_run_mode=subprocess_run_mode,
                **forwarded,
            )

    pot = BinaryPot(
        pot_id="feo_psat",
        kato_1993_table4_system="FeO-SiO2",
        why="Fe-bearing p_sat with no printed oxygen potential",
        composition_wt_pct={"FeO": 20.0, "SiO2": 80.0},
    )
    backend = _RecordingAlphaMELTSBackend()
    handle = EngineHandle(
        name="alphamelts",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1673.15,
        po2=Po2Request(mode=PO2_NOT_AN_INPUT, po2_bar=None),
        isolated=False,
        timeout_s=2.0,
    )

    assert received == [(None, omitted)], {
        "received": received,
        "status": cell.status,
        "refusal_reason": cell.refusal_reason,
        "engine_reason": cell.engine_reason,
    }
    assert cell.status == "refusal"
    assert "intrinsic closed-system fO2" in (cell.engine_reason or "")


@pytest.mark.parametrize(
    "oxide",
    ("FeO", "Fe2O3", "TiO2", "Cr2O3", "MnO", "FeOT"),
)
def test_backend_owned_multivalent_rule_keeps_pinned_results(oxide: str) -> None:
    from simulator.melt_backend.alphamelts import MELTS_OXIDE_ALIASES
    from simulator.melt_backend.base import multivalent_components

    composition = {oxide: 1.0, "SiO2": 0.0}
    expected = (oxide,)

    assert multivalent_components(
        composition,
        oxide_aliases=MELTS_OXIDE_ALIASES,
    ) == expected
    assert multivalent_components(
        SimpleNamespace(components=tuple(composition.items())),
        oxide_aliases=MELTS_OXIDE_ALIASES,
    ) == expected


@pytest.mark.parametrize(
    "redox_oxide",
    ("FeO", "Fe2O3", "TiO2", "Cr2O3", "MnO"),
)
def test_not_an_input_refusal_stays_at_backend_boundary_for_multivalent_cell(
    monkeypatch,
    redox_oxide: str,
) -> None:
    from engines.domain_reason import OutOfDomainReason
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.melt_backend.base import EquilibriumResult

    composition_kg = {"SiO2": 0.5, "CaO": 0.4, redox_oxide: 0.1}
    backend = AlphaMELTSBackend()
    backend._mode = "subprocess"
    transport_calls: list[dict[str, object]] = []

    def fake_transport(*args, **kwargs):
        transport_calls.append(kwargs)
        return EquilibriumResult(
            status="ok",
            liquid_fraction=1.0,
            activity_coefficients={"SiO2": 0.5},
        )

    monkeypatch.setattr(backend, "_equilibrate_subprocess", fake_transport)
    monkeypatch.setattr(backend, "_domain_gate", lambda *_args, **_kwargs: None)

    direct = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg=composition_kg,
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode=PO2_NOT_AN_INPUT,
        subprocess_run_mode="isothermal",
    )

    pot = BinaryPot(
        pot_id=f"redox_{redox_oxide}",
        kato_1993_table4_system="SiO2-CaO-redox oxide",
        why="multivalent redox-mode refusal fixture",
        composition_wt_pct={key: value * 100.0 for key, value in composition_kg.items()},
    )
    handle = EngineHandle(
        name="alphamelts",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1673.15,
        po2=Po2Request(mode=PO2_NOT_AN_INPUT, po2_bar=None),
        isolated=False,
        timeout_s=2.0,
    )

    assert direct.status == "out_of_domain"
    assert direct.diagnostics["backend_status_reason"] == (
        OutOfDomainReason.INVALID_INPUT.value
    )
    assert cell.status == "refusal"
    assert cell.engine_status == "ValueError"
    assert "intrinsic closed-system fO2" in (cell.engine_reason or "")
    assert transport_calls == []


def test_domain_exception_does_not_kill_engine_handle() -> None:
    pot = BinaryPot(
        pot_id="fixture_pot",
        kato_1993_table4_system="Al2O3-SiO2",
        why="fixture",
        composition_wt_pct={"SiO2": 50.0, "Al2O3": 50.0},
    )
    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)

    class _DomainBackend:
        closed = False

        def close(self) -> None:
            self.closed = True

        def equilibrate(self, **kwargs):
            raise RuntimeError(
                "fo2_requires_iron: ThermoEngine cannot impose absolute fO2"
            )

    backend = _DomainBackend()
    handle = EngineHandle(
        name="thermoengine",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    cell = equilibrate_cell(handle, pot, temperature_K=1500.0, po2=po2)
    assert cell.status == "refusal"
    assert handle.available is True
    assert handle.backend is backend
    assert backend.closed is False


def test_battery_engine_names_match_backends_py_surface() -> None:
    assert BATTERY_ENGINE_NAMES[:6] == (
        "internal-analytical",
        "alphamelts",
        "thermoengine",
        "vaporock",
        "magemin",
        "cached-real",
    )
    assert BATTERY_ENGINE_NAMES[-len(OPENIMCC_ENGINE_NAMES):] == OPENIMCC_ENGINE_NAMES


def test_openimcc_invalid_cell_refusal_uses_loaded_backend_model_id() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_OXYGEN_BALANCE_EFFUSION,
    )

    handle = open_battery_engine("openimcc")
    assert handle.available, handle.unavailable_reason
    backend = handle.backend
    assert backend is not None

    cell = equilibrate_cell(
        handle,
        BinaryPot(
            pot_id="invalid-cell-model-id",
            kato_1993_table4_system=None,
            why="identity refusal test",
            composition_wt_pct={"K2O": 43.94, "SiO2": 56.06},
        ),
        temperature_K=1933.0,
        po2=Po2Request(
            mode=PO2_OXYGEN_BALANCE_EFFUSION,
            po2_bar=None,
            cell_material="Pt",
        ),
        isolated=False,
    )

    assert cell.status == "refusal"
    assert cell.refusal_reason == "oxygen_balance_cell_material_invalid"
    assert cell.as_payload()["model_id"] == backend.model_id


def test_crash_serializer_uses_loaded_backend_model_id() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        ARM_HEADLINE,
        _crash_cell_from_returncode,
    )

    handle = open_battery_engine("openimcc")
    assert handle.available, handle.unavailable_reason
    backend = handle.backend
    assert backend is not None
    pot = BinaryPot(
        pot_id="crash-model-id",
        kato_1993_table4_system=None,
        why="identity crash test",
        composition_wt_pct={"K2O": 43.94, "SiO2": 56.06},
    )

    cell = _crash_cell_from_returncode(
        handle=handle,
        pot=pot,
        temperature_K=1933.0,
        po2=Po2Request(mode="commanded", po2_bar=1.0e-9),
        wall0=time.perf_counter(),
        cpu0=time.process_time(),
        hostname="test",
        returncode=1,
        timed_out=False,
        stderr="synthetic crash",
        arm=ARM_HEADLINE,
        notices=(),
        authority=None,
        certified_band=None,
    )

    assert cell.status == "refusal"
    assert cell.model_id == backend.model_id


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected_reason"),
    [
        (-6, "AlphaMELTS aborted", "SIGABRT (returncode -6): AlphaMELTS aborted"),
        (-6, "", "SIGABRT (returncode -6)"),
        (1, "synthetic crash", "isolated worker exit_code=1: synthetic crash"),
    ],
)
def test_crash_cell_preserves_existing_reason_and_signal_stderr(
    returncode: int, stderr: str, expected_reason: str
) -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        ARM_HEADLINE,
        _crash_cell_from_returncode,
    )

    handle = EngineHandle(
        name="alphamelts", backend=None, available=False,
        unavailable_reason="test", takes_fo2=True, supports_intrinsic_fo2=False,
    )
    cell = _crash_cell_from_returncode(
        handle=handle,
        pot=BinaryPot(
            pot_id="stderr-crash",
            kato_1993_table4_system=None,
            why="stderr retention test",
            composition_wt_pct={"SiO2": 100.0},
        ),
        temperature_K=1700.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        wall0=time.perf_counter(),
        cpu0=time.process_time(),
        hostname="test",
        returncode=returncode,
        timed_out=False,
        stderr=stderr,
        arm=ARM_HEADLINE,
        notices=(),
        authority=None,
        certified_band=None,
    )

    assert cell.refusal_reason == REFUSAL_ENGINE_CRASH
    assert cell.engine_reason == expected_reason


def test_signal_crash_stderr_is_bounded_to_4000_characters() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        ARM_HEADLINE,
        _crash_cell_from_returncode,
    )

    stderr = "prefix" + "x" * 5000 + "tail"
    handle = EngineHandle(
        name="alphamelts", backend=None, available=False,
        unavailable_reason="test", takes_fo2=True, supports_intrinsic_fo2=False,
    )
    cell = _crash_cell_from_returncode(
        handle=handle,
        pot=BinaryPot(
            pot_id="bounded-stderr-crash",
            kato_1993_table4_system=None,
            why="stderr bound test",
            composition_wt_pct={"SiO2": 100.0},
        ),
        temperature_K=1700.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        wall0=time.perf_counter(),
        cpu0=time.process_time(),
        hostname="test",
        returncode=-6,
        timed_out=False,
        stderr=stderr,
        arm=ARM_HEADLINE,
        notices=(),
        authority=None,
        certified_band=None,
    )

    assert cell.engine_reason.endswith("x" * 3996 + "tail")
    assert len(cell.engine_reason.rsplit(": ", 1)[1]) == 4000


def test_handle_without_backend_has_no_model_id() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import _handle_model_id

    handle = EngineHandle(
        name="openimcc",
        backend=None,
        available=False,
        unavailable_reason="engine is unavailable",
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )

    assert _handle_model_id(handle) is None


def _ok_cell(
    *,
    engine: str,
    gas: dict[str, float],
    activities: dict[str, float] | None = None,
    po2: Po2Request | None = None,
    temperature_K: float = 1700.0,
    vapor_pressures_source: dict[str, str] | None = None,
    vapor_pressure_backend_status: str | None = None,
    vapor_pressure_backend_status_reason: str | None = None,
    authoritative_for_requested_vapor_pressure: bool | None = None,
) -> EquilibrateCell:
    return EquilibrateCell(
        pot_id="feo_mgo_sio2_30_20_50",
        engine=engine,
        temperature_K=temperature_K,
        po2=po2 or Po2Request(mode="engine_default", po2_bar=None),
        status="ok",
        refusal_reason=None,
        engine_status="ok",
        engine_reason=None,
        melt_activities=dict(activities or {}),
        gas_partial_pressures_Pa=dict(gas),
        liquid_fraction=1.0,
        wall_s=0.0,
        cpu_s=0.0,
        hostname="test",
        vapor_pressures_source=dict(vapor_pressures_source or {}),
        vapor_pressure_backend_status=vapor_pressure_backend_status,
        vapor_pressure_backend_status_reason=vapor_pressure_backend_status_reason,
        authoritative_for_requested_vapor_pressure=(
            authoritative_for_requested_vapor_pressure
        ),
    )


_ISOLATED_CHILD_DISCLOSURE = {
    "law_id": "Fe:test-law",
    "provenance": "isolated child measurement",
    "authority": "extrapolated",
    "certified_band_K": None,
    "anchor_gaps_dex": {},
    "closer": "",
    "certification_route": [],
    "evaluation_count": 1,
}


def test_floor_value_is_typed_refusal_not_residual() -> None:
    floor_fill = MELT_DISSOCIATION_PO2_MIN_BAR
    floor_exploded = 4.527934710618984e20
    physical = 7.318136019588876e-12

    assert (
        classify_reported_value(
            floor_fill, quantity=QUANTITY_PRESSURE, engine="thermoengine"
        )
        is None
    )
    fill_refusal = classify_reported_value(
        floor_fill,
        quantity=QUANTITY_PRESSURE,
        engine="thermoengine",
        source_label=_FLOOR_INVERSION_REASON,
    )
    assert fill_refusal is not None
    assert fill_refusal["reason"] == REFUSAL_VALUE_IS_FLOOR
    assert fill_refusal["engine"] == "thermoengine"
    assert fill_refusal["floor_value"] == floor_fill
    assert fill_refusal["reported_value"] == floor_fill

    exploded_refusal = classify_reported_value(
        floor_exploded, quantity=QUANTITY_PRESSURE, engine="thermoengine"
    )
    assert exploded_refusal is not None
    assert exploded_refusal["reason"] == REFUSAL_VALUE_IS_FLOOR
    assert exploded_refusal["floor_value"] == MELT_DISSOCIATION_PO2_MIN_BAR
    assert exploded_refusal["reported_value"] == floor_exploded
    assert floor_exploded >= CATALOG_PHYSICAL_PRESSURE_CEILING_PA

    assert (
        classify_reported_value(
            physical, quantity=QUANTITY_PRESSURE, engine="alphamelts"
        )
        is None
    )

    synthetic = SimpleNamespace(
        activity_coefficients={"SiO2": 0.75},
        vapor_pressures_Pa={"Si": floor_fill, "SiO": 0.013},
        vaporock_full_speciation_Pa=None,
    )
    activities, pressures, invalid_pressures = extract_reported_quantities(synthetic)
    assert activities == {"SiO2": 0.75}
    assert pressures["Si"] == floor_fill
    assert pressures["SiO"] == pytest.approx(0.013)
    assert invalid_pressures == ()

    _speciation_builtin = {
        "Si": "builtin_authoritative:standard_reaction_term",
        "SiO": "builtin_authoritative:standard_reaction_term",
    }
    floor_cell = _ok_cell(
        engine="thermoengine",
        gas={"Si": floor_fill, "SiO": 0.013},
        vapor_pressures_source={
            "Si": _FLOOR_INVERSION_REASON,
            "SiO": "builtin_authoritative:standard_reaction_term",
        },
    )
    partner = _ok_cell(
        engine="alphamelts",
        gas={"Si": physical, "SiO": 0.0087},
        vapor_pressures_source=_speciation_builtin,
    )
    exploded_cell = _ok_cell(
        engine="thermoengine",
        gas={"Si": floor_exploded, "SiO": 0.013},
        vapor_pressures_source=_speciation_builtin,
    )
    vaporock = _ok_cell(
        engine="vaporock",
        gas={"Si": 9.540668602825991e-12, "SiO": 0.0127},
        vapor_pressures_source={"Si": "vaporock", "SiO": "vaporock"},
    )

    fill_rows = pairwise_residuals([floor_cell, partner])
    assert all(row["species"] != "Si" for row in fill_rows)
    assert any(row["species"] == "SiO" for row in fill_rows)

    exploded_rows = pairwise_residuals([exploded_cell, partner, vaporock])
    assert all(
        "thermoengine" not in (row["engine_a"], row["engine_b"])
        for row in exploded_rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    )
    assert any(
        row["species"] == "Si"
        and {row["engine_a"], row["engine_b"]} == {"alphamelts", "vaporock"}
        for row in exploded_rows
    )
    assert any(row["species"] == "SiO" for row in exploded_rows)

    refusals = collect_floor_refusals([floor_cell, exploded_cell, partner])
    assert {row["reason"] for row in refusals} == {REFUSAL_VALUE_IS_FLOOR}
    assert {row["engine"] for row in refusals} == {"thermoengine"}
    assert {row["species"] for row in refusals} == {"Si"}
    assert {row["floor_value"] for row in refusals} == {MELT_DISSOCIATION_PO2_MIN_BAR}

    rebuilt = recompute_residuals_from_report(
        {
            "pots": [
                {
                    "pot_id": "feo_mgo_sio2_30_20_50",
                    "kato_1993_table4_system": "FeO-MgO-SiO2",
                    "why": "fixture",
                    "composition_wt_pct": {
                        "FeO": 30.0,
                        "MgO": 20.0,
                        "SiO2": 50.0,
                    },
                }
            ],
            "cells": [
                floor_cell.as_payload(),
                exploded_cell.as_payload(),
                partner.as_payload(),
                vaporock.as_payload(),
            ],
        }
    )
    assert rebuilt["n_floor_refusals"] == 2
    assert all(
        "thermoengine" not in (row["engine_a"], row["engine_b"])
        for row in rebuilt["largest_in_envelope_residuals"]
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    )


def test_floor_labelled_subceiling_pressure_is_refused() -> None:
    """M05 confirm: floor provenance, not magnitude, refuses a 1 Pa source."""

    labelled = classify_reported_value(
        1.0,
        quantity=QUANTITY_PRESSURE,
        engine="thermoengine",
        source_label=_FLOOR_INVERSION_REASON,
    )
    assert labelled is not None
    assert labelled["reason"] == REFUSAL_VALUE_IS_FLOOR
    assert labelled["reported_value"] == 1.0

    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    floor_one = _ok_cell(
        engine="thermoengine",
        gas={"Si": 1.0},
        po2=po2,
        vapor_pressures_source={"Si": _FLOOR_INVERSION_REASON},
    )
    physical_tenth = _ok_cell(
        engine="alphamelts",
        gas={"Si": 0.1},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    rows = pairwise_residuals([floor_one, physical_tenth])
    assert all(row["species"] != "Si" for row in rows)
    refusals = collect_floor_refusals([floor_one, physical_tenth])
    assert {row["engine"] for row in refusals} == {"thermoengine"}
    assert {row["species"] for row in refusals} == {"Si"}
    assert {row["reported_value"] for row in refusals} == {1.0}

    tiny = classify_reported_value(
        1.0e-30, quantity=QUANTITY_PRESSURE, engine="alphamelts"
    )
    converted = classify_reported_value(
        1.0e-25, quantity=QUANTITY_PRESSURE, engine="alphamelts"
    )
    assert tiny is None
    assert converted is None
    physical_tiny = _ok_cell(
        engine="thermoengine",
        gas={"Si": 1.0e-30},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    physical_peer = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.0e-29},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    tiny_rows = pairwise_residuals([physical_tiny, physical_peer])
    si_tiny = [
        row
        for row in tiny_rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    ]
    assert len(si_tiny) == 1
    assert si_tiny[0]["engine_a"] == "alphamelts"
    assert si_tiny[0]["engine_b"] == "thermoengine"
    assert si_tiny[0]["delta_log10_a_minus_b"] == pytest.approx(1.0)
    converted_cell = _ok_cell(
        engine="thermoengine",
        gas={"Si": 1.0e-25},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    converted_peer = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.0e-24},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    converted_rows = pairwise_residuals([converted_cell, converted_peer])
    si_converted = [
        row
        for row in converted_rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    ]
    assert len(si_converted) == 1
    assert si_converted[0]["delta_log10_a_minus_b"] == pytest.approx(1.0)


def test_ordinary_sub_pascal_pressure_still_scores() -> None:
    """M05 control: unlabelled 1 Pa vs 0.1 Pa remains a 1 dex residual."""

    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    one = _ok_cell(
        engine="thermoengine",
        gas={"Si": 1.0},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    tenth = _ok_cell(
        engine="alphamelts",
        gas={"Si": 0.1},
        po2=po2,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    rows = pairwise_residuals([one, tenth])
    si_rows = [
        row
        for row in rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    ]
    assert len(si_rows) == 1
    assert si_rows[0]["engine_a"] == "alphamelts"
    assert si_rows[0]["engine_b"] == "thermoengine"
    assert si_rows[0]["delta_log10_a_minus_b"] == pytest.approx(-1.0)
    assert collect_floor_refusals([one, tenth]) == []


def test_fallback_vs_speciation_finding_class_reads_engine_flags() -> None:
    """Null hypothesis: the fallback is flagged; the harness must read it."""

    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    thermoengine = _ok_cell(
        engine="thermoengine",
        gas={"Si": 0.005055980955421236, "Mg": 85017.20906779557},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
            "Mg": "antoine_fallback_from_vaporock:legacy_pure_component_estimate",
        },
        vapor_pressure_backend_status="fallback",
        vapor_pressure_backend_status_reason="vaporock_to_antoine_fallback",
        authoritative_for_requested_vapor_pressure=False,
    )
    alphamelts = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.5412127415317158e-15, "Mg": 1.5650644335189703e-5},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
            "Mg": "builtin_authoritative:gas_standard_fugacity",
        },
    )
    vaporock = _ok_cell(
        engine="vaporock",
        gas={"Si": 2.6888346520180887e-15, "Mg": 1.077023000421466e-5},
        po2=po2,
        temperature_K=1600.0,
    )
    unflagged = _ok_cell(
        engine="thermoengine",
        gas={"Si": 0.005055980955421236, "Mg": 85017.20906779557},
        po2=po2,
        temperature_K=1600.0,
    )

    flagged = SimpleNamespace(
        activity_coefficients={"SiO2": 0.4},
        vapor_pressures_Pa={"Si": 0.005, "Mg": 85017.0},
        vaporock_full_speciation_Pa=None,
        vapor_pressures_source={
            "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
            "Mg": "antoine_fallback_from_vaporock:legacy_pure_component_estimate",
        },
        diagnostics={
            "vapor_pressure_backend_status": "fallback",
            "vapor_pressure_backend_status_reason": "vaporock_to_antoine_fallback",
            "authoritative_for_requested_vapor_pressure": False,
        },
    )
    authority = extract_vapor_authority(flagged)
    assert authority["vapor_pressure_backend_status"] == "fallback"
    assert authority["authoritative_for_requested_vapor_pressure"] is False
    assert authority["vapor_pressures_source"]["Si"].startswith(
        "antoine_fallback_from_vaporock"
    )

    assert (
        vapor_authority_kind(
            thermoengine.as_payload(), species="Si", quantity=QUANTITY_PRESSURE
        )
        == "fallback"
    )
    assert (
        vapor_authority_kind(
            alphamelts.as_payload(), species="Si", quantity=QUANTITY_PRESSURE
        )
        == "speciation"
    )
    assert (
        vapor_authority_kind(
            vaporock.as_payload(), species="Si", quantity=QUANTITY_PRESSURE
        )
        == "speciation"
    )
    assert (
        vapor_authority_kind(
            unflagged.as_payload(), species="Si", quantity=QUANTITY_PRESSURE
        )
        is None
    )

    assert (
        finding_class_for_pair(
            thermoengine.as_payload(),
            alphamelts.as_payload(),
            species="Si",
            quantity=QUANTITY_PRESSURE,
        )
        == FINDING_CLASS_FALLBACK_VS_SPECIATION
    )
    assert (
        finding_class_for_pair(
            alphamelts.as_payload(),
            vaporock.as_payload(),
            species="Si",
            quantity=QUANTITY_PRESSURE,
        )
        is None
    )
    assert (
        finding_class_for_pair(
            unflagged.as_payload(),
            vaporock.as_payload(),
            species="Si",
            quantity=QUANTITY_PRESSURE,
        )
        is None
    )

    rows = pairwise_residuals([thermoengine, alphamelts, vaporock])
    si_rows = [
        row
        for row in rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    ]
    assert si_rows
    te_pairs = [
        row
        for row in si_rows
        if "thermoengine" in (row["engine_a"], row["engine_b"])
    ]
    assert te_pairs == []
    am_vr = [
        row
        for row in si_rows
        if {row["engine_a"], row["engine_b"]} == {"alphamelts", "vaporock"}
    ]
    assert am_vr
    assert all(row["finding_class"] is None for row in am_vr)
    missing_rows = pairwise_residuals([unflagged, alphamelts])
    assert all(
        row["quantity"] != QUANTITY_PRESSURE
        for row in missing_rows
    )

    captured: dict[str, object] = {}

    class _FlaggedBackend:
        def equilibrate(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                status="ok",
                diagnostics={
                    "vapor_pressure_backend_status": "fallback",
                    "vapor_pressure_backend_status_reason": (
                        "vaporock_to_antoine_fallback"
                    ),
                    "authoritative_for_requested_vapor_pressure": False,
                },
                warnings=[],
                activity_coefficients={"SiO2": 0.4},
                vapor_pressures_Pa={"Si": 0.005, "Mg": 85017.0},
                vapor_pressures_source={
                    "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
                    "Mg": "antoine_fallback_from_vaporock:legacy_pure_component_estimate",
                },
                liquid_fraction=1.0,
                phase_assemblage_available=True,
            )

    handle = EngineHandle(
        name="thermoengine",
        backend=_FlaggedBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    pot = BinaryPot(
        pot_id="feo_mgo_sio2_30_20_50",
        kato_1993_table4_system="FeO-MgO-SiO2",
        why="fixture",
        composition_wt_pct={"FeO": 30.0, "MgO": 20.0, "SiO2": 50.0},
    )
    cell = equilibrate_cell(handle, pot, temperature_K=1600.0, po2=po2)
    assert cell.status == "ok"
    assert cell.vapor_pressure_backend_status == "fallback"
    assert cell.authoritative_for_requested_vapor_pressure is False
    assert cell.vapor_pressures_source["Si"].startswith(
        "antoine_fallback_from_vaporock"
    )
    assert "vapor_pressures_source" in cell.as_payload()
    assert captured["temperature_C"] == pytest.approx(1326.85)

    rebuilt = recompute_residuals_from_report(
        {
            "pots": [
                {
                    "pot_id": "feo_mgo_sio2_30_20_50",
                    "kato_1993_table4_system": "FeO-MgO-SiO2",
                    "why": "fixture",
                    "composition_wt_pct": {
                        "FeO": 30.0,
                        "MgO": 20.0,
                        "SiO2": 50.0,
                    },
                }
            ],
            "cells": [
                thermoengine.as_payload(),
                alphamelts.as_payload(),
                vaporock.as_payload(),
            ],
        }
    )
    assert rebuilt["n_fallback_vs_speciation"] == 0
    assert all(
        row.get("finding_class") != FINDING_CLASS_FALLBACK_VS_SPECIATION
        for row in rebuilt["largest_in_envelope_residuals"]
    )
    fixture = json.loads(FIXTURE_REPORT.read_text(encoding="utf-8"))
    markdown = render_report_markdown(recompute_residuals_from_report(fixture))
    assert "finding_class" in markdown
    assert FINDING_CLASS_FALLBACK_VS_SPECIATION in markdown or (
        "fallback vs speciation" in markdown
    )


def test_fallback_and_missing_authority_excluded_from_speciation_ranking() -> None:
    """M02 confirm: 12-dex fallback and unflagged pairs must not rank."""

    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    fallback = _ok_cell(
        engine="thermoengine",
        gas={"Si": 0.005055980955421236},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
        },
        vapor_pressure_backend_status="fallback",
        vapor_pressure_backend_status_reason="vaporock_to_antoine_fallback",
        authoritative_for_requested_vapor_pressure=False,
    )
    speciation = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.5412127415317158e-15},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    unflagged = _ok_cell(
        engine="thermoengine",
        gas={"Si": 0.005055980955421236},
        po2=po2,
        temperature_K=1600.0,
    )
    below_ceiling = _ok_cell(
        engine="thermoengine",
        gas={"Si": 1.0},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
        },
        vapor_pressure_backend_status="fallback",
    )
    below_ceiling_peer = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.0e-12},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )

    assert (
        finding_class_for_pair(
            fallback.as_payload(),
            speciation.as_payload(),
            species="Si",
            quantity=QUANTITY_PRESSURE,
        )
        == FINDING_CLASS_FALLBACK_VS_SPECIATION
    )
    assert (
        finding_class_for_pair(
            unflagged.as_payload(),
            speciation.as_payload(),
            species="Si",
            quantity=QUANTITY_PRESSURE,
        )
        is None
    )
    assert vapor_authority_kind(
        unflagged.as_payload(), species="Si", quantity=QUANTITY_PRESSURE
    ) is None

    flagged_rows = pairwise_residuals([fallback, speciation])
    missing_rows = pairwise_residuals([unflagged, speciation])
    dex12_rows = pairwise_residuals([below_ceiling, below_ceiling_peer])
    assert flagged_rows == []
    assert missing_rows == []
    assert dex12_rows == []
    assert fallback.gas_partial_pressures_Pa["Si"] == 0.005055980955421236
    assert unflagged.gas_partial_pressures_Pa["Si"] == 0.005055980955421236


def test_like_for_like_speciation_pressure_residual_still_ranks() -> None:
    """M02 control: alphamelts vs vaporock speciation still produces a residual."""

    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    alphamelts = _ok_cell(
        engine="alphamelts",
        gas={"Si": 1.5412127415317158e-15},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "builtin_authoritative:standard_reaction_term",
        },
    )
    vaporock = _ok_cell(
        engine="vaporock",
        gas={"Si": 2.6888346520180887e-15},
        po2=po2,
        temperature_K=1600.0,
    )
    rows = pairwise_residuals([alphamelts, vaporock])
    si_rows = [
        row
        for row in rows
        if row["species"] == "Si" and row["quantity"] == QUANTITY_PRESSURE
    ]
    assert len(si_rows) == 1
    assert si_rows[0]["finding_class"] is None
    assert si_rows[0]["delta_log10_a_minus_b"] == pytest.approx(
        residual_log10(
            alphamelts.gas_partial_pressures_Pa["Si"],
            vaporock.gas_partial_pressures_Pa["Si"],
        )
    )


def test_equilibrate_cell_payload_round_trip_keeps_flags() -> None:
    po2 = Po2Request(mode="commanded", po2_bar=1.0e-8)
    flagged = _ok_cell(
        engine="thermoengine",
        gas={"Si": 0.005, "Mg": 85017.0},
        po2=po2,
        temperature_K=1600.0,
        vapor_pressures_source={
            "Si": "antoine_fallback_from_vaporock:standard_reaction_term",
            "Mg": "antoine_fallback_from_vaporock:legacy_pure_component_estimate",
        },
        vapor_pressure_backend_status="fallback",
        vapor_pressure_backend_status_reason="vaporock_to_antoine_fallback",
        authoritative_for_requested_vapor_pressure=False,
    )
    projected = EquilibrateCell(
        pot_id="kambayashi_1985_feto_p2o5_s01",
        engine="magemin",
        temperature_K=1643.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        status="refusal",
        refusal_reason=REFUSAL_COMPOSITION_PROJECTED,
        engine_status="out_of_domain",
        engine_reason="dropped P2O5 (mass_fraction=0.0154881)",
        melt_activities={},
        gas_partial_pressures_Pa={},
        liquid_fraction=None,
        wall_s=0.2,
        cpu_s=0.0,
        hostname="test",
        invalid_gas_partial_pressure_components=("Na2",),
    )
    for cell in (flagged, projected):
        rebuilt = EquilibrateCell.from_payload(cell.as_payload())
        assert rebuilt.as_payload() == cell.as_payload()
    assert rebuilt.refusal_reason == REFUSAL_COMPOSITION_PROJECTED
    assert flagged.as_payload()["vapor_pressure_backend_status"] == "fallback"
    assert EquilibrateCell.from_payload(flagged.as_payload()).vapor_pressures_source[
        "Si"
    ].startswith("antoine_fallback_from_vaporock")


def test_equilibrate_cell_payload_shape_includes_activity_metadata() -> None:
    payload = _ok_cell(engine="internal-analytical", gas={}).as_payload()
    assert set(payload) == {
        "pot_id",
        "engine",
        "temperature_K",
        "po2",
        "status",
        "refusal_reason",
        "engine_status",
        "engine_reason",
        "engine_annotation",
        "melt_activities",
        "melt_activity_coefficients",
        "melt_activity_coefficient_details",
        "activities_standard_state",
        "gas_partial_pressures_Pa",
        "invalid_gas_partial_pressure_components",
        "liquid_fraction",
        "wall_s",
        "cpu_s",
        "hostname",
        "vapor_pressures_source",
        "vapor_pressure_backend_status",
        "vapor_pressure_backend_status_reason",
        "authoritative_for_requested_vapor_pressure",
        "arm",
        "notices",
        "authority",
        "certified_band",
        "exit_signal",
        "exit_code",
        "model_id",
        "liquid_composition_wt_pct",
        "fe_redox_split",
        "backend_failure_disposition",
    }


def test_equilibrate_cell_copies_liquid_composition_and_fe_redox_split() -> None:
    # Recorded ThermoEngine split shape: FeO 9 wt% and Fe2O3 1 wt%, plus Fe3Fet_Liq.
    class _Backend:
        def equilibrate(self, **_kwargs):
            return SimpleNamespace(
                status="ok",
                diagnostics={},
                warnings=[],
                activity_coefficients={},
                vapor_pressures_Pa={},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={
                    "SiO2": 50.0,
                    "FeO": 9.0,
                    "Fe2O3": 1.0,
                    "bad": float("nan"),
                },
                fe_redox_split={
                    "FeO_wt_pct": 9.0,
                    "Fe2O3_wt_pct": 1.0,
                    "Fe3Fet_Liq": 0.1,
                },
            )

    handle = EngineHandle(
        name="thermoengine",
        backend=_Backend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    pot = BinaryPot(
        pot_id="fe-split",
        kato_1993_table4_system=None,
        why="copy the engine ferric split onto the cell",
        composition_wt_pct={"SiO2": 50.0, "FeO": 9.0, "Fe2O3": 1.0},
    )
    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1673.15,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        isolated=False,
        qualification=False,
    )
    assert cell.status == "ok"
    assert cell.liquid_composition_wt_pct == {"SiO2": 50.0, "FeO": 9.0, "Fe2O3": 1.0}
    assert cell.fe_redox_split == {
        "FeO_wt_pct": 9.0,
        "Fe2O3_wt_pct": 1.0,
        "Fe3Fet_Liq": 0.1,
    }
    rebuilt = EquilibrateCell.from_payload(cell.as_payload())
    assert rebuilt.fe_redox_split == cell.fe_redox_split
    assert rebuilt.liquid_composition_wt_pct == cell.liquid_composition_wt_pct
    legacy = EquilibrateCell.from_payload({"pot_id": "legacy", "engine": "alphamelts"})
    assert legacy.fe_redox_split == {}
    assert legacy.liquid_composition_wt_pct == {}


def test_openimcc_cell_round_trips_through_harness() -> None:
    pot = BinaryPot(
        pot_id="mgo_sio2_40_60",
        kato_1993_table4_system="MgO-SiO2",
        why="IMCC round-trip fixture",
        composition_wt_pct={"MgO": 40.0, "SiO2": 60.0},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)
    handle = open_battery_engine("openimcc")
    assert handle.available is True
    assert handle.backend is not None
    cell = equilibrate_cell(
        handle, pot, temperature_K=1700.0, po2=po2, isolated=False
    )
    assert cell.engine == "openimcc"
    assert cell.model_id == handle.backend.model_id
    if cell.status == "ok":
        assert cell.melt_activities
        assert "SiO2" in cell.melt_activities
        assert cell.melt_activities["SiO2"] > 0.0
    else:
        assert cell.refusal_reason is not None
    rebuilt = EquilibrateCell.from_payload(cell.as_payload())
    assert rebuilt.as_payload() == cell.as_payload()
    assert rebuilt.model_id == handle.backend.model_id

def test_openimcc_refuses_species_outside_parent_basis() -> None:
    pot = BinaryPot(
        pot_id="pbo_p2o5",
        kato_1993_table4_system=None,
        why="PbO is not an IMCC parent",
        composition_wt_pct={"PbO": 73.75, "P2O5": 26.25},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)
    handle = open_battery_engine("openimcc")
    cell = equilibrate_cell(
        handle, pot, temperature_K=1573.0, po2=po2, isolated=False
    )
    assert cell.status == "refusal"
    assert cell.refusal_reason is not None
    assert cell.melt_activities == {}
    assert cell.gas_partial_pressures_Pa == {}


def test_qualification_cell_carries_gate_notice_and_extrapolated_authority() -> None:
    pot = BinaryPot(
        pot_id="qual_sio2_20_feo_mgo",
        kato_1993_table4_system="FeO-MgO-SiO2",
        why="qualification SiO2=20",
        composition_wt_pct=scale_feo_mgo_for_sio2(
            20.0, {"FeO": 30.0, "MgO": 20.0, "SiO2": 50.0}
        ),
    )
    assert sum(pot.composition_wt_pct.values()) == pytest.approx(100.0)
    assert pot.composition_wt_pct["SiO2"] == pytest.approx(20.0)
    gate = assess_qualification_gate(pot.composition_wt_pct, 1700.0)
    assert gate["valid"] is True
    assert "silicate_network_band" in gate["failed_constraints"]
    assert gate["authority"] == AUTHORITY_EXTRAPOLATED
    assert gate["certified_band"]["sio2_wt_pct"] == [30.0, 80.0]
    assert gate["certified_band"]["temperature_K"][1] == 1700.0

    po2 = Po2Request(mode="engine_default", po2_bar=None)

    class _OkBackend:
        def equilibrate(self, **kwargs):
            return SimpleNamespace(
                status="ok",
                diagnostics={},
                warnings=[],
                activity_coefficients={"SiO2": 0.2},
                vapor_pressures_Pa={},
                liquid_fraction=1.0,
                phase_assemblage_available=True,
            )

    handle = EngineHandle(
        name="alphamelts",
        backend=_OkBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1700.0,
        po2=po2,
        qualification=True,
        isolated=False,
    )
    assert cell.arm == ARM_QUALIFICATION
    assert cell.authority == AUTHORITY_EXTRAPOLATED
    assert cell.certified_band is not None
    assert cell.certified_band["sio2_wt_pct"] == [30.0, 80.0]
    assert any(notice.get("kind") == "melts_domain_gate" for notice in cell.notices)
    notice = next(n for n in cell.notices if n["kind"] == "melts_domain_gate")
    assert notice["authority"] == AUTHORITY_EXTRAPOLATED
    assert notice["gate_valid"] is True
    assert notice["run_anyway"] is True
    assert cell.status == "ok"
    assert cell.melt_activities["SiO2"] == pytest.approx(0.2)
    rebuilt = EquilibrateCell.from_payload(cell.as_payload())
    assert rebuilt.authority == AUTHORITY_EXTRAPOLATED
    assert rebuilt.certified_band == cell.certified_band
    assert rebuilt.notices == cell.notices


def test_qualification_temperature_below_and_above_published_band() -> None:
    pot = BinaryPot(
        pot_id="feo_mgo_sio2_30_20_50",
        kato_1993_table4_system="FeO-MgO-SiO2",
        why="in-band composition",
        composition_wt_pct={"FeO": 30.0, "MgO": 20.0, "SiO2": 50.0},
    )
    band = melts_certified_band()
    t_min, t_max = band["temperature_K"]
    low = assess_qualification_gate(pot.composition_wt_pct, 1100.0)
    high = assess_qualification_gate(pot.composition_wt_pct, 2600.0)
    in_band = assess_qualification_gate(pot.composition_wt_pct, 1700.0)
    assert t_min == pytest.approx(800.0 + 273.15)
    assert t_max == pytest.approx(1700.0)
    assert 2600.0 > t_max
    assert high["temperature_in_band"] is False
    assert "temperature_range" in high["failed_constraints"]
    assert in_band["temperature_in_band"] is True
    # 1100 K (826.85 C) is above the 800 C subprocess min, so the T gate
    # is valid; 1100/1200 K remain requested qualification points below
    # the engine-arm 1500 K start.
    assert 1100.0 > t_min
    assert low["temperature_in_band"] is True


@pytest.mark.parametrize("sio2_wt_pct", (32.0, 34.0))
def test_qualification_gate_pins_observed_crash_floor_assessment(
    sio2_wt_pct: float,
) -> None:
    from engines.engine_commissioning import assess_engine_commissioning

    composition = scale_feo_mgo_for_sio2(
        sio2_wt_pct,
        {"FeO": 30.0, "MgO": 20.0, "SiO2": 50.0},
    )
    expected = assess_engine_commissioning(
        "alphamelts",
        sio2_wt_pct=sio2_wt_pct,
        temperature_K=1700.0,
    )

    gate = assess_qualification_gate(composition, 1700.0)

    assert gate["below_crash_floor"] is expected.below_crash_floor
    assert gate["certified_band"]["sio2_crash_floor_wt_pct"] == (
        expected.spec.sio2_wt_pct.observed_crash_floor_wt_pct
    )
    assert any("crash floor" in warning for warning in gate["warnings"]) is (
        expected.below_crash_floor
    )


def test_qualification_sio2_sweep_pots_sum_to_100() -> None:
    pots = qualification_sio2_sweep_pots(
        BinaryPot(
            pot_id="feo_mgo_sio2_30_20_50",
            kato_1993_table4_system="FeO-MgO-SiO2",
            why="source",
            composition_wt_pct={"FeO": 30.0, "MgO": 20.0, "SiO2": 50.0},
        )
    )
    assert len(pots) == len(QUALIFICATION_SIO2_SWEEP_WT_PCT)
    for pot, sio2 in zip(pots, QUALIFICATION_SIO2_SWEEP_WT_PCT):
        assert pot.composition_wt_pct["SiO2"] == pytest.approx(sio2)
        assert sum(pot.composition_wt_pct.values()) == pytest.approx(100.0)
        assert "CaO" not in pot.composition_wt_pct
        ratio = pot.composition_wt_pct["FeO"] / pot.composition_wt_pct["MgO"]
        assert ratio == pytest.approx(30.0 / 20.0)


def test_simulated_crash_yields_engine_crash() -> None:
    pot = BinaryPot(
        pot_id="qual_crash",
        kato_1993_table4_system=None,
        why="simulated SIGABRT",
        composition_wt_pct={"SiO2": 20.0, "FeO": 48.0, "MgO": 32.0},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)
    handle = EngineHandle(
        name="alphamelts",
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1700.0,
        po2=po2,
        qualification=True,
        isolated=True,
        simulate_crash="SIGABRT",
        timeout_s=10.0,
    )
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_ENGINE_CRASH
    assert cell.exit_signal == 6  # SIGABRT
    assert cell.exit_code == -6
    assert cell.arm == ARM_QUALIFICATION
    assert cell.authority == AUTHORITY_EXTRAPOLATED
    assert any(notice.get("kind") == "melts_domain_gate" for notice in cell.notices)


def _fake_isolated_cell_bootstrap(
    engine: str,
    engine_settings: Mapping[str, Any] | None = None,
    *,
    initialization_delay_s: float = 0.0,
):
    time.sleep(initialization_delay_s)
    return None, "fake-ready"


def _fake_isolated_cell_handler(_resource, request, _diagnostic_log):
    mode = request.get("simulate_crash")
    if mode == "exit":
        os._exit(73)
    if mode == "grandchild":
        marker = Path(request["why"])
        release_file = marker.with_suffix(".release")
        child_code = "\n".join(
            (
                "import time",
                "from pathlib import Path",
                f"release = Path({str(release_file)!r})",
                f"marker = Path({str(marker)!r})",
                "while not release.exists():",
                "    time.sleep(0.01)",
                "time.sleep(2.5)",
                "marker.write_text('survived')",
            )
        )
        child = subprocess.Popen([sys.executable, "-c", child_code])
        marker.with_suffix(".pid").write_text(str(child.pid))
    if mode == "hang":
        time.sleep(30)
    po2_raw = request["po2"]
    cell = EquilibrateCell(
        pot_id=request["pot_id"],
        engine=request["engine"],
        temperature_K=float(request["temperature_K"]),
        po2=Po2Request(
            mode=po2_raw["mode"],
            po2_bar=po2_raw["po2_bar"],
            cell_material=po2_raw.get("cell_material"),
        ),
        status="ok",
        refusal_reason=None,
        engine_status="ok",
        engine_reason=None,
        melt_activities={},
        gas_partial_pressures_Pa={},
        liquid_fraction=None,
        wall_s=0.0,
        cpu_s=0.0,
        hostname="worker-test",
        arm=request["arm"],
    )
    response = cell.as_payload()
    response["law_disclosures"] = []
    return response


class _InternalAnalyticalBudgetBackend:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    def equilibrate(self, **_kwargs):
        if self.mode == "cpu_hang":
            while True:
                pass
        if self.mode == "idle_then_short_compute":
            time.sleep(6.0)
            cpu_deadline = time.process_time() + 0.4
            while time.process_time() < cpu_deadline:
                pass
        if self.mode == "short_compute":
            cpu_deadline = time.process_time() + 0.025
            while time.process_time() < cpu_deadline:
                pass
        from simulator.melt_backend.base import EquilibriumResult

        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 50.0}},
        )


def _internal_analytical_budget_bootstrap(
    engine: str,
    engine_settings: Mapping[str, Any] | None = None,
    *,
    mode: str,
    cpu_budget_s: float | None,
):
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    if cpu_budget_s is not None:
        battery._INTERNAL_ANALYTICAL_CPU_BUDGET_S = cpu_budget_s
    handle = battery.EngineHandle(
        name="internal-analytical",
        backend=_InternalAnalyticalBudgetBackend(mode),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    return (
        battery._IsolatedCellEngine(handle, engine_settings),
        "internal-analytical-budget-test",
    )


def _install_internal_analytical_budget_worker(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str,
    cpu_budget_s: float | None = 0.1,
):
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    battery._close_isolated_cell_workers()
    monkeypatch.setattr(
        battery,
        "_bootstrap_isolated_cell_engine",
        partial(
            _internal_analytical_budget_bootstrap,
            mode=mode,
            cpu_budget_s=cpu_budget_s,
        ),
    )
    if cpu_budget_s is not None:
        monkeypatch.setattr(
            battery,
            "_INTERNAL_ANALYTICAL_CPU_BUDGET_S",
            cpu_budget_s,
            raising=False,
        )
    return battery


def test_internal_analytical_cpu_budget_refuses_a_cpu_hung_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = _install_internal_analytical_budget_worker(
        monkeypatch, mode="cpu_hang"
    )
    try:
        cell = _run_fake_isolated_cell(
            battery,
            pot_id="worker-cpu-budget",
            engine="internal-analytical",
            timeout_s=1.0,
        )
    finally:
        battery._close_isolated_cell_workers()

    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_TIMEOUT
    assert cell.engine_status == "TimeoutError"
    assert cell.engine_reason == "equilibrate exceeded hard CPU budget of 0.1s"


def test_internal_analytical_wall_backstop_refuses_a_blocked_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator.engine_pool import EngineWorkerTimeout

    fake_wall = [0.0]
    worker = battery._IsolatedCellWorker("internal-analytical")

    def block_until_deadline(_payload, *, timeout_s: float):
        fake_wall[0] += timeout_s + 0.01
        raise EngineWorkerTimeout(
            "internal-analytical battery cell", timeout_s, phase="job"
        )

    monkeypatch.setattr(worker._worker, "call", block_until_deadline)
    try:
        with pytest.raises(battery._IsolatedCellWorkerFailure) as raised:
            worker.request({"pot_id": "worker-wall-budget"}, timeout_s=0.1)
    finally:
        worker.close()

    assert fake_wall[0] > 0.1
    assert raised.value.timed_out is True
    assert raised.value.timeout_reason is None


@pytest.mark.parametrize("engine_id", sorted(ENGINE_CACHE_DISCLOSURE_ENGINES))
def test_carrying_engine_isolated_worker_keeps_disclosures_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_id: str,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator import engine_cache
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    engine_cache.engine_cache_counters(reset=True)
    worker = battery._IsolatedCellWorker(engine_id)
    response = _ok_cell(engine=engine_id, gas={}).as_payload()
    calls = {"n": 0}

    def fake_call(_payload, *, timeout_s: float | None = None):
        calls["n"] += 1
        return dict(response)

    monkeypatch.setattr(worker._worker, "call", fake_call)
    request = {
        "pot_id": "isolated-cell-disclosure-cache",
        "temperature_K": 1700.0,
        "po2": Po2Request(mode="engine_default", po2_bar=None).as_payload(),
    }
    try:
        with _engine_cache_path_scope(tmp_path / "isolated-cell-disclosure.sqlite"):
            first = worker.request(request, timeout_s=1.0)
            with disclosure_scope(inherit=False) as disclosures:
                second = worker.request(request, timeout_s=1.0)
                third = worker.request(request, timeout_s=1.0)
                assert disclosures.snapshot() == ()
            counts = engine_cache.engine_cache_counters(reset=True)[engine_id]
    finally:
        worker.close()

    assert first["status"] == second["status"] == third["status"] == "refusal"
    assert first["refusal_reason"] == second["refusal_reason"] == (
        "law_disclosures_unknown"
    )
    assert calls["n"] == 3
    assert counts["hits"] == 0
    assert counts["stores"] == 0


def test_run_isolated_cell_worker_returns_its_measured_disclosures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator.vapour_rail import run_disclosure

    disclosure = dict(_ISOLATED_CHILD_DISCLOSURE)
    handle = EngineHandle(
        name="alphamelts",
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )

    def equilibrate(*_args, **_kwargs):
        registry = run_disclosure.active_registry()
        assert registry is not None
        registry.reregister_public([disclosure])
        return _ok_cell(engine="alphamelts", gas={})

    monkeypatch.setattr(battery, "_equilibrate_cell_uncached", equilibrate)
    payload = {
        "pot_id": "isolated-worker-disclosure",
        "composition_wt_pct": {"SiO2": 100.0},
        "why": "disclosure transport test",
        "po2": {"mode": "engine_default"},
        "engine": "alphamelts",
        "temperature_K": 1500.0,
    }

    response = battery.run_isolated_cell_worker(payload, handle=handle)

    assert response["law_disclosures"] == [disclosure]


@pytest.mark.parametrize("engine_id", sorted(ENGINE_CACHE_DISCLOSURE_ENGINES))
def test_isolated_worker_replays_child_disclosures_into_scoped_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_id: str,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator import engine_cache
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    engine_cache.engine_cache_counters(reset=True)
    worker = battery._IsolatedCellWorker(engine_id)
    disclosure = dict(_ISOLATED_CHILD_DISCLOSURE)
    response = _ok_cell(engine=engine_id, gas={}).as_payload()
    response["law_disclosures"] = [disclosure]
    calls = {"n": 0}

    def fake_call(_payload, *, timeout_s: float | None = None):
        calls["n"] += 1
        return dict(response)

    monkeypatch.setattr(worker._worker, "call", fake_call)
    request = {
        "pot_id": "isolated-cell-disclosure-replay",
        "temperature_K": 1700.0,
        "po2": Po2Request(mode="engine_default", po2_bar=None).as_payload(),
    }
    try:
        with _engine_cache_path_scope(
            tmp_path / "isolated-cell-disclosure-replay.sqlite"
        ):
            with disclosure_scope(inherit=False) as disclosures:
                first = worker.request(request, timeout_s=1.0)
                first_snapshot = disclosures.snapshot()
                second = worker.request(request, timeout_s=1.0)
                final_snapshot = disclosures.snapshot()
                counts = engine_cache.engine_cache_counters(reset=True)[engine_id]
    finally:
        worker.close()

    assert first["status"] == second["status"] == "ok"
    assert (
        first_snapshot[0]["law_id"]
        == final_snapshot[0]["law_id"]
        == "Fe:test-law"
    )
    assert first_snapshot[0]["evaluation_count"] == 1
    assert final_snapshot[0]["evaluation_count"] == 2
    assert calls["n"] == 1
    assert counts["hits"] == 1


@pytest.mark.parametrize("engine_id", sorted(ENGINE_CACHE_DISCLOSURE_ENGINES))
def test_isolated_worker_missing_disclosures_sets_typed_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_id: str,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator import engine_cache
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    worker = battery._IsolatedCellWorker(engine_id)
    response = _ok_cell(engine=engine_id, gas={}).as_payload()
    monkeypatch.setattr(
        worker._worker,
        "call",
        lambda request, *, timeout_s=None: dict(response),
    )
    request = {
        "pot_id": "isolated-cell-missing-disclosures",
        "temperature_K": 1700.0,
        "po2": Po2Request(mode="engine_default", po2_bar=None).as_payload(),
    }
    try:
        with _engine_cache_path_scope(
            tmp_path / "isolated-cell-missing-disclosures.sqlite"
        ):
            with disclosure_scope(inherit=False) as disclosures:
                result = worker.request(request, timeout_s=1.0)
                assert disclosures.snapshot() == ()
    finally:
        worker.close()

    assert result["status"] == "refusal"
    assert result["refusal_reason"] == "law_disclosures_unknown"
    assert result["engine_status"] == "law_disclosures_unknown"
    assert result["engine_reason"] == (
        "isolated_worker_response_missing_or_unreadable"
    )


@pytest.mark.parametrize("engine_id", sorted(ENGINE_CACHE_DISCLOSURE_ENGINES))
def test_isolated_cacheable_input_refusal_is_cached_inside_disclosure_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_id: str,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery
    from simulator import engine_cache
    from simulator.engine_cache import _engine_cache_path_scope
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE_MODE", raising=False)
    engine_cache._MEMORY_CACHE.clear()
    engine_cache.engine_cache_counters(reset=True)
    worker = battery._IsolatedCellWorker(engine_id)
    response = _ok_cell(engine=engine_id, gas={}).as_payload()
    response.update(
        status="refusal",
        refusal_reason=engine_cache.REFUSAL_INVALID_INPUT,
        engine_status="input_refusal",
        law_disclosures=[],
    )
    calls = {"n": 0}

    def fake_call(_payload, *, timeout_s: float | None = None):
        calls["n"] += 1
        return dict(response)

    monkeypatch.setattr(worker._worker, "call", fake_call)
    request = {
        "pot_id": "isolated-cacheable-refusal",
        "temperature_K": 1700.0,
        "po2": Po2Request(mode="engine_default", po2_bar=None).as_payload(),
    }
    try:
        with _engine_cache_path_scope(tmp_path / "isolated-refusal.sqlite"):
            with disclosure_scope(inherit=False) as disclosures:
                first = worker.request(request, timeout_s=1.0)
                second = worker.request(request, timeout_s=1.0)
                assert disclosures.snapshot() == ()
    finally:
        worker.close()

    assert first["status"] == second["status"] == "refusal"
    assert first["refusal_reason"] == second["refusal_reason"] == (
        engine_cache.REFUSAL_INVALID_INPUT
    )
    assert calls["n"] == 1


def test_internal_analytical_cpu_budget_tolerates_idle_wall_that_old_cap_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = _install_internal_analytical_budget_worker(
        monkeypatch, mode="idle_then_short_compute", cpu_budget_s=None
    )
    handle = EngineHandle(
        name="internal-analytical",
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    pot = BinaryPot(
        pot_id="worker-cpu-budget-idle-then-compute",
        kato_1993_table4_system=None,
        why="worker-test",
        composition_wt_pct={"SiO2": 20.0, "FeO": 48.0, "MgO": 32.0},
    )
    try:
        # Leave timeout_s unset so equilibrate_cell uses production defaults.
        # Green's 5 s wall cap refused this during the 6 s idle, despite only
        # 0.4 s of process CPU being used.
        cpu_budget_cell = battery.equilibrate_cell(
            handle,
            pot,
            temperature_K=1700.0,
            po2=Po2Request(mode="engine_default", po2_bar=None),
            isolated=True,
        )
    finally:
        battery._close_isolated_cell_workers()

    assert cpu_budget_cell.status == "ok"
    assert cpu_budget_cell.refusal_reason is None


def _nested_warm_hang_handler(_resource, _request, _diagnostic_log):
    time.sleep(30.0)


def _nested_warm_worker_bootstrap():
    return None, "nested-warm-ready"


class _NestedWarmHangBackend:
    def __init__(
        self,
        budget_path: str,
        pid_path: str,
        call_started_path: str,
    ) -> None:
        from simulator.engine_pool import WarmEngineWorker

        self.budget_path = Path(budget_path)
        self.worker = WarmEngineWorker(
            name="nested test warm engine",
            bootstrap=_nested_warm_worker_bootstrap,
            handler=_nested_warm_hang_handler,
            # Match the 30 s startup floor used by ThermoEngine's warm worker;
            # startup must not masquerade as the per-cell call timeout below.
            startup_timeout_s=30.0,
            call_timeout_s=5.0,
            diagnostic_signal=signal.SIGCONT,
            watchdog_grace_s=0.05,
            daemon=False,
        )
        self.worker.start()
        Path(pid_path).write_text(str(self.worker.process.pid), encoding="utf-8")
        self.call_started_path = Path(call_started_path)

    def equilibrate(self, *, call_timeout_s: float, **_kwargs):
        call_started = time.monotonic()
        self.call_started_path.write_text(repr(call_started), encoding="utf-8")
        original_call = self.worker.call

        def record_call_budget(request, *, timeout_s=None):
            self.budget_path.write_text(repr(timeout_s), encoding="utf-8")
            return original_call(request, timeout_s=timeout_s)

        self.worker.call = record_call_budget
        return self.worker.call({}, timeout_s=call_timeout_s)

    def close(self) -> None:
        self.worker.close()


def _nested_warm_hang_bootstrap(
    engine: str,
    engine_settings: Mapping[str, Any] | None = None,
    *,
    budget_path: str,
    pid_path: str,
    call_started_path: str,
):
    import simulator.diagnostic_helpers.binary_pot_battery as binary_pot_battery

    backend = _NestedWarmHangBackend(budget_path, pid_path, call_started_path)
    handle = EngineHandle(
        name=engine,
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
    )
    return binary_pot_battery._IsolatedCellEngine(handle), "nested-warm-ready"


def _install_fake_isolated_cell_worker(
    monkeypatch: pytest.MonkeyPatch,
    *,
    initialization_delay_s: float = 0.0,
):
    import simulator.diagnostic_helpers.binary_pot_battery as binary_pot_battery

    binary_pot_battery._close_isolated_cell_workers()
    monkeypatch.setattr(
        binary_pot_battery,
        "_bootstrap_isolated_cell_engine",
        partial(
            _fake_isolated_cell_bootstrap,
            initialization_delay_s=float(initialization_delay_s),
        ),
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "_handle_isolated_cell_request",
        _fake_isolated_cell_handler,
    )
    return binary_pot_battery


def _run_fake_isolated_cell(
    battery,
    *,
    pot_id: str,
    engine: str = "alphamelts",
    simulate_crash: str | None = None,
    why: str = "worker-test",
    timeout_s: float = 10.0,
) -> EquilibrateCell:
    handle = EngineHandle(
        name=engine,
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    pot = BinaryPot(
        pot_id=pot_id,
        kato_1993_table4_system=None,
        why=why,
        composition_wt_pct={"SiO2": 20.0, "FeO": 48.0, "MgO": 32.0},
    )
    return battery._run_cell_in_subprocess(
        handle,
        pot,
        temperature_K=1700.0,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        timeout_s=timeout_s,
        qualification=False,
        arm="headline",
        notices=(),
        authority=None,
        certified_band=None,
        simulate_crash=simulate_crash,
    )


def test_isolated_cell_worker_reuses_one_process_and_keeps_fds_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = _install_fake_isolated_cell_worker(monkeypatch)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    # Measure before tightening, and cap relative to what this process already
    # holds: under xdist a worker can legitimately sit above 256 fds when it gets
    # here, and lowering the cap below its current count used to raise EMFILE
    # outside the try, leaving the whole worker capped at 256 (b-651). 300 cells
    # against +64 headroom still catches a one-fd-per-cell leak.
    fd_before = len(os.listdir("/dev/fd"))
    capped_soft = max(256, fd_before + 64)
    if hard != resource.RLIM_INFINITY:
        capped_soft = min(capped_soft, hard)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (capped_soft, hard))
        first = _run_fake_isolated_cell(battery, pot_id="worker-0")
        assert first.status == "ok"
        fd_after_start = len(os.listdir("/dev/fd"))
        for index in range(1, 300):
            cell = _run_fake_isolated_cell(battery, pot_id=f"worker-{index}")
            assert cell.status == "ok"
        worker = battery._ISOLATED_CELL_WORKERS["alphamelts"]
        assert worker.start_count == 1
        assert len(os.listdir("/dev/fd")) <= fd_after_start + 2
    finally:
        battery._close_isolated_cell_workers()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_isolated_cell_startup_has_a_separate_budget_from_the_call_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = _install_fake_isolated_cell_worker(
        monkeypatch,
        initialization_delay_s=2.2,
    )
    try:
        cell = _run_fake_isolated_cell(
            battery,
            pot_id="worker-slow-initialization",
            engine="thermoengine",
            timeout_s=0.001,
        )
        assert cell.status == "ok"
        assert battery._ISOLATED_CELL_WORKERS["thermoengine"].start_count == 1
    finally:
        battery._close_isolated_cell_workers()


def test_isolated_cell_worker_crash_refuses_one_cell_then_restarts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battery = _install_fake_isolated_cell_worker(monkeypatch)
    try:
        crashed = _run_fake_isolated_cell(
            battery,
            pot_id="worker-crash",
            simulate_crash="exit",
        )
        assert crashed.refusal_reason == REFUSAL_ENGINE_CRASH
        assert crashed.exit_code == 73
        recovered = _run_fake_isolated_cell(battery, pot_id="worker-recovered")
        assert recovered.status == "ok"
        assert battery._ISOLATED_CELL_WORKERS["alphamelts"].start_count == 2
    finally:
        battery._close_isolated_cell_workers()


def test_isolated_cell_worker_timeout_kills_sleeping_grandchild(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    battery = _install_fake_isolated_cell_worker(monkeypatch)
    original_worker = battery.WarmEngineWorker

    def fatal_diagnostic_signal_worker(**kwargs):
        kwargs["diagnostic_signal"] = signal.SIGUSR1
        return original_worker(**kwargs)

    # Exercise the shared reaper against the fatal signal that exposed the
    # leak, even though isolated cells now use a non-fatal diagnostic signal.
    monkeypatch.setattr(
        battery, "WarmEngineWorker", fatal_diagnostic_signal_worker
    )
    marker = tmp_path / "grandchild.sentinel"
    pid_file = marker.with_suffix(".pid")
    release_file = marker.with_suffix(".release")
    try:
        started = _run_fake_isolated_cell(
            battery,
            pot_id="worker-timeout-grandchild-ready",
            simulate_crash="grandchild",
            why=str(marker),
        )
        assert started.status == "ok"
        assert pid_file.is_file()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
        release_file.touch()

        timed_out = _run_fake_isolated_cell(
            battery,
            pot_id="worker-timeout",
            simulate_crash="hang",
            why=str(marker),
            timeout_s=0.001,
        )
        assert timed_out.refusal_reason == REFUSAL_TIMEOUT
        deadline = time.monotonic() + 0.1
        while True:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                pytest.fail(
                    f"worker timeout left grandchild pid {grandchild_pid} alive"
                )
            time.sleep(0.05)
        time.sleep(0.5)
        assert not marker.exists(), "worker timeout left its sleeping grandchild alive"
        recovered = _run_fake_isolated_cell(battery, pot_id="worker-after-timeout")
        assert recovered.status == "ok"
        assert battery._ISOLATED_CELL_WORKERS["alphamelts"].start_count == 2
    finally:
        battery._close_isolated_cell_workers()


def test_thermoengine_nested_warm_hang_uses_cell_budget_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    battery._close_isolated_cell_workers()
    budget_path = tmp_path / "nested-budget.txt"
    pid_path = tmp_path / "nested-worker.pid"
    call_started_path = tmp_path / "nested-call-started.txt"
    monkeypatch.setattr(
        battery,
        "_bootstrap_isolated_cell_engine",
        partial(
            _nested_warm_hang_bootstrap,
            budget_path=str(budget_path),
            pid_path=str(pid_path),
            call_started_path=str(call_started_path),
        ),
    )
    timeout_s = 0.8
    try:
        cell = _run_fake_isolated_cell(
            battery,
            pot_id="nested-warm-timeout",
            engine="thermoengine",
            why="nested-warm-timeout",
            timeout_s=timeout_s,
        )

        assert cell.refusal_reason == REFUSAL_TIMEOUT
        assert cell.engine_reason == (
            f"equilibrate exceeded hard timeout of {timeout_s:g}s"
        )
        assert budget_path.is_file(), "nested worker reached equilibrate after startup"
        assert call_started_path.is_file(), "nested worker call began after startup"
        assert float(budget_path.read_text(encoding="utf-8")) == pytest.approx(
            timeout_s
        )
        nested_pid = int(pid_path.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.kill(nested_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                pytest.fail(
                    f"nested warm timeout left engine pid {nested_pid} alive"
                )
            time.sleep(0.05)
    finally:
        battery._close_isolated_cell_workers()


def test_qualification_inline_adapter_gate_is_gate_refused_in_adapter() -> None:
    pot = BinaryPot(
        pot_id="na2o_sio2_25_75",
        kato_1993_table4_system=None,
        why="fe-free absolute fO2 family",
        composition_wt_pct={"Na2O": 25.0, "SiO2": 75.0},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)

    class _InlineGateBackend:
        def equilibrate(self, **kwargs):
            return SimpleNamespace(
                status="out_of_domain",
                diagnostics={
                    "backend_status_reason": "subprocess_fe_free_absolute_fo2_crash",
                    "backend_failure_reason_code": "subprocess_fe_free_absolute_fo2_crash",
                },
                warnings=["Fe-free absolute fO2 crash family"],
                activity_coefficients={},
                vapor_pressures_Pa={},
                liquid_fraction=None,
            )

    handle = EngineHandle(
        name="alphamelts",
        backend=_InlineGateBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1700.0,
        po2=po2,
        qualification=True,
        isolated=False,
    )
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_GATE_REFUSED_IN_ADAPTER
    assert "fe_free" in (cell.engine_reason or "")


@pytest.mark.parametrize(
    "reason_code",
    ("subprocess_died", "magemin_engine_worker_died"),
)
def test_classify_worker_process_death_is_engine_crash(reason_code: str) -> None:
    status, reason, engine_reason = classify_equilibrate_outcome(
        SimpleNamespace(
            status="out_of_domain",
            diagnostics={
                "backend_status_reason": reason_code,
                "backend_failure_reason_code": reason_code,
            },
            warnings=["AlphaMELTS subprocess exited before producing a result"],
            activity_coefficients={},
            vapor_pressures_Pa={},
            liquid_fraction=None,
        )
    )
    assert status == "refusal"
    assert reason == REFUSAL_ENGINE_CRASH
    assert engine_reason


def _subprocess_death_result(*, annotated: bool):
    diagnostics = {
        "backend_status_reason": "subprocess_died",
        "backend_failure_reason_code": "subprocess_died",
        "backend_failure_category": "engine_crash",
        "subprocess_failure": {"returncode": -6, "signal": "SIGABRT"},
    }
    if annotated:
        diagnostics["engine_reason"] = "sio2_below_observed_crash_floor"
    return SimpleNamespace(
        status="out_of_domain",
        diagnostics=diagnostics,
        warnings=["AlphaMELTS subprocess exited before producing a result"],
        activity_coefficients={},
        vapor_pressures_Pa={},
        liquid_fraction=None,
    )


def _inline_death_cell(*, annotated: bool):
    pot = BinaryPot(
        pot_id="qual_sio2_30_feo_mgo",
        kato_1993_table4_system=None,
        why="below observed crash floor",
        composition_wt_pct={"SiO2": 30.0, "FeO": 42.0, "MgO": 28.0},
    )
    po2 = Po2Request(mode="engine_default", po2_bar=None)

    class _DeathBackend:
        def equilibrate(self, **kwargs):
            return _subprocess_death_result(annotated=annotated)

    handle = EngineHandle(
        name="alphamelts",
        backend=_DeathBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    return equilibrate_cell(
        handle,
        pot,
        temperature_K=1700.0,
        po2=po2,
        qualification=True,
        isolated=False,
    )


def test_annotated_subprocess_death_carries_engine_annotation() -> None:
    """E03 / grok P2-1: adapter floor annotation is a separate battery field."""
    cell = _inline_death_cell(annotated=True)
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_ENGINE_CRASH
    assert cell.engine_reason == "subprocess_died"
    assert cell.engine_annotation == "sio2_below_observed_crash_floor"
    assert cell.as_payload()["engine_annotation"] == (
        "sio2_below_observed_crash_floor"
    )


def test_plain_subprocess_death_has_no_engine_annotation() -> None:
    """E03 control: a plain subprocess death does not invent the annotation."""
    cell = _inline_death_cell(annotated=False)
    assert cell.status == "refusal"
    assert cell.refusal_reason == REFUSAL_ENGINE_CRASH
    assert cell.engine_reason == "subprocess_died"
    assert cell.engine_annotation is None
    assert cell.as_payload().get("engine_annotation") is None
