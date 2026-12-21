"""Engine-frame endmember bridge for MELTS parent-oxide activities.

Na2O, MgO, FeO, CaO, K2O, and Cr2O3 close when the solve reports
pure-endmember μ°. The carrier and every engine cofactor use those
engine μ°. The parent standard state is JANAF ΔfG plus the element
reference term, on the same apparent-G convention. K2O has no liquid
JANAF table: its parent μ° is the cited NASA thermo.inp K2O(L)
polynomial, not JANAF K-012 plus fusion. These tests call the
production owner. The unit limit supplies engine μ° that are not the
JANAF ΔfG of the carrier.
"""

from __future__ import annotations

import math
import re
import warnings
from dataclasses import replace
from decimal import Decimal

import pytest

from engines.alphamelts.domain import (
    MELTS_PARENT_OXIDE_NOT_ENDMEMBER,
    PARENT_OXIDE_ENDMEMBER_BRIDGE,
    PARENT_OXIDE_JANAF_BRIDGES,
    _bridge_parent_apparent_kJ,
    _k2o_liquid_nasa_segment,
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
    apparent_gibbs_from_janaf_formation_kJ_mol,
    element_reference_g_kJ_mol,
)
from simulator.physical_constants import GAS_CONSTANT_DECIMAL
from simulator.reference_data.janaf import (
    _formation_gibbs_energy_kj_per_mol_at,
    _janaf_rt_j_per_mol_K,
    interpolated_published_column,
)
from tests.battery.factories import series_stem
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
    """Parent apparent G in J/mol, on the route's cited standard.

    JANAF liquids are independent of
    ``apparent_gibbs_from_janaf_formation_kJ_mol``: the element counts
    above are written out, and g_ref is the production enthalpy/entropy
    chord. K2O calls ``_bridge_parent_apparent_kJ``, which calls
    ``Nasa9Segment.evaluate_ratios`` on NG-1599.
    """

    if route.parent_standard == "nasa_glenn_k2o_liquid":
        g_kJ, _clause = _bridge_parent_apparent_kJ(route, temperature)
        return g_kJ * Decimal("1000")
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
        assert result.parent_table == route.parent_table
        assert result.carrier == route.carrier
        assert result.parent_standard == route.parent_standard
        assert "Berman/MELTS" in result.notice
        assert "elements at 298.15 K" in result.notice
        if parent == "K2O":
            assert "flagged_offset=not_applied" in result.notice
        else:
            assert "flagged_offset" not in result.notice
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
    assert "k2o_liquid=nasa_thermo_inp_K2O(L)" in k2o.notice
    assert "Nasa9Segment.evaluate_ratios" in k2o.notice
    assert "flagged_offset=not_applied" in k2o.notice
    assert (
        "flagged_species=mu0_K2O_or_mu0_KAlSiO4_or_K_liquid_mixing"
        in k2o.notice
    )
    assert "flagged_species=mu0_Al2O3_or_mu0_K2O" not in k2o.notice
    assert "cleared_Al2O3_vs_Al-100_kJ_mol=+1.19/+1.43" in k2o.notice
    assert "cleared_SiO2_vs_O-038_kJ_mol=-0.06" in k2o.notice
    assert "flagged_comparator=Oeltjen_1999_p58_QUAS" in k2o.notice
    assert "crystal_plus_cited_fusion" not in k2o.notice
    assert "JANAF K-012 liquid" not in k2o.notice
    assert "b1 sets H(298.15)" not in k2o.notice
    assert "mu0_K2O_kJ_mol=" in k2o.notice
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
    assert result is not None and result.refusal == ""
    assert result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4), (
        f"nu_oxide 2→1 must leave the pure-FeO limit; got {result.value}"
    )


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
    assert result is not None and result.refusal == ""
    assert result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4), (
        "dropping the Al2O3 cofactor must leave the pure-K2O limit; "
        f"got {result.value}"
    )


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
    assert result is not None and result.refusal == ""
    assert result.value is not None
    assert result.value != pytest.approx(1.0, rel=1e-4), (
        "dropping the MgO cofactor must leave the pure-Cr2O3 limit; "
        f"got {result.value}"
    )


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
        _canonicalize_activity_prediction,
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
        source="Fe-019",
        destination="Fe2SiO4",
        band="janaf_liquid",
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
    canonical, refusal = _canonicalize_activity_prediction(prediction)
    assert refusal is None
    assert canonical is prediction
    prose_only = replace(
        prediction,
        notices=(replace(notice, source=None, destination=None, band=None),),
    )
    _canonical, prose_refusal = _canonicalize_activity_prediction(prose_only)
    assert prose_refusal is not None
    assert prose_refusal.detail["reason"] == "feo_activity_standard_not_declared"
    bare = replace(prediction, notices=())
    _canonical, bare_refusal = _canonicalize_activity_prediction(bare)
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
# K2O is not in this map. The old +1.769 dex mixed a 9 kJ parent-μ°
# error with the comparison to Oeltjen. That total is not the pin.
# The two terms below are. A parent-μ° change moves reference_dex and
# leaves activity_ratio_dex. Do not retune either term to the measurement.
_PRIMARY_DEX = {
    # d89649a90c uses printed starting glass #3 (added Fe2O3 unspecified)
    # instead of the measured final composition. Studio 2 at 088ffa443e:
    # log10(0.17253641687185858 / 0.159), Table 4 sample 1/2, PDF p. 14.
    "FeO": 0.03548365031952271,
    "CaO": 0.36018748076839396,
}
# Studio split at the cited NASA parent. activity_ratio_dex is
# ln(a_KAlSiO4 / (a_Al2O3^½ · a_SiO2)) / (ν ln 10). reference_dex is
# Δ / (ν R T ln 10). residual_dex is their sum minus log10(measured).
# Comparator: Oeltjen 1999 p.58, QUAS nearly ×3 (sample 1) and about
# ×10 (sample 2) above KEMS. The excess over that band is flagged on
# μ°(K2O), μ°(KAlSiO4), or K-bearing liquid mixing, and is not
# applied. Al2O3 versus Al-100 and SiO2 versus O-038 are cleared.
# reference_dex is the float
# evaluate_ratios parent G. A dropped ½ on Al2O3 would move the s1
# activity-ratio term by +1.675 dex; the pinned term is +0.070.
_K2O_DECOMPOSED_DEX = {
    "oeltjen-1999-coal-slag-thermochemistry::oeltjen_1999_fig621_s1_p01": (
        "0.07018536593076985048661426063",
        "-10.93463151754841961877298598",
        1.5202538318710048,
    ),
    "oeltjen-1999-coal-slag-thermochemistry::oeltjen_1999_fig621_s2_p01": (
        "-0.6174530474970913312041597405",
        "-11.25407168592971417654380854",
        2.139875245391906,
    ),
}
# Engine μ° minus JANAF liquid apparent G, kJ/mol. Al-100 and O-038.
# A frame change of 1 kJ/mol fails the 0.001 kJ/mol pin.
_CLEARED_FRAME_GAP_KJ = {
    ("s1_p01", "Al2O3"): Decimal("1.191967174935805"),
    ("s1_p01", "SiO2"): Decimal("-0.059039178439870"),
    ("s2_p01", "Al2O3"): Decimal("1.433322377818470"),
    ("s2_p01", "SiO2"): Decimal("-0.055694193998640"),
}
_K2O_SPLIT_IDS = frozenset({
    "oeltjen-1999-coal-slag-thermochemistry::oeltjen_1999_fig621_s1_p01",
    "oeltjen-1999-coal-slag-thermochemistry::oeltjen_1999_fig621_s2_p01",
})
# Kume 10–12: the engine raises ThermoEngineNonFiniteField. The scorer
# stores that class's backend_status_reason on engine_reason. 1823 K is
# outside the commissioning band, so qualification relabels the cell
# refusal to gate_refused_in_adapter. nonfinite_engine_value is the
# scorer token for a magnitude that is already non-finite; these rows
# never return one.
_KUME_NONFINITE_IDS = frozenset({
    "kume-2000-cao-activities::kume_2000_table1_sample_10",
    "kume-2000-cao-activities::kume_2000_table1_sample_11",
    "kume-2000-cao-activities::kume_2000_table1_sample_12",
})
_PARENT_SAMPLE_ROWS = {
    "FeO": (
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/2",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/4",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/6",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run1_a_feo::T=1483.15:row=1/8",
        "gaillard-2003-hydrous-silicic-melt-activity::"
        "gaillard_2003_table4_run7_a_feo::T=1518.15:row=7/1",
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
    "K2O": (
        *(
            "oeltjen-1999-coal-slag-thermochemistry::"
            f"oeltjen_1999_fig621_s1_p0{index}"
            for index in range(1, 7)
        ),
        "oeltjen-1999-coal-slag-thermochemistry::oeltjen_1999_fig621_s2_p01",
    ),
    "Cr2O3": (
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_01_activities_at_1950_2035_k"
        "::T=1950",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_01_activities_at_1950_2035_k"
        "::T=2035",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_02_activities_at_1950_2035_k"
        "::T=1950",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_02_activities_at_1950_2035_k"
        "::T=2035",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_03_activities_at_1950_2035_k"
        "::T=1950",
        "wang-2009-cr-slag-kems-original::"
        "wang_2009_table5_cr2o3_sample_03_activities_at_1950_2035_k"
        "::T=2035",
    ),
}


def _notice_decimal(notice: str, name: str) -> Decimal:
    match = re.search(rf"(?:^|; ){re.escape(name)}=([-+0-9.eE]+)", notice)
    assert match is not None, f"missing {name} in {notice}"
    return Decimal(match.group(1))


def _k2o_term_table(prediction) -> tuple[str, Decimal, Decimal]:
    """Split ln a(K2O) into the activity-ratio term and the Δ/(νRT) term.

    Premise: KAlSiO4(l) = ½ K2O(l) + ½ Al2O3(l) + SiO2(l), so
    ln a = ln(a_KAlSiO4 / (a_Al2O3^½ · a_SiO2)) / ν + Δ / (ν R T)
    with ν = 1/2 and
    Δ = μ°_KAlSiO4 − ½ μ°_Al2O3 − μ°_SiO2 − ν μ°_K2O.
    Each cofactor activity and its μ° are the engine liquid endmember
    of that name, so they share a reference state. μ°_K2O is
    ``Nasa9Segment.evaluate_ratios`` on NG-1599, not an engine
    endmember. Units: engine μ° and Δ are J/mol, the printed parent μ°
    is kJ/mol, R is J/(mol·K), and both ln terms are dimensionless. A
    rebuilt exp(ln a) that misses the printed activity means a term was
    dropped. The flagged QUAS excess is not a term in this rebuild.
    """

    bridge_notice = next(
        notice for notice in prediction.notices
        if notice.reason.startswith(f"{PARENT_OXIDE_ENDMEMBER_BRIDGE};")
    )
    notice = bridge_notice.reason
    assert bridge_notice.source == "K2O(L)", bridge_notice
    assert bridge_notice.destination == "KAlSiO4", bridge_notice
    assert bridge_notice.band == "nasa_glenn_k2o_liquid", bridge_notice
    temperature = _notice_decimal(notice, "T_K")
    mu_carrier = _notice_decimal(notice, "mu0_KAlSiO4_J_mol")
    mu_al = _notice_decimal(notice, "mu0_Al2O3_J_mol")
    mu_si = _notice_decimal(notice, "mu0_SiO2_J_mol")
    mu_parent_kJ = _notice_decimal(notice, "mu0_K2O_kJ_mol")
    a_carrier = _notice_decimal(notice, "a_KAlSiO4")
    a_al = _notice_decimal(notice, "a_Al2O3")
    a_si = _notice_decimal(notice, "a_SiO2")
    a_parent = _notice_decimal(notice, "a_K2O")
    nasa, _clause = _bridge_parent_apparent_kJ(
        PARENT_OXIDE_JANAF_BRIDGES["K2O"], temperature,
    )
    assert mu_parent_kJ == nasa, (mu_parent_kJ, nasa)
    assert "flagged_offset=not_applied" in notice
    assert "never_retune=true" in notice
    nu = Decimal("0.5")
    nu_al = Decimal("0.5")
    ratio_ln = (a_carrier.ln() - nu_al * a_al.ln() - a_si.ln()) / nu
    delta_J = mu_carrier - nu_al * mu_al - mu_si - nu * mu_parent_kJ * Decimal(1000)
    reference_ln = delta_J / (nu * GAS_CONSTANT_DECIMAL * temperature)
    ln_a = ratio_ln + reference_ln
    rebuilt = ln_a.exp()
    assert float(rebuilt) == pytest.approx(float(a_parent), rel=1e-8), (
        f"rebuilt={rebuilt} printed={a_parent} notice={notice}"
    )
    ln10 = Decimal(10).ln()
    ratio_dex = ratio_ln / ln10
    reference_dex = reference_ln / ln10
    table = (
        f"T_K={temperature}; "
        f"mu0_KAlSiO4_J_mol={mu_carrier}; "
        f"mu0_Al2O3_J_mol={mu_al}; "
        f"mu0_SiO2_J_mol={mu_si}; "
        f"mu0_K2O_kJ_mol={mu_parent_kJ}; "
        f"a_KAlSiO4={a_carrier}; a_Al2O3={a_al}; a_SiO2={a_si}; "
        f"a_K2O={a_parent}; nu=0.5; "
        f"activity_ratio_ln={ratio_ln}; "
        f"activity_ratio_dex={ratio_dex}; "
        f"delta_J={delta_J}; "
        f"reference_ln={reference_ln}; "
        f"reference_dex={reference_dex}; "
        f"ln_a={ln_a}; a_dex={ln_a / ln10}; "
        "frames: a_Al2O3 with mu0_Al2O3, a_SiO2 with mu0_SiO2, and "
        "a_KAlSiO4 with mu0_KAlSiO4 are each one engine liquid "
        "endmember; mu0_K2O is NASA thermo.inp K2O(L)"
    )
    return table, ratio_dex, reference_dex


def _published_k2o_liquid_g_kJ(temperature: Decimal) -> Decimal:
    """Independent H−TS from the three published K2O(L) strings.

    This is the check, not a second owner. The bridge calls
    ``Nasa9Segment.evaluate_ratios``.
    """

    a3 = Decimal("1.202716696E+01")
    b1 = Decimal("-4.389860860E+04")
    b2 = Decimal("-5.443771306E+01")
    gas_r = Decimal("8.314510")
    g_over_r = a3 * temperature + b1 - temperature * (
        a3 * temperature.ln() + b2
    )
    return g_over_r * gas_r / Decimal(1000)


def test_k2o_liquid_polynomial_matches_the_published_coefficients():
    """NG-1599 via evaluate_ratios. Valid range is 1013 K through 6000 K.

    b1 does not make H(298.15) equal the header ΔfH on the liquid
    segment. 298.15 K is outside the card and is not scored.
    """

    from simulator.physical_constants import NASA_CEA_R_J_MOL_K
    from simulator.reference_data.nasa_glenn import (
        COMPILATION_ROOT,
        load_record_document,
    )

    route = PARENT_OXIDE_JANAF_BRIDGES["K2O"]
    segment = _k2o_liquid_nasa_segment()
    assert segment.T_min_K == 1013.0
    assert segment.T_max_K == 6000.0
    document = load_record_document(COMPILATION_ROOT / "records" / "NG-1599.json")
    header = document["delta_f_H_298_15"]["value"]
    assert header == -361700.0
    for temperature in (Decimal("1889.11"), Decimal("1841.65")):
        _cp, _h, _s, g_over_rt = segment.evaluate_ratios(float(temperature))
        g_float = (
            g_over_rt * float(NASA_CEA_R_J_MOL_K) * float(temperature) / 1000.0
        )
        expect = _published_k2o_liquid_g_kJ(temperature)
        assert abs(Decimal(str(g_float)) - expect) < Decimal("1e-12")
        got, clause = _bridge_parent_apparent_kJ(route, temperature)
        assert got == Decimal(str(g_float))
        assert "flagged_offset=not_applied" in clause
        assert "valid_K=1013-6000" in clause
        assert "b1 sets H(298.15)" not in clause
    _bridge_parent_apparent_kJ(route, Decimal("1013"))
    _bridge_parent_apparent_kJ(route, Decimal("6000"))
    for outside in (Decimal("298.15"), Decimal("1012.9"), Decimal("6000.1")):
        with pytest.raises(ValueError, match="outside that interval"):
            _bridge_parent_apparent_kJ(route, outside)
    _cp, h_over_rt, _s, _g = segment.evaluate_ratios(298.15)
    enthalpy = h_over_rt * float(NASA_CEA_R_J_MOL_K) * 298.15
    assert enthalpy == pytest.approx(-335180.420203, abs=1e-3)
    assert abs(enthalpy - header) > 20000.0


def test_alumina_cofactor_is_only_on_the_k2o_bridge():
    """Na2O, MgO, FeO, and CaO use SiO2 only. Al2O3 is the K2O route."""

    for parent, route in PARENT_OXIDE_JANAF_BRIDGES.items():
        oxides = tuple(cofactor.oxide for cofactor in route.cofactors)
        if parent == "K2O":
            assert oxides == ("Al2O3", "SiO2")
            assert route.parent_standard == "nasa_glenn_k2o_liquid"
        elif parent == "Cr2O3":
            assert oxides == ("MgO",)
            assert route.parent_standard == "janaf_liquid"
        else:
            assert oxides == ("SiO2",)
            assert route.parent_standard == "janaf_liquid"


def test_kalsilite_has_no_independent_liquid_apparent_g():
    """No liquid KAlSiO4 apparent G on the element reference is in the repo.

    Robie and Waldbaum 1968 kaliophilite is a 298.15 K crystal table.
    Kelley and King 1961 is KAlSiO4(c) heat capacity at 298.15 K.
    Robie and Hemingway 1995 (USGS B2131, high-temperature p.369)
    covers crystal kalsilite only: hexagonal crystals from 298.15 K
    to 810 K and high kaliophilite from 810 K to 1800 K. Both scored
    temperatures are above 1800 K. That table has no liquid and no
    fusion enthalpy, so it is not a liquid comparator. Rows are
    NOT IMAGE-CHECKED.
    The Berman liquid integral is the engine μ°, not a second standard.
    IMCC sf04 stores a complex-formation A, B fit, not that apparent G.
    """

    import json

    from simulator.reference_data.janaf import _FUSION_TABLES

    assert "KAlSiO4" not in _FUSION_TABLES
    assert "K2O" not in _FUSION_TABLES
    robie = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/robie-waldbaum-1968-usgs-b1259"
            / "records/b1259-298k-0317-kaliophilite.json"
        ).read_text(encoding="utf-8")
    )
    assert robie["formula"] == "KAlSiO4"
    assert robie["table_kind"] == "properties_298k"
    b2131 = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/robie-hemingway-1995-usgs-b2131"
            / "records/high-temperature-p369.json"
        ).read_text(encoding="utf-8")
    )
    assert b2131["source_id"] == "robie-hemingway-1995-usgs-b2131"
    assert b2131["page"] == 369
    assert b2131["name_as_published"] == "KALIOPHILLITE (KALSILITE)"
    phase = b2131["phase_as_published"]
    assert "Hexagonal crystals 298.15 to 810 K" in phase
    assert "High kaliophillite 810 to 1800 K" in phase
    assert "liquid" not in phase.lower()
    assert "fusion" not in b2131
    temperatures = [
        row["cells"]["temperature"]["value"] for row in b2131["rows"]
    ]
    assert max(temperatures) == 1800.0
    assert Decimal("1841.65") > Decimal(str(max(temperatures)))
    assert Decimal("1889.11") > Decimal(str(max(temperatures)))
    kelley = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/kelley-king-1961-usbm-b592"
            / "records/table-006-0897.json"
        ).read_text(encoding="utf-8")
    )
    assert "KAlSiO4" in kelley["formula"]
    assert "298.15" in kelley["caption_raw"]
    imcc = json.loads(
        (REPO_ROOT / "data/melt_activity/imcc/imcc-sf04-ext-v1.json").read_text(
            encoding="utf-8",
        )
    )
    rows = imcc["rows"] if isinstance(imcc, dict) else imcc
    kalsilite = next(row for row in rows if row.get("complex") == "KAlSiO4")
    assert kalsilite["A"] == 0.97
    assert kalsilite["B"] == 8675
    assert "apparent_g" not in kalsilite
    assert "mu0" not in kalsilite


def _k2o_reference_dex(mu_carrier, mu_al, mu_si, mu_parent_kJ, temperature):
    nu = Decimal("0.5")
    delta_J = mu_carrier - nu * mu_al - mu_si - nu * mu_parent_kJ * Decimal(1000)
    return delta_J / (nu * GAS_CONSTANT_DECIMAL * temperature) / Decimal(10).ln()


def _flagged_quas_excess_kJ(residual_dex, quas_dex, temperature: Decimal) -> Decimal:
    """kJ/mol on the half-coefficient lever that would remove this excess.

    Not applied. Comparator is Oeltjen 1999 p.58: sample 1 nearly ×3,
    sample 2 about ×10.
    """

    excess_dex = Decimal(str(residual_dex)) - quas_dex
    return (
        excess_dex
        * GAS_CONSTANT_DECIMAL
        * temperature
        * Decimal(10).ln()
        / Decimal(1000)
    )


def _assert_k2o_frame_substitution(notice: str, measured, ratio_dex, dex, observation_id):
    """Swap each cofactor μ° for an independent liquid apparent G.

    Al2O3 comparator is JANAF Al-100, the metastable liquid: both scored
    temperatures are below the 2327 K melting point (Al-096 crystal,
    Al-100 liquid). SiO2 comparator is JANAF O-038. The solid on that
    route is high cristobalite O-035, fusion 1996±5 K, and both scored
    temperatures are below that too. KAlSiO4 has no independent liquid
    apparent G, so it is not substituted.
    """

    temperature = _notice_decimal(notice, "T_K")
    mu_carrier = _notice_decimal(notice, "mu0_KAlSiO4_J_mol")
    mu_al = _notice_decimal(notice, "mu0_Al2O3_J_mol")
    mu_si = _notice_decimal(notice, "mu0_SiO2_J_mol")
    mu_parent_kJ = _notice_decimal(notice, "mu0_K2O_kJ_mol")
    ln10 = Decimal(10).ln()
    if observation_id.endswith("s1_p01"):
        quas = Decimal(3).ln() / ln10
        excess_name = "flagged_excess_s1_p01_kJ_mol"
        point_temperature = Decimal("1889.11")
    else:
        quas = Decimal(1)
        excess_name = "flagged_excess_s2_p01_kJ_mol"
        point_temperature = Decimal("1841.65")
    assert temperature == point_temperature
    pinned_residual = _K2O_DECOMPOSED_DEX[observation_id][2]
    expected_excess = _flagged_quas_excess_kJ(
        pinned_residual, quas, point_temperature,
    )
    assert _notice_decimal(notice, excess_name) == expected_excess
    live_excess = _flagged_quas_excess_kJ(dex, quas, temperature)
    assert abs(live_excess - expected_excess) < Decimal("1e-6")
    assert "flagged_comparator=Oeltjen_1999_p58_QUAS" in notice
    assert (
        "flagged_species=mu0_K2O_or_mu0_KAlSiO4_or_K_liquid_mixing"
        in notice
    )
    assert "flagged_species=mu0_Al2O3_or_mu0_K2O" not in notice
    assert "cleared_Al2O3_vs_Al-100_kJ_mol=+1.19/+1.43" in notice
    assert "cleared_SiO2_vs_O-038_kJ_mol=-0.06" in notice
    assert "flagged_offset=not_applied" in notice
    measured_dex = Decimal(str(measured)).ln() / ln10
    substitutions = (
        ("Al2O3", "Al-100", "Al-096", mu_al, "Al2O3"),
        ("SiO2", "O-038", "O-035", mu_si, "SiO2"),
    )
    for label, liquid_id, crystal_id, engine_J, formula in substitutions:
        liquid_J = apparent_gibbs_from_janaf_formation_kJ_mol(
            formula, float(temperature), formation_table_id=liquid_id,
        ) * Decimal(1000)
        crystal_J = apparent_gibbs_from_janaf_formation_kJ_mol(
            formula, float(temperature), formation_table_id=crystal_id,
        ) * Decimal(1000)
        gap_kJ = (engine_J - liquid_J) / Decimal(1000)
        fusion_kJ = (liquid_J - crystal_J) / Decimal(1000)
        if label == "Al2O3":
            replaced_al, replaced_si = liquid_J, mu_si
        else:
            replaced_al, replaced_si = mu_al, liquid_J
        replaced_dex = _k2o_reference_dex(
            mu_carrier, replaced_al, replaced_si, mu_parent_kJ, temperature,
        )
        residual = ratio_dex + replaced_dex - measured_dex
        warnings.warn(
            f"K2O frame {observation_id} {label} "
            f"comparator=Oeltjen_1999_p58_QUAS "
            f"engine_kJ={engine_J / Decimal(1000)} "
            f"janaf_liquid_{liquid_id}_kJ={liquid_J / Decimal(1000)} "
            f"delta_engine_minus_liquid_kJ={gap_kJ} "
            f"janaf_crystal_{crystal_id}_kJ={crystal_J / Decimal(1000)} "
            f"liquid_minus_crystal_kJ={fusion_kJ} "
            f"substituted_residual_dex={residual} quas_dex={quas} "
            "KAlSiO4_independent_liquid=none NOT_IMAGE_CHECKED",
            UserWarning,
            stacklevel=2,
        )
        point = "s1_p01" if observation_id.endswith("s1_p01") else "s2_p01"
        expected_gap = _CLEARED_FRAME_GAP_KJ[(point, label)]
        # 0.001 kJ/mol is below a 1 kJ/mol frame change.
        assert abs(gap_kJ - expected_gap) < Decimal("0.001"), (
            observation_id, label, gap_kJ, expected_gap,
        )
        assert residual - quas > Decimal("0.9")


def test_new_parent_rows_score_on_thermoengine(migrated_rows):
    """One real row per new parent, plus a residual sample. NOT IMAGE-CHECKED.

    Cr2O3's real rows do not reach the bridge. Wang, Xiao, Liu, and Shi
    slags carry chromium and no iron, and di Donato's Cr2O3 rows have no
    composition. An imposed fO2 then hits the existing iron-couple gate.
    """

    from simulator.battery.score import _canonicalize_activity_prediction

    experiments, observations = migrated_rows
    for parent, observation_ids in _PARENT_SAMPLE_ROWS.items():
        for index, stem in enumerate(observation_ids):
            # The row hash changes on regeneration. Keep the printed coordinates
            # and require one unambiguous observation for each sample.
            (observation_id,) = (key for key in observations if series_stem(key) == stem)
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
            if observation_id in _KUME_NONFINITE_IDS:
                detail = prediction.refusal_detail or {}
                engine_reason = str(detail.get("engine_reason") or "")
                assert prediction.value is None, (
                    observation_id, prediction.value, detail,
                )
                assert detail.get("refusal_reason") == "gate_refused_in_adapter", detail
                assert engine_reason.startswith("thermoengine_nonfinite_field:"), detail
                assert "Liquid GibbsFreeEnergy is not finite" in engine_reason, detail
                continue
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
                if observation_id in _K2O_SPLIT_IDS:
                    raise AssertionError(
                        f"{observation_id} refused before the K2O split: "
                        f"{prediction.refusal_detail}"
                    )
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
            if observation_id in _K2O_SPLIT_IDS:
                table, ratio_dex, reference_dex = _k2o_term_table(prediction)
                pinned_ratio, pinned_reference, pinned_residual = (
                    _K2O_DECOMPOSED_DEX[observation_id]
                )
                # String equality, not a rounded total: a parent-μ° change
                # rewrites reference_dex and must fail here.
                assert str(ratio_dex) == pinned_ratio, (observation_id, ratio_dex)
                assert str(reference_dex) == pinned_reference, (
                    observation_id, reference_dex,
                )
                assert dex == pytest.approx(pinned_residual, abs=1e-12)
                measured_dex = Decimal(str(measured)).ln() / Decimal(10).ln()
                combined = float(ratio_dex + reference_dex - measured_dex)
                assert dex == pytest.approx(combined, abs=1e-9), (
                    observation_id, dex, combined,
                )
                warnings.warn(
                    f"K2O decomposition {observation_id} residual_dex={dex} "
                    f"measured={measured} {table} "
                    "comparator=Oeltjen_1999_p58_QUAS "
                    "NOT_IMAGE_CHECKED",
                    UserWarning,
                    stacklevel=1,
                )
                _assert_k2o_frame_substitution(
                    next(
                        notice.reason for notice in prediction.notices
                        if notice.reason.startswith(
                            f"{PARENT_OXIDE_ENDMEMBER_BRIDGE};"
                        )
                    ),
                    measured,
                    ratio_dex,
                    dex,
                    observation_id,
                )
            if index != 0:
                continue
            if parent in _PRIMARY_DEX:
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
                bridge_notices = [
                    notice for notice in prediction.notices
                    if notice.source == "Fe-019" and notice.destination == "Fe2SiO4"
                ]
                assert bridge_notices
                assert bridge_notices[0].band == "janaf_liquid"
                canonical, refusal = _canonicalize_activity_prediction(
                    prediction,
                )
                assert refusal is None
                assert canonical is not None
                assert canonical.value == prediction.value
            elif parent == "CaO":
                assert any("Ca-028" in reason and "CaSiO3" in reason for reason in reasons)
            elif parent == "K2O":
                assert any(
                    "k2o_liquid=nasa_thermo_inp_K2O(L)" in reason
                    and "flagged_offset=not_applied" in reason
                    and "flagged_comparator=Oeltjen_1999_p58_QUAS" in reason
                    for reason in reasons
                )
                assert not any(
                    "crystal_plus_cited_fusion" in reason for reason in reasons
                )
                assert not any("JANAF K-012 liquid" in reason for reason in reasons)
            elif parent == "Cr2O3":
                assert any(
                    "Cr-015" in reason and "MgCr2O4" in reason for reason in reasons
                )
                assert not any("mu0_SiO2" in reason or "a_SiO2" in reason for reason in reasons)
