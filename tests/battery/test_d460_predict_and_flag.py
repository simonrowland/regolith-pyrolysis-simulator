"""d-460: unstated pressure and sample mass are predicted and flagged.

The owners are residue._unstated_residue_pressure (via the method
decision) and score._resolved_mass_kg. These tests call those functions.
They do not run the integrator.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulator.battery.enums import (
    Engine,
    ExecutionState,
    MethodToken,
    NoticeKind,
    Quantity,
    RefusalReason,
    ValueKind,
)
from simulator.battery.records import Located, Locator, State, Value
from simulator.battery.residue import (
    ResidueInventoryRefusal,
    _mass_loss_method_for_prediction,
    _unstated_residue_pressure,
)
from simulator.battery.score import (
    FLAGGED_STRATUM_STATED_DEFAULT,
    FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
    _langmuir_cell_prediction,
    _langmuir_preset_notices,
    _langmuir_route_pressure_pa,
    _mass_endpoint_prediction_band,
    _resolved_mass_kg,
    flagged_strata,
)


def _experiment(method: MethodToken | None):
    return SimpleNamespace(
        method=None if method is None else State.of(method),
        pressure_environment=SimpleNamespace(
            total_pressure_Pa=None,
            sweep_gas=None,
            regime=SimpleNamespace(regime_class=None),
        ),
        fO2_control=None,
        sample=None,
    )


def _locator(note: str) -> Locator:
    return Locator(page=1, note=note)


def _observation() -> SimpleNamespace:
    return SimpleNamespace(
        source_id="d460-fixture",
        point_conditions={},
        locator=_locator("fixture"),
        identity=SimpleNamespace(sample_mass_kg=None),
    )


def _sample_mass(value: Value, note: str) -> SimpleNamespace:
    return SimpleNamespace(
        sample=SimpleNamespace(
            mass_kg=Located(State.of(value), _locator(note)),
            volume_m3=None,
            form=None,
        )
    )


def test_printed_point_mass_is_unchanged_and_unflagged() -> None:
    observation = _observation()
    observation.identity.sample_mass_kg = State.of(Decimal("0.001"))

    resolved = _resolved_mass_kg(observation, "row")

    assert resolved.amount == Decimal("0.001")
    assert resolved.field == "identity.sample_mass_kg"
    assert resolved.flag is None
    assert resolved.endpoint_low_kg is None
    assert resolved.endpoint_high_kg is None


def test_printed_mass_range_uses_geometric_mean_and_endpoints() -> None:
    # Richter 2002 prints 5 mg to 70 mg = 5e-6 kg to 7e-5 kg.
    low = Decimal("0.000005")
    high = Decimal("0.000070")
    observation = _observation()
    experiment = _sample_mass(
        Value(ValueKind.INTERVAL, interval_low=low, interval_high=high),
        "5-70 mg; converted to kg",
    )

    resolved = _resolved_mass_kg(observation, "row", experiment)

    assert resolved.amount == (low * high).sqrt()
    assert resolved.endpoint_low_kg == low
    assert resolved.endpoint_high_kg == high
    assert resolved.flag is not None
    assert resolved.flag.startswith("sample_mass_default_from_printed_range:")
    assert "5-70 mg" in resolved.flag
    assert resolved.amount != (low + high) / 2


def test_geometric_mean_is_mutation_killed(monkeypatch) -> None:
    low = Decimal("0.000005")
    high = Decimal("0.000070")
    observation = _observation()
    experiment = _sample_mass(
        Value(ValueKind.INTERVAL, interval_low=low, interval_high=high),
        "5-70 mg; converted to kg",
    )

    def assert_geometric() -> None:
        resolved = _resolved_mass_kg(observation, "row", experiment)
        # Independent of the production helper: sqrt(low * high).
        assert resolved.amount == (low * high).sqrt()

    assert_geometric()

    def arithmetic(low_kg: Decimal, high_kg: Decimal) -> Decimal:
        return (low_kg + high_kg) / 2

    monkeypatch.setattr(
        "simulator.battery.score._geometric_mean_mass_kg", arithmetic
    )
    with pytest.raises(AssertionError):
        assert_geometric()


def test_printed_typical_mass_is_derived_and_flagged() -> None:
    # Nagahara's unknown mass carries "~15 mg" and "Approximately 15 mg".
    located = Located(
        State.unknown("Source reports an approximate ~15 mg charge, not an exact mass."),
        _locator("Approximately 15 mg as stated in Methods."),
    )
    experiment = SimpleNamespace(
        sample=SimpleNamespace(mass_kg=located, volume_m3=None, form=None)
    )

    resolved = _resolved_mass_kg(_observation(), "row", experiment)

    assert resolved.amount == Decimal("15") * Decimal("1e-6")
    assert resolved.flag is not None
    assert resolved.flag.startswith("sample_mass_default_from_printed_typical:")
    assert "~15 mg" in resolved.flag
    assert "Approximately 15 mg" in resolved.flag
    assert resolved.endpoint_low_kg is None


def test_printed_volume_derives_mass_from_the_sphere_density() -> None:
    from simulator.battery.residue import _HASHIMOTO_DENSITY_KG_M3

    volume = Decimal("0.000001")
    located = Located(State.of(Value(ValueKind.POINT, point=volume)), _locator("1 cm3"))
    experiment = SimpleNamespace(
        sample=SimpleNamespace(mass_kg=None, volume_m3=located, form=None)
    )

    resolved = _resolved_mass_kg(_observation(), "row", experiment)

    assert resolved.amount == volume * Decimal(str(_HASHIMOTO_DENSITY_KG_M3))
    assert resolved.flag is not None
    assert resolved.flag.startswith("sample_mass_default_from_printed_geometry:")
    assert "m=rho*V" in resolved.flag


def test_nothing_printed_stays_sample_mass_not_stated() -> None:
    with pytest.raises(ResidueInventoryRefusal) as raised:
        _resolved_mass_kg(_observation(), "row", SimpleNamespace(sample=None))

    assert raised.value.reason == "sample_mass_not_stated"


def test_wide_endpoint_band_stays_comparable(monkeypatch) -> None:
    def assert_wide() -> None:
        import simulator.battery.score as score

        band = score._mass_endpoint_prediction_band(
            10.0, 1.0, 50.0, unit="oxide_wt_percent"
        )
        assert band["comparable"] is True
        assert band["lower"] == 1.0
        assert band["upper"] == 50.0
        assert band["point"] == 10.0

    assert_wide()

    def old_relative_width_gate(point, low, high, *, unit):
        del point, low, high, unit
        return {"comparable": False, "lower": 1.0, "upper": 50.0, "point": 10.0}

    monkeypatch.setattr(
        "simulator.battery.score._mass_endpoint_prediction_band",
        old_relative_width_gate,
    )
    with pytest.raises(AssertionError):
        assert_wide()


def test_explicit_vacuum_pressure_default_is_flagged() -> None:
    decision = _mass_loss_method_for_prediction(
        _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    )

    assert decision.total_pressure_Pa == pytest.approx(0.1)
    assert decision.buffered_fO2_log is None
    assert decision.species_backpressure_Pa is None
    assert decision.pressure_assumption is not None
    assert decision.pressure_assumption.startswith("pressure_default_applied:")
    assert "stated_default_total_pressure:" in decision.pressure_assumption


def test_vacuum_pressure_fill_is_mutation_killed(monkeypatch) -> None:
    def assert_filled() -> None:
        decision = _mass_loss_method_for_prediction(
            _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
        )
        assert decision.total_pressure_Pa == pytest.approx(0.1)
        assert decision.pressure_assumption is not None
        assert "pressure_default_applied:" in decision.pressure_assumption

    assert_filled()

    def drop_default(**_kwargs):
        return 101325.0, "pressure_default_applied: wrong-ambient"

    monkeypatch.setattr(
        "simulator.battery.residue._unstated_residue_pressure", drop_default
    )
    with pytest.raises(AssertionError):
        assert_filled()


def test_vacuum_text_selects_the_vacuum_default_not_ambient(monkeypatch) -> None:
    import simulator.battery.residue as residue

    decision = _mass_loss_method_for_prediction(_experiment(None))
    assert decision.total_pressure_Pa == pytest.approx(101325.0)
    assert decision.buffered_fO2_log is not None

    monkeypatch.setattr(residue, "_mass_loss_vacuum_printed", lambda *_args: True)
    vacuum = _mass_loss_method_for_prediction(_experiment(None))
    assert vacuum.total_pressure_Pa == pytest.approx(0.1)
    assert vacuum.buffered_fO2_log is None
    assert vacuum.pressure_assumption is not None
    assert vacuum.pressure_assumption.startswith("pressure_default_applied:")


def test_ambient_default_names_101325_pa() -> None:
    decision = _mass_loss_method_for_prediction(_experiment(MethodToken.DTA_DSC))

    assert decision.total_pressure_Pa == pytest.approx(101325.0)
    published = "\n".join(
        (decision.pressure_assumption or "", *decision.flags)
    )
    assert "pressure_default_applied:" in published
    assert "default=101325 Pa" in published
    assert "stated_default_total_pressure:" in published


def test_printed_pressure_wins_over_the_default() -> None:
    experiment = _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    experiment.pressure_environment.total_pressure_Pa = Located(
        State.of(Value(ValueKind.POINT, point=Decimal("50"))),
        _locator("printed chamber pressure"),
    )

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.total_pressure_Pa == pytest.approx(50.0)
    assert decision.pressure_assumption is None
    assert not any(
        str(flag).startswith("pressure_default_applied:") for flag in decision.flags
    )


def test_printed_pressure_interval_is_not_reduced() -> None:
    experiment = _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    experiment.pressure_environment.total_pressure_Pa = Located(
        State.of(
            Value(
                ValueKind.INTERVAL,
                interval_low=Decimal("0.001"),
                interval_high=Decimal("0.01"),
            )
        ),
        _locator("printed range"),
    )

    with pytest.raises(ResidueInventoryRefusal) as raised:
        _mass_loss_method_for_prediction(experiment)

    assert raised.value.reason == "total_pressure_not_stated"
    assert "no ruled reduction" in str(raised.value.detail)


def test_noncongruent_route_records_the_owner_pressure(monkeypatch) -> None:
    import simulator.battery.score as score

    decision = _mass_loss_method_for_prediction(
        _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    )
    experiment = SimpleNamespace(
        pressure_environment=SimpleNamespace(total_pressure_Pa=None)
    )

    def assert_owner_pressure() -> None:
        try:
            pressure = score._langmuir_route_pressure_pa(
                experiment,
                SimpleNamespace(),
                decision,
                congruent_vacuum_preset=False,
            )
        except ResidueInventoryRefusal as exc:
            raise AssertionError(exc.reason) from exc
        assert float(pressure) == pytest.approx(0.1)

    assert_owner_pressure()

    def old_refusal(*_args, **_kwargs):
        raise ResidueInventoryRefusal(
            "total_pressure_not_stated",
            "non-vacuum mass-loss decision left total pressure unset",
        )

    monkeypatch.setattr(score, "_langmuir_route_pressure_pa", old_refusal)
    with pytest.raises(AssertionError):
        assert_owner_pressure()


def test_flags_reach_the_scored_notice_strata() -> None:
    notices = _langmuir_preset_notices(
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
        (
            "pressure_default_applied: reason=total_pressure_not_stated; "
            "default=0.1 Pa; basis=vacuum melting; "
            "stated_default_total_pressure: default=1e-6 bar",
            "sample_mass_default_from_printed_range: "
            "low_kg=0.000005; high_kg=0.000070",
            "sample_mass_default_from_printed_typical: mass_kg=0.000015; quote=~15 mg",
        ),
        "unknown",
        geometry_default=False,
    )

    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and notice.reason.startswith("pressure_default_applied:")
        for notice in notices
    )
    mass_notices = [
        notice
        for notice in notices
        if notice.kind is NoticeKind.STATED_DEFAULT
        and notice.reason.startswith("sample_mass_default_")
    ]
    assert len(mass_notices) == 2
    assert all(
        notice.stated_default is not None
        and notice.stated_default.axis == "sample_mass_kg"
        for notice in mass_notices
    )
    strata = flagged_strata(notices)
    assert FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE in strata
    assert FLAGGED_STRATUM_STATED_DEFAULT in strata


def test_printed_range_prices_both_endpoints_on_the_prediction(monkeypatch) -> None:
    """The residue caller prices the owner's mean and both printed endpoints.

    Nagahara supplies a real residue row (temperature and clock). The sample
    mass is replaced with Richter's printed 5-70 mg interval. The integrator
    is patched, so this does not call OpenIMCC.
    """

    from dataclasses import replace
    from pathlib import Path

    import simulator.battery.residue as residue
    import simulator.battery.score as score
    from simulator.battery.migrate import Migrator
    from simulator.battery.records import Located
    from simulator.battery.score import ScoreContext

    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
    migrator = Migrator(root)
    migrator._migrate_extract(extract)
    migrator.finalize()
    result = migrator.result
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=root,
    )
    row = next(
        item
        for item in context.observations.values()
        if item.identity.quantity.is_value
        and item.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and item.identity.species is not None
        and item.identity.subtype is not None
        and item.identity.subtype.is_value
        and item.identity.subtype.value == "oxide_wt_percent"
    )
    formula = row.identity.species.formula
    experiment = context.experiments[row.experiment_id]
    low = Decimal("0.000005")
    high = Decimal("0.000070")
    replaced = replace(
        experiment,
        sample=replace(
            experiment.sample,
            mass_kg=Located(
                State.of(
                    Value(ValueKind.INTERVAL, interval_low=low, interval_high=high)
                ),
                getattr(experiment.sample.mass_kg, "locator", None),
            ),
        ),
    )
    context = replace(
        context,
        experiments={**context.experiments, replaced.experiment_id: replaced},
    )
    seen: list[Decimal] = []

    def predict(_engine, scoring, **_kwargs):
        mass = scoring.sample.mass_kg.state.value.point
        seen.append(Decimal(str(mass)))
        wt = {0: 40.0, 1: 30.0, 2: 55.0}[len(seen) - 1]
        return SimpleNamespace(
            composition_wt_pct={formula: wt},
            final_inventory_mol={formula: 1.0},
            engine_flags=(),
            engine_metadata=None,
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)
    prediction = score._langmuir_residue_prediction(
        context, row, Engine.OPENIMCC, {}
    )

    assert seen == [(low * high).sqrt(), low, high]
    assert prediction.value == Decimal("40.0")
    band = prediction.refusal_detail["residue_interval"]
    assert band["comparable"] is True
    assert band["point"] == 40.0
    assert band["lower"] == 30.0
    assert band["upper"] == 55.0
    assert any(
        notice.reason.startswith("sample_mass_default_from_printed_range:")
        for notice in prediction.notices
    )


def test_endpoint_band_is_stored_on_the_produced_prediction() -> None:
    band = _mass_endpoint_prediction_band(
        40.0, 30.0, 55.0, unit="oxide_wt_percent"
    )
    reference = SimpleNamespace(
        observation_id="d460-cell",
        source_id="d460-fixture",
        experiment_id="d460-experiment",
        identity=SimpleNamespace(quantity=None),
    )

    produced = _langmuir_cell_prediction(
        Engine.OPENIMCC,
        "openimcc",
        (),
        reference,
        reason="predicted",
        execution=ExecutionState.PRODUCED,
        refusal=RefusalReason.UNSUPPORTED,
        value=Decimal("40"),
        extra_detail={"reason": "predicted", "residue_interval": band},
    )

    assert produced.refusal_detail["residue_interval"]["comparable"] is True
    assert produced.refusal_detail["residue_interval"]["lower"] == 30.0
    assert produced.refusal_detail["residue_interval"]["upper"] == 55.0
    point = _langmuir_cell_prediction(
        Engine.OPENIMCC,
        "openimcc",
        (),
        reference,
        reason="predicted",
        execution=ExecutionState.PRODUCED,
        refusal=RefusalReason.UNSUPPORTED,
        value=Decimal("40"),
    )
    assert point.refusal_detail == {}


def test_owner_vacuum_and_ambient_numbers_are_the_existing_constants() -> None:
    vacuum, vacuum_flag = _unstated_residue_pressure(
        regime="free_molecular",
        assumption=None,
        experiment=_experiment(MethodToken.VACUUM_CHAMBER_PYROLYSIS),
        observation=None,
    )
    ambient, ambient_flag = _unstated_residue_pressure(
        regime="gas_film",
        assumption="mass_loss_method_assumption: default",
        experiment=_experiment(MethodToken.TGA),
        observation=None,
    )

    assert vacuum == pytest.approx(0.1)
    assert vacuum_flag.startswith("pressure_default_applied:")
    assert "1e-6 bar" in vacuum_flag
    assert ambient == pytest.approx(101325.0)
    assert "default=101325 Pa" in ambient_flag
    assert "stated_default_total_pressure:" in ambient_flag
