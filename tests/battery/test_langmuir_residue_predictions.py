"""Production-path residue route for Neuman 2026 and Zhang 2021.

The free-evaporation integrator is the owner. Oxide rows score through
score_store. Cr2O3 and MnO are held out of the OpenIMCC activity call and
flagged. Na2O, K2O and Rb2O are not spectators. Missing IA channels are disclosed.
Only a cell with no channel for its measured oxide refuses on that basis. A stub is used only where the probe has to move
the integrator's returned composition or the engine call itself.

In-domain Hashimoto numbers stay on
test_hashimoto_openimcc_primary_numeric_output_is_pinned. This file does
not copy those values.
"""

from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulator.battery.enums import Authority, Engine, NoticeKind, Quantity, Rail
from simulator.battery.migrate import Migrator, wt_pct_to_mole_fraction
from simulator.battery.score import (
    FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND,
    ScoreContext,
    _starting_oxide_weights,
    flagged_strata,
    load_score_context,
    score_store,
)

ROOT = Path(__file__).resolve().parents[2]
ZHANG_EXTRACT = ROOT / "data/literature/extracts/zhang-2021-acsesc-si.yaml"
NORRIS_EXTRACT = ROOT / "data/literature/extracts/norris-2016-trace-volatility-thesis.yaml"
NEUMAN_SOURCE = "neuman-2026-levitation-k-isotopes"
ZHANG_SOURCE = "zhang-2021-acsesc-si"
NEUMAN_CAO = (
    "neuman-2026-levitation-k-isotopes::"
    "neuman_2026_table_1_basalt_residue_oxide_composition::"
    "T=2073.15:row=3\u201312:h=098ad9dd229a"
)
ZHANG_SIO2 = (
    "zhang-2021-acsesc-si::"
    "zhang_2021_table1_bas1400c15m_residue_composition::"
    "T=1673.15:row=bas1400c15m:h=5f66783a4627"
)


def _residue_rows(context: ScoreContext, source_id: str) -> dict[str, object]:
    return {
        row.observation_id: row
        for row in context.observations.values()
        if row.source_id == source_id
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    }


def _narrow(context: ScoreContext, rows: dict[str, object]) -> ScoreContext:
    return ScoreContext(
        works=context.works,
        experiments=context.experiments,
        observations=rows,
        root=context.root,
    )


def _score_single(context: ScoreContext, row, engine: Engine):
    residuals, _candidates = score_store(
        _narrow(context, {row.observation_id: row}),
        engines=(engine,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    for record in (*residuals, *_candidates.values()):
        for notice in record.notices:
            if notice.kind is NoticeKind.FALLBACK:
                assert notice.source and notice.destination, notice.reason
    return next(residual for residual in residuals if residual.reference == row.observation_id)


def _extract_context(path: Path) -> ScoreContext:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(path)
    migrator.finalize()
    result = migrator.result
    return ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=ROOT,
    )


def _by_engine(residuals, observation_id: str) -> dict[str, object]:
    selected = [
        residual
        for residual in residuals
        if residual.reference == observation_id
    ]
    found = {}
    for residual in selected:
        for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
            if residual.key.endswith(engine.value):
                found[engine.value] = residual
    assert set(found) == {Engine.OPENIMCC.value, Engine.INTERNAL_ANALYTICAL.value}
    return found


def _stub(
    cao: float,
    calls: list[tuple[object, object, dict[str, object]]],
    *,
    engine_flags: tuple[str, ...] = (),
):
    oxides = {
        "SiO2": 45.0,
        "TiO2": 1.9,
        "Cr2O3": 0.06,
        "Al2O3": 16.0,
        "FeO": 10.0,
        "MnO": 0.2,
        "MgO": 8.0,
        "CaO": cao,
        "Na2O": 2.0,
        "K2O": 1.7,
        "Rb2O": 1.5,
    }

    def predict(_engine, experiment, **kwargs):
        calls.append((_engine, experiment, kwargs))
        return SimpleNamespace(
            composition_wt_pct=dict(oxides),
            final_inventory_mol={"CaO": 1.0, "SiO2": 1.0},
            engine_flags=engine_flags,
        )

    return predict


def _spectator_notice(residual):
    matches = [
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.reason.startswith("residue_spectator:")
    ]
    assert len(matches) == 1
    notice = matches[0]
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.band
    return notice


def _parsed_spectators(reason: str) -> dict[str, float]:
    for part in reason.split(";"):
        piece = part.strip()
        if not piece.startswith("spectators="):
            continue
        found = {}
        for item in piece.split("=", 1)[1].split(","):
            oxide, amount = item.split("=", 1)
            found[oxide] = float(amount.split()[0])
        return found
    return {}


def _charge_wt_percent(row, oxide: str) -> float:
    from simulator.battery.score import _starting_oxide_weights

    weights, _locator, _field = _starting_oxide_weights(row)
    total = sum(weights.values(), Decimal(0))
    return float(weights[oxide] / total * Decimal(100))


def _assert_flagged_quantity(residual, oxide: str, row) -> None:
    assert residual.numeric is not None and residual.numeric.value > 0
    notice = _spectator_notice(residual)
    assert FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in flagged_strata(residual.notices)
    parsed = _parsed_spectators(notice.reason)
    assert oxide in parsed
    assert math.isclose(
        parsed[oxide],
        _charge_wt_percent(row, oxide),
        rel_tol=1e-4,
        abs_tol=1e-4,
    )


def test_declared_routes_predict_and_flag_out_of_domain_charges() -> None:
    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    neuman_rows = _residue_rows(neuman, NEUMAN_SOURCE)
    cao = neuman_rows[NEUMAN_CAO]
    barium = next(
        row
        for row in neuman_rows.values()
        if row.identity.species.formula == "Ba"
        and row.identity.subtype.is_value
        and row.identity.subtype.value == "element_ppm_by_mass"
        and row.locator is not None
        and row.locator.note == "row=3\u201312"
    )
    zhang = _extract_context(ZHANG_EXTRACT)
    zhang_rows = _residue_rows(zhang, ZHANG_SOURCE)
    assert len(zhang_rows) == 106
    zero_rows = {
        row.observation_id: row
        for row in zhang_rows.values()
        if row.locator is not None
        and row.locator.note is not None
        and any(
            token in row.locator.note
            for token in ("Bas1400C0m", "Bas1200C0h")
        )
    }
    assert len(zero_rows) == 36
    silica = zhang_rows[ZHANG_SIO2]
    rubidium = next(
        row for row in zhang_rows.values()
        if row.identity.species.formula == "Rb2O" and row.locator.note == silica.locator.note
    )
    context = ScoreContext(
        works={**neuman.works, **zhang.works},
        experiments={**neuman.experiments, **zhang.experiments},
        observations={
            cao.observation_id: cao,
            barium.observation_id: barium,
            silica.observation_id: silica,
            rubidium.observation_id: rubidium,
            **zero_rows,
        },
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    neuman_by_engine = _by_engine(residuals, NEUMAN_CAO)
    openimcc = neuman_by_engine[Engine.OPENIMCC.value]
    analytical = neuman_by_engine[Engine.INTERNAL_ANALYTICAL.value]
    _assert_flagged_quantity(openimcc, "Cr2O3", cao)
    _assert_flagged_quantity(openimcc, "MnO", cao)
    openimcc_spectator = _spectator_notice(openimcc).reason
    assert "Cr2O3" in openimcc_spectator and "MnO" in openimcc_spectator
    assert "evaporation_negligible_next_to=Na,K,Fe" in openimcc_spectator
    assert "volatile_not_inert" not in openimcc_spectator
    assert "Rb2O" not in openimcc_spectator
    assert analytical.numeric is not None, analytical.refusal
    assert any(
        n.kind is NoticeKind.INPUT_OMITTED
        and n.reason.startswith("FeO omitted from residue flux: flux_dormant_reporting_only")
        for n in analytical.notices
    )
    assert "residue_spectator:" not in "\n".join(
        notice.reason for notice in analytical.notices
    )
    barium_rows = _by_engine(residuals, barium.observation_id)
    assert all(
        row.numeric is None
        and row.refusal.detail["reason"] == "element_unavailable"
        for row in barium_rows.values()
    )

    zhang_by_engine = _by_engine(residuals, ZHANG_SIO2)
    zhang_openimcc = zhang_by_engine[Engine.OPENIMCC.value]
    zhang_analytical = zhang_by_engine[Engine.INTERNAL_ANALYTICAL.value]
    # Rb2O now reaches the package as a registered trace component.
    assert zhang_openimcc.numeric is not None
    assert zhang_openimcc.refusal is None
    assert zhang_analytical.numeric is not None, zhang_analytical.refusal
    rb = _by_engine(residuals, rubidium.observation_id)[Engine.INTERNAL_ANALYTICAL.value]
    assert rb.numeric is None and rb.refusal.detail["reason"] == "channel_missing"
    assert "Rb2O" in str(rb.refusal.detail)
    for row in (analytical, zhang_analytical, rb):
        omitted = {
            n.reason.split()[0]: n for n in row.notices
            if n.kind is NoticeKind.INPUT_OMITTED and "omitted from residue flux" in n.reason
        }
        assert {"AlSiO", "Si2O2", "NaO", "KO"} <= omitted.keys()
        assert FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in flagged_strata(tuple(omitted.values()))
        if row is analytical:
            assert "0.00139001" in omitted["NaO"].reason
        else:
            assert {"Rb", "RbO", "Rb2O"} <= omitted.keys()
            assert "OpenIMCC" in omitted["Rb"].reason
            assert "langmuir" in omitted["Rb"].reason
            assert "0.195527" in omitted["Rb"].reason
            assert "0.384679" in omitted["Rb"].reason
    zero_ids = set(zero_rows)
    zero_residuals = [
        residual for residual in residuals if residual.reference in zero_ids
    ]
    assert zero_residuals
    assert all(
        residual.numeric is None
        and residual.refusal.detail["reason"] == "duration_not_stated"
        and str(residual.refusal.detail["detail"]).startswith(
            "point_conditions.duration"
        )
        for residual in zero_residuals
    )


def test_printed_method_produces_flagged_ia_residue_with_partial_channels():
    from simulator.battery.score import _langmuir_residue_prediction

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    # The printed levitation method supplies buffered oxygen.
    result = _langmuir_residue_prediction(
        context, context.observations[NEUMAN_CAO], Engine.INTERNAL_ANALYTICAL, {}
    )
    assert result.value is not None and result.value > 0, result.refusal_detail
    omissions = tuple(n for n in result.notices if n.kind is NoticeKind.INPUT_OMITTED)
    assert {"NaO", "KO"} <= {n.reason.split()[0] for n in omissions}
    assert FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in flagged_strata(omissions)


@pytest.fixture(scope="module")
def unclaimed_cao():
    """Lu M07 supplies a real unclaimed CaO assay and duration.

    Give the synthetic default-method probe a mass and a printed method
    without a transport adapter. Levitation now has its own film adapter.
    """
    from dataclasses import replace

    from simulator.battery.enums import MethodToken
    from simulator.battery.records import Located, State, Value
    from simulator.battery.source_declarations import declared_residue_predictor

    source = "lu-2024-mgsio3-levitation"
    assert declared_residue_predictor(source) is None
    context = load_score_context(sources=(source,))
    row = next(r for r in _residue_rows(context, source).values()
               if r.identity.species.formula == "CaO" and r.locator.note == "row=M07")
    experiment = context.experiments[row.experiment_id]
    experiment = replace(experiment, method=State.of(MethodToken.TRANSPIRATION))
    conditions = dict(row.point_conditions)
    conditions["sample_mass_kg"] = Located(State.of(Value.point_of(Decimal("0.0001"))), row.locator)
    row = replace(row, point_conditions=conditions)
    return replace(context, experiments={row.experiment_id: experiment},
                   observations={row.observation_id: row}), row


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unclaimed_residue_uses_defaulted_free_evaporation_route(
    unclaimed_cao,
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue
    import simulator.battery.score_run as score_run

    calls: list[tuple[object, object, dict[str, object]]] = []
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)
    monkeypatch.setattr(
        residue,
        "predict_mass_loss_fraction",
        _stub(12.5, calls, engine_flags=("mass_loss_alpha_assumed_unity:Ca",)),
    )
    context, cao = unclaimed_cao
    residual = _score_single(context, cao, engine)
    assert residual.numeric is not None
    assert calls
    assert any(
        notice.kind is NoticeKind.FALLBACK
        and notice.reason.startswith("stated default: evaporation alpha=1")
        for notice in residual.notices
    )


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unclaimed_residue_route_removal_is_mutation_killed(
    unclaimed_cao,
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    import simulator.battery.score_run as score_run

    calls: list[tuple[object, object, dict[str, object]]] = []
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(12.5, calls))
    context, cao = unclaimed_cao

    def assert_routed() -> None:
        residual = _score_single(context, cao, engine)
        assert residual.numeric is not None

    assert_routed()
    monkeypatch.setattr(
        score_module,
        "_langmuir_residue_prediction",
        lambda context, reference, engine, cache, *, forward=None, congruent_vacuum_preset=False: None,
    )
    with pytest.raises(AssertionError):
        assert_routed()
    assert calls


def _state_amount(state) -> float:
    raw = state.value
    point = getattr(raw, "point", None)
    if point is not None:
        return float(point)
    return float(raw)


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unclaimed_row_keeps_printed_method_and_owner_fo2(
    unclaimed_cao,
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unclaimed row is not rewritten to Langmuir and not left without fO2.

    DP-010 is pO2 = 0.21 * P_total. The probe has no chamber pressure and no
    numeric fO2, so P_total is the flagged 101325 Pa and pO2 is 0.21 of that.
    """

    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    import simulator.battery.score_run as score_run

    context, cao = unclaimed_cao
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)

    def assert_printed_conditions() -> None:
        calls: list[tuple[object, object, dict[str, object]]] = []
        monkeypatch.setattr(
            residue,
            "predict_mass_loss_fraction",
            _stub(12.5, calls, engine_flags=("mass_loss_alpha_assumed_unity:Ca",)),
        )
        residual = _score_single(context, cao, engine)
        assert calls
        method = calls[-1][1].method
        assert method.is_value
        assert method.value.value == "transpiration"
        reasons = "\n".join(notice.reason for notice in residual.notices)
        assert "mass_loss_ambient_air_redox_default" in reasons
        assert "101325" in reasons
        assert "congruent oxygen balance" not in reasons
        assert "scoring preset uses langmuir_free_evaporation" not in reasons
        assert "1e-06" not in reasons
        prediction = score_module._langmuir_residue_prediction(
            context, cao, engine, {}
        )
        assert prediction.value is not None
        identity = prediction.identity
        assert identity.fO2_Pa is not None and identity.fO2_Pa.is_value
        assert identity.total_pressure_Pa is not None and identity.total_pressure_Pa.is_value
        assert _state_amount(identity.fO2_Pa) == pytest.approx(0.21 * 101325.0)
        assert _state_amount(identity.total_pressure_Pa) == pytest.approx(101325.0)

    assert_printed_conditions()
    real_scoring = score_module._langmuir_scoring_experiment

    def force_langmuir(*args, **kwargs):
        kwargs["congruent_vacuum_preset"] = True
        return real_scoring(*args, **kwargs)

    monkeypatch.setattr(score_module, "_langmuir_scoring_experiment", force_langmuir)
    with pytest.raises(AssertionError):
        assert_printed_conditions()
    monkeypatch.setattr(score_module, "_langmuir_scoring_experiment", real_scoring)
    real_owner = residue._mass_loss_method_for_prediction

    def drop_fo2(*args, **kwargs):
        decision = real_owner(*args, **kwargs)
        kept = tuple(
            flag for flag in decision.flags
            if "mass_loss_ambient_air_redox_default" not in flag
        )
        return replace(decision, buffered_fO2_log=None, flags=kept)

    monkeypatch.setattr(residue, "_mass_loss_method_for_prediction", drop_fo2)
    with pytest.raises(AssertionError):
        assert_printed_conditions()


@pytest.mark.parametrize("shape", ("explicit_langmuir", "vacuum_classified"))
@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unclaimed_congruent_retention_uses_integral_fo2_and_schedule(
    unclaimed_cao,
    engine: Engine,
    shape: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retention admits the integral's oxygen balance and schedule clock.

    The row has no observation duration. The experiment schedule is 1234 s.
    Explicit Langmuir and a vacuum-classified printed method both leave the
    owner fO2 unset. A mutation back to a missing fO2 token and the
    observation amount must fail.
    """

    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    from simulator.battery.enums import MethodToken, Phase, Quantity
    from simulator.battery.records import (
        Located,
        Locator,
        Species,
        State,
        ThermalSchedule,
        Value,
    )

    context, source_row = unclaimed_cao
    experiment = context.experiments[source_row.experiment_id]
    schedule_s = Decimal("1234")
    printed_pressure = (
        Decimal("101325")
        if shape == "explicit_langmuir"
        else Decimal("0.0001")
    )
    experiment = replace(
        experiment,
        thermal_schedule=ThermalSchedule(
            total_duration_s=Located(
                State.of(Value.point_of(schedule_s)),
                locator=Locator(page=1, note="schedule-only duration"),
            )
        ),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.of(Value.point_of(printed_pressure)),
                locator=Locator(page=1, note="printed total pressure"),
            ),
        ),
    )
    if shape == "explicit_langmuir":
        experiment = replace(
            experiment,
            method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
        )
    conditions = {
        key: value
        for key, value in (source_row.point_conditions or {}).items()
        if key not in {"duration_s", "duration_h"}
    }
    conditions["sample_mass_kg"] = Located(
        State.of(Value.point_of(Decimal("0.0001"))),
        locator=Locator(page=1),
    )
    conditions["fm_definition"] = Located(
        State.of(
            {
                "definition": "mass_retention",
                "quote": "synthetic congruent retention probe",
                "page": 1,
            }
        ),
        locator=Locator(page=1),
    )
    reference = replace(
        source_row,
        locator=Locator(page=1, note="row=schedule-only"),
        identity=replace(
            source_row.identity,
            quantity=Quantity.ELEMENT_RETENTION_RATIO,
            subtype=State.of("mass_retention"),
            species=Species("Ca", Phase.L),
            exposure=State.unknown("schedule-only probe has no row duration"),
        ),
        point_conditions=conditions,
    )
    context = replace(
        context,
        experiments={
            **context.experiments,
            experiment.experiment_id: experiment,
        },
        observations={**context.observations, source_row.observation_id: reference},
    )

    def predict(_engine, _experiment, **_kwargs):
        return SimpleNamespace(
            composition_wt_pct={"CaO": 8.0, "SiO2": 45.0},
            final_inventory_mol={"CaO": 0.001, "SiO2": 0.01},
            engine_flags=(),
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)

    def assert_retention() -> None:
        prediction = score_module._langmuir_residue_prediction(
            context, reference, engine, {}
        )
        assert prediction.value is not None, prediction.refusal_detail
        duration_state = prediction.identity.exposure.value.duration_s
        assert _state_amount(duration_state) == pytest.approx(float(schedule_s))

    assert_retention()
    real_owner = residue._mass_loss_method_for_prediction

    def drop_congruent_oxygen(*args, **kwargs):
        decision = real_owner(*args, **kwargs)
        return replace(decision, regime="gas_film", buffered_fO2_log=None)

    def observation_duration_only(_experiment, observation):
        point = getattr(observation, "point_conditions", None)
        located = None if point is None else point.get("duration_s")
        amount = None if located is None else residue._located_point(located)
        return amount, "point_conditions.duration_s"

    for name, mutation in (
        ("_mass_loss_method_for_prediction", drop_congruent_oxygen),
        ("_duration_seconds_with_source", observation_duration_only),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(residue, name, mutation)
            with pytest.raises(AssertionError):
                assert_retention()


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unmodelled_species_is_typed_and_never_scores_as_zero(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.residue as residue
    import simulator.battery.score_run as score_run

    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)

    def should_not_integrate(*_args, **_kwargs):
        raise AssertionError("an unmodelled element reached the integrator")

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", should_not_integrate)
    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    barium = next(
        row
        for row in _residue_rows(neuman, NEUMAN_SOURCE).values()
        if row.identity.species.formula == "Ba"
        and row.identity.subtype.is_value
        and row.identity.subtype.value == "element_ppm_by_mass"
    )

    residual = _score_single(neuman, barium, engine)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == "element_unavailable"


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_unmodelled_oxide_wt_percent_is_typed_and_never_zero(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score_run as score_run
    from simulator.battery.enums import Phase
    from simulator.battery.records import Species

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    calcium_oxide = _residue_rows(context, NEUMAN_SOURCE)[NEUMAN_CAO]
    unsupported_oxide = replace(
        calcium_oxide,
        identity=replace(
            calcium_oxide.identity,
            species=Species("BaO", Phase.L),
        ),
    )
    context = replace(
        context,
        observations={
            **context.observations,
            unsupported_oxide.observation_id: unsupported_oxide,
        },
    )
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)

    def should_not_integrate(*_args, **_kwargs):
        raise AssertionError("an absent oxide reached the integrator")

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", should_not_integrate)
    residual = _score_single(context, unsupported_oxide, engine)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == "oxide_not_in_starting_charge"


def _no_channel_stub(calls: list):
    def predict(_engine, experiment, **kwargs):
        calls.append((_engine, experiment, kwargs))
        return SimpleNamespace(
            composition_wt_pct={"CaO": 12.5, "SiO2": 45.0},
            final_inventory_mol={"CaO": 1.0, "SiO2": 1.0},
            engine_flags=(
                "mass_loss_not_modelled: missing evaporation channel; "
                "retain at initial inventory",
            ),
            engine_metadata={"not_modelled_oxides": '["CaO"]'},
        )

    return predict


@pytest.mark.parametrize(
    "cell",
    ("oxide_wt_percent", "element_ppm_by_mass", "mass_retention"),
)
@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_no_channel_oxide_in_the_charge_is_refused(
    engine: Engine,
    cell: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CaO is in the starting charge and the integrator names it unmodelled.

    The cell must refuse for wt%, ppm and retention. A mutation that drops
    the unmodelled set emits the retained number and fails this assertion.
    """

    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    from simulator.battery.enums import Phase, Quantity
    from simulator.battery.records import Located, Locator, Species, State

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    source_row = context.observations[NEUMAN_CAO]
    weights, _locator, _field = score_module._starting_oxide_weights(source_row)
    assert "CaO" in weights
    if cell == "oxide_wt_percent":
        reference = source_row
    elif cell == "element_ppm_by_mass":
        reference = replace(
            source_row,
            identity=replace(
                source_row.identity,
                subtype=State.of("element_ppm_by_mass"),
                species=Species("Ca", Phase.L),
            ),
        )
    else:
        reference = replace(
            source_row,
            identity=replace(
                source_row.identity,
                quantity=Quantity.ELEMENT_RETENTION_RATIO,
                subtype=State.of("mass_retention"),
                species=Species("Ca", Phase.L),
            ),
            point_conditions={
                **(source_row.point_conditions or {}),
                "fm_definition": Located(
                    State.of(
                        {
                            "definition": "mass_retention",
                            "quote": "synthetic no-channel probe",
                            "page": 1,
                        }
                    ),
                    locator=Locator(page=1),
                ),
            },
        )
    context = replace(
        context,
        observations={**context.observations, source_row.observation_id: reference},
    )

    def assert_channel_refusal() -> None:
        calls: list = []
        monkeypatch.setattr(residue, "predict_mass_loss_fraction", _no_channel_stub(calls))
        prediction = score_module._langmuir_residue_prediction(
            context, reference, engine, {}
        )
        assert calls, "the oxide never reached the integrator"
        assert prediction.value is None
        assert prediction.refusal_detail["reason"] == "channel_missing"

    assert_channel_refusal()
    monkeypatch.setattr(
        score_module, "_langmuir_not_modelled_oxides", lambda _metadata: frozenset()
    )
    with pytest.raises(AssertionError):
        assert_channel_refusal()


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_computed_zero_is_metric_domain_not_unsupported_species(
    unclaimed_cao,
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    from simulator.battery.enums import ExecutionState, Phase, Quantity, RefusalReason
    from simulator.battery.records import Located, Locator, Species, State

    context, source_row = unclaimed_cao

    metadata = {"law_disclosures": "[]"}

    def predict_zero(_engine, _experiment, **_kwargs):
        return SimpleNamespace(
            engine_metadata=metadata,
            composition_wt_pct={"CaO": 0.0, "SiO2": 50.0},
            final_inventory_mol={"CaO": 0.0, "SiO2": 1.0},
            engine_flags=(),
        )

    def predict_missing(_engine, _experiment, **_kwargs):
        return SimpleNamespace(
            composition_wt_pct={"SiO2": 50.0},
            final_inventory_mol={"SiO2": 1.0},
            engine_flags=(),
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict_zero)
    zero = score_module._langmuir_residue_prediction(
        context, source_row, engine, {}
    )
    assert zero.value is None
    assert zero.refusal_detail["reason"] == "residue_metric_domain"
    assert zero.refusal_reason is RefusalReason.UNSUPPORTED
    assert zero.execution.state is ExecutionState.NOT_PROBED
    assert zero.refusal_reason is not RefusalReason.OUTSIDE_SUPPORTED_SPECIES

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict_missing)
    missing = score_module._langmuir_residue_prediction(
        context, source_row, engine, {}
    )
    assert missing.refusal_detail["reason"] == "oxide_not_in_integrator_inventory"
    assert missing.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES

    metadata["exhausted_at_s"] = '{"CaO": 12.5, "Ca": 12.5}'
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict_zero)
    exhausted = score_module._langmuir_residue_prediction(context, source_row, engine, {})
    assert exhausted.value == 0
    assert any("component exhausted in the model at t = 12.5 s; predicted 0 wt%" in n.reason
               for n in exhausted.notices)

    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_residual_metric_operation",
                      lambda *_: score_module.MetricOperation.DEX)
        log = score_module._langmuir_residue_prediction(context, source_row, engine, {})
        assert log.refusal_detail["reason"] == "residue_metric_domain"

    for amount in (-1.0, math.nan, math.inf):
        endpoint = predict_zero(None, None)
        endpoint.composition_wt_pct["CaO"] = amount
        monkeypatch.setattr(residue, "predict_mass_loss_fraction", lambda *a, **kw: endpoint)
        result = score_module._langmuir_residue_prediction(context, source_row, engine, {})
        assert result.value is None

    ppm_row = replace(
        source_row,
        identity=replace(
            source_row.identity,
            subtype=State.of("element_ppm_by_mass"),
            species=Species("Ca", Phase.L),
        ),
    )
    context = replace(
        context,
        observations={**context.observations, source_row.observation_id: ppm_row},
    )
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict_zero)
    ppm = score_module._langmuir_residue_prediction(context, ppm_row, engine, {})
    assert ppm.value is None
    assert ppm.refusal_detail["reason"] == "residue_metric_domain"
    assert ppm.refusal_reason is not RefusalReason.OUTSIDE_SUPPORTED_SPECIES

    retention_row = replace(
        ppm_row,
        identity=replace(
            ppm_row.identity,
            quantity=Quantity.ELEMENT_RETENTION_RATIO,
            subtype=State.of("mass_retention"),
        ),
        point_conditions={
            **(source_row.point_conditions or {}),
            "fm_definition": Located(
                State.of(
                    {
                        "definition": "mass_retention",
                        "quote": "synthetic zero-retention probe",
                        "page": 1,
                    }
                ),
                locator=Locator(page=1),
            ),
        },
    )
    context = replace(
        context,
        observations={
            **context.observations,
            source_row.observation_id: retention_row,
        },
    )
    retention = score_module._langmuir_residue_prediction(
        context, retention_row, engine, {}
    )
    assert retention.refusal_detail["reason"] == "residue_metric_domain"
    assert retention.refusal_detail["detail"] == "no positive Ca retention"
    assert retention.refusal_reason is not RefusalReason.OUTSIDE_SUPPORTED_SPECIES


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_generic_retention_route_preserves_typed_species_refusal(
    engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module
    import simulator.battery.score_run as score_run
    from simulator.battery.enums import Quantity

    migrator = Migrator(ROOT)
    migrator._migrate_extract(NORRIS_EXTRACT)
    migrator.finalize()
    result = migrator.result
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=ROOT,
    )
    reference = next(
        row
        for row in context.observations.values()
        if row.source_id == "norris-2016-trace-volatility-thesis"
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.ELEMENT_RETENTION_RATIO
    )
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)

    def assert_typed_refusal() -> None:
        residual = _score_single(context, reference, engine)
        assert residual.numeric is None
        assert residual.refusal is not None
        assert residual.refusal.detail.get("reason") != "quantity_not_predicted"

    assert_typed_refusal()
    monkeypatch.setattr(
        score_module,
        "_langmuir_residue_prediction",
        lambda context, reference, engine, cache, *, forward=None, congruent_vacuum_preset=False: None,
    )
    with pytest.raises(AssertionError):
        assert_typed_refusal()


@pytest.mark.parametrize(
    ("definition", "concentration_basis"),
    (
        ("mass_retention", None),
        ("concentration_retention", "mole_fraction_single_cation_oxide"),
    ),
)
@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL))
def test_retention_mapping_uses_printed_basis_and_mutation_kills_flip(
    unclaimed_cao,
    engine: Engine,
    definition: str,
    concentration_basis: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    import simulator.battery.residue as residue
    import simulator.battery.score as score_module
    import simulator.battery.score_run as score_run
    from simulator.battery.enums import Phase, Quantity
    from simulator.battery.records import Located, Locator, Species, State, Value

    context, source_row = unclaimed_cao
    reference = replace(
        source_row,
        identity=replace(
            source_row.identity,
            quantity=Quantity.ELEMENT_RETENTION_RATIO,
            subtype=State.of(definition),
            species=Species("Ca", Phase.L),
        ),
        value=Value.point_of(Decimal("0.75")),
        point_conditions={
            **(source_row.point_conditions or {}),
            "fm_definition": Located(
                State.of(
                    {
                        "definition": definition,
                        "concentration_basis": concentration_basis,
                        "quote": "synthetic mapping probe",
                        "page": 1,
                    }
                ),
                locator=Locator(page=1),
            ),
        },
    )
    context = replace(
        context,
        observations={**context.observations, source_row.observation_id: reference},
    )
    weights, _locator, _field = score_module._starting_oxide_weights(reference)
    weights, _ = score_module._oxide_charge_omitting_printed_ppm(weights)
    sample_token = score_module._residue_sample_token(reference)
    assert sample_token is not None
    mass_kg, _mass_locator, _mass_field = score_module._resolved_mass_kg(
        reference, sample_token
    )
    initial = residue._mass_loss_initial_inventory_mol(
        {str(name): float(amount) for name, amount in weights.items()},
        float(mass_kg),
    )
    final = {
        oxide: amount
        * (
            0.8
            if residue._formula_terms(oxide)[0].get("Ca", 0.0) > 0.0
            else 0.4
        )
        for oxide, amount in initial.items()
    }
    definition, definition_record = residue._printed_fm_definition(
        (reference.point_conditions or {}).get("fm_definition")
    )
    expected_fm = residue._element_retention_ratio_from_inventories(
        initial,
        final,
        "Ca",
        definition,
        concentration_basis=definition_record.get("concentration_basis"),
    )
    flipped_fm = residue._element_retention_ratio_from_inventories(
        initial,
        final,
        "Ca",
        "concentration_retention",
        concentration_basis="mass_fraction",
    )
    assert not math.isclose(expected_fm, flipped_fm, rel_tol=1e-12)

    calls = []

    def predict(_engine, _experiment, **_kwargs):
        calls.append(_engine)
        return SimpleNamespace(
            composition_wt_pct={name: float(value) for name, value in weights.items()},
            final_inventory_mol=dict(final),
            engine_flags=(),
        )

    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)

    def assert_projection() -> None:
        prediction = score_module._langmuir_residue_prediction(
            context, reference, engine, {}
        )
        assert prediction.value is not None, prediction.refusal_detail
        assert float(prediction.value) == pytest.approx(expected_fm, rel=1e-12)

    assert_projection()
    monkeypatch.setattr(
        residue,
        "_element_retention_ratio_from_inventories",
        lambda *_args, **_kwargs: flipped_fm,
    )
    with pytest.raises(AssertionError):
        assert_projection()
    assert calls


def test_integrator_output_moves_the_production_residual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    neuman_rows = _residue_rows(neuman, NEUMAN_SOURCE)
    cao = neuman_rows[NEUMAN_CAO]
    loess = next(
        row
        for row in neuman_rows.values()
        if row.identity.species.formula == "SiO2"
        and row.identity.subtype.is_value
        and row.identity.subtype.value == "oxide_wt_percent"
        and "loess" in row.experiment_id
    )
    zhang = _extract_context(ZHANG_EXTRACT)
    silica = zhang.observations[ZHANG_SIO2]
    context = ScoreContext(
        works={**neuman.works, **zhang.works},
        experiments={**neuman.experiments, **zhang.experiments},
        observations={
            cao.observation_id: cao,
            loess.observation_id: loess,
            silica.observation_id: silica,
        },
        root=ROOT,
    )

    def score_with(cao_wt: float):
        calls: list[tuple[object, object, dict[str, object]]] = []
        monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(cao_wt, calls))
        residuals, _candidates = score_store(
            context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            rail=Rail.RESIDUE_COMPOSITION,
        )
        return residuals, calls

    low, low_calls = score_with(12.5)
    high, _high_calls = score_with(20.0)
    low_cao = next(row for row in low if row.reference == NEUMAN_CAO)
    high_cao = next(row for row in high if row.reference == NEUMAN_CAO)
    assert low_cao.numeric is not None and high_cao.numeric is not None
    assert low_cao.numeric.value != high_cao.numeric.value
    cao_call = next(
        call
        for call in low_calls
        if call[2]["observation"].observation_id == NEUMAN_CAO
    )
    _engine, experiment, kwargs = cao_call
    assert kwargs["project_composition"] is True
    assert experiment.method.is_value
    assert experiment.method.value.value == "langmuir_free_evaporation"
    assert experiment.sample.mass_kg.state.value.point == Decimal("0.00001782")
    charge = wt_pct_to_mole_fraction(
        {
            "SiO2": Decimal("44.1"),
            "TiO2": Decimal("1.92"),
            "Cr2O3": Decimal("0.066"),
            "Al2O3": Decimal("19.7"),
            "FeO": Decimal("10.5"),
            "MnO": Decimal("0.227"),
            "MgO": Decimal("9.43"),
            "CaO": Decimal("9.83"),
            "Na2O": Decimal("2.47"),
            "K2O": Decimal("1.72"),
        }
    )
    assert (
        dict(experiment.sample.initial_composition.state.value.components)["SiO2"]
        == dict(charge.components)["SiO2"]
    )
    stored_method = neuman.experiments[cao.experiment_id].method
    assert stored_method.value.value == "aerodynamic_levitation_laser_heating"
    assert any("2700" in notice.reason for notice in low_cao.notices)
    assert any(
        "aerodynamic_levitation_laser_heating" in notice.reason
        for notice in low_cao.notices
    )
    loess_row = next(row for row in low if row.reference == loess.observation_id)
    loess_call = next(
        call for call in low_calls if call[2]["observation"].observation_id == loess.observation_id
    )
    loess_charge = wt_pct_to_mole_fraction(
        {
            "SiO2": Decimal("69.3"),
            "TiO2": Decimal("0.906"),
            "Cr2O3": Decimal("0.017"),
            "Al2O3": Decimal("14.7"),
            "FeO": Decimal("5.28"),
            "MnO": Decimal("0.149"),
            "MgO": Decimal("2.92"),
            "CaO": Decimal("1.95"),
            "Na2O": Decimal("1.24"),
            "K2O": Decimal("3.62"),
        }
    )
    assert (
        dict(loess_call[1].sample.initial_composition.state.value.components)["SiO2"]
        == dict(loess_charge.components)["SiO2"]
    )
    assert loess_call[1].sample.mass_kg.state.value.point > 0
    assert loess_row.numeric is not None
    silica_row = next(row for row in low if row.reference == ZHANG_SIO2)
    silica_call = next(
        call for call in low_calls if call[2]["observation"].observation_id == ZHANG_SIO2
    )
    assert silica_call[1].sample.mass_kg.state.value.point == Decimal("0.0000565")
    assert (
        silica_call[1].apparatus.geometry.exposed_area_m2.state.value.point
        == Decimal("0.0000308")
    )
    duration = silica_call[2]["observation"].point_conditions["duration_s"]
    assert duration.state.value.point == Decimal("900")
    pressure = silica_call[1].pressure_environment.total_pressure_Pa.state.value
    assert pressure.kind.value == "bound"
    assert pressure.bound_value == Decimal("0.0001")
    # Initial glass, Table 1. Not the measured residue (SiO2 50.31, Na2O 0.66)
    # and not the zero-time printed residue (SiO2 48.89, Na2O 1.9).
    # Mole fractions go through the owner's Decimal objects. Re-typing 16.0
    # changes the last digit of the conversion.
    weights, _locator, _field = _starting_oxide_weights(silica_call[2]["observation"])
    printed_glass = {
        "Na2O": Decimal("2.27"),
        "MgO": Decimal("7.09"),
        "CaO": Decimal("11.21"),
        "TiO2": Decimal("1.79"),
        "SiO2": Decimal("45.94"),
        "Al2O3": Decimal("16.0"),
        "FeO": Decimal("10.67"),
        "K2O": Decimal("2.49"),
        "Rb2O": Decimal("1.86"),
    }
    assert weights == printed_glass
    assert weights["SiO2"] != Decimal("50.31")
    assert weights["Na2O"] != Decimal("0.66")
    components = dict(
        silica_call[1].sample.initial_composition.state.value.components
    )
    assert components == dict(wt_pct_to_mole_fraction(weights).components)
    measured = dict(weights)
    measured["SiO2"] = Decimal("50.31")
    measured["Na2O"] = Decimal("0.66")
    measured_charge = dict(wt_pct_to_mole_fraction(measured).components)
    assert components["SiO2"] != measured_charge["SiO2"]
    assert components["Na2O"] != measured_charge["Na2O"]
    assert any("printed exposed area" in notice.reason for notice in silica_row.notices)
    high_silica = next(row for row in high if row.reference == ZHANG_SIO2)
    assert silica_row.numeric is not None and high_silica.numeric is not None
    # The stub changes only CaO. SiO2 must stay put, so the residual is the
    # predicted component and not a run-wide constant.
    assert silica_row.numeric.value == high_silica.numeric.value


def _spectator_held(flags, composition_wt_pct, oxide: str) -> bool:
    named = any(
        flag.startswith("residue_spectator:") and f"{oxide}=" in flag
        for flag in flags
    )
    retained = float(composition_wt_pct.get(oxide, 0.0) or 0.0) > 0.0
    return named and retained


def test_fcmas_charge_is_not_partitioned() -> None:
    """Hashimoto, Sossi, and Markova printed majors are this parent set.

    Their numeric pins stay in
    test_hashimoto_openimcc_primary_numeric_output_is_pinned and the Sossi
    and Markova cohort tests. A positive Rb2O or Fe2O3 is returned on the
    original mapping. Only positive Cr2O3 or MnO, with no other extra oxide,
    is held out of the call.
    """

    from simulator.battery.residue import _partition_openimcc_residue_composition

    # Oxide set of the Hashimoto, Sossi, and Markova printed majors.
    # Amounts are not a prediction pin.
    composition = {
        "SiO2": 1.0,
        "Al2O3": 1.0,
        "FeO": 1.0,
        "MgO": 1.0,
        "CaO": 1.0,
    }
    engine, spectators = _partition_openimcc_residue_composition(composition)
    assert spectators == {}
    assert engine is composition
    ferric = {"SiO2": 1.0, "Fe2O3": 0.2}
    ferric_engine, ferric_spectators = _partition_openimcc_residue_composition(ferric)
    assert ferric_spectators == {}
    assert ferric_engine is ferric
    alkalis = {"SiO2": 1.0, "Na2O": 0.2, "K2O": 0.1}
    alkali_engine, alkali_spectators = _partition_openimcc_residue_composition(alkalis)
    assert alkali_spectators == {}
    assert alkali_engine is alkalis
    rubidium = {"SiO2": 1.0, "Rb2O": 0.05}
    rubidium_engine, rubidium_spectators = _partition_openimcc_residue_composition(
        rubidium
    )
    assert rubidium_spectators == {}
    assert rubidium_engine is rubidium
    both = {"SiO2": 1.0, "Cr2O3": 0.01, "Rb2O": 0.05}
    both_engine, both_spectators = _partition_openimcc_residue_composition(both)
    assert both_spectators == {}
    assert both_engine is both


def test_zero_spectator_matches_the_in_domain_engine_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("openimcc")
    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    seen: list[dict[str, float]] = []

    def fake_state(composition, _temperature_K, **_kwargs):
        seen.append({str(name): float(amount) for name, amount in composition.items()})
        return SimpleNamespace(
            flags=(),
            extrapolated=False,
            pack_model_id="m",
            pack_version="v",
            pack_digest="d",
            openimcc_version="o",
            parent_oxide_activities={str(name): 0.2 for name in composition},
            parent_oxides=tuple(str(name) for name in composition),
        )

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", fake_state)
    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        lambda activities, *_args, **_kwargs: {str(name): 1e-6 for name in activities},
    )
    flags: set[str] = set()
    channels = (
        ("Si", ("SiO2", 1.0, -0.5)),
        ("Cr", ("Cr2O3", 2.0, 0.75)),
        ("O2", (None, 0.0, 1.0)),
    )
    model = residue._make_residue_pressure_model(
        "openimcc",
        channels,
        object(),
        temperature_K=1800.0,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="limiting case",
    )
    domain = {"SiO2": 1.0, "MgO": 0.4}
    with_zero = {"SiO2": 1.0, "MgO": 0.4, "Cr2O3": 0.0}
    zero_engine, zero_spectators = residue._partition_openimcc_residue_composition(
        with_zero
    )
    assert zero_spectators == {}
    assert zero_engine == domain
    assert model(domain, -5.0) == model(with_zero, -5.0)
    assert seen[0] == seen[1] == {"SiO2": 1.0, "MgO": 0.4}
    assert not any(flag.startswith("residue_spectator:") for flag in flags)
    held = {"SiO2": 1.0, "MgO": 0.4, "Cr2O3": 0.01}
    before = dict(held)
    model(held, -5.0)
    assert seen[-1] == {"SiO2": 1.0, "MgO": 0.4}
    assert "Cr2O3" not in seen[-1]
    assert held == before
    projected = residue._hashimoto_project_oxide_wt_pct(held)
    assert _spectator_held(flags, projected, "Cr2O3")
    spectator = next(flag for flag in flags if flag.startswith("residue_spectator:"))
    assert "evaporation_negligible_next_to=Na,K,Fe" in spectator
    assert "volatile_not_inert" not in spectator
    rubidium_flags: set[str] = set()
    rubidium_model = residue._make_residue_pressure_model(
        "openimcc",
        channels + (("Rb", ("Rb2O", 2.0, 0.5)),),
        object(),
        temperature_K=1800.0,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=rubidium_flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="limiting case",
    )
    rubidium = {"SiO2": 1.0, "MgO": 0.4, "Rb2O": 0.05}
    rubidium_model(dict(rubidium), -5.0)
    assert seen[-1]["Rb2O"] == 0.05
    assert not any(flag.startswith("residue_spectator:") for flag in rubidium_flags)


def test_pressure_callback_rejects_missing_required_keys_after_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery
    import simulator.battery.residue as residue

    def vapor(**kwargs):
        composition = kwargs["composition_mol"]
        pressures = {}
        if float(composition.get("SiO2", 0.0) or 0.0) > 0.0:
            pressures["Si"] = 3.0
        if float(composition.get("Na2O", 0.0) or 0.0) > 0.0:
            pressures["Na"] = 2.0
        if float(composition.get("K2O", 0.0) or 0.0) > 0.0:
            pressures["K"] = 1.0
        return SimpleNamespace(vapor_pressures_Pa=pressures, diagnostics={})

    monkeypatch.setattr(binary_pot_battery, "_new_internal_analytical_core", lambda: object())
    monkeypatch.setattr(
        binary_pot_battery, "internal_analytical_residue_vapor_pressure", vapor
    )
    flags: set[str] = set()
    channels = (
        ("Si", ("SiO2", 1.0, -0.5)),
        ("Na", ("Na2O", 2.0, 0.5)),
        ("K", ("K2O", 2.0, 0.5)),
        ("NaO", ("Na2O", 2.0, -0.5)),
        ("KO", ("K2O", 2.0, -0.5)),
        ("Rb", ("Rb2O", 2.0, 0.5)),
        ("RbO", ("Rb2O", 2.0, -0.5)),
        ("Rb2O", ("Rb2O", 1.0, 0.0)),
        ("O2", (None, 0.0, 1.0)),
    )
    model = residue._make_residue_pressure_model(
        "internal-analytical",
        channels,
        object(),
        temperature_K=1673.15,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="channel admission",
    )
    inventory = {"SiO2": 1.0, "Na2O": 0.2, "K2O": 0.1, "Rb2O": 0.04}
    with pytest.raises(residue.ResidueInventoryRefusal) as missing:
        model(dict(inventory), -6.0)
    assert missing.value.reason == "residue_pressure_channels_missing"
    missing_names = {part.strip() for part in str(missing.value.detail).split(",")}
    assert {"NaO", "KO", "Rb", "RbO", "Rb2O"} <= missing_names
    assert "Na" not in missing_names
    assert "K" not in missing_names
    assert "Si" not in missing_names
    assert not any(flag.startswith("residue_spectator:") for flag in flags)
    refused_flags: set[str] = set()
    refused_channels = (
        ("Si", ("SiO2", 1.0, -0.5)),
        ("Na", ("Na2O", 2.0, 0.5)),
        ("Zr", ("ZrO2", 1.0, -1.0)),
        ("O2", (None, 0.0, 1.0)),
    )
    refused = residue._make_residue_pressure_model(
        "internal-analytical",
        refused_channels,
        object(),
        temperature_K=1673.15,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=refused_flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="channel admission",
    )
    with pytest.raises(residue.ResidueInventoryRefusal) as failure:
        refused(dict(inventory), -6.0)
    assert failure.value.reason == "residue_pressure_channels_missing"
    assert failure.value.detail == "Zr"


def test_mutation_dropping_the_spectator_flag_or_mass_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    inventory = {"SiO2": 1.0, "Cr2O3": 0.01}
    channels = (("Cr", ("Cr2O3", 2.0, 0.75)),)
    projected = residue._hashimoto_project_oxide_wt_pct(inventory)
    flag = residue._residue_spectator_flag(
        inventory, {"Cr2O3": inventory["Cr2O3"]}, channels
    )
    assert flag.startswith("residue_spectator:")
    assert "evaporation_negligible_next_to=Na,K,Fe" in flag
    assert _spectator_held((flag,), projected, "Cr2O3")

    real_project = residue._hashimoto_project_oxide_wt_pct

    def drop_spectator_mass(inventory_mol):
        certified = residue._certified_openimcc_parent_oxides()
        kept = {
            oxide: amount
            for oxide, amount in inventory_mol.items()
            if oxide in certified
        }
        return real_project(kept)

    monkeypatch.setattr(residue, "_hashimoto_project_oxide_wt_pct", drop_spectator_mass)
    dropped = residue._hashimoto_project_oxide_wt_pct(inventory)
    assert not _spectator_held((flag,), dropped, "Cr2O3")

    def drop_flag(*_args, **_kwargs):
        return "engine caveat with the spectator removed"

    monkeypatch.setattr(residue, "_residue_spectator_flag", drop_flag)
    assert not _spectator_held(
        (residue._residue_spectator_flag(inventory, {"Cr2O3": 0.01}, channels),),
        projected,
        "Cr2O3",
    )


def test_zhang_table4_gamma_reaches_the_residue_experiment() -> None:
    import yaml
    from simulator.battery.residue import _mass_loss_sourced_alphas

    zhang = _extract_context(ZHANG_EXTRACT)
    silica = zhang.observations[ZHANG_SIO2]
    experiment = zhang.experiments[silica.experiment_id]
    source = yaml.safe_load(ZHANG_EXTRACT.read_text())
    local_id = str(experiment.experiment_id).rsplit("::", 1)[-1]
    assert local_id != "zhang_si_vacuum_free_evaporation"
    at_run = _mass_loss_sourced_alphas(experiment, source, 1673.15)
    assert at_run["Na"]["alpha"] == 0.14
    assert at_run["K"]["alpha"] == 0.13
    assert at_run["Rb"]["alpha"] == 0.17
    assert "Na" not in _mass_loss_sourced_alphas(experiment, source, 1600.0)
    leaked = dict(source)
    leaked["experiments"] = [
        *list(source["experiments"]),
        {"experiment_id": "other_campaign"},
    ]
    assert "Na" not in _mass_loss_sourced_alphas(experiment, leaked, 1673.15)
    one_campaign = {
        "experiments": [{"experiment_id": "only_campaign"}],
        "species": {
            "Na": {
                "context": [
                    {
                        "applies_to_experiments": ["only_campaign"],
                        "units": "dimensionless",
                        "observation_id": "alpha-na",
                        "locator": {"page": 1},
                        "values": {
                            "gas_species": "Na(g)",
                            "alpha_form": {
                                "type": "point",
                                "temperature_K": 1673.15,
                                "alpha": 0.14,
                            },
                        },
                    }
                ]
            }
        },
    }
    other = SimpleNamespace(experiment_id="migrated_residue_row")
    broadened = _mass_loss_sourced_alphas(other, one_campaign, 1673.15)
    assert broadened["Na"]["alpha"] == 0.14
    two = dict(one_campaign)
    two["experiments"] = [
        {"experiment_id": "only_campaign"},
        {"experiment_id": "second"},
    ]
    assert "Na" not in _mass_loss_sourced_alphas(other, two, 1673.15)


def test_shared_refusal_table_is_what_the_predictors_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import ExecutionState, RefusalReason
    import simulator.battery.residue as residue
    from simulator.battery.score import (
        _knudsen_residue_prediction,
        _langmuir_refusal_from_reason,
        _residue_reason_classification,
    )

    assert _residue_reason_classification("element_unavailable") == (
        RefusalReason.OUTSIDE_SUPPORTED_SPECIES,
        ExecutionState.UNSUPPORTED,
    )
    assert _residue_reason_classification("channel_missing")[0] is (
        RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    )
    assert (
        _residue_reason_classification("preheat_bound_not_negligible")[0]
        is RefusalReason.UNDERDETERMINED_APPARATUS
    )
    assert (
        _residue_reason_classification("sample_geometry_not_stated")[0]
        is RefusalReason.IDENTITY_INCOMPLETE
    )
    assert _residue_reason_classification("engine_capability_unsupported") == (
        RefusalReason.UNSUPPORTED,
        ExecutionState.UNSUPPORTED,
    )
    assert (
        _residue_reason_classification("oxygen_condition_missing")[0]
        is RefusalReason.IDENTITY_INCOMPLETE
    )
    assert _residue_reason_classification(
        "hashimoto_internal_analytical_channels_missing"
    ) == (RefusalReason.UNSUPPORTED, ExecutionState.NOT_PROBED)
    assert _residue_reason_classification("residue_pressure_channels_missing") == (
        RefusalReason.UNSUPPORTED,
        ExecutionState.NOT_PROBED,
    )

    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    cao = neuman.observations[NEUMAN_CAO]
    langmuir = _langmuir_refusal_from_reason(
        Engine.INTERNAL_ANALYTICAL,
        "internal-analytical",
        (),
        cao,
        "element_unavailable",
        element="Ba",
    )
    assert langmuir.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert langmuir.execution.state is ExecutionState.UNSUPPORTED

    def refuse(*_args, **_kwargs):
        raise residue.ResidueInventoryRefusal("element_unavailable", "Ba")

    monkeypatch.setattr(residue, "predict_knudsen_residue_composition", refuse)
    knudsen = _knudsen_residue_prediction(
        neuman, cao, Engine.INTERNAL_ANALYTICAL, {}
    )
    assert knudsen.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES

    def old_knudsen_bucket(_reason):
        return RefusalReason.UNSUPPORTED, ExecutionState.NOT_PROBED

    monkeypatch.setattr(
        "simulator.battery.score._residue_reason_classification",
        old_knudsen_bucket,
    )
    mutated = _langmuir_refusal_from_reason(
        Engine.INTERNAL_ANALYTICAL,
        "internal-analytical",
        (),
        cao,
        "element_unavailable",
        element="Ba",
    )
    assert mutated.refusal_reason is not RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    mutated_knudsen = _knudsen_residue_prediction(
        neuman, cao, Engine.INTERNAL_ANALYTICAL, {}
    )
    assert mutated_knudsen.refusal_reason is not RefusalReason.OUTSIDE_SUPPORTED_SPECIES


def test_unexpected_integrator_exception_is_attempted_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import ExecutionState, RefusalReason
    import simulator.battery.residue as residue
    from simulator.battery.score import _langmuir_residue_prediction

    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    cao = neuman.observations[NEUMAN_CAO]

    def blow_up(*_args, **_kwargs):
        raise RuntimeError("solver blew up")

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", blow_up)
    unexpected = _langmuir_residue_prediction(
        neuman, cao, Engine.INTERNAL_ANALYTICAL, {}
    )
    assert unexpected.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert unexpected.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert unexpected.refusal_reason is not RefusalReason.UNSUPPORTED

    def nonconverged(*_args, **_kwargs):
        raise residue.ResidueEngineNonconvergence("internal-analytical", "no root")

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", nonconverged)
    failed = _langmuir_residue_prediction(
        neuman, cao, Engine.INTERNAL_ANALYTICAL, {}
    )
    assert failed.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert failed.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert failed.refusal_detail["reason"] == "engine_nonconvergence"


def test_langmuir_projection_replays_only_complete_law_disclosures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import simulator.battery.residue as residue
    from simulator.battery.enums import ExecutionState, RefusalReason
    from simulator.battery.score import _langmuir_residue_prediction

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    reference = context.observations[NEUMAN_CAO]
    expected_disclosure = {
        "law_id": "CaO:langmuir-projection-fixture",
        "provenance": "fixture:projected-residue-law",
        "authority": "cited",
        "certified_band_K": [1500.0, 2200.0],
        "anchor_gaps_dex": {"anchor-a": 0.125},
        "closer": "fixture-table-1",
        "certification_route": ["d-test-1"],
        "evaluation_count": 1,
    }
    calls = []

    def predict(_engine, _experiment, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            composition_wt_pct={"CaO": 12.5},
            final_inventory_mol={"CaO": 1.0},
            engine_flags=(),
            engine_metadata={
                "law_disclosures": json.dumps([expected_disclosure])
            },
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)
    cache = {}
    cold = _langmuir_residue_prediction(
        context, reference, Engine.INTERNAL_ANALYTICAL, cache
    )
    warm = _langmuir_residue_prediction(
        context, reference, Engine.INTERNAL_ANALYTICAL, cache
    )

    assert len(calls) == 1
    assert calls[0]["project_composition"] is True
    assert cold.execution.state is ExecutionState.PRODUCED
    assert warm.execution.state is ExecutionState.PRODUCED
    assert cold.law_disclosures == warm.law_disclosures == (expected_disclosure,)

    def missing_disclosures(_engine, _experiment, **_kwargs):
        return SimpleNamespace(
            composition_wt_pct={"CaO": 12.5},
            final_inventory_mol={"CaO": 1.0},
            engine_flags=(),
            engine_metadata={},
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", missing_disclosures)
    unknown = _langmuir_residue_prediction(
        context, reference, Engine.INTERNAL_ANALYTICAL, {}
    )

    assert unknown.value is None
    assert unknown.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert unknown.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert unknown.refusal_detail["reason"] == "law_disclosures_unknown"


def test_langmuir_shared_cache_keeps_integration_disclosures_across_cell_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from dataclasses import replace

    import simulator.battery.residue as residue
    from simulator.battery.enums import ExecutionState
    from simulator.battery.score import _langmuir_residue_prediction
    from simulator.vapour_rail import run_disclosure

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    no_channel = context.observations[NEUMAN_CAO]
    modeled = replace(
        no_channel,
        observation_id=f"{no_channel.observation_id}::modeled-sibling",
        identity=replace(
            no_channel.identity,
            species=replace(no_channel.identity.species, formula="SiO2"),
        ),
    )
    expected_disclosure = {
        "law_id": "SiO2:shared-langmuir-integration",
        "provenance": "fixture:shared-residue-integration",
        "authority": "cited",
        "certified_band_K": [1500.0, 2200.0],
        "anchor_gaps_dex": {"anchor-a": 0.125},
        "closer": "fixture-table-1",
        "certification_route": ["d-test-1"],
        "evaluation_count": 1,
    }
    calls: list[dict[str, object]] = []

    def predict(_engine, _experiment, **kwargs):
        calls.append(kwargs)
        return residue.ResidueMassLossPrediction(
            mass_loss_fraction=0.1,
            engine_flags=(),
            engine_metadata={
                "not_modelled_oxides": '["CaO"]',
                "law_disclosures": json.dumps([expected_disclosure]),
            },
            composition_wt_pct={"CaO": 12.5, "SiO2": 45.0},
            final_inventory_mol={"CaO": 1.0, "SiO2": 1.0},
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)
    accepted: list[object] = []
    accept = run_disclosure.accept_stored_memo

    def record_accept(record, *, owner=None):
        accepted.append(record)
        return accept(record, owner=owner)

    monkeypatch.setattr(run_disclosure, "accept_stored_memo", record_accept)

    def score_order(no_channel_first: bool):
        cache = {}
        ordered = (
            (no_channel, modeled) if no_channel_first else (modeled, no_channel)
        )
        predictions = {
            observation.identity.species.formula: _langmuir_residue_prediction(
                context, observation, Engine.INTERNAL_ANALYTICAL, cache
            )
            for observation in ordered
        }
        assert predictions["CaO"].refusal_detail["reason"] == "channel_missing"
        return predictions["SiO2"]

    no_channel_first = score_order(True)
    modeled_first = score_order(False)

    assert len(calls) == 2
    assert no_channel_first.execution.state is ExecutionState.PRODUCED
    assert modeled_first.execution.state is ExecutionState.PRODUCED
    assert no_channel_first.law_disclosures == (expected_disclosure,)
    assert modeled_first.law_disclosures == (expected_disclosure,)
    # Both cells of both orders register the laws of the shared run, also the
    # cell that then refuses because CaO has no evaporation channel.
    assert len(accepted) == 4


@pytest.mark.parametrize(("oxide", "gas"), [("MnO", "Mn"), ("Cr2O3", "Cr"), ("CaO", "Mn")])
def test_openimcc_retains_unreturned_own_parent_with_bounds(oxide, gas):
    context = load_score_context(sources=(NEUMAN_SOURCE,))
    row = next(
        row for row in _residue_rows(context, NEUMAN_SOURCE).values()
        if row.identity.species.formula == oxide
        and row.locator.note == context.observations[NEUMAN_CAO].locator.note
    )
    residual = _score_single(context, row, Engine.OPENIMCC)
    assert residual.numeric is not None, residual.refusal
    parent = "MnO" if gas == "Mn" else "Cr2O3"
    assert any(
        notice.kind is NoticeKind.INPUT_OMITTED
        and notice.reason.startswith(f"{gas} omitted from residue flux")
        and f"loss of {parent} is a lower bound" in notice.reason
        and f"retained {parent} is an upper bound" in notice.reason
        and "other species are not bounded" in notice.reason
        for notice in residual.notices
    )
    assert all("loss of CaO" not in notice.reason for notice in residual.notices)


def test_standalone_residue_cache_separates_film_and_vacuum(unclaimed_cao, monkeypatch):
    from dataclasses import replace

    import simulator.battery.residue as residue
    from simulator.battery.records import Apparatus, ApparatusGeometry, Located, State, Value
    from simulator.battery.score import _langmuir_residue_prediction

    context, row = unclaimed_cao
    diameter = Located(State.of(Value.point_of(Decimal("0.004"))), row.locator)
    experiment = context.experiments[row.experiment_id]
    experiment = replace(
        experiment, method=State.unknown("unprinted"),
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.of(Value.point_of(Decimal("10"))), row.locator),
        ),
        apparatus=Apparatus(geometry=ApparatusGeometry(
            cell_internal_dimensions={"inner_diameter_m": diameter},
        )),
    )
    context = replace(context, experiments={row.experiment_id: experiment})
    vacuum = replace(row, locator=replace(row.locator, note="row=M07; high vacuum"))
    calls = []
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(10, calls))
    cache = {}
    for cell, film in ((row, True), (vacuum, False), (row, True)):
        result = _langmuir_residue_prediction(context, cell, Engine.INTERNAL_ANALYTICAL, cache)
        assert result.value is not None, result.refusal_detail
        assert any("default=gas_film" in n.reason for n in result.notices) == film
    assert len(calls) == 2
    assert residue._mass_loss_printed_crucible_inner_diameter_m(calls[0][1])[0] == 0.004


def test_standalone_residue_cache_separates_printed_areas(unclaimed_cao, monkeypatch):
    from dataclasses import replace

    import simulator.battery.residue as residue
    from simulator.battery.records import Located, State, Value
    from simulator.battery.score import _langmuir_residue_prediction

    context, row = unclaimed_cao
    calls = []
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(10, calls))
    cache = {}
    for area in (Decimal("0.0001"), Decimal("0.0002"), Decimal("0.0001")):
        cell = replace(row, point_conditions={
            **row.point_conditions,
            "exposed_area_m2": Located(State.of(Value.point_of(area)), row.locator),
        })
        result = _langmuir_residue_prediction(context, cell, Engine.INTERNAL_ANALYTICAL, cache)
        assert result.value is not None, result.refusal_detail
    assert [
        experiment.apparatus.geometry.exposed_area_m2.state.value.point
        for _, experiment, _ in calls
    ] == [Decimal("0.0001"), Decimal("0.0002")]


def test_langmuir_cache_separates_resolved_starting_charges(monkeypatch):
    from dataclasses import replace

    import simulator.battery.residue as residue
    from simulator.battery.records import Located, State
    from simulator.battery.score import _langmuir_residue_prediction

    context = load_score_context(sources=(NEUMAN_SOURCE,))
    reference = context.observations[NEUMAN_CAO]
    cache = {}
    charges = []

    def predict(engine, experiment, **kwargs):
        charges.append(experiment.sample.initial_composition.state.value)
        return SimpleNamespace(
            composition_wt_pct={"CaO": 10.0 * len(charges)},
            final_inventory_mol={"CaO": 1.0}, engine_flags=(),
            engine_metadata={"law_disclosures": "[]"},
        )

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", predict)

    def project(weights, mass=0.001):
        row = replace(reference, point_conditions={
            **(reference.point_conditions or {}),
            "starting_composition": Located(State.of(weights), reference.locator),
            "sample_mass_kg": Located(State.of(mass), reference.locator),
        })
        return _langmuir_residue_prediction(context, row, Engine.INTERNAL_ANALYTICAL, cache)

    assert project({"CaO": 10, "SiO2": 90}).value == 10
    assert project({"CaO": 20, "SiO2": 80}).value == 20
    assert project({"SiO2": 90, "CaO": 10}).value == 10
    assert project({"CaO": 10.0, "SiO2": 90.0}, mass=Decimal("0.0010")).value == 10
    assert len(charges) == 2 and charges[0] != charges[1]
    assert project({"CaO": 10, "SiO2": 90}, mass=0.002).value == 30


def test_opening_pressure_for_one_gas_precludes_parent_bounds():
    from simulator.battery.residue import _opening_residue_species

    notices = []
    _opening_residue_species(
        {"SiO": "SiO2", "SiO2": "SiO2"}, {"SiO": 0.0}, notices,
        Quantity.MASS_LOSS_FRACTION,
    )
    notice, = notices
    assert notice.kind is NoticeKind.INPUT_OMITTED
    assert "no opening pressure for SiO2" in notice.reason
    assert "loss of SiO2 excludes SiO2 gas" in notice.reason
    assert "bound" not in notice.reason


def test_opening_notice_for_a_gas_without_parent_oxide_claims_no_bound():
    from simulator.battery.residue import _opening_residue_species

    notices = []
    _opening_residue_species(
        {"Na": "Na2O", "O2": None}, {"Na": 1.0}, notices,
        Quantity.MASS_LOSS_FRACTION,
    )
    notice, = notices
    assert "no opening pressure for O2; no parent oxide, so no bound" in notice.reason
    assert "None" not in notice.reason


WANG_SOURCE = "wang-2001-solar-melt-evaporation-residues"
WANG_ELECTRON = (
    f"{WANG_SOURCE}::wang_2001_table1_electron_microprobe_residue_compositions::T=2073.15:"
)
WANG_SC13 = WANG_ELECTRON + "row=sc13:h=7e7727d9e89f"


@pytest.fixture(scope="module")
def wang_context():
    return _extract_context(ROOT / "data/literature/extracts" / f"{WANG_SOURCE}.yaml")


def test_wang_assay_declarations_preserve_stored_residue_ids(wang_context):
    stored = load_score_context(sources=(WANG_SOURCE,))
    assert set(wang_context.observations) == set(stored.observations)
    assert wang_context.observations[WANG_SC13].provenance["assay_scope"]["scope"] == "bulk_sample"


def test_bulk_residue_uses_declared_scope_and_keeps_printed_conditions(monkeypatch, wang_context):
    from dataclasses import replace

    from simulator.battery import residue
    from simulator.battery.records import State
    from simulator.battery.score import refusal_census

    context = wang_context
    row = context.observations[WANG_SC13]
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(5.0, []))
    result = _score_single(context, row, Engine.INTERNAL_ANALYTICAL)
    assert result.numeric is not None, result.refusal
    assert any("congruent_vacuum_oxygen_balance" in n.reason for n in result.notices)
    assert "identity_equal" not in result.exclusions
    assert "source_relation_independent_complete_ancestry" in result.exclusions
    assert not result.score_eligible
    assert row.identity.species.polymorph.is_unknown
    assert row.identity.composition.is_unknown

    reworded = replace(row, locator=replace(row.locator, note="mean of spot analyses; row=SC13"))
    assert _score_single(context, reworded, Engine.INTERNAL_ANALYTICAL).numeric == result.numeric
    conflict = replace(row, identity=replace(row.identity, total_pressure_Pa=State.of(Decimal(10))))
    refused = _score_single(context, conflict, Engine.INTERNAL_ANALYTICAL)
    assert refused.refusal.detail["fields"] == ["total_pressure_Pa"]

    ion = next(
        obs for key, obs in context.observations.items()
        if "ion_microprobe" in key and "row=sc13:" in key and obs.identity.species.formula == "CaO"
    )
    assert "assay_scope" not in (ion.provenance or {})
    refused = _score_single(context, ion, Engine.INTERNAL_ANALYTICAL)
    assert refused.refusal.detail["reason"] == "assay_scope_not_stated"

    for scope, reason in (
        (None, "assay_scope_not_stated"),
        ("unknown", "assay_scope_not_stated"),
        ("single_phase", "assay_scope_single_phase"),
        ("local_spot", "assay_scope_local_spot"),
    ):
        provenance = dict(row.provenance)
        declared = provenance.pop("assay_scope")
        if scope is not None:
            provenance["assay_scope"] = {**declared, "scope": scope}
        variant = replace(row, provenance=provenance)
        refused = _score_single(context, variant, Engine.INTERNAL_ANALYTICAL)
        assert refused.numeric is None
        assert refused.refusal.detail["reason"] == reason
        assert refusal_census([refused]) == {f"{refused.refusal.reason.value}:{reason}": 1}


def test_wang_openimcc_exhausted_iron_scores_absolute_difference(wang_context, historical_residue_alphas):
    row = wang_context.observations[WANG_ELECTRON + "row=sc15:h=a75578721169"]
    result = _score_single(wang_context, row, Engine.OPENIMCC)
    assert result.numeric.value == -row.value.point
    assert any("FeO component exhausted in the model at t =" in n.reason
               and "predicted 0 wt%" in n.reason for n in result.notices)


def test_retired_trace_without_opening_pressure_stays_refused(wang_context, monkeypatch):
    from simulator.battery import residue

    row = wang_context.observations[WANG_ELECTRON + "row=sc15:h=a75578721169"]
    initial = residue._mass_loss_initial_inventory_mol
    opening = residue._opening_residue_species

    def trace_charge(wt_pct, sample_mass_kg):
        charge = initial(wt_pct, sample_mass_kg)
        charge["FeO"] = residue._component_exhaustion_floor_mol(sum(charge.values())) / 2
        return charge

    def without_iron(parents, pressures, notices, quantity):
        pressures = {gas: p for gas, p in pressures.items() if parents.get(gas) != "FeO"}
        return opening(parents, pressures, notices, quantity)

    monkeypatch.setattr(residue, "_mass_loss_initial_inventory_mol", trace_charge)
    monkeypatch.setattr(residue, "_opening_residue_species", without_iron)
    result = _score_single(wang_context, row, Engine.OPENIMCC)
    assert result.numeric is None
    assert result.refusal.detail["reason"] == "residue_metric_domain"


def test_wang_openimcc_iron_without_duration_stays_refused(wang_context):
    row = wang_context.observations[WANG_ELECTRON + "row=sc5:h=2999a1295267"]
    result = _score_single(wang_context, row, Engine.OPENIMCC)
    assert result.numeric is None
    assert result.refusal.detail["reason"] == "duration_not_stated"


def test_wang_sc3_iron_exhausts_with_literature_alpha(wang_context):
    row = wang_context.observations[WANG_ELECTRON + "row=sc3:h=aadfd34aa387"]
    assert row.identity.species.formula == "FeO"
    result = _score_single(wang_context, row, Engine.OPENIMCC)
    assert result.numeric.value == -row.value.point
    assert any("FeO component exhausted in the model at t =" in n.reason
               and "predicted 0 wt%" in n.reason for n in result.notices)


def test_wang_sc15_iron_uses_fedkin_and_keeps_unity_exhaustion(wang_context):
    from simulator.battery.score import _langmuir_residue_prediction, candidate_observation

    row = wang_context.observations[WANG_ELECTRON + "row=sc15:h=a75578721169"]
    prediction = _langmuir_residue_prediction(wang_context, row, Engine.OPENIMCC, {})
    assert prediction.value is not None and prediction.value > 0
    candidate = candidate_observation(row, prediction)
    assert candidate.value.point == prediction.value
    assert candidate.provenance["alpha_one_upper_bound"] == 0
    iron = next(c for c in candidate.provenance["alpha_by_channel"] if c["channel"] == "Fe")
    assert iron["alpha_value"] == 0.25
    assert iron["donors"][0]["data_owners"] == ["kems-015-hashimoto-1983"]


def test_bulk_vacuum_cache_uses_identity_pressure_without_located_pressure(monkeypatch, wang_context):
    from dataclasses import replace

    from simulator.battery import residue
    from simulator.battery.records import Located, State
    from simulator.battery.score import _langmuir_residue_prediction

    row = wang_context.observations[WANG_SC13]
    experiment = wang_context.experiments[row.experiment_id]
    environment = replace(
        experiment.pressure_environment, total_pressure_Pa=Located(State.unknown("unreported"))
    )
    context = replace(wang_context, experiments={
        row.experiment_id: replace(experiment, pressure_environment=environment)
    })
    conditions = dict(row.point_conditions)
    conditions.pop("total_pressure_Pa", None)
    calls = []
    cache = {}
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(5.0, calls))
    for pressure in (Decimal("0.2"), Decimal("0.1"), Decimal("11.3"), Decimal("0.2")):
        identity = replace(row.identity, total_pressure_Pa=State.of(pressure))
        variant = replace(row, identity=identity, point_conditions=conditions)
        prediction = _langmuir_residue_prediction(
            context, variant, Engine.INTERNAL_ANALYTICAL, cache, congruent_vacuum_preset=True
        )
        assert prediction.identity.total_pressure_Pa.value == pressure
    assert len(calls) == 3


def test_bulk_unbuffered_argon_refuses_oxygen_only_on_identity(monkeypatch, wang_context):
    from dataclasses import replace

    from simulator.battery import residue
    from simulator.battery.enums import MethodToken
    from simulator.battery.records import Located, State, SweepGas

    row = wang_context.observations[WANG_SC13]
    experiment = wang_context.experiments[row.experiment_id]
    argon = SweepGas("Ar", State.unknown("unreported"), State.unknown("unreported"))
    environment = replace(
        experiment.pressure_environment, sweep_gas=Located(State.of(argon), row.locator)
    )
    experiment = replace(experiment, method=State.of(MethodToken.TGA), pressure_environment=environment)
    context = replace(wang_context, experiments={row.experiment_id: experiment})
    identity = replace(row.identity, fO2_Pa=State.of(Decimal("0.00001")))
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(5.0, []))
    refused = _score_single(context, replace(row, identity=identity), Engine.INTERNAL_ANALYTICAL)
    assert refused.refusal.detail["fields"] == ["fO2_Pa"]
    assert any("unbuffered oxygen balance" in n.reason for n in refused.notices)


def test_sc15_missing_iron_requires_exhausted_parent(monkeypatch):
    from simulator.battery import residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    source = "wang-2001-solar-melt-evaporation-residues"
    context = load_score_context(sources=(source,))
    row = context.observations[
        f"{source}::wang_2001_table1_electron_microprobe_residue_compositions::"
        "T=2073.15:row=sc15:h=3052fbeb1530"
    ]
    weights, _, _ = _starting_oxide_weights(row)
    inventory = residue._mass_loss_initial_inventory_mol(
        {key: float(value) for key, value in weights.items()}, 176.1e-6
    )
    response = SimpleNamespace(
        vapor_pressures_Pa={"Mg": 2.0}, activity_coefficients={}, diagnostics={}
    )
    monkeypatch.setattr(battery, "_new_internal_analytical_core", object)
    monkeypatch.setattr(battery, "internal_analytical_residue_vapor_pressure", lambda **kw: response)
    flags = set()
    pressure = residue._make_residue_pressure_model(
        "internal-analytical", (("Fe", ("FeO", 1, -0.5)), ("Mg", ("MgO", 1, -0.5))),
        None, temperature_K=2073.15, total_pressure_Pa=0.00013332236842105,
        engine_metadata={}, engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing", caller="SC15",
    )
    with pytest.raises(residue.ResidueInventoryRefusal) as absent:
        pressure(inventory, -8)
    assert absent.value.reason == "residue_pressure_channels_missing"
    response.vapor_pressures_Pa["Fe"] = 1.0
    assert pressure(inventory, -8)["Fe"] == 1.0
    del response.vapor_pressures_Pa["Fe"]
    with pytest.raises(residue.ResidueInventoryRefusal) as lost:
        pressure(inventory, -8)
    assert lost.value.detail == "Fe"


@pytest.mark.parametrize("transition", ["step", "segment", "retry"])
def test_hashimoto_active_arm_after_iron_exhaustion(monkeypatch, transition):
    from simulator.battery import residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    calls = []

    def evaluate(**kw):
        calls.append(kw["composition_mol"])
        if transition == "retry" and len(calls) == 1:
            raise residue.ResidueEngineNonconvergence("internal-analytical", "coarse interval")
        pressures = {"Mg": 0.01}
        if "FeO" in calls[-1]:
            pressures["Fe"] = 1e5
        return SimpleNamespace(vapor_pressures_Pa=pressures, activity_coefficients={}, diagnostics={})

    monkeypatch.setattr(battery, "_new_internal_analytical_core", object)
    monkeypatch.setattr(battery, "internal_analytical_residue_vapor_pressure", evaluate)
    # FeO(g) is a reporting row only. Fe(g) must still debit FeO(l).
    catalog = (("Fe", ("FeO", 1, -0.5)), ("FeO", ("FeO", 1, 0)), ("Mg", ("MgO", 1, -0.5)))
    flags = set()
    pressure = residue._make_residue_pressure_model(
        "internal-analytical", catalog, None, temperature_K=2073.15, total_pressure_Pa=0.1,
        engine_metadata={}, engine_flags=flags,
        missing_channels_reason="hashimoto_internal_analytical_channels_missing", caller="Hashimoto",
    )
    channels = tuple(
        residue.ResidueChannel(gas, gas, parent, 1.0, "unit sticking")
        for gas, parent in (("Fe", "FeO"), ("Mg", "MgO"))
    )
    charge = {"FeO": 1e-4, "MgO": 1e-3}

    def integrate(inventory, seconds, steps):
        return residue._hashimoto_integrate_geometry(
            inventory, channels, pressure, temperature_K=2073.15, charge_mol=charge,
            duration_s=seconds, steps=steps, initial_area_m2=1e-4,
            geometry_policy_id="sphere_constant", buffered_fO2_log=-8,
        )

    if transition == "segment":
        first = integrate(charge, 1.0, 1)
        assert first.inventory_mol["FeO"] == 0.0
        assert first.exhaustion_notices[0]["component"] == "FeO"
        result = integrate(first.inventory_mol, 1.0, 1)
        assert not result.exhaustion_notices
    elif transition == "retry":
        result = integrate(charge, 2.0, 1)
        assert result.exhaustion_notices[0]["substep"] == 2
        assert calls[0] == calls[1]
    else:
        result = integrate(charge, 2.0, 2)
        assert result.exhaustion_notices[0]["step"] == 2
    assert result.refusal is None
    assert "FeO" in calls[0] and "FeO" not in calls[-1]
    assert "component_exhausted: FeO; retired Fe" in flags
    assert "FeO" not in result.evaporated_mol


@pytest.mark.parametrize("silica", [0.0, 1e-12])
def test_mixed_gas_requires_secondary_parent_at_first_evaluation(monkeypatch, silica):
    from simulator.battery import residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    monkeypatch.setattr(battery, "_new_internal_analytical_core", object)
    monkeypatch.setattr(
        battery, "internal_analytical_residue_vapor_pressure",
        lambda **kw: SimpleNamespace(vapor_pressures_Pa={"Mg": 0.01}, diagnostics={}),
    )
    flags = set()
    pressure = residue._make_residue_pressure_model(
        "internal-analytical", (("AlSiO", ("Al2O3", 0.5, -1.25)), ("Mg", ("MgO", 1, -0.5))),
        None, temperature_K=2073.15, total_pressure_Pa=0.1,
        engine_metadata={}, engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing", caller="mixed gas",
    )
    channels = tuple(
        residue.ResidueChannel(gas, gas, parent, 1.0, "unit sticking")
        for gas, parent in (("AlSiO", "Al2O3"), ("Mg", "MgO"))
    )
    result = residue._hashimoto_integrate_geometry(
        {"Al2O3": 1.0, "SiO2": silica, "MgO": 1.0}, channels, pressure,
        temperature_K=2073.15, duration_s=1.0, steps=1, initial_area_m2=1e-4,
        geometry_policy_id="sphere_constant", buffered_fO2_log=-8,
    )
    assert result.inventory_mol["Al2O3"] == 1.0
    assert "AlSiO" not in result.evaporated_mol
    if silica:
        assert flags == {"component_exhausted: SiO2; retired AlSiO"}
        assert result.exhaustion_notices[0]["component"] == "SiO2"
    else:
        assert flags == {"mass_loss_not_modelled: AlSiO has no initial SiO2"}
        assert not result.exhaustion_notices


@pytest.mark.parametrize("engine", [Engine.INTERNAL_ANALYTICAL, Engine.OPENIMCC])
def test_wang_subliquidus_residues_share_the_heated_run(wang_context, engine):
    from simulator.battery import score

    runs = {}
    for key, siblings in wang_context._observations_by_experiment.items():
        runs.update(score._forward_beads(wang_context.experiments[key], siblings))
    assert {sample for _, _, sample in runs} == {"SC11", "SC12"}
    cache = {}
    for (_, experiment_id, sample), (run, reason) in runs.items():
        assert reason is None
        siblings = wang_context._observations_by_experiment[experiment_id]
        oxide = next(
            row for row in siblings
            if score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and score._residue_sample_token(row) == sample and row.identity.species.formula == "MgO"
        )
        for row in (run, oxide):
            prediction = score._forward_bead_prediction(wang_context, row, run, engine, cache)
            assert prediction.value is not None, prediction.refusal_detail
            assert any("partly molten in print" in n.reason for n in prediction.notices)
            assert any("mass_loss_alpha_held" in n.reason for n in prediction.notices)
            mg = next(c for c in prediction.refusal_detail["alpha_by_channel"] if c["channel"] == "Mg")
            assert mg["alpha_value"] == 0.24
            assert mg["band"] == [0.09, 1.0]
    assert len(cache) == 2
