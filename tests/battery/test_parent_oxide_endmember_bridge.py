"""Engine-frame endmember bridge for MELTS parent-oxide activities.

Na2O, MgO, FeO, CaO, K2O, and Cr2O3 close when the solve reports
pure-endmember μ°. The carrier and every engine cofactor use those
engine μ°. The parent standard state is JANAF ΔfG plus the element
reference term, on the same apparent-G convention. K2O adds the cited
fusion estimate because it has no liquid JANAF table. These tests call
the production owner. The unit limit supplies engine μ° that are not
the JANAF ΔfG of the carrier.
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
from simulator.melt_backend.pure_phase_janaf_score import (
    ELEMENT_REFERENCE_TABLES,
    element_reference_g_kJ_mol,
)
from simulator.physical_constants import GAS_CONSTANT_DECIMAL
from simulator.reference_data.janaf import (
    _formation_gibbs_energy_kj_per_mol_at,
    _janaf_rt_j_per_mol_K,
    interpolated_published_column,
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
# Apparent-G scale, chosen so each one is far from the JANAF ΔfG of that
# liquid. The unit limit derives the carrier activity from these values.
_ENGINE_MU0_J = {
    "Na2SiO3": -2_400_000.0,
    "Mg2SiO4": -3_600_000.0,
    "SiO2": -1_800_000.0,
    "Fe2SiO4": -2_100_000.0,
    "CaSiO3": -2_800_000.0,
    "KAlSiO4": -3_200_000.0,
    "Al2O3": -1_900_000.0,
    "MgCr2O4": -2_600_000.0,
}
# Oxygen is O2. These counts are the formation-reaction stoichiometry,
# not a second parse of the bridge's formula reader.
_PARENT_REFERENCE_COUNTS = {
    "Na2O": (("Na", Decimal("2")), ("O2", Decimal("0.5"))),
    "MgO": (("Mg", Decimal("1")), ("O2", Decimal("0.5"))),
    "FeO": (("Fe", Decimal("1")), ("O2", Decimal("0.5"))),
    "CaO": (("Ca", Decimal("1")), ("O2", Decimal("0.5"))),
    "K2O": (("K", Decimal("2")), ("O2", Decimal("0.5"))),
    "Cr2O3": (("Cr", Decimal("2")), ("O2", Decimal("1.5"))),
}


def _parent_apparent_J(route, temperature: Decimal) -> Decimal:
    """JANAF parent liquid on the apparent-G convention, J/mol.

    Independent of ``apparent_gibbs_from_janaf_formation_kJ_mol``: the
    element counts above are written out, and g_ref is the production
    enthalpy/entropy chord.
    """

    total = _formation_gibbs_energy_kj_per_mol_at(route.parent_table, temperature)
    for element, count in _PARENT_REFERENCE_COUNTS[route.parent]:
        table_id = ELEMENT_REFERENCE_TABLES[element]
        enthalpy = interpolated_published_column(
            table_id, "enthalpy_increment", temperature,
        )
        entropy = interpolated_published_column(
            table_id, "entropy", temperature,
        )
        reference = Decimal(str(element_reference_g_kJ_mol(
            float(enthalpy), float(entropy), float(temperature),
        )))
        total += count * reference
    if route.parent_standard == "crystal_plus_cited_fusion":
        # The fusion owner, not a second copy of ΔH*(1 − T/Tm).
        from simulator.reference_data.janaf import (
            _FUSION_ENTHALPY_ESTIMATES,
            _janaf_fusion_gibbs_kJ_per_mol,
        )

        estimate = _FUSION_ENTHALPY_ESTIMATES[route.parent]
        total += _janaf_fusion_gibbs_kJ_per_mol(
            estimate.delta_h_fus_J_per_mol / Decimal(1000),
            temperature,
            estimate.melting_K,
        )
    return total * Decimal("1000")


def _frame_activity(route, temperature, activities, mu0) -> float:
    delta_J = (
        Decimal(str(mu0[route.carrier]))
        - Decimal(route.nu_silica) * Decimal(str(mu0["SiO2"]))
        - Decimal(route.nu_oxide) * _parent_apparent_J(route, temperature)
    )
    factor = (
        delta_J / (Decimal(route.nu_oxide) * GAS_CONSTANT_DECIMAL * temperature)
    ).exp()
    ratio = Decimal(str(activities[route.carrier])) / (
        Decimal(str(activities["SiO2"])) ** route.nu_silica
    )
    return float((ratio ** (Decimal(1) / Decimal(route.nu_oxide))) * factor)


def _rejected_janaf_activity(route, temperature, activities) -> float:
    """The shipped exponent: JANAF ΔfG for the carrier and SiO2 as well."""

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
    factor = (
        (delta_kj * Decimal("1000")) / (Decimal(route.nu_oxide) * rt_j)
    ).exp()
    ratio = Decimal(str(activities[route.carrier])) / (
        Decimal(str(activities["SiO2"])) ** route.nu_silica
    )
    return float((ratio ** (Decimal(1) / Decimal(route.nu_oxide))) * factor)


def _is_janaf_table_id(table_id: str) -> bool:
    if not table_id or "-" not in table_id:
        return False
    head, tail = table_id.split("-", 1)
    return bool(head) and head[0].isupper() and tail.isdigit()


def _mu0_far_from_janaf(route, temperature: Decimal) -> dict[str, float]:
    mu0 = {route.carrier: _ENGINE_MU0_J[route.carrier]}
    for cofactor in route.cofactors:
        if cofactor.source == "engine":
            mu0[cofactor.oxide] = _ENGINE_MU0_J[cofactor.oxide]
        else:
            nested = PARENT_OXIDE_JANAF_BRIDGES[cofactor.oxide]
            mu0.update(_mu0_far_from_janaf(nested, temperature))
    for table_id, name in (
        (route.carrier_table, route.carrier),
        (route.silica_table, "SiO2"),
    ):
        if not _is_janaf_table_id(table_id) or name not in mu0:
            continue
        janaf_J = (
            _formation_gibbs_energy_kj_per_mol_at(table_id, temperature)
            * Decimal("1000")
        )
        assert abs(Decimal(str(mu0[name])) - janaf_J) > Decimal("10000")
    return mu0


def _unit_limit_activities(route, temperature, mu0) -> dict[str, float]:
    """Cofactor activities that make a(parent)=1, and the carrier that does it.

    a_carrier = exp(-Δ / RT) when every cofactor activity is 1. A bridge
    cofactor is not an endmember: its activity of 1 is the nested route's
    own unit limit. Δ uses the engine μ° and the parent apparent G, so
    this is not the JANAF equilibrium constant.
    """

    delta_J = Decimal(str(mu0[route.carrier]))
    activities: dict[str, float] = {}
    for cofactor in route.cofactors:
        coeff = (
            cofactor.nu if isinstance(cofactor.nu, Decimal) else Decimal(cofactor.nu)
        )
        if cofactor.source == "engine":
            mu_j = Decimal(str(mu0[cofactor.oxide]))
            activities[cofactor.oxide] = 1.0
        else:
            nested = PARENT_OXIDE_JANAF_BRIDGES[cofactor.oxide]
            mu_j = _parent_apparent_J(nested, temperature)
            activities.update(_unit_limit_activities(nested, temperature, mu0))
        delta_J = delta_J - coeff * mu_j
    coeff_p = (
        route.nu_oxide if isinstance(route.nu_oxide, Decimal) else Decimal(route.nu_oxide)
    )
    delta_J = delta_J - coeff_p * _parent_apparent_J(route, temperature)
    assert abs(delta_J) > Decimal("10000")
    carrier = float(((-delta_J) / (GAS_CONSTANT_DECIMAL * temperature)).exp())
    activities[route.carrier] = carrier
    return activities


def _bridge_at_limit(parent: str, temperature: Decimal = _LIMIT_T):
    route = PARENT_OXIDE_JANAF_BRIDGES[parent]
    mu0 = _mu0_far_from_janaf(route, temperature)
    activities = _unit_limit_activities(route, temperature, mu0)
    return parent_oxide_janaf_endmember_bridge(
        parent,
        quantity="activity",
        temperature_K=temperature,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
    )


@pytest.fixture(scope="module")
def migrated_rows():
    _works, experiments, observations = load_migrated_store(
        REPO_ROOT,
        sources=(
            "rego-1988-silicate-na2o-activities",
            "doyle-1988-feo-activity-multicomponent-magma",
            "kambayashi-kato-1984-mgo-sio2-1973k",
            "kume-2000-cao-activities",
            "oeltjen-1999-coal-slag-thermochemistry",
            "wang-2009-cr-slag-kems-original",
            "gaillard-2003-hydrous-silicic-melt-activity",
        ),
    )
    return experiments, observations


def test_pure_endmember_limit_is_unit_activity():
    """Engine μ° on the apparent-G scale, not a JANAF ΔfG round-trip."""

    for parent in ("Na2O", "MgO", "FeO", "CaO", "K2O", "Cr2O3"):
        route = PARENT_OXIDE_JANAF_BRIDGES[parent]
        mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
        activities = _unit_limit_activities(route, _LIMIT_T, mu0)
        result = parent_oxide_janaf_endmember_bridge(
            parent,
            quantity="activity",
            temperature_K=_LIMIT_T,
            endmember_activities=activities,
            engine_standard_gibbs_J_mol=mu0,
        )
        assert result is not None
        assert result.value == pytest.approx(1.0, rel=1e-8)
        assert result.refusal == ""
        assert result.notice.startswith(f"{PARENT_OXIDE_ENDMEMBER_BRIDGE};")
        assert route.reaction in result.notice
        assert route.parent_table in result.notice
        assert "Berman/MELTS" in result.notice
        assert "elements at 298.15 K" in result.notice
        assert "1 bar" in result.notice
        assert "authority=bridge" in result.notice
        assert "standard_state=JANAF liquid formation Gibbs" not in result.notice
    for parent in ("Na2O", "MgO"):
        route = PARENT_OXIDE_JANAF_BRIDGES[parent]
        mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
        activities = _unit_limit_activities(route, _LIMIT_T, mu0)
        rejected = _rejected_janaf_activity(route, _LIMIT_T, activities)
        assert rejected != pytest.approx(1.0, rel=1e-4)
    k2o = parent_oxide_janaf_endmember_bridge(
        "K2O",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=_unit_limit_activities(
            PARENT_OXIDE_JANAF_BRIDGES["K2O"],
            _LIMIT_T,
            _mu0_far_from_janaf(PARENT_OXIDE_JANAF_BRIDGES["K2O"], _LIMIT_T),
        ),
        engine_standard_gibbs_J_mol=_mu0_far_from_janaf(
            PARENT_OXIDE_JANAF_BRIDGES["K2O"], _LIMIT_T,
        ),
    )
    assert k2o is not None
    assert "k2o_liquid=crystal_plus_cited_fusion" in k2o.notice
    assert "JANAF K-012 liquid" not in k2o.notice
    chromia = parent_oxide_janaf_endmember_bridge(
        "Cr2O3",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=_unit_limit_activities(
            PARENT_OXIDE_JANAF_BRIDGES["Cr2O3"],
            _LIMIT_T,
            _mu0_far_from_janaf(PARENT_OXIDE_JANAF_BRIDGES["Cr2O3"], _LIMIT_T),
        ),
        engine_standard_gibbs_J_mol=_mu0_far_from_janaf(
            PARENT_OXIDE_JANAF_BRIDGES["Cr2O3"], _LIMIT_T,
        ),
    )
    assert chromia is not None
    assert "mu0_SiO2" not in chromia.notice
    assert "a_SiO2" not in chromia.notice
    assert "Mg2SiO4" in chromia.notice


def test_engine_mu0_different_from_janaf_changes_the_exponent():
    """A carrier/SiO2 μ° that is not JANAF ΔfG must move the activity.

    The oracle is the one-line frame combination. The rejected exponent
    ignores the engine μ° and must not match.
    """

    for parent in ("Na2O", "MgO"):
        route = PARENT_OXIDE_JANAF_BRIDGES[parent]
        mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
        activities = {route.carrier: 0.25, "SiO2": 0.55}
        result = parent_oxide_janaf_endmember_bridge(
            parent,
            quantity="activity",
            temperature_K=_LIMIT_T,
            endmember_activities=activities,
            engine_standard_gibbs_J_mol=mu0,
        )
        assert result is not None and result.value is not None
        oracle = _frame_activity(route, _LIMIT_T, activities, mu0)
        rejected = _rejected_janaf_activity(route, _LIMIT_T, activities)
        assert result.value == pytest.approx(oracle, rel=1e-8)
        assert result.value != pytest.approx(rejected, rel=1e-4)


def test_mutation_wrong_stoichiometric_coefficient_breaks_the_limit(monkeypatch):
    route = PARENT_OXIDE_JANAF_BRIDGES["MgO"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    monkeypatch.setitem(
        PARENT_OXIDE_JANAF_BRIDGES,
        "MgO",
        replace(route, nu_oxide=1),
    )
    result = parent_oxide_janaf_endmember_bridge(
        "MgO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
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


def test_missing_engine_standard_state_is_a_typed_refusal():
    route = PARENT_OXIDE_JANAF_BRIDGES["Na2O"]
    result = parent_oxide_janaf_endmember_bridge(
        "Na2O",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities={route.carrier: 0.2, "SiO2": 0.4},
    )
    assert result is not None
    assert result.value is None
    assert result.notice == ""
    assert "engine pure-endmember standard-state Gibbs energy was not reported" in (
        result.refusal
    )
    assert "no a(Na2O) was invented" in result.refusal
    partial = parent_oxide_janaf_endmember_bridge(
        "Na2O",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities={route.carrier: 0.2, "SiO2": 0.4},
        engine_standard_gibbs_J_mol={"SiO2": _ENGINE_MU0_J["SiO2"]},
    )
    assert partial is not None and partial.value is None
    assert "Na2SiO3" in partial.refusal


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
    for parent in ("SiO2", "MnO", "P2O5"):
        assert parent_oxide_janaf_endmember_bridge(
            parent,
            quantity="activity",
            temperature_K=_LIMIT_T,
            endmember_activities=activities,
        ) is None
    for parent in ("FeO", "CaO", "K2O", "Cr2O3"):
        result = parent_oxide_janaf_endmember_bridge(
            parent,
            quantity="activity",
            temperature_K=_LIMIT_T,
            endmember_activities=activities,
        )
        assert result is not None
        assert result.value is None
        assert result.notice == ""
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


def test_synthetic_cell_without_engine_mu0_is_refused(monkeypatch, migrated_rows):
    experiments, observations = migrated_rows
    observation = observations[_REGO_ID]
    experiment = experiments[observation.experiment_id]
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
    assert prediction.value is None
    detail = prediction.refusal_detail or {}
    assert "engine pure-endmember standard-state Gibbs" in str(detail.get("converter"))
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE not in flagged_strata(prediction.notices)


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
        endmember_standard_gibbs_J_mol=_ENGINE_MU0_J,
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
    assert any("Berman/MELTS" in reason and "Na-013" in reason for reason in reasons)
    assert not any(
        "standard_state=JANAF liquid formation Gibbs" in reason for reason in reasons
    )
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
        endmember_standard_gibbs_J_mol=_ENGINE_MU0_J,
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
        endmember_standard_gibbs_J_mol=_ENGINE_MU0_J,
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
    assert any("Berman/MELTS" in reason and "Mg-009" in reason for reason in reasons)
    assert not any(
        "standard_state=JANAF liquid formation Gibbs" in reason for reason in reasons
    )
    assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(prediction.notices)


def test_feo_row_without_engine_mu0_is_a_typed_refusal(monkeypatch):
    """alphaMELTS is admitted, then refused because it reports no μ°."""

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
    assert seen["cell_calls"]
    converter = str((prediction.refusal_detail or {}).get("converter"))
    assert "engine pure-endmember standard-state Gibbs energy was not reported" in (
        converter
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
    rego_reasons = [notice.reason for notice in rego_prediction.notices]
    assert any("Berman/MELTS" in reason and "Na-013" in reason for reason in rego_reasons)
    assert not any(
        "standard_state=JANAF liquid formation Gibbs" in reason
        for reason in rego_reasons
    )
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
    kambayashi_reasons = [
        notice.reason for notice in kambayashi_prediction.notices
    ]
    assert any(
        "Berman/MELTS" in reason and "Mg-009" in reason
        for reason in kambayashi_reasons
    )
    assert not any(
        "standard_state=JANAF liquid formation Gibbs" in reason
        for reason in kambayashi_reasons
    )
    assert not any(
        "reference_converted_via_fusion" in notice.reason
        for notice in kambayashi_prediction.notices
    )
    kambayashi_dex = math.log10(
        float(kambayashi_prediction.value) / float(converted.value.point)
    )
    # Studio values of this frame, not a fit. 1e-6 dex is tighter than a
    # meaningful residual change. The rejected JANAF-for-everything formula
    # printed +0.009468954837494421 and −0.11900318623928376.
    assert rego_dex == pytest.approx(0.12021424298648921, abs=1e-6)
    assert kambayashi_dex == pytest.approx(0.0005786474350412017, abs=1e-6)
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


def test_mutation_wrong_feo_coefficient_breaks_the_limit(monkeypatch):
    route = PARENT_OXIDE_JANAF_BRIDGES["FeO"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    monkeypatch.setitem(
        PARENT_OXIDE_JANAF_BRIDGES,
        "FeO",
        replace(route, nu_oxide=1),
    )
    result = parent_oxide_janaf_endmember_bridge(
        "FeO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
    )
    value = None if result is None else result.value
    assert value is None or value != pytest.approx(1.0, rel=1e-4)


def test_mutation_dropping_alumina_breaks_the_k2o_limit(monkeypatch):
    route = PARENT_OXIDE_JANAF_BRIDGES["K2O"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    silica_only = tuple(
        cofactor for cofactor in route.cofactors if cofactor.oxide == "SiO2"
    )
    monkeypatch.setitem(
        PARENT_OXIDE_JANAF_BRIDGES,
        "K2O",
        replace(route, cofactors=silica_only),
    )
    result = parent_oxide_janaf_endmember_bridge(
        "K2O",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
    )
    value = None if result is None else result.value
    assert value is None or value != pytest.approx(1.0, rel=1e-4)


def test_mutation_dropping_mgo_breaks_the_cr2o3_limit(monkeypatch):
    route = PARENT_OXIDE_JANAF_BRIDGES["Cr2O3"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    monkeypatch.setitem(
        PARENT_OXIDE_JANAF_BRIDGES,
        "Cr2O3",
        replace(route, cofactors=()),
    )
    result = parent_oxide_janaf_endmember_bridge(
        "Cr2O3",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
    )
    value = None if result is None else result.value
    assert value is None or value != pytest.approx(1.0, rel=1e-4)


def test_mutation_janaf_carrier_frame_is_not_the_unit_limit(monkeypatch):
    """A JANAF ΔfG in the carrier slot is the rejected frame."""

    route = PARENT_OXIDE_JANAF_BRIDGES["CaO"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    import engines.alphamelts.domain as melt_domain

    janaf_silica_J = float(
        _formation_gibbs_energy_kj_per_mol_at("O-038", _LIMIT_T) * Decimal("1000")
    )
    real = melt_domain._reported_standard_gibbs_J_mol

    def wrong_frame(mapping, name):
        if name == route.carrier:
            return janaf_silica_J
        return real(mapping, name)

    monkeypatch.setattr(
        "engines.alphamelts.domain._reported_standard_gibbs_J_mol",
        wrong_frame,
    )
    result = parent_oxide_janaf_endmember_bridge(
        "CaO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
    )
    assert result is not None and result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4)


def test_non_stoichiometric_feo_label_is_flagged_and_still_scored():
    route = PARENT_OXIDE_JANAF_BRIDGES["FeO"]
    mu0 = _mu0_far_from_janaf(route, _LIMIT_T)
    activities = _unit_limit_activities(route, _LIMIT_T, mu0)
    clean = parent_oxide_janaf_endmember_bridge(
        "FeO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
        measured_species="FeO",
        measured_endmember="FeO",
        measured_basis="FeO",
    )
    assert clean is not None and clean.value == pytest.approx(1.0, rel=1e-8)
    assert "feo_basis=" not in clean.notice
    flagged = parent_oxide_janaf_endmember_bridge(
        "FeO",
        quantity="activity",
        temperature_K=_LIMIT_T,
        endmember_activities=activities,
        engine_standard_gibbs_J_mol=mu0,
        measured_species="FeO_total",
        measured_endmember="Fe(1-x)O",
        measured_basis="FeO*",
    )
    assert flagged is not None and flagged.value == pytest.approx(1.0, rel=1e-8)
    assert "feo_basis=default_stoichiometric_Fe2+" in flagged.notice
    assert "FeO_total" in flagged.notice
    assert "Fe(1-x)O" in flagged.notice
    assert "Fe2O3 is a separate MELTS endmember" in flagged.notice


def test_feo_bridge_notice_is_already_the_janaf_standard():
    from simulator.battery.enums import ExecutionState, NoticeKind, Quantity
    from simulator.battery.records import Execution, Notice
    from simulator.battery.score import (
        EnginePrediction,
        _canonicalize_feo_activity_prediction,
    )

    _experiment, _bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-7"),
        formula="FeO",
    )
    notice = Notice(
        kind=NoticeKind.DERIVATION_USES_COMPILATION,
        affected_quantities=(Quantity.ACTIVITY,),
        reason=(
            f"{PARENT_OXIDE_ENDMEMBER_BRIDGE}; "
            "route=Fe2SiO4(l) = 2 FeO(l) + SiO2(l); "
            "parent_mu0=JANAF Fe-019 liquid"
        ),
        origin="test",
        authority=Authority.BRIDGE,
    )
    prediction = EnginePrediction(
        engine=Engine.THERMOENGINE,
        channel="test",
        execution=Execution(state=ExecutionState.PRODUCED),
        value=Decimal("0.2"),
        identity=observation.identity,
        notices=(notice,),
    )
    canonical, refusal = _canonicalize_feo_activity_prediction(prediction)
    assert refusal is None
    assert canonical is prediction
    bare = replace(prediction, notices=())
    _canonical, bare_refusal = _canonicalize_feo_activity_prediction(bare)
    assert bare_refusal is not None
    assert bare_refusal.detail["reason"] == "feo_activity_standard_not_declared"


# Primary row first. The rest are the residual sample: a refusal is named,
# not turned into a failure. Dex is whatever the engine returns.
# FeO primary is Gaillard run 1 (fO2 about -8.73, endmember already FeO).
# Doyle 1988 prints fO2 from -12.06 to -11.01; the ferric-fraction bracket
# refuses those rows, so r10_c1 stays in the sample and is not the primary.
# Studio dex of the primary, prediction over the compared point. Cr2O3 has
# no pin: every census activity row is Fe-free or has no composition, and
# other_redox_without_iron_couple_refusal fires before the bridge.
_PRIMARY_DEX = {
    "FeO": 0.5201000312150635,
    "CaO": 0.36018748076839396,
    "K2O": 1.7690257166257741,
}
_PARENT_SAMPLE_ROWS = {
    "FeO": (
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/2:h=80664875cde7",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/4:h=a0b88df38563",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/6:h=3037c910af11",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/8:h=584477f953dd",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run7_a_feo::T=1518.15:row=7/1:h=20c9bc91dfa3",
        "doyle-1988-feo-activity-multicomponent-magma::"
        "doyle_1988_activity_p004_t01_r10_c1",
    ),
    "CaO": (
        "kume-2000-cao-activities::kume_2000_table1_sample_1",
        "kume-2000-cao-activities::kume_2000_table1_sample_10",
        "kume-2000-cao-activities::kume_2000_table1_sample_11",
        "kume-2000-cao-activities::kume_2000_table1_sample_12",
        "kume-2000-cao-activities::kume_2000_table1_sample_2",
        "kume-2000-cao-activities::kume_2000_table1_sample_3",
    ),
    "K2O": tuple(
        "oeltjen-1999-coal-slag-thermochemistry::"
        f"oeltjen_1999_fig621_s1_p0{index}"
        for index in range(1, 7)
    ),
    "Cr2O3": (
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_01_activities_at_1950_2035_k"
        "::T=1950:h=83b9b240221e",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_01_activities_at_1950_2035_k"
        "::T=2035:h=b486c87a003c",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_02_activities_at_1950_2035_k"
        "::T=1950:h=b956e2c09eed",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_02_activities_at_1950_2035_k"
        "::T=2035:h=03a3dc6d92b6",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_03_activities_at_1950_2035_k"
        "::T=1950:h=a1bf075772bc",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_03_activities_at_1950_2035_k"
        "::T=2035:h=843ad91080de",
    ),
}


def test_new_parent_rows_score_on_thermoengine(migrated_rows):
    """One real row per new parent, plus a residual sample. NOT IMAGE-CHECKED.

    Cr2O3's real rows do not reach the bridge. Wang, Xiao, Liu, and Shi
    slags carry chromium and no iron, and di Donato's Cr2O3 rows have no
    composition. An imposed fO2 then hits the existing iron-couple gate.
    """

    from simulator.battery.score import _canonicalize_feo_activity_prediction

    experiments, observations = migrated_rows
    for parent, observation_ids in _PARENT_SAMPLE_ROWS.items():
        for index, observation_id in enumerate(observation_ids):
            observation = observations[observation_id]
            compared = observation
            if parent != "K2O":
                compared = fusion_comparison_reference(
                    observation, engine=Engine.THERMOENGINE,
                )
            prediction = predict_with_engine(
                Engine.THERMOENGINE,
                compared,
                experiment=experiments[observation.experiment_id],
                isolated=True,
            )
            measured = compared.value.point
            if prediction.value is None or measured is None:
                warnings.warn(
                    f"{parent} {observation_id} refused "
                    f"detail={prediction.refusal_detail} NOT_IMAGE_CHECKED",
                    UserWarning,
                    stacklevel=1,
                )
                if parent == "Cr2O3" and index == 0:
                    detail = prediction.refusal_detail or {}
                    assert detail.get("refusal_reason") == "gate_refused_in_adapter"
                    assert detail.get("engine_reason") == "unsupported_input"
                    assert PARENT_OXIDE_ENDMEMBER_BRIDGE not in flagged_strata(
                        prediction.notices
                    )
                    continue
                if index == 0:
                    raise AssertionError(
                        f"{parent} primary row refused: {prediction.refusal_detail}"
                    )
                continue
            dex = math.log10(float(prediction.value) / float(measured))
            warnings.warn(
                f"{parent} {observation_id} dex={dex} "
                f"prediction={prediction.value} measured={measured} "
                "NOT_IMAGE_CHECKED",
                UserWarning,
                stacklevel=1,
            )
            if index != 0:
                continue
            assert dex == pytest.approx(_PRIMARY_DEX[parent], abs=1e-6)
            assert PARENT_OXIDE_ENDMEMBER_BRIDGE in flagged_strata(
                prediction.notices
            )
            reasons = [notice.reason for notice in prediction.notices]
            assert any("Berman/MELTS" in reason for reason in reasons)
            assert not any(
                "standard_state=JANAF liquid formation Gibbs" in reason
                for reason in reasons
            )
            if parent == "FeO":
                assert any("Fe-019" in reason and "Fe2SiO4" in reason for reason in reasons)
                canonical, refusal = _canonicalize_feo_activity_prediction(
                    prediction,
                )
                assert refusal is None
                assert canonical is not None
                assert canonical.value == prediction.value
            elif parent == "CaO":
                assert any("Ca-028" in reason and "CaSiO3" in reason for reason in reasons)
            elif parent == "K2O":
                assert any(
                    "k2o_liquid=crystal_plus_cited_fusion" in reason
                    for reason in reasons
                )
                assert not any("JANAF K-012 liquid" in reason for reason in reasons)
            elif parent == "Cr2O3":
                assert any(
                    "Cr-015" in reason and "MgCr2O4" in reason for reason in reasons
                )
                assert not any("mu0_SiO2" in reason or "a_SiO2" in reason for reason in reasons)
