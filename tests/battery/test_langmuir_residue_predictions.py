"""Production-path residue route for Neuman 2026 and Zhang 2021.

The free-evaporation integrator is the owner. These tests score through
score_store. A stub is used only where the probe has to move the integrator's
returned composition; the unstubbed tests keep the engine refusal.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulator.battery.enums import Engine, Quantity, Rail
from simulator.battery.migrate import Migrator, wt_pct_to_mole_fraction
from simulator.battery.score import ScoreContext, load_score_context, score_store

ROOT = Path(__file__).resolve().parents[2]
ZHANG_EXTRACT = ROOT / "data/literature/extracts/zhang-2021-acsesc-si.yaml"
NEUMAN_SOURCE = "neuman-2026-levitation-k-isotopes"
ZHANG_SOURCE = "zhang-2021-acsesc-si"
NEUMAN_CAO = (
    "neuman-2026-levitation-k-isotopes::"
    "neuman_2026_table_1_basalt_residue_oxide_composition::"
    "T=2073.15:row=3\u201312:h=45468e6f08f6"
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


def _zhang_context() -> ScoreContext:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(ZHANG_EXTRACT)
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


def _stub(cao: float, calls: list[tuple[object, object, dict[str, object]]]):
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
            engine_flags=(),
        )

    return predict


def test_declared_routes_report_the_engine_refusal() -> None:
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
    zhang = _zhang_context()
    zhang_rows = _residue_rows(zhang, ZHANG_SOURCE)
    assert len(zhang_rows) == 106
    context = ScoreContext(
        works={**neuman.works, **zhang.works},
        experiments={**neuman.experiments, **zhang.experiments},
        observations={
            cao.observation_id: cao,
            barium.observation_id: barium,
            **zhang_rows,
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
    assert openimcc.numeric is None
    assert openimcc.refusal.detail["reason"] == "imcc_component_outside_domain"
    assert "Cr2O3" in openimcc.refusal.detail["detail"]
    assert "MnO" in openimcc.refusal.detail["detail"]
    assert analytical.numeric is None
    assert analytical.refusal.detail["reason"] == "residue_pressure_channels_missing"
    assert "NaO" in analytical.refusal.detail["detail"]
    assert "KO" in analytical.refusal.detail["detail"]
    barium_rows = _by_engine(residuals, barium.observation_id)
    assert all(
        row.refusal.detail["reason"] == "element_unavailable"
        for row in barium_rows.values()
    )

    zhang_by_engine = _by_engine(residuals, ZHANG_SIO2)
    assert all(
        row.refusal.detail["reason"] == "imcc_component_outside_domain"
        and "Rb2O" in row.refusal.detail["detail"]
        for row in (zhang_by_engine[Engine.OPENIMCC.value],)
    )
    assert (
        zhang_by_engine[Engine.INTERNAL_ANALYTICAL.value].refusal.detail["reason"]
        == "residue_pressure_channels_missing"
    )
    assert "Rb2O" in (
        zhang_by_engine[Engine.INTERNAL_ANALYTICAL.value].refusal.detail["detail"]
    )
    zero_ids = [
        row.observation_id
        for row in zhang_rows.values()
        if row.locator is not None
        and row.locator.note is not None
        and any(
            token in row.locator.note
            for token in ("Bas1400C0m", "Bas1200C0h")
        )
    ]
    assert len(zero_ids) == 36
    assert all(
        residual.refusal.detail["reason"] == "duration_not_stated"
        for residual in residuals
        if residual.reference in set(zero_ids)
    )


def test_removing_the_declaration_restores_quantity_not_predicted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue
    import simulator.battery.score_run as score_run

    calls: list[tuple[object, object, dict[str, object]]] = []
    monkeypatch.setattr(score_run, "declared_residue_predictor", lambda _source_id: None)
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", _stub(12.5, calls))
    neuman = load_score_context(sources=(NEUMAN_SOURCE,))
    cao = neuman.observations[NEUMAN_CAO]
    residuals, _candidates = score_store(
        _narrow(neuman, {cao.observation_id: cao}),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    residual = next(row for row in residuals if row.reference == NEUMAN_CAO)
    assert residual.numeric is None
    assert residual.refusal.detail["reason"] == "quantity_not_predicted"
    assert calls == []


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
    zhang = _zhang_context()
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
    assert any("printed exposed area" in notice.reason for notice in silica_row.notices)
    high_silica = next(row for row in high if row.reference == ZHANG_SIO2)
    assert silica_row.numeric is not None and high_silica.numeric is not None
    # The stub changes only CaO. SiO2 must stay put, so the residual is the
    # predicted component and not a run-wide constant.
    assert silica_row.numeric.value == high_silica.numeric.value
