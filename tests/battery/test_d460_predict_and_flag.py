"""d-460: unstated or ranged residue inputs are predicted and flagged.

The owners are residue._unstated_residue_pressure (via the method
decision), score._resolved_mass_kg, and residue._duration_seconds_with_source.
The source probes report match / mismatch / no_band from the scoring path.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

# The repository venv has a different OpenIMCC tree. Put the declared pin
# first before importing score.py, which loads the optional bridge.
_OPENIMCC_PIN_SOURCE = Path.home() / ".cache/regolith-engine/oimcc-66ec4a3/src"
sys.path.insert(0, str(_OPENIMCC_PIN_SOURCE))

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
    _duration_seconds_with_source,
    _mass_loss_method_for_prediction,
    _unstated_residue_pressure,
)
from simulator.battery.score import (
    FLAGGED_STRATUM_STATED_DEFAULT,
    FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
    _langmuir_cell_prediction,
    _langmuir_preset_notices,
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
    observation.identity.sample_mass_kg = State.of(Decimal("0.000015"))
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


def test_experiment_mass_precedence_is_mutation_killed(monkeypatch) -> None:
    import simulator.battery.score as score

    low = Decimal("0.000005")
    high = Decimal("0.000070")
    observation = _observation()
    observation.identity.sample_mass_kg = State.of(Decimal("0.000015"))
    experiment = _sample_mass(
        Value(ValueKind.INTERVAL, interval_low=low, interval_high=high),
        "5-70 mg; converted to kg",
    )

    def assert_printed_range_wins() -> None:
        resolved = score._resolved_mass_kg(observation, "row", experiment)
        assert resolved.amount == (low * high).sqrt()
        assert resolved.endpoint_low_kg == low
        assert resolved.endpoint_high_kg == high
        assert resolved.flag is not None
        assert resolved.flag.startswith("sample_mass_default_from_printed_range:")

    def assert_printed_geometry_wins() -> None:
        from simulator.battery.residue import _HASHIMOTO_DENSITY_KG_M3

        volume = Decimal("0.000001")
        geometry_experiment = SimpleNamespace(
            sample=SimpleNamespace(
                mass_kg=None,
                volume_m3=Located(
                    State.of(Value(ValueKind.POINT, point=volume)),
                    _locator("1 cm3"),
                ),
                form=None,
            )
        )
        resolved = score._resolved_mass_kg(
            observation, "row", geometry_experiment
        )
        assert resolved.amount == volume * Decimal(
            str(_HASHIMOTO_DENSITY_KG_M3)
        )
        assert resolved.flag is not None
        assert resolved.flag.startswith(
            "sample_mass_default_from_printed_geometry:"
        )

    assert_printed_range_wins()
    assert_printed_geometry_wins()
    original = score._resolved_mass_kg

    def old_identity_first(observation, sample_token, experiment=None):
        from simulator.battery.residue import _identity_sample_mass_kg

        identity_mass = _identity_sample_mass_kg(observation)
        if identity_mass is not None:
            return score._ResolvedMassKg(
                Decimal(str(identity_mass)), None, "identity.sample_mass_kg"
            )
        return original(observation, sample_token, experiment)

    monkeypatch.setattr(score, "_resolved_mass_kg", old_identity_first)
    with pytest.raises(AssertionError):
        assert_printed_range_wins()
    with pytest.raises(AssertionError):
        assert_printed_geometry_wins()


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


def _duration_range_experiment(low: Decimal, high: Decimal):
    located = Located(
        State.of(Value(ValueKind.INTERVAL, interval_low=low, interval_high=high)),
        Locator(
            source_path="raw/yakovlev-kosolapov-1972-basalt-fractional-vaporization.pdf",
            page=1,
            published_page=970,
            pdf_page_index=0,
            line_range="22-24",
            note="3-100 min",
        ),
    )
    return SimpleNamespace(
        thermal_schedule=SimpleNamespace(total_duration_s=located)
    )


def test_printed_duration_range_uses_geometric_mean_and_endpoints() -> None:
    low = Decimal(180)
    high = Decimal(6000)

    resolved = _duration_seconds_with_source(
        _duration_range_experiment(low, high), None
    )

    assert resolved.seconds == float((low * high).sqrt())
    assert resolved.endpoint_low_s == float(low)
    assert resolved.endpoint_high_s == float(high)
    assert resolved.source.startswith("experiment.thermal_schedule.total_duration_s")
    assert resolved.flag is not None
    assert resolved.flag.startswith("duration_default_from_printed_range:")
    assert "low_s=180" in resolved.flag
    assert "high_s=6000" in resolved.flag
    assert "geometric_mean_s" in resolved.flag
    assert "page=1" in resolved.flag
    assert "line_range=22-24" in resolved.flag
    assert resolved.stated_default is not None
    assert resolved.stated_default.axis == "duration_s"
    assert resolved.stated_default.assumed_value == str((low * high).sqrt())


def test_duration_geometric_mean_is_mutation_killed(monkeypatch) -> None:
    low = Decimal(180)
    high = Decimal(6000)
    experiment = _duration_range_experiment(low, high)

    def assert_geometric() -> None:
        resolved = _duration_seconds_with_source(experiment, None)
        assert resolved.seconds == float((low * high).sqrt())

    assert_geometric()

    def arithmetic(low_s: Decimal, high_s: Decimal) -> Decimal:
        return (low_s + high_s) / 2

    monkeypatch.setattr(
        "simulator.battery.residue._geometric_mean_duration_s", arithmetic
    )
    with pytest.raises(AssertionError):
        assert_geometric()


def test_printed_row_clock_precedes_experiment_range_and_is_mutation_killed(
    monkeypatch,
) -> None:
    import simulator.battery.residue as residue

    experiment = _duration_range_experiment(Decimal(180), Decimal(6000))
    observation = SimpleNamespace(
        point_conditions={
            "time_min": Located(
                State.of(Value(ValueKind.POINT, point=Decimal(7))),
                _locator("printed row clock 7 min"),
            )
        }
    )

    def assert_row_clock_wins() -> None:
        resolved = residue._duration_seconds_with_source(experiment, observation)
        assert resolved.seconds == 420.0
        assert resolved.source.startswith("point_conditions.time_min")
        assert resolved.endpoint_low_s is None
        assert resolved.flag is None

    assert_row_clock_wins()

    owner = residue._duration_seconds_with_source
    monkeypatch.setattr(
        residue,
        "_duration_seconds_with_source",
        lambda source_experiment, _observation: owner(source_experiment, None),
    )
    with pytest.raises(AssertionError):
        assert_row_clock_wins()


@pytest.mark.parametrize(
    ("low", "high"), [(Decimal(0), Decimal(60)), (Decimal(600), Decimal(60))]
)
def test_invalid_printed_duration_range_is_a_typed_refusal(
    low: Decimal, high: Decimal
) -> None:
    with pytest.raises(ResidueInventoryRefusal) as raised:
        _duration_seconds_with_source(_duration_range_experiment(low, high), None)

    assert raised.value.reason == "duration_not_stated"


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


def test_approximate_mass_points_stay_flagged_before_identity() -> None:
    approximate_mass = Value(
        ValueKind.POINT,
        point=Decimal("0.000015"),
        approximate=True,
    )
    observation = _observation()
    observation.identity.sample_mass_kg = State.of(Decimal("0.001"))
    experiment = _sample_mass(approximate_mass, "Printed about 15 mg per charge.")

    resolved_sample_mass = _resolved_mass_kg(observation, "row", experiment)

    assert resolved_sample_mass.amount == Decimal("0.000015")
    assert resolved_sample_mass.flag is not None
    assert resolved_sample_mass.flag.startswith(
        "sample_mass_default_from_printed_typical:"
    )
    assert "about 15 mg" in resolved_sample_mass.flag

    observation.point_conditions = {
        "sample_mass_kg": Located(
            State.of(approximate_mass), _locator("approximately 15 mg")
        )
    }
    resolved_condition_mass = _resolved_mass_kg(observation, "row")

    assert resolved_condition_mass.amount == Decimal("0.000015")
    assert resolved_condition_mass.flag is not None
    assert resolved_condition_mass.flag.startswith(
        "sample_mass_default_from_approximate_printed_point:"
    )


def test_approximate_sample_mass_rule_is_mutation_killed(monkeypatch) -> None:
    import simulator.battery.score as score

    approximate_mass = Value(
        ValueKind.POINT,
        point=Decimal("0.000015"),
        approximate=True,
    )
    observation = _observation()
    experiment = _sample_mass(approximate_mass, "method locator")

    def assert_approximate_mass_is_flagged() -> None:
        resolved = score._resolved_mass_kg(observation, "row", experiment)
        assert resolved.amount == Decimal("0.000015")
        assert resolved.flag is not None
        assert resolved.flag.startswith(
            "sample_mass_default_from_approximate_printed_point:"
        )

    assert_approximate_mass_is_flagged()
    original = score._resolved_mass_kg

    def old_treat_approximate_as_exact(observation, sample_token, experiment=None):
        located = experiment.sample.mass_kg
        return score._ResolvedMassKg(
            located.state.value.point,
            located.locator,
            "experiment.sample.mass_kg",
        )

    monkeypatch.setattr(score, "_resolved_mass_kg", old_treat_approximate_as_exact)
    with pytest.raises(AssertionError):
        assert_approximate_mass_is_flagged()
    monkeypatch.setattr(score, "_resolved_mass_kg", original)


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


def test_normalized_endpoint_hull_is_not_comparable(monkeypatch) -> None:
    def assert_not_comparable() -> None:
        import simulator.battery.score as score

        band = score._mass_endpoint_prediction_band(
            10.0, 1.0, 50.0, unit="oxide_wt_percent"
        )
        assert band["comparable"] is False
        assert band["lower"] == 1.0
        assert band["upper"] == 50.0
        assert band["point"] == 10.0

    assert_not_comparable()

    def incorrectly_comparable_hull(
        point,
        low,
        high,
        *,
        unit,
        basis="sample_mass_default_from_printed_range_endpoints",
    ):
        del point, low, high, unit, basis
        return {"comparable": True, "lower": 1.0, "upper": 50.0, "point": 10.0}

    monkeypatch.setattr(
        "simulator.battery.score._mass_endpoint_prediction_band",
        incorrectly_comparable_hull,
    )
    with pytest.raises(AssertionError):
        assert_not_comparable()


def test_langmuir_fe2o3_rows_use_the_printed_basis_and_mutation_is_killed(
    monkeypatch,
) -> None:
    import simulator.battery.score as score
    from simulator.melt_backend.openimcc_bridge import (
        FE2O3_TO_FEO_TOTAL_WT_FACTOR,
    )

    factor = float(FE2O3_TO_FEO_TOTAL_WT_FACTOR)

    def assert_printed_basis() -> None:
        model_formula, scale = score._langmuir_model_oxide_for_identity(
            "Fe2O3", {"FeO": 8.0}
        )
        assert model_formula == "FeO"
        assert 8.0 * factor * scale == pytest.approx(8.0)
        assert score._langmuir_model_oxide_for_identity(
            "FeO", {"FeO": 8.0}
        ) == ("FeO", 1.0)

    assert_printed_basis()
    monkeypatch.setattr(
        score,
        "_langmuir_model_oxide_for_identity",
        lambda formula, _composition: (formula, 1.0),
    )
    with pytest.raises(AssertionError):
        assert_printed_basis()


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
    published = decision.pressure_assumption
    assert published is not None
    assert published.startswith("mass_loss_total_pressure_assumption: ")
    assert "source total pressure is unstated" in published
    assert "default=101325 Pa" in published
    assert "stated_default_total_pressure:" in published
    notices = _langmuir_preset_notices(
        Quantity.RESIDUE_COMPONENT_COMPOSITION, (published,), "unknown",
        geometry_default=False,
    )
    assert FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE in flagged_strata(notices)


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


def test_printed_pressure_interval_uses_the_geometric_mean(monkeypatch) -> None:
    # 0.001 Pa to 0.01 Pa. sqrt(1e-5) Pa is the log midpoint.
    # The arithmetic mean is 0.0055 Pa and is not that midpoint.
    low = Decimal("0.001")
    high = Decimal("0.01")
    experiment = _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    experiment.pressure_environment.total_pressure_Pa = Located(
        State.of(
            Value(ValueKind.INTERVAL, interval_low=low, interval_high=high)
        ),
        _locator("printed range"),
    )

    def assert_geometric() -> None:
        decision = _mass_loss_method_for_prediction(experiment)
        # Independent of the production helper: sqrt(low * high).
        assert decision.total_pressure_Pa == float((low * high).sqrt())
        assert decision.pressure_endpoint_low_Pa == float(low)
        assert decision.pressure_endpoint_high_Pa == float(high)
        published = "\n".join(
            (decision.pressure_assumption or "", *decision.flags)
        )
        assert "pressure_default_from_printed_range:" in published
        assert "pressure_default_applied:" not in published
        assert decision.total_pressure_Pa != float((low + high) / 2)

    assert_geometric()

    def arithmetic(low_pa: Decimal, high_pa: Decimal) -> Decimal:
        return (low_pa + high_pa) / 2

    monkeypatch.setattr(
        "simulator.battery.residue._geometric_mean_pressure_pa", arithmetic
    )
    with pytest.raises(AssertionError):
        assert_geometric()


def _vacuum_interval_experiment(low: Decimal, high: Decimal):
    """Unknown method, vacuum regime, located structured pressure interval."""

    experiment = _experiment(None)
    experiment.regime = "vacuum_chamber_pyrolysis"
    experiment.pressure_environment.total_pressure_Pa = Located(
        State.of(
            Value(ValueKind.INTERVAL, interval_low=low, interval_high=high)
        ),
        _locator("printed vacuum range"),
    )
    return experiment


def test_vacuum_regime_printed_interval_beats_the_default(monkeypatch) -> None:
    """A vacuum row with a structured interval is not priced at 0.1 Pa.

    The regime default would be 0.1 Pa. The located Value interval wins:
    geometric mean, both endpoints, and pressure_default_from_printed_range.
    Replacing the mean with 0.1 Pa fails this test.
    """

    low = Decimal("0.001")
    high = Decimal("0.01")
    mean = float((low * high).sqrt())
    experiment = _vacuum_interval_experiment(low, high)

    def assert_interval() -> None:
        decision = _mass_loss_method_for_prediction(experiment)
        assert decision.regime == "free_molecular"
        assert decision.total_pressure_Pa == pytest.approx(mean)
        assert decision.total_pressure_Pa != pytest.approx(0.1)
        assert decision.pressure_endpoint_low_Pa == pytest.approx(float(low))
        assert decision.pressure_endpoint_high_Pa == pytest.approx(float(high))
        published = "\n".join(
            (decision.pressure_assumption or "", *decision.flags)
        )
        assert "pressure_default_from_printed_range:" in published
        assert "stated_default_total_pressure:" in published
        assert "pressure_default_applied:" not in published

    assert_interval()

    def regime_default(_low_pa: Decimal, _high_pa: Decimal) -> Decimal:
        return Decimal("0.1")

    monkeypatch.setattr(
        "simulator.battery.residue._geometric_mean_pressure_pa", regime_default
    )
    with pytest.raises(AssertionError):
        assert_interval()


def test_nonpositive_or_inverted_pressure_interval_is_invalid() -> None:
    cases = (
        (Decimal("0"), Decimal("1")),
        (Decimal("-1"), Decimal("2")),
        (Decimal("0.01"), Decimal("0.001")),
    )
    for low, high in cases:
        experiment = _vacuum_interval_experiment(low, high)
        with pytest.raises(ResidueInventoryRefusal) as raised:
            _mass_loss_method_for_prediction(experiment)
        assert raised.value.reason == "pressure_interval_invalid"
        assert raised.value.reason != "total_pressure_not_stated"


def test_noncongruent_route_records_the_owner_pressure(monkeypatch) -> None:
    """The route returns the owner's pressure, not the 0.1 Pa vacuum default.

    The previous mutation replaced this function with a refusal. That kill
    did not depend on the number. This mutation returns 0.1 Pa, and the
    assertion on the geometric mean fails.
    """

    import simulator.battery.score as score

    low = Decimal("0.001")
    high = Decimal("0.01")
    mean = float((low * high).sqrt())
    experiment = _vacuum_interval_experiment(low, high)
    decision = _mass_loss_method_for_prediction(experiment)

    def assert_owner_pressure() -> None:
        pressure = score._langmuir_route_pressure_pa(
            experiment,
            SimpleNamespace(),
            decision,
            congruent_vacuum_preset=False,
        )
        assert float(pressure) == pytest.approx(mean)
        assert float(pressure) != pytest.approx(0.1)

    assert_owner_pressure()

    def vacuum_default(*_args, **_kwargs):
        return Decimal("0.1")

    monkeypatch.setattr(score, "_langmuir_route_pressure_pa", vacuum_default)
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
            "sample_mass_default_from_approximate_printed_point: "
            "mass_kg=0.000015; basis=approximate printed point",
            "pressure_default_from_printed_range: low_Pa=0.001; high_Pa=0.01; "
            "geometric_mean_Pa=0.003162277660168379; "
            "stated_default_total_pressure: geometric_mean of the printed interval",
            "pressure_regime_unmapped: regime=not_a_real_regime; "
            "predicted=101325 Pa; "
            "stated_default_total_pressure: default=101325 Pa",
        ),
        "unknown",
        geometry_default=False,
    )

    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and notice.reason.startswith("pressure_default_applied:")
        for notice in notices
    )
    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and notice.reason.startswith("pressure_default_from_printed_range:")
        for notice in notices
    )
    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and "regime=not_a_real_regime" in notice.reason
        for notice in notices
    )
    mass_notices = [
        notice
        for notice in notices
        if notice.kind is NoticeKind.STATED_DEFAULT
        and notice.reason.startswith("sample_mass_default_")
    ]
    assert len(mass_notices) == 3
    assert all(
        notice.stated_default is not None
        and notice.stated_default.axis == "sample_mass_kg"
        for notice in mass_notices
    )
    range_notice = next(
        notice
        for notice in mass_notices
        if notice.reason.startswith("sample_mass_default_from_printed_range:")
    )
    typical_notice = next(
        notice
        for notice in mass_notices
        if notice.reason.startswith("sample_mass_default_from_printed_typical:")
    )
    assert range_notice.stated_default is not None
    assert (
        range_notice.stated_default.original_reason
        == "sample_mass_default_from_printed_range"
    )
    assert typical_notice.stated_default is not None
    assert typical_notice.stated_default.original_reason == "sample_mass_not_stated"
    approximate_notice = next(
        notice
        for notice in mass_notices
        if notice.reason.startswith(
            "sample_mass_default_from_approximate_printed_point:"
        )
    )
    assert approximate_notice.stated_default is not None
    assert (
        approximate_notice.stated_default.original_reason
        == "sample_mass_approximate_printed_point"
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
    assert band["comparable"] is False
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

    assert produced.refusal_detail["residue_interval"]["comparable"] is False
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


def test_printed_vacuum_regime_selects_the_vacuum_default() -> None:
    # Nagahara's method is unknown and its experiment regime is
    # vacuum_chamber_pyrolysis. That regime is the vacuum default, 0.1 Pa,
    # on the free-molecular return. It is not the ambient 101325 Pa fill.
    experiment = _experiment(None)
    experiment.regime = "vacuum_chamber_pyrolysis"

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.regime == "free_molecular"
    assert decision.total_pressure_Pa == pytest.approx(0.1)
    assert decision.carrier_pressure_Pa == 0.0
    assert decision.species_backpressure_Pa == 0.0
    assert decision.buffered_fO2_log is None
    assert decision.pressure_assumption is not None
    assert decision.pressure_assumption.startswith("pressure_default_applied:")
    assert "experiment_regime=vacuum_chamber_pyrolysis" in decision.pressure_assumption
    assert "1e-6 bar" in decision.pressure_assumption


def test_unmapped_regime_is_ambient_and_named() -> None:
    experiment = _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    experiment.regime = "not_a_real_regime"

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.total_pressure_Pa == pytest.approx(101325.0)
    published = "\n".join(
        (decision.pressure_assumption or "", *decision.flags)
    )
    assert "pressure_regime_unmapped:" in published
    assert "regime=not_a_real_regime" in published
    assert "pressure_default_applied:" not in published
    assert decision.buffered_fO2_log is not None


def test_quench_regime_stays_ambient() -> None:
    experiment = _experiment(MethodToken.QUENCH_EQUILIBRATION)
    experiment.regime = "quench_equilibration"

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.total_pressure_Pa == pytest.approx(101325.0)
    assert decision.regime != "free_molecular"
    published = "\n".join(
        (decision.pressure_assumption or "", *decision.flags)
    )
    assert "experiment_regime=quench_equilibration" in published
    assert "default=101325 Pa" in published


def test_flowing_gas_regime_is_one_atmosphere_of_that_gas(monkeypatch) -> None:
    import simulator.battery.residue as residue

    monkeypatch.setitem(
        residue._EXPERIMENT_REGIME_PRESSURE,
        "argon_flow_fixture",
        residue._ExperimentRegimePressure("flowing-gas", "Ar"),
    )
    experiment = _experiment(None)
    experiment.regime = "argon_flow_fixture"

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.regime == "gas_film"
    assert decision.total_pressure_Pa == pytest.approx(101325.0)
    assert decision.carrier_gas == "Ar"
    assert decision.carrier_pressure_Pa == pytest.approx(101325.0)
    published = "\n".join(
        (decision.pressure_assumption or "", decision.assumption or "", *decision.flags)
    )
    assert "1 atm of Ar" in published
    assert "printed_flowing_gas=Ar" in published


def test_extract_regimes_are_the_owner_table() -> None:
    """A new experiment regime fails here until the owner table maps it."""

    import subprocess
    from pathlib import Path

    import yaml

    from simulator.battery.residue import _EXPERIMENT_REGIME_PRESSURE

    root = Path(__file__).resolve().parents[2]
    files = subprocess.check_output(
        ["git", "ls-files", "data/literature/extracts"],
        cwd=root,
        text=True,
    ).splitlines()
    try:
        from yaml import CSafeLoader as loader
    except ImportError:
        from yaml import SafeLoader as loader
    found: set[str] = set()
    for rel in files:
        if not rel.endswith((".yaml", ".yml")):
            continue
        path = root / rel
        try:
            document = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)
        except yaml.YAMLError:
            if "/audits/" in f"/{rel}":
                continue
            raise
        if not isinstance(document, dict):
            continue
        raw = document.get("experiments")
        items: list[dict] = []
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("experiment_id", key)
                    items.append(item)
        elif isinstance(raw, list):
            items = [item for item in raw if isinstance(item, dict)]
        for item in items:
            regime = item.get("regime")
            if isinstance(regime, str) and regime.strip():
                found.add(regime.strip())

    assert found
    assert found == set(_EXPERIMENT_REGIME_PRESSURE)


def test_printed_pressure_range_prices_both_endpoints(monkeypatch) -> None:
    from dataclasses import replace
    from pathlib import Path

    import simulator.battery.residue as residue
    import simulator.battery.score as score
    from simulator.battery.migrate import Migrator
    from simulator.battery.score import ScoreContext

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
    )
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
    low = Decimal("0.001")
    high = Decimal("0.01")
    replaced = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.of(
                    Value(ValueKind.INTERVAL, interval_low=low, interval_high=high)
                ),
                experiment.pressure_environment.total_pressure_Pa.locator,
            ),
        ),
    )
    context = replace(
        context,
        experiments={**context.experiments, replaced.experiment_id: replaced},
    )
    seen: list[object] = []

    def predict(_engine, scoring, **_kwargs):
        value = scoring.pressure_environment.total_pressure_Pa.state.value
        if value.kind is ValueKind.POINT:
            seen.append(value.point)
        else:
            seen.append((value.interval_low, value.interval_high))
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

    assert seen[0] == (low, high)
    assert float(seen[1]) == pytest.approx(float(low))
    assert float(seen[2]) == pytest.approx(float(high))
    assert len(seen) == 3
    band = prediction.refusal_detail["residue_interval"]
    assert band["comparable"] is False
    assert band["point"] == 40.0
    assert band["lower"] == 30.0
    assert band["upper"] == 55.0
    assert band["basis"] == "pressure_default_from_printed_range_endpoints"
    priced = prediction.identity.total_pressure_Pa
    assert priced is not None and priced.is_value
    assert float(priced.value) == pytest.approx(float((low * high).sqrt()))
    assert float(priced.value) != pytest.approx(0.1)
    assert any(
        notice.reason.startswith("pressure_default_from_printed_range:")
        for notice in prediction.notices
    )


def test_joint_mass_and_pressure_ranges_use_the_four_corners(monkeypatch) -> None:
    """Both ranges on one row: the band is the four-corner hull.

    The corners are (mass, pressure) pairs. A union of the mass slice at
    the mean pressure and the pressure slice at the mean mass is not that
    hull. Nagahara's regime is vacuum_chamber_pyrolysis; the point pressure
    is still the geometric mean, not 0.1 Pa.
    """

    from dataclasses import replace
    from pathlib import Path

    import simulator.battery.residue as residue
    import simulator.battery.score as score
    from simulator.battery.migrate import Migrator
    from simulator.battery.score import ScoreContext

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
    )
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
    assert experiment.regime == "vacuum_chamber_pyrolysis"
    mass_low = Decimal("0.000005")
    mass_high = Decimal("0.000070")
    pressure_low = Decimal("0.001")
    pressure_high = Decimal("0.01")
    replaced = replace(
        experiment,
        sample=replace(
            experiment.sample,
            mass_kg=Located(
                State.of(
                    Value(
                        ValueKind.INTERVAL,
                        interval_low=mass_low,
                        interval_high=mass_high,
                    )
                ),
                getattr(experiment.sample.mass_kg, "locator", None),
            ),
        ),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.of(
                    Value(
                        ValueKind.INTERVAL,
                        interval_low=pressure_low,
                        interval_high=pressure_high,
                    )
                ),
                experiment.pressure_environment.total_pressure_Pa.locator,
            ),
        ),
    )
    context = replace(
        context,
        experiments={**context.experiments, replaced.experiment_id: replaced},
    )
    seen: list[object] = []

    def predict(_engine, scoring, **_kwargs):
        mass = Decimal(str(scoring.sample.mass_kg.state.value.point))
        value = scoring.pressure_environment.total_pressure_Pa.state.value
        if value.kind is ValueKind.POINT:
            seen.append((mass, Decimal(str(value.point))))
        else:
            seen.append((mass, value.interval_low, value.interval_high))
        wt = (40.0, 10.0, 90.0, 25.0, 70.0)[len(seen) - 1]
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

    mean_mass = (mass_low * mass_high).sqrt()
    assert seen[0] == (mean_mass, pressure_low, pressure_high)
    assert seen[1:] == [
        (mass_low, pressure_low),
        (mass_low, pressure_high),
        (mass_high, pressure_low),
        (mass_high, pressure_high),
    ]
    band = prediction.refusal_detail["residue_interval"]
    assert band["comparable"] is False
    assert band["point"] == 40.0
    assert band["lower"] == 10.0
    assert band["upper"] == 90.0
    assert band["basis"] == "sample_mass_and_pressure_printed_range_corners"
    priced = prediction.identity.total_pressure_Pa
    assert priced is not None and priced.is_value
    assert float(priced.value) == pytest.approx(float((pressure_low * pressure_high).sqrt()))
    assert float(priced.value) != pytest.approx(0.1)


def test_richter_2002_mass_interval_is_the_geometric_mean() -> None:
    from pathlib import Path

    from simulator.battery.migrate import Migrator

    root = Path(__file__).resolve().parents[2]
    migrator = Migrator(root)
    migrator._migrate_extract(root / "data/literature/extracts/kems-037-richter-2002.yaml")
    migrator.finalize()
    result = migrator.result
    low = Decimal("0.000005")
    high = Decimal("0.000070")
    seen = 0
    for local_id in ("b-133-evaporation", "b-113-evaporation", "bcai-evaporation"):
        suffix = f"::experiment::{local_id}"
        matches = [
            experiment
            for experiment in result.experiments.values()
            if str(experiment.experiment_id).endswith(suffix)
        ]
        assert len(matches) == 1
        resolved = _resolved_mass_kg(
            SimpleNamespace(point_conditions={}, identity=None, source_id=""),
            "row",
            matches[0],
        )
        assert resolved.amount == (low * high).sqrt()
        assert resolved.endpoint_low_kg == low
        assert resolved.endpoint_high_kg == high
        assert resolved.flag is not None
        assert resolved.flag.startswith("sample_mass_default_from_printed_range:")
        seen += 1
    assert seen == 3


def test_nagahara_prices_the_vacuum_default() -> None:
    """Nagahara residue rows. NOT IMAGE-CHECKED.

    The printed regime is vacuum_chamber_pyrolysis and the mass text is
    ~15 mg. The owner prices 0.1 Pa and that mass. OpenIMCC statuses are
    warned so the receipt can report match / mismatch / no_band. A vacuum
    free-molecular trajectory can consume the charge; that refusal is the
    residual, and it is not an ambient price.
    """

    import warnings
    from collections import Counter
    from pathlib import Path

    from simulator.battery.enums import Rail
    from simulator.battery.migrate import Migrator
    from simulator.battery.score import ScoreContext, score_store

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
    )
    local_ids = {
        "sio2-60-wt-pct-start",
        "sio2-62-wt-pct-start",
        "sio2-64-wt-pct-start",
        "sio2-68-wt-pct-start",
    }
    migrator = Migrator(root)
    migrator._migrate_extract(extract)
    migrator.finalize()
    result = migrator.result
    experiments = []
    for local_id in local_ids:
        suffix = f"::experiment::{local_id}"
        matches = [
            experiment
            for experiment in result.experiments.values()
            if str(experiment.experiment_id).endswith(suffix)
        ]
        assert len(matches) == 1
        experiment = matches[0]
        assert experiment.regime == "vacuum_chamber_pyrolysis"
        decision = _mass_loss_method_for_prediction(experiment)
        assert decision.total_pressure_Pa == pytest.approx(0.1)
        published = decision.pressure_assumption or ""
        assert published.startswith("pressure_default_applied:")
        assert "experiment_regime=vacuum_chamber_pyrolysis" in published
        assert "1e-6 bar" in published
        assert "default=101325 Pa" not in published
        experiments.append(experiment)
    rows = [
        row
        for row in result.observations.values()
        if any(
            str(row.experiment_id).endswith(f"::experiment::{local_id}")
            for local_id in local_ids
        )
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert rows
    for experiment in experiments:
        sample_rows = [
            row for row in rows if row.experiment_id == experiment.experiment_id
        ]
        assert sample_rows
        resolved = _resolved_mass_kg(sample_rows[0], "nagahara", experiment)
        assert resolved.amount == Decimal("15") * Decimal("1e-6")
        assert resolved.flag is not None
        assert resolved.flag.startswith("sample_mass_default_from_printed_typical:")
        assert "about 15 mg" in resolved.flag
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations={row.observation_id: row for row in rows},
        root=root,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    counts: Counter[str] = Counter()
    produced = 0
    refused: Counter[str] = Counter()
    assert residuals
    for residual in residuals:
        counts[residual.status.value] += 1
        if residual.numeric is None:
            detail = {} if residual.refusal is None else residual.refusal.detail
            engine_reason = str(detail.get("reason") or "")
            if not engine_reason and residual.refusal is not None:
                enum = getattr(residual.refusal.reason, "value", residual.refusal.reason)
                primary = detail.get("primary_check") or ""
                engine_reason = f"gate:{enum}:{primary}"
            refused[engine_reason] += 1
            continue
        produced += 1
        notices = " ".join(notice.reason for notice in residual.notices)
        assert "sample_mass_default_from_printed_typical:" in notices
        assert "pressure_default_applied:" in notices
        assert "experiment_regime=vacuum_chamber_pyrolysis" in notices
        assert "1e-6 bar" in notices
        assert "default=101325 Pa" not in notices
    warnings.warn(
        "D460-NAGAHARA "
        f"match={counts['match']} mismatch={counts['mismatch']} "
        f"no_band={counts['no_band']} numeric={produced} "
        f"refused={dict(refused)}",
        stacklevel=1,
    )
    assert counts["match"] + counts["mismatch"] + counts["no_band"] == produced


def _migrate_yakovlev(root):
    from simulator.battery.migrate import Migrator

    extract = (
        root
        / "data/literature/extracts/yakovlev-kosolapov-1972-basalt-fractional-vaporization.yaml"
    )
    migrator = Migrator(root)
    migrator._migrate_extract(extract)
    migrator.finalize()
    return migrator.result


def test_yakovlev_series_duration_range_survives_migration_without_row_assignment() -> None:
    import yaml

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/yakovlev-kosolapov-1972-basalt-fractional-vaporization.yaml"
    )
    document = yaml.safe_load(extract.read_text(encoding="utf-8"))
    raw_duration = document["experiments"][0]["thermal_schedule"]["total_duration_s"]
    assert raw_duration["state"]["value"] == {
        "kind": "interval",
        "interval_low": 180,
        "interval_high": 6000,
    }
    assert raw_duration["locator"]["line_range"] == "22-24"
    assert "3 × 60 = 180 s" in raw_duration["locator"]["note"]

    result = _migrate_yakovlev(root)
    experiment = next(
        item
        for item in result.experiments.values()
        if str(item.experiment_id).endswith(
            "::experiment::basalt-fractional-vaporization"
        )
    )
    rows = [
        row
        for row in result.observations.values()
        if row.experiment_id == experiment.experiment_id
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    numeric_rows = [row for row in rows if row.value.kind is ValueKind.POINT]
    assert len(numeric_rows) == 17
    for row in rows:
        assert row.identity.temperature_K.is_value
        conditions = row.point_conditions or {}
        row_temperature = conditions.get("temperature_K")
        assert row_temperature is not None
        assert row_temperature.state.is_value
        assert row_temperature.state.value == row.identity.temperature_K.value
        assert row_temperature.locator is not None
        row_time = conditions.get("time_min")
        assert row_time is not None and row_time.state.is_unknown
        assert row_time.locator is not None
        resolved = _duration_seconds_with_source(experiment, row)
        assert resolved.seconds == float((Decimal(180) * Decimal(6000)).sqrt())
        assert resolved.endpoint_low_s == 180.0
        assert resolved.endpoint_high_s == 6000.0
        assert resolved.flag is not None


def test_langmuir_joint_range_band_prices_all_mass_pressure_duration_corners(
    monkeypatch,
) -> None:
    from dataclasses import replace
    from itertools import product as cartesian_product

    import simulator.battery.residue as residue
    import simulator.battery.score as score
    from simulator.battery.migrate import Migrator
    from simulator.battery.records import ThermalSchedule
    from simulator.battery.score import ScoreContext

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
    )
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
    # This test exercises the series duration range. Remove row and identity
    # clocks so point-over-range precedence does not make it unreachable.
    row_conditions = dict(row.point_conditions or {})
    for field in ("duration_s", "duration_h", "time_min", "duration_min"):
        row_conditions.pop(field, None)
    row = replace(
        row,
        identity=replace(row.identity, exposure=None),
        point_conditions=row_conditions,
    )
    formula = row.identity.species.formula
    experiment = context.experiments[row.experiment_id]
    mass_low, mass_high = Decimal("0.000005"), Decimal("0.000070")
    pressure_low, pressure_high = Decimal("0.001"), Decimal("0.01")
    duration_low, duration_high = Decimal(180), Decimal(6000)
    replaced = replace(
        experiment,
        sample=replace(
            experiment.sample,
            mass_kg=Located(
                State.of(
                    Value(
                        ValueKind.INTERVAL,
                        interval_low=mass_low,
                        interval_high=mass_high,
                    )
                ),
                _locator("5-70 mg"),
            ),
        ),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.of(
                    Value(
                        ValueKind.INTERVAL,
                        interval_low=pressure_low,
                        interval_high=pressure_high,
                    )
                ),
                _locator("0.001-0.01 Pa"),
            ),
        ),
        thermal_schedule=ThermalSchedule(
            total_duration_s=Located(
                State.of(
                    Value(
                        ValueKind.INTERVAL,
                        interval_low=duration_low,
                        interval_high=duration_high,
                    )
                ),
                _locator("180-6000 seconds"),
            )
        ),
    )
    context = replace(
        context,
        experiments={**context.experiments, replaced.experiment_id: replaced},
    )
    seen: list[tuple[float, float, float]] = []

    def predict(_engine, scoring, **_kwargs):
        mass = scoring.sample.mass_kg.state.value
        pressure = scoring.pressure_environment.total_pressure_Pa.state.value
        duration = scoring.thermal_schedule.total_duration_s.state.value
        if duration.kind is ValueKind.POINT:
            duration_s = float(duration.point)
        elif (
            duration.kind is ValueKind.INTERVAL
            and duration.interval_low == duration.interval_high
        ):
            duration_s = float(duration.interval_low)
        else:
            duration_s = None
        if duration_s is not None:
            seen.append(
                (float(mass.point), float(pressure.point), duration_s)
            )
            amount = float(len(seen))
        else:
            amount = 4.5
        return SimpleNamespace(
            composition_wt_pct={formula: amount},
            final_inventory_mol={formula: 1.0},
            engine_flags=(),
            engine_metadata=None,
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)
    cache = {}
    prediction = score._langmuir_residue_prediction(
        context, row, Engine.OPENIMCC, cache
    )

    expected = set(
        cartesian_product(
            (float(mass_low), float(mass_high)),
            (float(pressure_low), float(pressure_high)),
            (float(duration_low), float(duration_high)),
        )
    )
    assert set(seen) == expected
    band = prediction.refusal_detail["residue_interval"]
    assert band["lower"] == 1.0
    assert band["upper"] == 8.0
    assert band["basis"] == (
        "sample_mass_and_pressure_and_duration_printed_range_corner_hull"
    )
    assert band["comparable"] is False
    assert score._mass_endpoint_prediction_band(
        1.0, 0.5, 2.0, unit="element_ppm"
    )["comparable"] is False
    assert any(
        notice.reason.startswith("duration_default_from_printed_range:")
        for notice in prediction.notices
    )

    # Duration changes the integrator output, so the existing prediction
    # cache must distinguish a different printed interval for the same row.
    longer_duration = Located(
        State.of(
            Value(
                ValueKind.INTERVAL,
                interval_low=duration_low,
                interval_high=Decimal(7200),
            )
        ),
        _locator("180-7200 seconds"),
    )
    longer_experiment = replace(
        replaced,
        thermal_schedule=ThermalSchedule(total_duration_s=longer_duration),
    )
    longer_context = replace(
        context,
        experiments={
            **context.experiments,
            longer_experiment.experiment_id: longer_experiment,
        },
    )
    score._langmuir_residue_prediction(
        longer_context, row, Engine.OPENIMCC, cache
    )
    expected_longer = set(
        cartesian_product(
            (float(mass_low), float(mass_high)),
            (float(pressure_low), float(pressure_high)),
            (float(duration_low), 7200.0),
        )
    )
    assert set(seen) == expected | expected_longer
    assert len(seen) == 16


def test_yakovlev_1972_scored_openimcc_duration_range_receipt() -> None:
    """Report all numeric statuses for the 17 Fe2O3-basis residue cells."""

    import subprocess
    import warnings
    from collections import Counter

    import openimcc

    from simulator.battery.enums import Rail
    from simulator.battery.score import ScoreContext, score_store
    from simulator.melt_backend.openimcc_bridge import (
        FE2O3_TO_FEO_TOTAL_WT_FACTOR,
    )

    root = Path(__file__).resolve().parents[2]
    result = _migrate_yakovlev(root)
    experiment = next(
        item
        for item in result.experiments.values()
        if str(item.experiment_id).endswith(
            "::experiment::basalt-fractional-vaporization"
        )
    )
    rows = [
        row
        for row in result.observations.values()
        if row.experiment_id == experiment.experiment_id
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.value.kind is ValueKind.POINT
    ]
    assert len(rows) == 17
    rows_by_id = {row.observation_id: row for row in rows}
    assert all(row.identity.species is not None for row in rows)
    assert float(FE2O3_TO_FEO_TOTAL_WT_FACTOR) == pytest.approx(0.89981, abs=5e-6)
    package_root = Path(openimcc.__file__).resolve().parent
    package_hash = subprocess.check_output(
        ["sh", "-c", "find . -name '*.py' | sort | xargs shasum | shasum"],
        cwd=package_root,
        text=True,
    ).split()[0][:12]
    assert package_hash == "308672269d6e"

    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=root,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    target_ids = set(rows_by_id)
    residuals = [row for row in residuals if row.reference in target_ids]
    statuses: Counter[str] = Counter()
    refusals: Counter[str] = Counter()
    identity_unknown_fields: list[tuple[str, object]] = []
    row_outcomes: list[str] = []
    numeric = 0
    ferric_rows = 0
    for residual in residuals:
        if residual.numeric is None:
            refusal = residual.refusal
            detail = {} if refusal is None else refusal.detail
            reason = str(
                detail.get("reason")
                or ("" if refusal is None else refusal.reason.value)
            )
            refusals[reason] += 1
            if reason == "identity_unknown":
                identity_unknown_fields.append(
                    (residual.reference, detail.get("fields"))
                )
            row_outcomes.append(
                f"{residual.reference}:{rows_by_id[residual.reference].identity.species.formula}:{reason}"
            )
            continue
        numeric += 1
        statuses[residual.status.value] += 1
        row_outcomes.append(
            f"{residual.reference}:{rows_by_id[residual.reference].identity.species.formula}:{residual.status.value}"
        )
        reasons = " ".join(notice.reason for notice in residual.notices)
        assert "duration_default_from_printed_range:" in reasons
        if rows_by_id[residual.reference].identity.species.formula == "Fe2O3":
            ferric_rows += 1
            assert any(
                "openimcc_ferric_fold:" in notice.reason
                for notice in residual.notices
            )
            assert any(
                notice.stated_default is not None
                and notice.stated_default.axis == "duration_s"
                for notice in residual.notices
            )
    warnings.warn(
        "D460-YAKOVLEV-1972 "
        f"rows={len(rows)} numeric={numeric} match={statuses['match']} "
        f"mismatch={statuses['mismatch']} no_band={statuses['no_band']} "
        f"next_refusal={dict(refusals)} row_outcomes={sorted(row_outcomes)} "
        f"Fe2O3_fold_factor={float(FE2O3_TO_FEO_TOTAL_WT_FACTOR):.5f} "
        f"openimcc_file={openimcc.__file__} openimcc_hash={package_hash}",
        stacklevel=1,
    )
    assert numeric + sum(refusals.values()) == len(rows)
    assert refusals["duration_not_stated"] == 0
    assert numeric == 16
    assert refusals == Counter({"residue_metric_domain": 1})
    assert identity_unknown_fields == []
    assert sum(
        row.identity.species.formula == "Fe2O3" for row in rows
    ) == 2
    if numeric:
        assert ferric_rows == 2
    assert statuses["match"] + statuses["mismatch"] + statuses["no_band"] == numeric
