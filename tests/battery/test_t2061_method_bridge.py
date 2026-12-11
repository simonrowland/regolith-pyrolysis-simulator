from __future__ import annotations

import math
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
    # d-460: unstated total pressure on explicit Langmuir is the existing
    # 1e-6 bar default, flagged. It is not left unset. Oxygen stays congruent.
    assert decision.total_pressure_Pa == pytest.approx(0.1)
    assert decision.pressure_assumption is not None
    assert decision.pressure_assumption.startswith("pressure_default_applied:")
    assert "stated_default_total_pressure:" in decision.pressure_assumption
    assert decision.carrier_pressure_Pa is None


def test_defaulted_langmuir_fo2_drop_is_mutation_killed(monkeypatch) -> None:
    import simulator.battery.residue as residue
    from dataclasses import replace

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

    assert decision.method == MethodToken.LANGMUIR_FREE_EVAPORATION.value
    assert decision.species_backpressure_Pa == 0.0
    assert "ambient=H2" in decision.assumption
    assert any("default=0 Pa" in flag for flag in decision.flags)


def test_knudsen_effusion_remains_on_its_separate_ruling() -> None:
    with pytest.raises(ResidueInventoryRefusal) as raised:
        _mass_loss_method_for_prediction(_experiment(MethodToken.KNUDSEN_EFFUSION))

    assert raised.value.reason == "residue_method_unsupported"
