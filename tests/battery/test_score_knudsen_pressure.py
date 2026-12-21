from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulator.battery.enums import (
    Engine,
    EvidenceClass,
    ExecutionState,
    NoticeKind,
    Quantity,
    RefusalReason,
    ResidualStatus,
)
from simulator.battery.records import (
    DecisionBand,
    State,
)
from simulator.battery.score import (
    ScoreContext,
    compile_residual,
    predict_with_engine,
)
from tests.battery import factories as F


_PRESSURE_NOTICE_ORIGIN = "score:knudsen_total_pressure"


def _partial_row(observation_id: str, *, observed_value: Decimal = Decimal("10")):
    experiment = F.kems_experiment()
    identity = replace(
        F.pref_identity(T_K=Decimal("1500")),
        quantity=Quantity.P_PARTIAL,
        composition=F.activity_identity().composition,
        total_pressure_Pa=State.unknown("total pressure not printed"),
    )
    reference = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        observed_value,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="knudsen-pressure-test",
    )
    work = F.work()
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={"knudsen-pressure-test": None},
        hostname="test",
    )
    return experiment, reference, context


def _mock_knudsen_prediction(
    engine,
    experiment,
    reference,
    monkeypatch,
    *,
    sensitivity_dex: float = 0.0,
    na_pressure: float | None = 10.0,
    o2_pressure: float = 10.0,
    updated_na_pressure: float | None = None,
    updated_o2_pressure: float | None = None,
    invalid_components_call: int | None = None,
    invalid_balance_pass: str | None = None,
    oxygen_balance_pO2_values: tuple[float, ...] | None = None,
    po2_calls: list[tuple[float, str, float | None]] | None = None,
    oxygen_balance_calls: list[float] | None = None,
    backend_mode: str | None = None,
    missing_na_call: int | None = None,
    solve_pressure_dependent_oxygen_balance: bool = False,
):
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
        PO2_COMMANDED,
        PO2_OXYGEN_BALANCE_EFFUSION,
        Po2Request,
    )
    import simulator.battery.score as score_mod

    if backend_mode is None:
        backend_mode = {
            Engine.ALPHAMELTS: "subprocess",
            Engine.THERMOENGINE: "thermoengine",
        }.get(engine)
    backend = SimpleNamespace(_mode=backend_mode)

    calls: list[float] = []

    def fail_on_default_pressure(*_args, **_kwargs):
        pytest.fail("Knudsen p_partial scoring reached the 1e-6-bar default")

    def fake_equilibrate(
        handle,
        pot,
        *,
        temperature_K,
        po2,
        physical_pressure_bar=None,
        **_kwargs,
    ):
        call_number = len(calls) + 1
        calls.append(physical_pressure_bar)
        if po2_calls is not None:
            po2_calls.append((physical_pressure_bar, po2.mode, po2.po2_bar))
        reported_na_pressure = na_pressure
        if na_pressure is not None and sensitivity_dex != 0.0:
            # The fake engine responds to the pressure it receives, with a
            # fixed reference pair from this fixture (1e-3 bar seed and
            # 20 Pa derived total). This stays independent of the scorer's
            # effective-pressure resolver under test.
            log_pressure_ratio = math.log10(physical_pressure_bar / 1e-3)
            reported_na_pressure = na_pressure * math.pow(
                10.0,
                sensitivity_dex * log_pressure_ratio / math.log10(0.2),
            )
        if (
            na_pressure is not None
            and solve_pressure_dependent_oxygen_balance
            and po2.po2_bar is not None
        ):
            # The root fixture's gas chemistry supplies a fixed Na2O
            # equilibrium response while the production solver varies pO2.
            reported_na_pressure *= math.pow(1e-6 / po2.po2_bar, 0.25)
        if call_number > 1 and updated_na_pressure is not None:
            reported_na_pressure = updated_na_pressure
        if call_number == missing_na_call:
            reported_na_pressure = None
        reported_o2_pressure = (
            po2.po2_bar * 1e5
            if solve_pressure_dependent_oxygen_balance
            and po2.po2_bar is not None
            else (
                o2_pressure
                if call_number == 1 or updated_o2_pressure is None
                else updated_o2_pressure
            )
        )
        pressures = {"O2": reported_o2_pressure}
        if reported_na_pressure is not None:
            pressures["Na"] = reported_na_pressure
        return EquilibrateCell(
            pot_id=pot.pot_id,
            engine=engine.value,
            temperature_K=temperature_K,
            po2=po2,
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={},
            gas_partial_pressures_Pa=pressures,
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
            invalid_gas_partial_pressure_components=(
                ("O2",) if call_number == invalid_components_call else ()
            ),
        )

    if solve_pressure_dependent_oxygen_balance:
        solver = battery._solve_vapor_engine_cell_oxygen_balance

        def capture_oxygen_balance(engine_call_at_po2, **kwargs):
            result = solver(engine_call_at_po2, **kwargs)
            if oxygen_balance_calls is not None:
                oxygen_balance_calls.append(result[0])
            return result

        monkeypatch.setattr(
            battery,
            "_solve_vapor_engine_cell_oxygen_balance",
            capture_oxygen_balance,
        )
        monkeypatch.setattr(
            score_mod,
            "_oxygen_input_request",
            lambda **_kwargs: Po2Request(
                mode=PO2_OXYGEN_BALANCE_EFFUSION,
                po2_bar=None,
                cell_material=None,
            ),
        )
    elif oxygen_balance_pO2_values is not None:
        def fake_oxygen_balance(engine_call_at_po2, **_kwargs):
            index = 0 if oxygen_balance_calls is None else len(oxygen_balance_calls)
            solved_po2_bar = oxygen_balance_pO2_values[index]
            if oxygen_balance_calls is not None:
                oxygen_balance_calls.append(solved_po2_bar)
            pass_name = "seed" if index == 0 else "derived"
            if invalid_balance_pass == pass_name:
                refusal = battery._OxygenBalanceRefusal(
                    "oxygen_balance_engine_pressure_invalid",
                    "engine returned invalid gas channels ['O2']",
                )
                refusal.invalid_components = ("O2",)
                raise refusal
            cell = engine_call_at_po2(solved_po2_bar)
            return (
                solved_po2_bar,
                cell.gas_partial_pressures_Pa,
                {
                    "residual": 0.0,
                    "bracket": (-2.0, -1.0),
                    "dominant_O_carriers": (),
                    "dominant_metal_carriers": (),
                },
                1.0,
                {
                    "cell_material": "W",
                    "buffer_pinned": False,
                    "buffer_pO2_bar": None,
                    "cell_oxide_janaf_sources": (),
                },
            )

        monkeypatch.setattr(
            battery, "_solve_vapor_engine_cell_oxygen_balance", fake_oxygen_balance
        )
        monkeypatch.setattr(
            score_mod,
            "_oxygen_input_request",
            lambda **_kwargs: Po2Request(
                mode=PO2_OXYGEN_BALANCE_EFFUSION,
                po2_bar=None,
                cell_material="W",
            ),
        )

    monkeypatch.setattr(
        score_mod, "total_pressure_bar_for_score", fail_on_default_pressure
    )
    monkeypatch.setattr(battery, "equilibrate_cell", fake_equilibrate)
    handle = EngineHandle(
        name=engine.value,
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    prediction = predict_with_engine(
        engine,
        reference,
        handles={engine.value: handle},
        isolated=False,
        experiment=experiment,
    )
    return prediction, calls


@pytest.mark.parametrize("flagged_call", [1, 2], ids=["seed", "reevaluated"])
def test_knudsen_pressure_reuses_selected_key_for_both_evaluations(
    monkeypatch, flagged_call
) -> None:
    from simulator.battery.enums import Authority, Phase
    from simulator.battery.records import Species
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    experiment, reference, _context = _partial_row(
        f"knudsen-pressure-reordered-key-{flagged_call}"
    )
    reference = replace(
        reference,
        identity=replace(
            reference.identity,
            species=Species("O2Si(g)", Phase.G),
        ),
    )
    original_cell = battery.EquilibrateCell
    reported_keys: list[str] = []
    reason = "review scoped pressure rail"

    def cell_with_reported_key(**kwargs):
        pressures = kwargs["gas_partial_pressures_Pa"]
        key = "SiO2(g)" if not reported_keys else "SiO2_gas"
        reported_keys.append(key)
        pressures[key] = pressures.pop("Na")
        if len(reported_keys) == flagged_call:
            kwargs["authority"] = "extrapolated"
            kwargs["notices"] = [{
                "kind": "out_of_certified_band",
                "authority": "extrapolated",
                "reason": reason,
                "affected_species": [key],
                "affected_quantities": ["p_partial"],
            }]
        return original_cell(**kwargs)

    monkeypatch.setattr(battery, "EquilibrateCell", cell_with_reported_key)
    prediction, pressure_calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        backend_mode="python_api",
    )

    assert reported_keys == ["SiO2(g)", "SiO2_gas"]
    assert pressure_calls == pytest.approx([1e-3, 2e-4])
    assert prediction.value == Decimal("10.0")
    assert prediction.authority is Authority.EXTRAPOLATED
    assert any(notice.reason == reason for notice in prediction.notices)


@pytest.mark.parametrize(
    (
        "engine",
        "backend_mode",
        "sensitivity_status",
        "effective_seed_pressure",
        "effective_derived_pressure",
        "sensitivity_reason",
    ),
    (
        (
            Engine.ALPHAMELTS,
            "subprocess",
            "not_evaluated",
            "1",
            "1",
            "effective_pressure_identical: alphamelts subprocess reference 1 bar",
        ),
        (
            Engine.ALPHAMELTS,
            "python_api",
            "measured",
            "0.001",
            "0.0002",
            "effective_pressure_differs: alphamelts Python API floor 1e-6 bar",
        ),
        (
            Engine.VAPOROCK,
            None,
            "not_evaluated",
            "null",
            "null",
            "engine_does_not_accept_total_pressure",
        ),
        (
            Engine.THERMOENGINE,
            "thermoengine",
            "measured",
            "0.001",
            "0.0002",
            "effective_pressure_differs: ThermoEngine floor 1e-6 bar",
        ),
    ),
)
def test_knudsen_partial_pressure_derives_total_pressure_and_scores(
    engine,
    backend_mode,
    sensitivity_status,
    effective_seed_pressure,
    effective_derived_pressure,
    sensitivity_reason,
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row(f"knudsen-pressure-{engine.value}")
    prediction, calls = _mock_knudsen_prediction(
        engine,
        experiment,
        reference,
        monkeypatch,
        backend_mode=backend_mode,
    )

    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10.0")
    assert calls == pytest.approx([1e-3, 20 / 1e5])
    assert all(pressure != 1e-6 for pressure in calls)
    assert prediction.identity.total_pressure_Pa == State.of(Decimal("20.0"))
    pressure_notices = [
        notice
        for notice in prediction.notices
        if notice.origin == _PRESSURE_NOTICE_ORIGIN
    ]
    assert len(pressure_notices) == 1
    assert "not printed" in pressure_notices[0].reason
    assert "total_pressure_Pa=20" in pressure_notices[0].reason
    assert f"sensitivity_status={sensitivity_status}" in pressure_notices[0].reason
    assert f"sensitivity_reason={sensitivity_reason}" in pressure_notices[0].reason
    assert (
        f"effective_seed_pressure_bar={effective_seed_pressure}"
        in pressure_notices[0].reason
    )
    assert (
        f"effective_derived_pressure_bar={effective_derived_pressure}"
        in pressure_notices[0].reason
    )
    if sensitivity_status == "not_evaluated":
        assert "sensitivity_dex=null" in pressure_notices[0].reason
    else:
        assert "sensitivity_dex=0" in pressure_notices[0].reason
    assert pressure_notices[0].fo2_mode is None

    residual, _candidate = compile_residual(
        reference,
        engine,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    assert residual.status is ResidualStatus.MATCH
    assert residual.numeric is not None
    assert pressure_notices[0] in residual.notices


def test_knudsen_total_pressure_sensitivity_above_row_band_refuses(
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row("knudsen-pressure-over-band")
    prediction, _calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        sensitivity_dex=0.02,
        backend_mode="python_api",
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail["reason"] == (
        "knudsen_total_pressure_sensitivity_exceeds_band"
    )
    assert float(residual.refusal.detail["sensitivity_dex"]) == pytest.approx(0.02)
    assert residual.refusal.detail["band_dex"] == "0.01"
    pressure_notice = next(
        notice for notice in residual.notices
        if notice.origin == _PRESSURE_NOTICE_ORIGIN
    )
    assert "sensitivity_status=measured" in pressure_notice.reason
    assert "sensitivity_dex=0.02" in pressure_notice.reason


@pytest.mark.parametrize(
    ("invalid_call", "expected_pass"), ((1, "seed"), (2, "derived"))
)
def test_invalid_gas_channel_refuses_knudsen_pressure_sum(
    invalid_call, expected_pass, monkeypatch
) -> None:
    experiment, reference, _context = _partial_row(
        f"knudsen-invalid-pressure-{invalid_call}"
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.VAPOROCK,
        experiment,
        reference,
        monkeypatch,
        invalid_components_call=invalid_call,
    )

    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail["reason"] == (
        "knudsen_total_pressure_invalid_gas_components"
    )
    assert prediction.refusal_detail["pressure_pass"] == expected_pass
    assert prediction.refusal_detail["invalid_components"] == ["O2"]


def test_oxygen_balance_invalid_pressure_preserves_channel_name() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _OxygenBalanceRefusal,
        _engine_gas_pressures_bar_for_oxygen_balance,
    )

    with pytest.raises(_OxygenBalanceRefusal) as exc_info:
        _engine_gas_pressures_bar_for_oxygen_balance(
            {"O2": float("nan")}, {"O2": object()}
        )

    assert exc_info.value.reason_code == "oxygen_balance_engine_pressure_invalid"
    assert exc_info.value.invalid_components == ("O2",)


def test_knudsen_sensitivity_uses_target_species_not_other_channels(
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-target-species-sensitivity"
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        updated_o2_pressure=100.0,
        backend_mode="python_api",
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    assert prediction.value == Decimal("10.0")
    assert residual.status is ResidualStatus.MATCH
    pressure_notice = next(
        notice
        for notice in residual.notices
        if notice.origin == _PRESSURE_NOTICE_ORIGIN
    )
    assert "sensitivity_status=measured" in pressure_notice.reason
    assert "sensitivity_dex=0" in pressure_notice.reason


def test_vaporock_does_not_claim_pressure_sensitivity_and_keeps_prediction(
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-vaporock-sensitivity-not-evaluated"
    )
    oxygen_balance_calls: list[float] = []
    prediction, _calls = _mock_knudsen_prediction(
        Engine.VAPOROCK,
        experiment,
        reference,
        monkeypatch,
        oxygen_balance_pO2_values=(0.01, 0.01),
        oxygen_balance_calls=oxygen_balance_calls,
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.VAPOROCK,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    pressure_notice = next(
        notice
        for notice in residual.notices
        if notice.origin == _PRESSURE_NOTICE_ORIGIN
    )
    assert prediction.value == Decimal("10.0")
    assert residual.status is ResidualStatus.MATCH
    assert oxygen_balance_calls == pytest.approx([0.01, 0.01])
    assert "sensitivity_status=not_evaluated" in pressure_notice.reason
    assert "sensitivity_reason=engine_does_not_accept_total_pressure" in (
        pressure_notice.reason
    )
    assert "oxygen_balance_pressure_response=no_op_engine_ignores_total_pressure" in (
        pressure_notice.reason
    )
    assert "sensitivity_dex=null" in pressure_notice.reason


def test_missing_seed_target_refuses_without_a_band(monkeypatch) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-missing-seed-target"
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        na_pressure=None,
        updated_na_pressure=10.0,
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=prediction,
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail == {
        "reason": "knudsen_total_pressure_target_species_missing",
        "pressure_pass": "seed",
        "species": "Na",
    }


def test_missing_derived_target_refuses_without_a_band(monkeypatch) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-missing-derived-target"
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        missing_na_call=2,
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=prediction,
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail == {
        "reason": "knudsen_total_pressure_target_species_missing",
        "pressure_pass": "derived",
        "species": "Na",
    }


@pytest.mark.parametrize("invalid_pass", ("seed", "derived"))
def test_invalid_gas_channel_inside_oxygen_balance_is_typed(
    invalid_pass, monkeypatch
) -> None:
    experiment, reference, _context = _partial_row(
        f"knudsen-invalid-balance-pressure-{invalid_pass}"
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.VAPOROCK,
        experiment,
        reference,
        monkeypatch,
        oxygen_balance_pO2_values=(0.01, 0.1),
        invalid_balance_pass=invalid_pass,
        oxygen_balance_calls=[],
    )

    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail["reason"] == (
        "knudsen_total_pressure_invalid_gas_components"
    )
    assert prediction.refusal_detail["pressure_pass"] == invalid_pass
    assert prediction.refusal_detail["invalid_components"] == ["O2"]


def test_rung_three_pressure_sensitivity_re_solves_coupled_oxygen_balance(
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-coupled-oxygen-sensitivity"
    )
    pressure_calls: list[tuple[float, str, float | None]] = []
    oxygen_balance_calls: list[float] = []
    prediction, _calls = _mock_knudsen_prediction(
        Engine.ALPHAMELTS,
        experiment,
        reference,
        monkeypatch,
        sensitivity_dex=1.0,
        po2_calls=pressure_calls,
        oxygen_balance_calls=oxygen_balance_calls,
        backend_mode="python_api",
        solve_pressure_dependent_oxygen_balance=True,
    )

    assert len(oxygen_balance_calls) == 2, (
        prediction.refusal_reason,
        prediction.refusal_detail,
    )
    assert oxygen_balance_calls[0] != pytest.approx(oxygen_balance_calls[1])
    assert len({call[2] for call in pressure_calls if call[2] is not None}) > 2
    assert any(call[0] == pytest.approx(1e-3) for call in pressure_calls)
    assert any(call[0] != pytest.approx(1e-3) for call in pressure_calls)
    residual, _candidate = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == (
        "knudsen_total_pressure_sensitivity_exceeds_band"
    )
    assert float(residual.refusal.detail["sensitivity_dex"]) > 0.01


def test_knudsen_total_pressure_round_trip_matches_prediction_identity(
    monkeypatch,
) -> None:
    experiment, reference, context = _partial_row(
        "knudsen-pressure-decimal-round-trip",
        observed_value=Decimal("0.1"),
    )
    prediction, _calls = _mock_knudsen_prediction(
        Engine.VAPOROCK,
        experiment,
        reference,
        monkeypatch,
        na_pressure=0.1,
        o2_pressure=0.0,
    )

    assert prediction.value == Decimal("0.1")
    residual, _candidate = compile_residual(
        reference,
        Engine.VAPOROCK,
        context=context,
        prediction=prediction,
        derived_band=DecisionBand(
            Decimal("0.01"), "dimensionless", "test row band"
        ),
    )

    assert residual.status is ResidualStatus.MATCH


def test_backend_pressure_policies_pin_current_evaluation_endpoints(
    monkeypatch,
) -> None:
    from engines.alphamelts.thermoengine import ThermoEnginePayload
    from simulator.alphamelts_reference_pressure import (
        ALPHAMELTS_CONDENSED_PHASE_REFERENCE_PRESSURE_BAR,
        alphamelts_condensed_phase_pressure_bar,
    )
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.melt_backend.base import EquilibriumResult
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    alpha_calls: list[dict[str, float]] = []
    alpha = AlphaMELTSBackend()
    alpha._mode = "python_api"
    alpha._melts_model_code = lambda: 1
    alpha._require_petthermotools_runtime = lambda: object()
    alpha._to_petthermotools_liq_comp = lambda comp: comp
    alpha._run_petthermotools_isolated = (
        lambda _operation, *, kwargs: alpha_calls.append(kwargs) or {}
    )
    alpha._parse_petthermotools_result = lambda _raw, **kwargs: EquilibriumResult(
        status="ok",
        temperature_C=kwargs["temperature_C"],
        pressure_bar=kwargs["pressure_bar"],
        fO2_log=kwargs["fO2_log"],
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={"SiO2": 100.0},
    )
    alpha._vaporock_available = True
    alpha._vapor_pressures_via_vaporock_or_antoine = (
        lambda **_kwargs: ({}, "test")
    )
    alpha._vapor_pressure_source_map = lambda _pressures, _source: {}
    alpha._vapor_pressure_diagnostics = (
        lambda diagnostics, _pressures, _source: dict(diagnostics or {})
    )
    monkeypatch.setattr(
        alpha, "_fail_closed_on_clamped_operating_point", lambda eq: eq
    )
    alpha._equilibrate_python(1400.0, {"SiO2": 100.0}, -9.0, 1e-9)
    assert alpha_calls[0]["P_bar"].hex() == float(1e-6).hex()
    subprocess_pressure_bar = alphamelts_condensed_phase_pressure_bar(
        1e-3,
        transport="subprocess",
    )
    assert subprocess_pressure_bar.hex() == (
        ALPHAMELTS_CONDENSED_PHASE_REFERENCE_PRESSURE_BAR.hex()
    )

    thermoengine_calls: list[dict[str, object]] = []

    class FakeThermoEngineTransport:
        def equilibrate(self, **kwargs):
            thermoengine_calls.append(kwargs)
            return ThermoEnginePayload(
                phases_present=("liquid",),
                phase_masses_kg={"liquid": 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={"SiO2": 100.0},
                activity_coefficients={},
                solved_fO2_log=-9.0,
            )

    thermoengine = ThermoEngineBackend()
    thermoengine._mode = "thermoengine"
    thermoengine._engine_version = "test"
    thermoengine._vaporock_available = False
    thermoengine._thermoengine_transport = FakeThermoEngineTransport()
    monkeypatch.setattr(
        thermoengine,
        "_activities_times_antoine_or_fail",
        lambda *_args, **_kwargs: {},
    )
    thermoengine._equilibrate_thermoengine(
        1400.0,
        {"SiO2": 100.0},
        -9.0,
        1e-9,
    )
    assert (
        float(thermoengine_calls[0]["pressure_bar"]).hex()
        == float(1e-6).hex()
    )
