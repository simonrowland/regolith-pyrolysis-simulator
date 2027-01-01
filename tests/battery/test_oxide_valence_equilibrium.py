"""JANAF ideal-mixing valence for non-Fe couples, and the redox census.

The slope expected value is the physical statement 1/4. It is not read
back from ``oxygen_exponent``. Flipping that sign, or dropping the fO2
power, must fail the slope assertion.
"""

from __future__ import annotations

import warnings
from collections import Counter
from decimal import Decimal

import pytest

from simulator.battery.enums import (
    AmountBasis,
    Authority,
    Engine,
    EvidenceClass,
    NoticeKind,
    Phase,
    Quantity,
    RefusalReason,
    ValenceDenominatorKind,
    ValenceValueForm,
)
from simulator.battery.identity import (
    Identity,
    ValenceBasis,
    log10K_from_delta_fG_kJ_mol,
    quantity_token,
)
from simulator.battery.migrate import REPO_ROOT
from simulator.battery.records import Composition, Species, State
from simulator.battery.score import (
    SCORE_ENGINE_SET,
    flagged_strata,
    load_score_context,
    point_magnitude,
    predict_with_engine,
)
from simulator.battery.oxygen_identity import (
    resolve_printed_redox_atmospheres,
    valence_printed_atmosphere_labels,
)
from simulator.chemistry.oxide_valence_equilibrium import (
    OxideValenceResult,
    oxygen_exponent,
    project_ideal_oxide_valence,
)
from tests.battery.factories import observation as make_observation

_SLOPE_BAND = Decimal("1e-9")
_PHYSICAL_TITANIUM_SLOPE = Decimal("0.25")
# Green census ae3fb1d8657bedca7208164dce0554121691d720: the 1,064
# non_fe_valence_not_fe3_fe2 rows come from these 28 sources (1,074
# non-Fe valence observations in the extracts; the scorecard's dominant
# reason is the before count).
_NON_FE_VALENCE_SOURCES = (
    "burnham-2015-europium-redox",
    "berry-oneill-2004-chromium-xanes",
    "berry-2006-chromium-composition",
    "xiao-2002-chromium-oxide-activities",
    "sutton-2005-vanadium-xanes",
    "tranell-2002-titanium-valence",
    "park-morita-2025-vanadium-activity",
    "gca-366-210-berry-2024",
    "johnston-1965-sodium-disilicate-redox",
    "smythe-2013-cerium-thesis",
    "smythe-brenan-2015-cerium-redox",
    "tranell-2000-silica-activity-titanium",
    "tranell-1999-unsw-thesis",
    "leister-1999-v-sodium-silicate-high-temperature",
    "lee-bruckner-1986-borate-redox-series",
    "lee-bruckner-1984-cr-mn-glass-redox",
    "leister-1999-fe-v-redox-2000c",
    "wang-seetharaman-2010-cr-oxidation-original",
    "ehrt-2008-sn-redox-aluminosilicate",
    "borisov-2004-karrooite-liquidus-redox",
    "schreiber-1977-plsc8-redox-ti-zr-hf-cr-eu",
    "schreiber-haskin-1976-plsc7-chromium-in-basalts",
    "jugo-2010-sulfur-xanes",
    "ferkl-2026-waste-glass-thermal-redox",
    "jin-2022-cl-cr-sulfur-glass-solubility",
    "schreiber-1977-tetravalent-cr-diopside",
    "kems-045-sossi-2018-pnas-cr",
    "berry-2003-in-situ-cr-xanes-furnace",
)
_NO_CONDENSED_JANAF_OXIDE = frozenset(
    {"Cr", "Eu", "Ce", "Mn", "Sn", "S", "Co", "Sb", "Ni", "Zr", "Hf"}
)


def _basis(
    form: ValenceValueForm,
    numerator: tuple[int, ...],
    *,
    denominator: int | None,
) -> ValenceBasis:
    kind = (
        ValenceDenominatorKind.TOTAL_ELEMENT
        if denominator is None
        else ValenceDenominatorKind.OXIDATION_STATE
    )
    return ValenceBasis(
        numerator_oxidation_states=numerator,
        denominator_kind=kind,
        denominator_oxidation_state=denominator,
        value_form=form,
    )


def _project(**kwargs):
    return project_ideal_oxide_valence(
        log10_k_from_delta_g=log10K_from_delta_fG_kJ_mol,
        **kwargs,
    )


def _project_ti(fo2_bar: Decimal, temperature_K: Decimal = Decimal("1800")):
    return _project(
        element="Ti",
        numerator_states=(4,),
        denominator_kind=ValenceDenominatorKind.OXIDATION_STATE,
        denominator_state=3,
        value_form=ValenceValueForm.RATIO,
        temperature_K=temperature_K,
        fo2_bar=fo2_bar,
    )


def _ti_pair_slope() -> Decimal:
    low = _project_ti(Decimal("1e-8"))
    high = _project_ti(Decimal("1e-4"))
    if not isinstance(low, OxideValenceResult) or not isinstance(high, OxideValenceResult):
        raise AssertionError("Ti4+/Ti3+ did not project at both fO2 values")
    if low.value <= 0 or high.value <= 0:
        raise AssertionError("Ti4+/Ti3+ ratio is not positive")
    return (high.value / low.value).ln() / (Decimal("1e4")).ln()


def _assert_physical_slope() -> None:
    slope = _ti_pair_slope()
    if abs(slope - _PHYSICAL_TITANIUM_SLOPE) >= _SLOPE_BAND:
        raise AssertionError(
            f"d ln(Ti4+/Ti3+)/d ln fO2 is {slope}, not 1/4"
        )


def test_ideal_mixing_slope_is_one_quarter_oxygen() -> None:
    """One-electron oxidation consumes one-quarter of an O2 molecule."""

    assert oxygen_exponent(4, 3) == _PHYSICAL_TITANIUM_SLOPE
    _assert_physical_slope()


def test_sign_flip_of_oxygen_exponent_breaks_the_slope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.chemistry.oxide_valence_equilibrium as owner

    real = owner.oxygen_exponent

    def flipped(oxidized: int, reduced: int) -> Decimal:
        return -real(oxidized, reduced)

    monkeypatch.setattr(owner, "oxygen_exponent", flipped)
    with pytest.raises(AssertionError):
        _assert_physical_slope()


def test_dropping_the_fo2_term_breaks_the_slope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.chemistry.oxide_valence_equilibrium as owner

    monkeypatch.setattr(
        owner,
        "_relative_cation_amount",
        lambda equilibrium_constant, fo2_bar, exponent: equilibrium_constant,
    )
    with pytest.raises(AssertionError):
        _assert_physical_slope()


def test_liquid_titanium_inside_the_printed_band_is_bridge() -> None:
    projected = _project_ti(Decimal("1e-8"))
    assert isinstance(projected, OxideValenceResult)
    assert projected.value > 0
    assert projected.authority == "bridge"
    assert projected.extrapolated is False
    assert projected.crystal_standard_state is False
    assert projected.temperature_band_K is not None
    low, high = projected.temperature_band_K
    assert low <= Decimal("1800") <= high


def test_temperature_outside_the_printed_span_is_extrapolated_not_zero() -> None:
    projected = _project_ti(Decimal("1e-8"), temperature_K=Decimal("5000"))
    assert isinstance(projected, OxideValenceResult)
    assert projected.value > 0
    assert projected.authority == "extrapolated"
    assert projected.extrapolated is True
    assert "endpoint chord" in projected.band_reason


def test_copper_crystal_standard_state_is_flagged() -> None:
    projected = _project(
        element="Cu",
        numerator_states=(2,),
        denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
        denominator_state=None,
        value_form=ValenceValueForm.FRACTION,
        temperature_K=Decimal("1500"),
        fo2_bar=Decimal("0.21"),
    )
    assert isinstance(projected, OxideValenceResult)
    assert Decimal(0) < projected.value < Decimal(1)
    assert projected.authority == "extrapolated"
    assert projected.crystal_standard_state is True
    assert "crystal standard state" in projected.band_reason


def test_elements_without_a_condensed_janaf_oxide_stay_refused() -> None:
    for element in ("Cr", "Eu", "Ce", "Mn", "Sn", "Co"):
        projected = _project(
            element=element,
            numerator_states=(3,),
            denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
            denominator_state=None,
            value_form=ValenceValueForm.FRACTION,
            temperature_K=Decimal("1800"),
            fo2_bar=Decimal("0.21"),
        )
        assert not isinstance(projected, OxideValenceResult)
        assert projected.reason == "no_independent_delta_g"


def test_unknown_oxidation_state_stays_refused() -> None:
    projected = _project(
        element="Ti",
        numerator_states=(5,),
        denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
        denominator_state=None,
        value_form=ValenceValueForm.FRACTION,
        temperature_K=Decimal("1800"),
        fo2_bar=Decimal("0.21"),
    )
    assert not isinstance(projected, OxideValenceResult)
    assert projected.reason == "oxidation_state_not_in_thermochemical_set"


def _melt() -> Composition:
    return Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("1")), ("MgO", Decimal("1"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )


def _valence_observation(
    formula: str,
    basis: ValenceBasis,
    *,
    fo2_pa: Decimal | None,
    composition: Composition | None,
):
    identity = Identity(
        quantity=Quantity.VALENCE_RATIO,
        species=Species(formula, Phase.L),
        temperature_K=State.of(Decimal("1800")),
        valence_basis=State.of(basis),
        composition=(
            State.unknown("composition not printed")
            if composition is None
            else State.of(composition)
        ),
        fO2_Pa=(
            State.unknown("fO2 not printed")
            if fo2_pa is None
            else State.of(fo2_pa)
        ),
        total_pressure_Pa=State.of(Decimal("100000")),
    )
    return make_observation(
        f"{formula.lower()}-valence",
        "sample-1",
        identity,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-oxide-valence",
    )


def test_internal_analytical_titanium_uses_the_ideal_oxide_equilibrium() -> None:
    observation = _valence_observation(
        "Ti",
        _basis(ValenceValueForm.RATIO, (4,), denominator=3),
        fo2_pa=Decimal("10"),
        composition=_melt(),
    )
    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        observation,
    )
    assert prediction.value is not None
    assert prediction.value > 0
    assert prediction.version == "janaf-ideal-oxide-valence"
    assert prediction.authority is Authority.BRIDGE
    assert any(
        notice.kind is NoticeKind.FALLBACK
        and notice.reason.startswith("stated_default_activity_model:")
        for notice in prediction.notices
    )
    assert "stated-default-activity-model" in flagged_strata(prediction.notices)
    assert "nist-janaf-4th:O-044" in prediction.coefficient_sources


def test_missing_composition_stays_a_typed_refusal() -> None:
    observation = _valence_observation(
        "Ti",
        _basis(ValenceValueForm.RATIO, (4,), denominator=3),
        fo2_pa=Decimal("10"),
        composition=None,
    )
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail["reason"] == "missing_input"
    assert prediction.refusal_detail["input"] == "composition"


def test_internal_analytical_chromium_has_no_independent_delta_g() -> None:
    observation = _valence_observation(
        "Cr",
        _basis(ValenceValueForm.FRACTION, (2,), denominator=None),
        fo2_pa=Decimal("10"),
        composition=_melt(),
    )
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "no_independent_delta_g"


def test_magemin_non_fe_valence_stays_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("_predict_redox must not be called")

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    observation = _valence_observation(
        "Cr",
        _basis(ValenceValueForm.FRACTION, (2,), denominator=None),
        fo2_pa=Decimal("10"),
        composition=_melt(),
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "non_fe_valence_not_fe3_fe2"


_JOHNSTON_TI = (
    "johnston-1965-sodium-disilicate-redox::"
    "johnston_1965_t1_ti_r01::valence_ratio"
)
# Reviewer measurement of imposed_fo2({"CO": 10, "CO2": 1}, 1358.15 K).
# Not read back from oxygen_exponent, and not an activity-model offset.
_JOHNSTON_COUPLE_LOG10_FO2 = Decimal("-14.664")
_JOHNSTON_COUPLE_TI_FRACTION = Decimal("0.085")


def _johnston_ti_prediction():
    context = load_score_context(
        REPO_ROOT,
        sources=("johnston-1965-sodium-disilicate-redox",),
    )
    observation = context.observations[_JOHNSTON_TI]
    identity = observation.identity
    assert isinstance(identity, Identity)
    experiment = context.experiments.get(observation.experiment_id)
    bench = None
    if experiment is not None and experiment.bench_id is not None:
        bench = context.benches.get(experiment.bench_id)
    return observation, predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        observation,
        experiment=experiment,
        bench=bench,
    )


def _assert_johnston_ti_uses_the_couple() -> None:
    observation, prediction = _johnston_ti_prediction()
    identity = observation.identity
    assert isinstance(identity, Identity)
    raw_temperature = identity.temperature_K.value
    temperature = (
        raw_temperature
        if isinstance(raw_temperature, Decimal)
        else Decimal(str(raw_temperature))
    )
    if temperature != Decimal("1358.15"):
        raise AssertionError(f"johnston Ti temperature is {temperature}")
    observed = point_magnitude(observation.value)
    if observed != Decimal("0.014"):
        raise AssertionError(f"johnston Ti observed fraction is {observed}")
    if prediction.value is None:
        raise AssertionError(
            f"johnston Ti was refused {prediction.refusal_detail}"
        )
    reasons = " ".join(
        notice.reason
        for notice in prediction.notices
        if isinstance(notice.reason, str)
    )
    if "route=ambient_air_default" in reasons:
        raise AssertionError(
            f"produced on ambient_air_default: value={prediction.value}"
        )
    if "route=observation_gas_couple_equilibrium" not in reasons:
        raise AssertionError(
            f"did not use the gas-couple owner: {reasons}"
        )
    oxygen = prediction.identity.fO2_Pa
    if oxygen is None or not oxygen.is_value or oxygen.value is None:
        raise AssertionError("couple fO2 did not become a pascal identity")
    log10_fo2 = (oxygen.value / Decimal(100000)).ln() / Decimal(10).ln()
    if abs(log10_fo2 - _JOHNSTON_COUPLE_LOG10_FO2) >= Decimal("0.001"):
        raise AssertionError(
            f"log10 fO2 is {log10_fo2}, not the CO/CO2 couple "
            f"{_JOHNSTON_COUPLE_LOG10_FO2}"
        )
    if abs(prediction.value - _JOHNSTON_COUPLE_TI_FRACTION) >= Decimal("0.002"):
        raise AssertionError(
            f"Ti3+ fraction {prediction.value} is not the CO/CO2 couple "
            f"{_JOHNSTON_COUPLE_TI_FRACTION}"
        )


def test_johnston_co_co2_ratio_is_not_scored_as_ambient_air() -> None:
    """Printed CO/CO2 = 10 at 1358.15 K must use the gas-couple owner."""

    _assert_johnston_ti_uses_the_couple()


def test_forcing_the_air_route_fails_the_johnston_couple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.oxygen_identity as owner

    def as_air(_labels: tuple[str, ...]) -> owner.PrintedRedoxAtmosphere:
        return owner.PrintedRedoxAtmosphere("air", "air")

    monkeypatch.setattr(owner, "resolve_printed_redox_atmospheres", as_air)
    with pytest.raises(AssertionError, match="ambient_air_default"):
        _assert_johnston_ti_uses_the_couple()


def _fo2_route(notices) -> str:
    for notice in notices:
        reason = notice.reason if isinstance(notice.reason, str) else ""
        if "route=ambient_air_default" in reason:
            return "ambient_air_default"
        if "route=observation_gas_couple_equilibrium" in reason:
            return "observation_gas_couple_equilibrium"
        if "route=log10_fo2_c_co_bar" in reason:
            return "log10_fo2_c_co_bar"
    return "printed_or_other"


def _median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _log10_ratio(predicted: Decimal, observed: Decimal) -> Decimal:
    return (predicted / observed).ln() / Decimal(10).ln()


def test_non_fe_valence_census_on_the_twenty_eight_sources() -> None:
    """After-census of the green non-Fe valence population.

    Before, at ae3fb1d8657bedca7208164dce0554121691d720, 1,064 distinct
    redox observations were unscored as unsupported:non_fe_valence_not_fe3_fe2.
    This test does not tune the ideal-mixing offset.
    """

    context = load_score_context(REPO_ROOT, sources=_NON_FE_VALENCE_SOURCES)
    rows = []
    for observation in context.observations.values():
        identity = observation.identity
        if not isinstance(identity, Identity):
            continue
        if quantity_token(identity) is not Quantity.VALENCE_RATIO:
            continue
        if observation.source_id not in _NON_FE_VALENCE_SOURCES:
            continue
        formula = identity.species.formula if identity.species is not None else ""
        if formula == "Fe":
            continue
        rows.append(observation)
    assert rows, "the 28 sources did not load any non-Fe valence rows"

    produced_any = 0
    produced_ia = 0
    unscored_reasons: Counter[str] = Counter()
    ia_reasons: Counter[str] = Counter()
    element_produced: Counter[str] = Counter()
    element_refused: Counter[tuple[str, str]] = Counter()
    offsets: dict[tuple[str, str, str, str], list[Decimal]] = {}
    for observation in rows:
        identity = observation.identity
        assert isinstance(identity, Identity)
        formula = identity.species.formula if identity.species is not None else ""
        atmosphere = resolve_printed_redox_atmospheres(
            valence_printed_atmosphere_labels(observation.point_conditions)
        )
        experiment = context.experiments.get(observation.experiment_id)
        bench = None
        if experiment is not None and experiment.bench_id is not None:
            bench = context.benches.get(experiment.bench_id)
        engine_reasons: list[str] = []
        any_value = False
        for engine in SCORE_ENGINE_SET:
            prediction = predict_with_engine(
                engine,
                observation,
                experiment=experiment,
                bench=bench,
            )
            if prediction.value is None:
                assert prediction.refusal_reason is not None
                detail = prediction.refusal_detail.get("reason")
                typed = (
                    f"{prediction.refusal_reason.value}:{detail}"
                    if detail
                    else prediction.refusal_reason.value
                )
                engine_reasons.append(typed)
                if engine is Engine.INTERNAL_ANALYTICAL:
                    ia_reasons[typed] += 1
                    element_refused[(formula, typed)] += 1
                continue
            any_value = True
            assert prediction.value != 0
            if engine is not Engine.INTERNAL_ANALYTICAL:
                continue
            produced_ia += 1
            element_produced[formula] += 1
            assert any(
                notice.reason.startswith("stated_default_activity_model:")
                for notice in prediction.notices
            )
            assert "stated-default-activity-model" in flagged_strata(
                prediction.notices
            )
            assert formula not in _NO_CONDENSED_JANAF_OXIDE
            route = _fo2_route(prediction.notices)
            if atmosphere.kind not in {"absent", "air"}:
                assert route != "ambient_air_default", observation.observation_id
                if atmosphere.kind == "gas_couple":
                    assert route == "observation_gas_couple_equilibrium"
                elif atmosphere.kind == "graphite_co":
                    assert route == "log10_fo2_c_co_bar"
            basis = identity.valence_basis
            assert basis is not None and basis.is_value
            form = basis.value.value_form
            if form in {ValenceValueForm.RATIO, ValenceValueForm.FRACTION}:
                assert prediction.value > 0
            observed = point_magnitude(observation.value)
            if observed is None:
                continue
            if form in {ValenceValueForm.RATIO, ValenceValueForm.FRACTION}:
                if observed <= 0:
                    continue
                delta = _log10_ratio(prediction.value, observed)
            elif form in {
                ValenceValueForm.LOG10_RATIO,
                ValenceValueForm.AVERAGE_OXIDATION_STATE,
            }:
                delta = prediction.value - observed
            else:
                continue
            source = observation.source_id or ""
            offsets.setdefault(
                (formula, form.value, route, source), []
            ).append(delta)
        if any_value:
            produced_any += 1
        else:
            dominant = Counter(engine_reasons).most_common(1)[0][0]
            unscored_reasons[dominant] += 1

    lines = [
        "NON_FE_VALENCE_CENSUS",
        f"rows {len(rows)}",
        f"produced_any_engine {produced_any}",
        f"produced_internal_analytical {produced_ia}",
        "UNSCORED_DOMINANT",
    ]
    lines.extend(
        f"{count:5d} {reason}" for reason, count in unscored_reasons.most_common()
    )
    lines.append("INTERNAL_ANALYTICAL_REFUSALS")
    lines.extend(
        f"{count:5d} {reason}" for reason, count in ia_reasons.most_common()
    )
    lines.append("BY_ELEMENT")
    elements = sorted(
        {formula for formula, _reason in element_refused} | set(element_produced)
    )
    for element in elements:
        lines.append(f"{element} produced {element_produced[element]}")
        for (formula, reason), count in sorted(element_refused.items()):
            if formula == element:
                lines.append(f"{element} refused {count:5d} {reason}")
    lines.append("IDEAL_MIXING_OFFSET")
    for key in sorted(offsets):
        values = offsets[key]
        element, form, route, source = key
        lines.append(
            f"{element} {form} {route} {source} n={len(values)} "
            f"median={_median(values)}"
        )
    table = "\n".join(lines)
    # The gate profile rejects pytest -s, so a passing test's stdout is hidden.
    # A warning is still printed in the receipt.
    warnings.warn(table, UserWarning, stacklevel=1)
    assert produced_ia > 0, table


@pytest.mark.parametrize("label,ratio", [
    ("H2-H2O gas mixture; P_H2O/P_H2 = 1", 1),
    ("H2O/H2 mixed gas; P_H2O/P_H2 = 0.5", 0.5),
    ("H2O/H2 = 0.5 (Table 1 ratio)", 0.5),
    ("Ar; H2/H2O = 2", 0.5),
])
def test_printed_water_ratio_uses_janaf(label, ratio):
    from simulator.battery.score import _fo2_bar_from_printed_redox_atmosphere

    labels = valence_printed_atmosphere_labels({"gas_mix": label})
    decision = resolve_printed_redox_atmospheres(labels)
    pressure, notice = _fo2_bar_from_printed_redox_atmosphere(decision, Decimal(1800))
    # JANAF H-064 prints log10 Kf = 4.269 at 1800 K, rounded to 0.001.
    expected = 2 * (Decimal(str(ratio)).log10() - Decimal("4.269"))
    assert abs(pressure.log10() - expected) < Decimal("0.001")
    assert notice.kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert "JANAF H-064" in notice.reason


@pytest.mark.parametrize("labels", [
    ("H2/N2",), ("pure CO2 atmosphere; P_CO2 = 1 atm",),
    ("H2O/H2 = 0",), ("CO/CO2 = infinity",), ("H2O/CO = 1",),
    ("H2O/H2 = 1", "H2O/H2 = 2"),
])
def test_incomplete_or_conflicting_printed_couple_is_unresolved(labels):
    assert resolve_printed_redox_atmospheres(labels).kind == "unresolved"


def test_printed_carbon_ratio_with_carrier_keeps_direction():
    decision = resolve_printed_redox_atmospheres(("P_CO2/P_CO = 3 in N2",))
    assert dict(decision.species_mol) == {"CO2": Decimal(3), "CO": Decimal(1)}


@pytest.mark.parametrize("labels", [
    ("H2O/H2 = 0.5", "H2/H2O = 2"),
    ("CO/CO2 = 4", "CO2/CO = 0.25"),
])
def test_reciprocal_printed_ratios_agree_exactly(labels):
    assert resolve_printed_redox_atmospheres(labels).kind == "gas_couple"
    assert resolve_printed_redox_atmospheres(
        (labels[0], labels[1] + "00000000000000000000000000001")
    ).kind == "unresolved"


@pytest.fixture(scope="module")
def chiba_context():
    return load_score_context(REPO_ROOT, sources=("banya-chiba-hikosaka-1980",))


def test_off_grid_gas_ratio_and_oxygen_precedence_without_bench(chiba_context):
    from dataclasses import replace

    from simulator.battery.enums import FO2Channel
    from simulator.battery.records import FO2Control, GasRatio, Value
    from tests.battery.factories import located

    row = next(o for key, o in chiba_context.observations.items()
               if key.endswith("bch80_t2_c_a_18_valence_ratio"))
    experiment = chiba_context.experiments[row.experiment_id]

    def log_pressure(observation, run):
        result = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation, experiment=run)
        assert result.value is not None, result.refusal_detail
        return float((result.identity.fO2_Pa.value / Decimal(100000)).log10())

    # JANAF H-064 interpolation at 1673.15 K gives -154.428486 kJ/mol.
    assert log_pressure(row, experiment) == pytest.approx(-10.46670, abs=1e-5)
    experiment = replace(experiment, fO2_control=None)
    assert log_pressure(row, experiment) == pytest.approx(-10.46670, abs=1e-5)
    ratio = FO2Control(
        channel=State.of(FO2Channel.GAS_MIX),
        gas_ratio=GasRatio("CO", "CO2", located(Value.point_of(Decimal(2))), "mole"),
    )
    run = replace(experiment, fO2_control=ratio)
    from simulator.chemistry.offgas_fo2 import imposed_fo2

    expected = imposed_fo2({"CO": 2, "CO2": 1}, 1673.15).log10_fO2
    assert log_pressure(row, run) == pytest.approx(expected)
    printed = replace(row, identity=replace(row.identity, fO2_Pa=State.of(Decimal("0.01"))))
    assert log_pressure(printed, run) == pytest.approx(-7)

    # Frost IW at 1200 K, 1 bar. Even conflicting labels cannot displace it.
    conditions = dict(row.point_conditions, temperature_K=located(Decimal(1200)),
                      total_pressure_Pa=located(Decimal(100000)))
    row = replace(row, point_conditions=conditions, identity=replace(
        row.identity, temperature_K=State.of(Decimal(1200)), total_pressure_Pa=State.of(Decimal(100000)),
    ))
    buffer = FO2Control(channel=State.of(FO2Channel.BUFFER), buffer=located("IW"))
    run = replace(experiment, fO2_control=buffer)
    assert log_pressure(row, run) == pytest.approx(-27489 / 1200 + 6.702)
    for label in ("H2O/H2 = 1", "H2/N2"):
        conflict = replace(row, point_conditions=dict(conditions, atmosphere=located(label)))
        assert log_pressure(conflict, run) == pytest.approx(-27489 / 1200 + 6.702)
        refused = predict_with_engine(Engine.ALPHAMELTS, conflict, experiment=experiment)
        assert refused.refusal_detail["reason"] == "printed_atmosphere_unresolved"


def test_chiba_suspected_misprint_retains_printed_gas_ratio(chiba_context):
    row = next(o for key, o in chiba_context.observations.items()
               if key.endswith("bch80_t1_c_b_6_valence_ratio"))
    result = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=chiba_context.experiments[row.experiment_id],
    )
    assert result.value is not None
    assert any(n.kind is NoticeKind.PROBABLE_SOURCE_MISPRINT and "2.216" in n.reason
               for n in result.notices)
    log_pressure = (result.identity.fO2_Pa.value / Decimal(100000)).log10()
    assert float(log_pressure) == pytest.approx(2 * (float(Decimal("9.761").log10()) - 4.82106), abs=2e-5)
