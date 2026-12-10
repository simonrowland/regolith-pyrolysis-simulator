"""JANAF endmember bridge for MELTS parent-oxide activities.

Na2O and MgO close on JANAF liquid tables, so the engine-frame offset
cancels. FeO does not: JANAF has no Fe2SiO4 liquid. These tests call the
production owner. The pure-limit activity is 1 when the endmember ratio
is the JANAF equilibrium constant, which is the limiting case, not a
pasted copy of the bridge formula.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import replace
from decimal import Decimal

import pytest

from engines.alphamelts.domain import (
    MELTS_PARENT_OXIDE_NOT_ENDMEMBER,
    PARENT_OXIDE_ENDMEMBER_BRIDGE,
    PARENT_OXIDE_JANAF_BRIDGES,
    melts_endmember_to_parent_oxide_activity,
    parent_oxide_janaf_endmember_bridge,
)
from simulator.battery.enums import Authority, Engine, Phase
from simulator.battery.migrate import REPO_ROOT, load_migrated_store
from simulator.battery.records import phase_token
from simulator.battery.score import (
    flagged_strata,
    fusion_comparison_reference,
    predict_with_engine,
)
from simulator.reference_data.janaf import (
    _formation_gibbs_energy_kj_per_mol_at,
    _janaf_rt_j_per_mol_K,
)
from tests.battery.test_melt_activity_requirements import (
    _case,
    _composition,
    _install_scoring_cell,
)

_REGO_ID = (
    "rego-1988-silicate-na2o-activities::rego_1988_fig3_cir_01"
)
_DOYLE_ID = (
    "doyle-1988-feo-activity-multicomponent-magma::"
    "doyle_1988_activity_p004_t01_r10_c1"
)
_KAMBAYASHI_ID = (
    "kambayashi-kato-1984-mgo-sio2-1973k::"
    "kambayashi_kato_1984_mgo_sio2_1973k_p006_t02_r02_c03"
)
_LIMIT_T = Decimal("1673.15")


def _carrier_activity_for_unit_parent(route, temperature: Decimal) -> float:
    """Endmember activity that the JANAF equilibrium constant says gives a=1.

    a_SiO2 is 1 in this construction. a_carrier / a_SiO2**nu_silica =
    exp(-ΔG°/RT), with ΔG° from the production JANAF interpolator.
    """

    g_carrier = _formation_gibbs_energy_kj_per_mol_at(
        route.carrier_table, temperature,
    )
    g_parent = _formation_gibbs_energy_kj_per_mol_at(
        route.parent_table, temperature,
    )
    g_silica = _formation_gibbs_energy_kj_per_mol_at(
        route.silica_table, temperature,
    )
    delta_kj = (
        g_carrier
        - Decimal(route.nu_silica) * g_silica
        - Decimal(route.nu_oxide) * g_parent
    )
    rt_j = _janaf_rt_j_per_mol_K(temperature)
    return float(((-delta_kj * Decimal("1000")) / rt_j).exp())


def _bridge_at_limit(parent: str, temperature: Decimal = _LIMIT_T):
    route = PARENT_OXIDE_JANAF_BRIDGES[parent]
    carrier = _carrier_activity_for_unit_parent(route, temperature)
    return parent_oxide_janaf_endmember_bridge(
        parent,
        quantity="activity",
        temperature_K=temperature,
        endmember_activities={route.carrier: carrier, "SiO2": 1.0},
    )


@pytest.fixture(scope="module")
def migrated_rows():
    _works, experiments, observations = load_migrated_store(
        REPO_ROOT,
        sources=(
            "rego-1988-silicate-na2o-activities",
            "doyle-1988-feo-activity-multicomponent-magma",
            "kambayashi-kato-1984-mgo-sio2-1973k",
        ),
    )
    return experiments, observations


def test_pure_endmember_limit_is_unit_activity():
    for parent in ("Na2O", "MgO"):
        result = _bridge_at_limit(parent)
        assert result is not None
        assert result.value == pytest.approx(1.0, rel=1e-8)
        assert result.refusal == ""
        assert result.notice.startswith(f"{PARENT_OXIDE_ENDMEMBER_BRIDGE};")
        route = PARENT_OXIDE_JANAF_BRIDGES[parent]
        assert route.reaction in result.notice
        assert route.carrier_table in result.notice
        assert route.parent_table in result.notice
        assert route.silica_table in result.notice
        assert "authority=bridge" in result.notice


def test_mutation_wrong_stoichiometric_coefficient_breaks_the_limit(monkeypatch):
    route = PARENT_OXIDE_JANAF_BRIDGES["MgO"]
    carrier = _carrier_activity_for_unit_parent(route, _LIMIT_T)
    monkeypatch.setitem(
        PARENT_OXIDE_JANAF_BRIDGES,
        "MgO",
        replace(route, nu_oxide=1),
    )
    result = parent_oxide_janaf_endmember_bridge(
        "MgO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities={route.carrier: carrier, "SiO2": 1.0},
    )
    assert result is not None and result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4)


def test_mutation_skipping_the_reference_conversion_breaks_the_limit(monkeypatch):
    monkeypatch.setattr(
        "engines.alphamelts.domain._bridge_reference_factor",
        lambda *_args, **_kwargs: Decimal(1),
    )
    result = _bridge_at_limit("Na2O")
    assert result is not None and result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4)


def test_missing_carrier_activity_is_refused():
    result = parent_oxide_janaf_endmember_bridge(
        "Na2O",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities={"SiO2": 0.4, "CaSiO3": 0.2},
    )
    assert result is not None
    assert result.value is None
    assert result.notice == ""
    assert result.refusal.startswith(f"{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:Na2O:")
    assert "Na2SiO3" in result.refusal
    assert "no a(Na2O) was invented" in result.refusal


def test_oxide_with_no_janaf_route_is_not_a_bridge():
    activities = {"Fe2SiO4": 0.3, "SiO2": 0.4, "CaSiO3": 0.2, "KAlSiO4": 0.1}
    for parent in ("FeO", "CaO", "K2O", "Cr2O3", "SiO2"):
        assert parent_oxide_janaf_endmember_bridge(
            parent,
            quantity="activity",
            temperature_K=_LIMIT_T,
            endmember_activities=activities,
        ) is None
    value, reason = melts_endmember_to_parent_oxide_activity(activities, "FeO")
    assert value is None
    assert "Fe2SiO4" in reason
    assert "pure-FeO liquid standard state the model does not define" in reason
    assert "JANAF" not in reason


def test_temperature_outside_janaf_rows_is_not_extrapolated():
    route = PARENT_OXIDE_JANAF_BRIDGES["Na2O"]
    result = parent_oxide_janaf_endmember_bridge(
        "Na2O",
        quantity="activity",
        temperature_K=Decimal("50"),
        endmember_activities={route.carrier: 0.2, "SiO2": 0.4},
    )
    assert result is not None
    assert result.value is None
    assert "no extrapolation" in result.refusal


def test_bridge_does_not_call_the_fitted_gamma_table(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("fitted gamma table was called")

    monkeypatch.setattr(
        "simulator.chemistry.melt_activity.melt_oxide_activity", boom,
    )
    monkeypatch.setattr(
        "simulator.chemistry.melt_activity.melt_oxide_activity_coefficient", boom,
    )
    result = _bridge_at_limit("Na2O")
    assert result is not None and result.value == pytest.approx(1.0, rel=1e-8)


def test_rego_na2o_row_is_a_flagged_bridge(monkeypatch, migrated_rows):
    experiments, observations = migrated_rows
    observation = observations[_REGO_ID]
    experiment = experiments[observation.experiment_id]
    assert observation.source_id == "rego-1988-silicate-na2o-activities"
    assert observation.identity.species.formula == "Na2O"
    assert observation.value.point is not None
    _install_scoring_cell(
        monkeypatch,
        melt_activities={"Na2SiO3": 0.25, "SiO2": 0.55, "CaSiO3": 0.1},
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        isolated=False,
    )
    assert prediction.value is not None
    assert prediction.value > 0
    assert prediction.authority in {Authority.BRIDGE, Authority.EXTRAPOLATED}
    assert prediction.authority is not Authority.CERTIFIED
    reasons = [notice.reason for notice in prediction.notices]
    assert any(reason.startswith(f"{PARENT_OXIDE_ENDMEMBER_BRIDGE};") for reason in reasons)
    assert any("Na2SiO3(l) = Na2O(l) + SiO2(l)" in reason for reason in reasons)
    assert any("Na-017/Na-013/O-038" in reason for reason in reasons)
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(prediction.notices)
    measured = float(observation.value.point)
    residual_dex = math.log10(float(prediction.value) / measured)
    warnings.warn(
        "Rego 1988 fig3 cir 01 synthetic endmember activities; "
        f"prediction={prediction.value} measured={observation.value.point} "
        f"residual_dex={residual_dex} NOT_IMAGE_CHECKED",
        UserWarning,
        stacklevel=1,
    )


def test_mutation_dropping_the_bridge_notice_drops_the_flag(monkeypatch, migrated_rows):
    experiments, observations = migrated_rows
    observation = observations[_REGO_ID]
    experiment = experiments[observation.experiment_id]
    real = parent_oxide_janaf_endmember_bridge

    def without_notice(*args, **kwargs):
        result = real(*args, **kwargs)
        return replace(result, notice="")

    monkeypatch.setattr(
        "engines.alphamelts.domain.parent_oxide_janaf_endmember_bridge",
        without_notice,
    )
    _install_scoring_cell(
        monkeypatch,
        melt_activities={"Na2SiO3": 0.25, "SiO2": 0.55},
    )
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        observation,
        experiment=experiment,
        isolated=False,
    )
    assert prediction.value is not None
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE not in flagged_strata(prediction.notices)


def test_mgo_scorer_attaches_the_forsterite_bridge(monkeypatch):
    experiment, _bench, observation = _case(
        composition=_composition(("MgO", "0.3"), ("SiO2", "0.7")),
        formula="MgO",
        temperature=Decimal("1673.15"),
    )
    _install_scoring_cell(
        monkeypatch,
        melt_activities={"Mg2SiO4": 0.12, "SiO2": 0.48},
    )
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        observation,
        experiment=experiment,
        isolated=False,
    )
    assert prediction.value is not None
    assert prediction.authority in {Authority.BRIDGE, Authority.EXTRAPOLATED}
    reasons = [notice.reason for notice in prediction.notices]
    assert any("Mg2SiO4(l) = 2 MgO(l) + SiO2(l)" in reason for reason in reasons)
    assert any("Mg-029/Mg-009/O-038" in reason for reason in reasons)
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(prediction.notices)


def test_feo_row_stays_a_typed_refusal_when_fayalite_is_reported(monkeypatch):
    experiment, _bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-7"),
        formula="FeO",
    )
    seen = _install_scoring_cell(
        monkeypatch,
        melt_activities={"Fe2SiO4": 0.3, "SiO2": 0.5},
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        isolated=False,
    )
    assert prediction.value is None
    assert seen["cell_calls"] == []
    assert "pure-FeO liquid standard state the model does not define" in (
        prediction.refusal_detail["engine_convention"]
    )
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE not in flagged_strata(prediction.notices)


def test_real_doyle_feo_row_is_not_given_a_bridge_number(migrated_rows):
    experiments, observations = migrated_rows
    observation = observations[_DOYLE_ID]
    experiment = experiments[observation.experiment_id]
    assert observation.source_id == "doyle-1988-feo-activity-multicomponent-magma"
    assert observation.identity.species.formula == "FeO"
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        observation,
        experiment=experiment,
        isolated=True,
    )
    assert prediction.value is None
    detail = prediction.refusal_detail or {}
    text = " ".join(str(part) for part in detail.values())
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE not in text
    assert "parent_oxide_endmember_bridge" not in text
    warnings.warn(
        "Doyle 1988 p004 t01 r10 c1 stayed a refusal; "
        f"detail={detail} NOT_IMAGE_CHECKED",
        UserWarning,
        stacklevel=1,
    )


def test_real_rego_and_kambayashi_engine_residuals(migrated_rows):
    """One ThermoEngine solve per family. The dex is reported, not tuned."""

    experiments, observations = migrated_rows
    rego = observations[_REGO_ID]
    rego_prediction = predict_with_engine(
        Engine.THERMOENGINE,
        rego,
        experiment=experiments[rego.experiment_id],
        isolated=True,
    )
    assert rego_prediction.value is not None, rego_prediction.refusal_detail
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(rego_prediction.notices)
    rego_dex = math.log10(
        float(rego_prediction.value) / float(rego.value.point)
    )
    kambayashi = observations[_KAMBAYASHI_ID]
    converted = fusion_comparison_reference(
        kambayashi, engine=Engine.THERMOENGINE,
    )
    # endmember.phase is a State whose value is the Phase token.
    assert (
        phase_token(converted.identity.reference_state.value.endmember)
        is Phase.L
    )
    kambayashi_prediction = predict_with_engine(
        Engine.THERMOENGINE,
        converted,
        experiment=experiments[kambayashi.experiment_id],
        isolated=True,
    )
    assert kambayashi_prediction.value is not None, (
        kambayashi_prediction.refusal_detail
    )
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(
        kambayashi_prediction.notices
    )
    assert not any(
        "reference_converted_via_fusion" in notice.reason
        for notice in kambayashi_prediction.notices
    )
    kambayashi_dex = math.log10(
        float(kambayashi_prediction.value) / float(converted.value.point)
    )
    warnings.warn(
        "ThermoEngine residuals NOT_IMAGE_CHECKED; "
        f"Rego Na2O dex={rego_dex} prediction={rego_prediction.value} "
        f"measured={rego.value.point}; "
        f"Kambayashi MgO dex={kambayashi_dex} "
        f"prediction={kambayashi_prediction.value} "
        f"fusion_converted_measured={converted.value.point}",
        UserWarning,
        stacklevel=1,
    )
