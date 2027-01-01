from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulator.battery.enums import MethodToken
from simulator.battery.records import State
from simulator.battery.residue import (
    ResidueInventoryRefusal,
    _mass_loss_method_for_prediction,
)


def _experiment(method: MethodToken):
    return SimpleNamespace(
        method=State.of(method),
        pressure_environment=SimpleNamespace(
            total_pressure_Pa=None,
            sweep_gas=None,
            regime=SimpleNamespace(regime_class=None),
        ),
        fO2_control=None,
    )


def test_tga_defaults_to_flagged_open_air_gas_film() -> None:
    decision = _mass_loss_method_for_prediction(_experiment(MethodToken.TGA))

    assert decision.regime == "gas_film"
    assert decision.carrier_gas == "N2"
    assert decision.carrier_pressure_Pa == 101325.0
    assert decision.species_backpressure_Pa == 0.0
    assert decision.buffered_fO2_log == pytest.approx(
        math.log10(0.21 * 101325.0 / 100000.0)
    )
    assert "method_bridge_tga_gas_film" in decision.assumption
    assert any(
        "carrier_air_as_n2_transport" in flag for flag in decision.flags
    )
    assert any(
        "mass_loss_far_field_species_backpressure_zero_open_purge" in flag
        for flag in decision.flags
    )


def test_unsupported_printed_carrier_keeps_n2_default_on_published_flags() -> None:
    printed_carrier = "not-a-carrier-xyz"
    experiment = _experiment(MethodToken.TGA)
    experiment.pressure_environment.sweep_gas = SimpleNamespace(
        species=printed_carrier
    )

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.carrier_gas == "N2"
    assert "method_bridge_tga_gas_film" in decision.assumption
    published = "\n".join((decision.assumption, *decision.flags))
    assert printed_carrier in published
    assert "default=N2" in published
    assert "not supported by the transport provider" in published
    assert "existing Chapman-Enskog carrier data" in published
    assert any(
        flag.startswith("mass_loss_carrier_unsupported_default:")
        for flag in decision.flags
    )


def test_air_redox_default_uses_the_environment_composition_owner(monkeypatch) -> None:
    import simulator.environment as environment

    calls = []

    def changed_air_composition(atmosphere: str, total_pressure: float):
        calls.append((atmosphere, total_pressure))
        return {"O2": total_pressure * 0.35, "N2": total_pressure * 0.65}

    monkeypatch.setattr(
        environment, "cover_gas_partial_pressures", changed_air_composition
    )
    decision = _mass_loss_method_for_prediction(_experiment(MethodToken.TGA))

    assert calls == [("air", 101325.0)]
    assert decision.buffered_fO2_log == pytest.approx(
        math.log10(0.35 * 101325.0 / 100000.0)
    )


def test_solar_furnace_defaults_to_air_and_vacuum_chamber_is_free_molecular() -> None:
    solar = _mass_loss_method_for_prediction(
        _experiment(MethodToken.SOLAR_FURNACE_PYROLYSIS)
    )
    vacuum = _mass_loss_method_for_prediction(
        _experiment(MethodToken.VACUUM_CHAMBER_PYROLYSIS)
    )

    assert solar.regime == "gas_film"
    assert solar.carrier_gas == "N2"
    assert solar.carrier_pressure_Pa == 101325.0
    assert "method_bridge_solar_furnace" in solar.assumption
    assert vacuum.regime == "free_molecular"
    assert vacuum.carrier_pressure_Pa == 0.0
    assert vacuum.species_backpressure_Pa == 0.0
    assert "method_bridge_vacuum_chamber_as_langmuir" in vacuum.assumption


def test_other_unknown_method_uses_flagged_langmuir_default() -> None:
    decision = _mass_loss_method_for_prediction(_experiment(MethodToken.DTA_DSC))

    assert decision.method == MethodToken.LANGMUIR_FREE_EVAPORATION.value
    assert decision.regime == "legacy_free_molecular"
    assert decision.carrier_pressure_Pa is None
    assert decision.species_backpressure_Pa == 0.0
    assert decision.total_pressure_Pa == 101325.0
    assert decision.buffered_fO2_log == pytest.approx(
        math.log10(0.21 * 101325.0 / 100000.0)
    )
    assert "mass_loss_method_assumption:" in decision.assumption
    assert "default=langmuir_free_evaporation" in decision.assumption
    assert any(
        flag.startswith("mass_loss_ambient_air_redox_default:")
        for flag in decision.flags
    )
    assert any("default=101325 Pa" in flag for flag in (
        decision.pressure_assumption or "",
        *decision.flags,
    ))
    carrier_flags = (
        "mass_loss_far_field_species_backpressure_zero_open_purge:",
        "mass_loss_carrier_unprinted_default_air:",
        "mass_loss_carrier_air_as_n2_transport:",
    )
    assert not any(
        flag.startswith(carrier_flags) for flag in decision.flags
    )


def test_explicit_langmuir_keeps_congruent_vacuum_preset() -> None:
    decision = _mass_loss_method_for_prediction(
        _experiment(MethodToken.LANGMUIR_FREE_EVAPORATION)
    )

    assert decision.method == MethodToken.LANGMUIR_FREE_EVAPORATION.value
    assert decision.regime == "legacy_free_molecular"
    assert decision.assumption is None
    assert decision.buffered_fO2_log is None
    assert decision.species_backpressure_Pa is None
    assert decision.total_pressure_Pa is None
    assert decision.carrier_pressure_Pa is None


def test_defaulted_langmuir_fo2_drop_is_mutation_killed(monkeypatch) -> None:
    import simulator.battery.residue as residue

    def assert_owner_fo2() -> None:
        decision = residue._mass_loss_method_for_prediction(
            _experiment(MethodToken.DTA_DSC)
        )
        assert decision.buffered_fO2_log == pytest.approx(
            math.log10(0.21 * 101325.0 / 100000.0)
        )
        assert decision.total_pressure_Pa == 101325.0
        assert decision.species_backpressure_Pa == 0.0

    assert_owner_fo2()
    real = residue._mass_loss_method_for_prediction

    def drop_fo2(*args, **kwargs):
        decision = real(*args, **kwargs)
        return replace(decision, buffered_fO2_log=None, flags=())

    monkeypatch.setattr(residue, "_mass_loss_method_for_prediction", drop_fo2)
    with pytest.raises(AssertionError):
        assert_owner_fo2()


def test_ambient_total_is_not_the_species_far_field(monkeypatch) -> None:
    import simulator.battery.residue as residue

    def assert_ambient_sink() -> None:
        assert residue._species_far_field_background_Pa(
            None, 101325.0, zero_background=False
        ) == 0.0

    assert_ambient_sink()
    assert residue._species_far_field_background_Pa(
        None, 0.0001, zero_background=False
    ) == pytest.approx(0.0001)
    assert residue._species_far_field_background_Pa(
        0.0, 101325.0, zero_background=False
    ) == 0.0
    assert residue._species_far_field_background_Pa(
        None, 101325.0, zero_background=True
    ) == 0.0

    def always_total(_species, total, *, zero_background):
        del zero_background
        return float(total or 0.0)

    monkeypatch.setattr(residue, "_species_far_field_background_Pa", always_total)
    with pytest.raises(AssertionError):
        assert_ambient_sink()


def test_missing_method_with_hydrogen_uses_flagged_open_sink_default() -> None:
    experiment = _experiment(MethodToken.TGA)
    experiment.method = None
    experiment.pressure_environment.sweep_gas = SimpleNamespace(species="H2")

    decision = _mass_loss_method_for_prediction(experiment)

    assert decision.regime == "gas_film"
    assert decision.carrier_pressure_Pa == 101325.0
    assert decision.species_backpressure_Pa == 0.0
    assert "ambient=H2" in decision.assumption
    assert "stagnant film estimate (Sh = 2); convection omitted" in decision.assumption
    assert any("default=0 Pa" in flag for flag in decision.flags)


@pytest.mark.parametrize("carrier,components,expected", [
    ("CO", (), True), ("CO2", (), True), ("H2", (), True), ("H2O", (), True),
    ("controlledO2", (), True), ("air", (), True), ("N2O", (), True),
    ("Ar", (), False), ("Ar", ("Ar", "N2O"), True), ("Ar with O2", ("Ar", "N2"), False),
    ("CO2-free Ar", (), False), ("no oxygen", (), False),
    ("dry air", (), True), ("Ar with ppm O2", (), True),
])
def test_film_reaction_notice_uses_resolved_carrier_then_components_then_text(
    carrier, components, expected,
):
    experiment = _experiment(MethodToken.TGA)
    experiment.pressure_environment.sweep_gas = SimpleNamespace(
        species=carrier, components=tuple(SimpleNamespace(species=c) for c in components),
    )
    decision = _mass_loss_method_for_prediction(experiment, temperature_K=1683.15)
    assert any("film_without_gas_reaction" in f for f in decision.flags) == expected


def test_georges_table_iii_6_missing_method_uses_stagnant_film() -> None:
    from simulator.battery.migrate import load_migrated_store
    from simulator.battery.score import _mass_loss_substitution

    source = "georges-2000-potassium-evaporation-thesis"
    _, experiments, observations = load_migrated_store(sources=(source,))
    row = next(
        row for row in observations.values()
        if "table_iii_6_al2o3_residue_composition" in row.observation_id
        and "row=georges-2000-iii-6-r004" in row.locator.note
    )
    decision = _mass_loss_method_for_prediction(
        experiments[row.experiment_id], observation=row, temperature_K=1683.15
    )
    assert decision.regime == "gas_film"
    assert decision.carrier_pressure_Pa == 101325.0
    assert decision.species_backpressure_Pa == 0.0
    assert decision.carrier_gas == "N2"
    assert any("CO" in flag and "default=N2" in flag for flag in decision.flags)
    assert "stagnant film estimate (Sh = 2); convection omitted" in decision.assumption
    assert "lower bound" not in decision.assumption
    assert "exposed area and diffusion path of this apparatus not modelled" in decision.assumption
    assert any("film_without_gas_reaction" in f and "Stefan" in f for f in decision.flags)
    assert "no gas film" not in decision.assumption
    assert _mass_loss_substitution(decision.assumption) == (
        "missing method", "stagnant sphere gas film (Sh=2)"
    )

    # Strip the buffer and carrier to isolate the DP-010 air default.
    def at_pressure(pa):
        identity = replace(row.identity, total_pressure_Pa=State.of(Decimal(pa)), fO2_Pa=None)
        return _mass_loss_method_for_prediction(
            experiments[row.experiment_id],
            observation=replace(row, identity=identity, point_conditions={}),
        )

    printed = at_pressure("80000")
    assert printed.carrier_pressure_Pa == 80000.0
    assert printed.pressure_assumption is None
    assert printed.buffered_fO2_log == pytest.approx(math.log10(16800 / 100000))
    vacuum = at_pressure("0.0001")
    assert vacuum.total_pressure_Pa == 0.0001
    assert vacuum.regime == "legacy_free_molecular"
    assert vacuum.carrier_pressure_Pa is None
    assert vacuum.buffered_fO2_log is None


def test_mendybaev_vacuum_ceiling_reaches_standalone_scorer() -> None:
    from simulator.battery.migrate import load_migrated_store
    from simulator.battery.score import _langmuir_route_pressure_pa

    source = "mendybaev-2013-fun-cai-evaporation"
    _, experiments, observations = load_migrated_store(sources=(source,))
    row = next(row for row in observations.values() if "row=fun1-10:" in row.observation_id)
    experiment = experiments[row.experiment_id]
    decision = _mass_loss_method_for_prediction(experiment, observation=row)
    assert decision.regime == "legacy_free_molecular"
    assert decision.carrier_pressure_Pa is None
    assert "printed upper bound used as the run pressure" in decision.pressure_bound_notice
    assert "before the temperature was raised to 1900 °C" in decision.pressure_bound_notice
    assert "not stated for the hold" in decision.pressure_bound_notice
    assert _langmuir_route_pressure_pa(
        experiment, row, decision, congruent_vacuum_preset=False
    ) == Decimal("0.0001")


def test_knudsen_effusion_remains_on_its_separate_ruling() -> None:
    with pytest.raises(ResidueInventoryRefusal) as raised:
        _mass_loss_method_for_prediction(_experiment(MethodToken.KNUDSEN_EFFUSION))

    assert raised.value.reason == "residue_method_unsupported"
