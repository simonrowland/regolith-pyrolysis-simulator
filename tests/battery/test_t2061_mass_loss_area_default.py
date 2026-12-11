from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import simulator.battery.residue as residue
from simulator.battery.residue import (
    ResidueChannel,
    ResidueInventoryRefusal,
    _formula_terms,
    _hashimoto_integrate_geometry,
    _mass_loss_area_inputs,
)
from simulator.battery.enums import NoticeKind, Quantity
from simulator.battery.score import (
    FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    _mass_loss_assumption_notices,
    flagged_strata,
)


def _missing_area_case():
    experiment = SimpleNamespace(
        sample=SimpleNamespace(
            form=None,
            mass_kg=None,
            volume_m3=None,
            surface_area_m2=None,
        ),
        apparatus=SimpleNamespace(
            geometry=SimpleNamespace(
                exposed_area_m2=None,
                cell_internal_dimensions={},
            )
        ),
    )
    observation = SimpleNamespace(
        observation_id="test-source::run-1",
        locator=SimpleNamespace(paragraph="run-1"),
        value=SimpleNamespace(point=0.2),
        point_conditions={},
    )
    return experiment, observation


def _integrated_mass_loss_fraction(area_m2: float, sample_mass_kg: float) -> float:
    initial_inventory = {
        "MgO": sample_mass_kg / _formula_terms("MgO")[1]
    }
    channels = (
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "mutation probe"),
        ResidueChannel("O2", "O2", None, 1.0, "stoichiometric coproduct"),
    )
    result = _hashimoto_integrate_geometry(
        initial_inventory,
        channels,
        lambda _inventory, logp: {
            "Mg": 0.001 / (10.0**logp) ** 0.5,
            "O2": 100000.0 * 10.0**logp,
        },
        temperature_K=2073.15,
        duration_s=60.0,
        steps=256,
        geometry_policy_id="sphere_shrinking",
        initial_area_m2=area_m2,
        initial_sample_mass_kg=sample_mass_kg,
        background_pressure_Pa=0.00013332236842105263,
    )
    assert result.refusal is None
    return result.evaporated_mol["Mg"] * _formula_terms("MgO")[1] / sample_mass_kg


def test_removing_missing_area_default_restores_typed_refusal(monkeypatch) -> None:
    experiment, observation = _missing_area_case()

    def removed_default(*_args, **_kwargs):
        raise ResidueInventoryRefusal("sample_geometry_not_stated")

    monkeypatch.setattr(residue, "_mass_loss_default_area", removed_default)
    with pytest.raises(ResidueInventoryRefusal) as failure:
        _mass_loss_area_inputs(
            experiment, observation, {}, sample_mass_kg=0.001
        )
    assert failure.value.reason == "sample_geometry_not_stated"


def test_changing_default_area_changes_integrated_mass_loss(monkeypatch) -> None:
    experiment, observation = _missing_area_case()
    sample_mass_kg = 0.001
    default = _mass_loss_area_inputs(
        experiment, observation, {}, sample_mass_kg=sample_mass_kg
    )[3]
    assert default is not None
    baseline_loss = _integrated_mass_loss_fraction(
        float(default["area_m2"]), sample_mass_kg
    )
    original_default = residue._mass_loss_default_area

    def doubled_default(*args, **kwargs):
        changed = dict(original_default(*args, **kwargs))
        changed["area_m2"] = 2.0 * float(changed["area_m2"])
        return changed

    monkeypatch.setattr(residue, "_mass_loss_default_area", doubled_default)
    changed = _mass_loss_area_inputs(
        experiment, observation, {}, sample_mass_kg=sample_mass_kg
    )[3]
    assert changed is not None
    changed_loss = _integrated_mass_loss_fraction(
        float(changed["area_m2"]), sample_mass_kg
    )
    assert changed_loss > baseline_loss


def test_area_default_uses_the_existing_unverified_apparatus_stratum() -> None:
    experiment, observation = _missing_area_case()
    default = _mass_loss_area_inputs(
        experiment, observation, {}, sample_mass_kg=0.001
    )[3]
    assert default is not None
    notice = _mass_loss_assumption_notices({
        "area_assumption": "mass_loss_area_default: "
        + json.dumps(default, sort_keys=True)
    })[0]
    assert notice.kind is NoticeKind.UNVERIFIED_APPARATUS
    assert notice.affected_quantities == (Quantity.MASS_LOSS_FRACTION,)
    assert flagged_strata((notice,)) == (FLAGGED_STRATUM_UNVERIFIED_APPARATUS,)
