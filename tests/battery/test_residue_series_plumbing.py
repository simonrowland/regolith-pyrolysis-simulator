"""Residue series plumbing: start map, mass, duration, and the yield domain catch.

Each new read is exercised on the production owner. A mutation that drops
that read makes the same row refuse again. The Zhang residue-plus-yield
score calls the engine; the other tests stop at the typed refusal.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import simulator.battery.identity as identity_module
import simulator.battery.migrate as migrate_module
import simulator.battery.score as score_module
from simulator.battery.enums import AmountBasis, Engine, Quantity, ValueKind
from simulator.battery.identity import Exposure
from simulator.battery.migrate import (
    Migrator,
    _index_named_sample_starts,
    _lookup_named_sample_start,
    migrate,
    wt_pct_to_mole_fraction,
)
from simulator.battery.records import (
    INITIAL_CHARGE_ONLY_PROXY_FLAG,
    Composition,
    Located,
    Locator,
    Value,
)
from simulator.battery.residue import (
    IsolatedOpenImccWorkerError,
    ResidueInventoryRefusal,
    _duration_seconds_with_source,
    _identity_sample_mass_kg,
    _initial_oxide_wt_percent,
    _predict_mass_loss_fraction_after_duration,
)
from simulator.battery.score import (
    ScoreContext,
    _extract_run_amount,
    _predict_mass_loss_with_residue,
    _printed_run_inputs,
    _oxide_charge_omitting_printed_ppm,
    _residue_sample_token,
    _resolved_mass_kg,
    _starting_oxide_weights,
    score_store,
)
from simulator.state_types import State

ROOT = Path(__file__).resolve().parents[2]
ZHANG_EXTRACT = ROOT / "data/literature/extracts/zhang-2021-acsesc-si.yaml"
LU_EXTRACT = ROOT / "data/literature/extracts/lu-2024-mgsio3-levitation.yaml"
_OXIDES = {
    "MgO": "24.8",
    "Al2O3": "2.46",
    "SiO2": "33.8",
    "CaO": "2.04",
    "TiO2": "0.110",
    "FeO": "36.7",
}
_OTHER_OXIDES = {"SiO2": "50", "MgO": "50"}


def _locator() -> Locator:
    return Locator(page=6, table="2", note="row=SC12")


def _point(amount: Decimal | str) -> Located[Value]:
    return Located(
        State.of(Value(ValueKind.POINT, point=Decimal(str(amount)))),
        _locator(),
    )


def _bare_observation(**identity_fields: object) -> SimpleNamespace:
    identity = {
        "composition": None,
        "sample_mass_kg": None,
        "exposure": None,
    }
    identity.update(identity_fields)
    return SimpleNamespace(
        source_id="plumbing-fixture",
        point_conditions={},
        locator=_locator(),
        identity=SimpleNamespace(**identity),
    )


def _mole_composition(*, proxy_flag: str | None = None) -> Composition:
    return Composition(
        basis="oxide",
        components=(("SiO2", Decimal("0.5")), ("MgO", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag=proxy_flag,
    )


def _migrate_document(tmp_path: Path, document: dict):
    root = tmp_path / "tree"
    extracts = root / "data" / "literature" / "extracts"
    extracts.mkdir(parents=True)
    (root / "data" / "literature" / "compilations").mkdir(parents=True)
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_index.v1",
                "sources": [
                    {
                        "source_id": document["source_id"],
                        "citation": document["source"]["citation"],
                        "doi": document["source"]["doi"],
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (extracts / f"{document['source_id']}.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False),
        encoding="utf-8",
    )
    return migrate(root, write=False)


def _wang_cell(*, oxides: dict[str, str] | None, second_oxides: dict[str, str] | None = None) -> dict:
    """One residue cell plus the printed start map on a sibling point."""

    locator = {
        "page": 6,
        "published_page": 484,
        "table": "2",
        "row": "SC12",
    }
    residue_point = {
        "sample": "SC12",
        "T_C": "1400",
        "t_min": "0",
        "TiO2_wt_pct": "0.097",
        "locator": locator,
        "point_conditions": {
            "temperature_K": {
                "state": {"tag": "value", "value": "1673.15"},
                "locator": locator,
            },
            "time_min": {
                "state": {"tag": "value", "value": "0"},
                "locator": locator,
            },
        },
    }
    observations = [
        {
            "observation_id": "wang_residue_cell",
            "type": "composition_series",
            "locator": locator,
            "phase": "l",
            "units": "wt%",
            "values": {
                "quantity": "residue_composition_vs_time",
                "method_class": "measured_direct",
                "series": [residue_point],
            },
        }
    ]
    if oxides is not None:
        observations.append(
            {
                "observation_id": "wang_mass_loss_cell",
                "type": "rate_series",
                "locator": locator,
                "phase": "l",
                "regime": "langmuir_free_evaporation",
                "units": "wt%",
                "point_conditions": {
                    "printed_composition": {
                        "state": {
                            "tag": "value",
                            "value": "Table 1 starting comp. b",
                        },
                        "locator": locator,
                    }
                },
                "values": {
                    "quantity": "mass_loss_fraction",
                    "method_class": "measured_direct",
                    "points": [
                        {
                            "sample": "SC12",
                            "oxides_wt_pct": oxides,
                            "T_C": "1400",
                            "time_min": "0",
                            "mass_loss_wt_pct": "0.38",
                            "locator": locator,
                        }
                    ],
                },
            }
        )
    if second_oxides is not None:
        observations.append(
            {
                "observation_id": "wang_mass_loss_other",
                "type": "rate_series",
                "locator": locator,
                "phase": "l",
                "units": "wt%",
                "values": {
                    "quantity": "mass_loss_fraction",
                    "method_class": "measured_direct",
                    "points": [
                        {
                            "sample": "SC12",
                            "oxides_wt_pct": second_oxides,
                            "locator": locator,
                        }
                    ],
                },
            }
        )
    return {
        "source_id": "wang-2001-solar-melt-evaporation-residues",
        "source": {
            "citation": "Wang et al. (2001), Geochimica et Cosmochimica Acta 65(3)",
            "doi": "10.1016/S0016-7037(00)00529-9",
        },
        "species": {"SiO2": {"observations": observations}},
    }


def _residue_rows(result):
    return [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.identity.species is not None
        and row.identity.species.formula == "TiO2"
    ]


def _start_map(row) -> dict | None:
    located = (row.point_conditions or {}).get("starting_composition")
    state = None if located is None else located.state
    if state is None or not state.is_value or not isinstance(state.value, dict):
        return None
    return {str(name): str(amount) for name, amount in state.value.items()}


def _clear_printed_cache() -> None:
    _printed_run_inputs.cache_clear()


def _install_extract(monkeypatch, document: dict) -> None:
    _clear_printed_cache()
    monkeypatch.setattr(
        "simulator.battery.score._literature_extract",
        lambda _source_id: document,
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


@pytest.fixture(scope="module")
def zhang_context() -> ScoreContext:
    return _zhang_context()


def test_named_sample_start_index_keeps_one_map_and_drops_a_disagreement() -> None:
    rows = [
        (
            "SiO2",
            {
                "values": {
                    "points": [
                        {"sample": "SC12", "oxides_wt_pct": dict(_OXIDES)},
                        {"sample": "SC1", "oxides_wt_pct": dict(_OXIDES)},
                    ]
                }
            },
        ),
        (
            "SiO2",
            {
                "values": {
                    "points": [
                        {"sample": "SC12", "oxides_wt_pct": dict(_OTHER_OXIDES)},
                    ]
                }
            },
        ),
    ]
    index, ambiguous = _index_named_sample_starts(rows)
    assert "SC12" in ambiguous and "SC12" not in index
    assert "SC1" in index
    assert index["SC1"][2] == "oxides_wt_pct"
    prose = {"values": {"sample": "SC9", "printed_composition": "starting comp. b"}}
    empty_index, empty_ambiguous = _index_named_sample_starts([("SiO2", prose)])
    assert empty_index == {} and empty_ambiguous == set()
    found = _lookup_named_sample_start(
        {"sample": "SC1"}, index, ambiguous
    )
    assert found is not None and found[2] == "oxides_wt_pct"
    assert _lookup_named_sample_start({"sample": "SC12"}, index, ambiguous) is None


def test_unique_printed_oxide_map_joins_onto_the_residue_point(tmp_path: Path) -> None:
    result = _migrate_document(tmp_path, _wang_cell(oxides=_OXIDES))
    rows = _residue_rows(result)
    assert len(rows) == 1
    start = _start_map(rows[0])
    assert start is not None
    assert start["SiO2"] == "33.8"
    assert start["FeO"] == "36.7"
    reasons = [notice.reason for notice in rows[0].notices]
    assert "starting_composition supplied by oxides_wt_pct" in reasons
    composition = rows[0].identity.composition
    if composition is not None and composition.is_value:
        assert composition.value.proxy_flag != "initial_charge_only"


def test_two_printed_start_maps_do_not_join(tmp_path: Path) -> None:
    result = _migrate_document(
        tmp_path, _wang_cell(oxides=_OXIDES, second_oxides=_OTHER_OXIDES)
    )
    rows = _residue_rows(result)
    assert len(rows) == 1
    assert _start_map(rows[0]) is None


def test_prose_only_start_stays_unknown(tmp_path: Path) -> None:
    result = _migrate_document(tmp_path, _wang_cell(oxides=None))
    rows = _residue_rows(result)
    assert len(rows) == 1
    located = (rows[0].point_conditions or {}).get("starting_composition")
    if located is not None:
        assert not located.state.is_value


def test_removing_the_named_lookup_leaves_the_prose_start_unknown(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "simulator.battery.migrate._lookup_named_sample_start",
        lambda *_args, **_kwargs: None,
    )
    result = _migrate_document(tmp_path, _wang_cell(oxides=_OXIDES))
    rows = _residue_rows(result)
    assert len(rows) == 1
    assert _start_map(rows[0]) is None


def test_initial_charge_identity_proxy_is_the_residue_start() -> None:
    observation = _bare_observation(
        composition=State.of(
            _mole_composition(proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG)
        ),
    )
    weights, _locator, field = _starting_oxide_weights(observation)
    assert field == "identity.composition"
    restored = wt_pct_to_mole_fraction(weights)
    fractions = restored.as_map()
    assert fractions["SiO2"] == pytest.approx(Decimal("0.5"))
    assert fractions["MgO"] == pytest.approx(Decimal("0.5"))


def test_untyped_identity_composition_is_not_the_residue_start() -> None:
    observation = _bare_observation(
        composition=State.of(_mole_composition()),
    )
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _starting_oxide_weights(observation)
    assert exc.value.reason == "initial_composition_not_stated"


def test_located_point_start_precedes_identity_charge_proxy() -> None:
    observation = _bare_observation(
        composition=State.of(
            _mole_composition(proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG)
        ),
    )
    observation.point_conditions = {
        "starting_composition": Located(
            State.of({name: Decimal(value) for name, value in _OXIDES.items()}),
            _locator(),
        )
    }
    weights, locator, field = _starting_oxide_weights(observation)
    assert field == "point_conditions.starting_composition"
    assert locator == _locator()
    assert weights["FeO"] == Decimal("36.7")


def test_a_prose_starting_composition_is_not_parsed() -> None:
    observation = _bare_observation()
    observation.point_conditions = {
        "starting_composition": Located(
            State.of("Table 1 starting comp. b"), _locator()
        ),
        "printed_composition": Located(
            State.of("Table 1 starting comp. b"), _locator()
        ),
    }
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _starting_oxide_weights(observation)
    assert exc.value.reason == "initial_composition_not_stated"


def test_a_residue_assay_cell_is_not_the_starting_charge() -> None:
    """The measured cell is not the charge, including an allowlisted oxide name."""

    observation = _bare_observation()
    observation.point_conditions = {
        "printed_composition": Located(
            State.of({"ThO2_wt_pct": Decimal("0.02"), "Al2O3": Decimal("0.47")}),
            _locator(),
        )
    }
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _starting_oxide_weights(observation)
    assert exc.value.reason == "initial_composition_not_stated"


def test_identity_sample_mass_unblocks_the_residue_mass_gate() -> None:
    _clear_printed_cache()
    observation = _bare_observation(
        sample_mass_kg=State.of(Decimal("0.001")),
    )
    resolved = _resolved_mass_kg(observation, "SC12")
    assert resolved.amount == Decimal("0.001")
    assert resolved.field == "identity.sample_mass_kg"


def test_without_the_identity_mass_read_the_residue_mass_is_unstated(
    monkeypatch,
) -> None:
    _clear_printed_cache()
    monkeypatch.setattr(
        "simulator.battery.residue._identity_sample_mass_kg",
        lambda *_args, **_kwargs: None,
    )
    observation = _bare_observation(
        sample_mass_kg=State.of(Decimal("0.001")),
    )
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _resolved_mass_kg(observation, "SC12")
    assert exc.value.reason == "sample_mass_not_stated"


def test_initial_mass_mg_is_indexed_as_kilograms(monkeypatch) -> None:
    # 1 mg = 1e-6 kg. 182.7 mg is the printed SC12 charge.
    _install_extract(
        monkeypatch,
        {
            "species": {
                "SiO2": {
                    "observations": [
                        {
                            "locator": {"page": 6, "table": "2", "row": "SC12"},
                            "values": {
                                "sample": "SC12",
                                "initial_mass_mg_as_printed": "182.7",
                            },
                        }
                    ]
                }
            }
        },
    )
    found = _extract_run_amount("plumbing-fixture", "SC12", "mass_kg")
    assert found is not None
    assert found[0] == Decimal("182.7") * Decimal("1e-6")
    assert found[2] == "initial_mass_mg_as_printed"
    resolved = _resolved_mass_kg(_bare_observation(), "SC12")
    assert resolved.amount == found[0]
    assert resolved.field == "initial_mass_mg_as_printed"


def test_removing_the_milligram_field_refuses_the_mass(monkeypatch) -> None:
    _install_extract(
        monkeypatch,
        {
            "species": {
                "SiO2": {
                    "observations": [
                        {
                            "locator": {"row": "SC12", "table": "2"},
                            "values": {
                                "sample": "SC12",
                                "initial_mass_mg_as_printed": "182.7",
                            },
                        }
                    ]
                }
            }
        },
    )
    monkeypatch.setattr(
        "simulator.battery.score._EXTRA_PRINTED_MASS_FIELDS",
        (),
    )
    _clear_printed_cache()
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _resolved_mass_kg(_bare_observation(), "SC12")
    assert exc.value.reason == "sample_mass_not_stated"


def test_identity_duration_and_point_minutes_are_clocks() -> None:
    identity_row = _bare_observation(
        exposure=State.of(
            Exposure(
                area_m2=State.unknown("area not used"),
                duration_s=State.of(Decimal("600")),
            )
        )
    )
    seconds, source = _duration_seconds_with_source(None, identity_row)
    assert seconds == 600.0
    assert source == "identity.exposure.duration_s"
    minute_row = _bare_observation()
    minute_row.point_conditions = {"time_min": _point(Decimal("60"))}
    seconds, source = _duration_seconds_with_source(None, minute_row)
    # 1 min = 60 s, so a printed 60 min hold is 3600 s.
    assert seconds == 3600.0
    assert source.startswith("point_conditions.time_min")


def test_a_printed_zero_does_not_replace_an_unknown_located_duration() -> None:
    row = _bare_observation(
        exposure=State.of(
            Exposure(
                area_m2=State.unknown("area not used"),
                duration_s=State.of(Decimal("0")),
            )
        )
    )
    row.point_conditions = {
        "duration_s": Located(State.unknown("printed hold is blank"), _locator())
    }
    seconds, source = _duration_seconds_with_source(None, row)
    assert seconds is None
    assert source.startswith("point_conditions.duration_s")
    numeric_zero = _bare_observation()
    numeric_zero.point_conditions = {"duration_s": _point(Decimal("0"))}
    seconds, source = _duration_seconds_with_source(None, numeric_zero)
    assert seconds == 0.0
    assert source.startswith("point_conditions.duration_s")


def test_without_the_new_clocks_a_minute_hold_is_unstated(monkeypatch) -> None:
    monkeypatch.setattr(
        "simulator.battery.residue._identity_exposure_duration_s",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulator.battery.residue._point_minute_duration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulator.battery.score._PRINTED_MINUTE_DURATION_FIELDS",
        (),
    )
    _clear_printed_cache()
    row = _bare_observation(
        exposure=State.of(
            Exposure(
                area_m2=State.unknown("area not used"),
                duration_s=State.of(Decimal("600")),
            )
        )
    )
    row.point_conditions = {"time_min": _point(Decimal("60"))}
    seconds, source = _duration_seconds_with_source(None, row)
    assert seconds is None
    assert source == "no located experiment or row duration"


def test_v1_duration_minutes_are_already_seconds(monkeypatch) -> None:
    # 1 min = 60 s. 595 min is the Zhang 10 h hold (9 h 55 min).
    _install_extract(
        monkeypatch,
        {
            "species": {
                "SiO2": {
                    "observations": [
                        {
                            "locator": {"page": 71, "table": "1", "row": "Bas1200C10h"},
                            "values": {
                                "sample": "Bas1200C10h",
                                "duration_min_as_published": 595,
                            },
                        }
                    ]
                }
            }
        },
    )
    row = _bare_observation()
    row.locator = Locator(page=71, table="1", note="row=Bas1200C10h")
    seconds, source = _duration_seconds_with_source(None, row)
    assert seconds == 595.0 * 60.0
    assert source == "duration_min_as_published"


def test_point_starting_wt_percent_feeds_the_yield_start() -> None:
    sample = SimpleNamespace(initial_composition=None, printed_composition=None)
    observation = _bare_observation()
    observation.point_conditions = {
        "starting_composition": Located(State.of(dict(_OXIDES)), _locator())
    }
    weights = _initial_oxide_wt_percent(sample, observation)
    assert weights["SiO2"] == pytest.approx(33.8)
    assert getattr(weights, "field", None) == "point_conditions.starting_composition"


def test_without_the_point_start_read_the_yield_charge_is_unstated(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "simulator.battery.residue._point_start_oxide_wt_percent",
        lambda *_args, **_kwargs: None,
    )
    sample = SimpleNamespace(initial_composition=None, printed_composition=None)
    observation = _bare_observation()
    observation.point_conditions = {
        "printed_composition": Located(State.of(dict(_OXIDES)), _locator())
    }
    with pytest.raises(ResidueInventoryRefusal) as exc:
        _initial_oxide_wt_percent(sample, observation)
    assert exc.value.reason == "initial_composition_not_stated"


def test_identity_mass_passes_the_yield_mass_gate_and_its_removal_refuses(
    monkeypatch,
) -> None:
    observation = _bare_observation(
        sample_mass_kg=State.of(Decimal("0.0001827")),
    )
    sample = SimpleNamespace(mass_kg=None)
    with pytest.raises(ResidueInventoryRefusal) as opened:
        _predict_mass_loss_fraction_after_duration(
            "openimcc",
            SimpleNamespace(),
            temperature_K=1673.15,
            source_document={},
            observation=observation,
            sample=sample,
            wt_pct={"SiO2": 50.0, "MgO": 50.0},
            duration_s=600.0,
            duration_source="identity.exposure.duration_s",
            provenance={},
            project_composition=True,
        )
    assert opened.value.reason == "sample_geometry_not_stated"
    assert _identity_sample_mass_kg(observation) == pytest.approx(0.0001827)
    monkeypatch.setattr(
        "simulator.battery.residue._identity_sample_mass_kg",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulator.battery.residue._printed_initial_mass_kg",
        lambda *_args, **_kwargs: None,
    )
    with pytest.raises(ResidueInventoryRefusal) as closed:
        _predict_mass_loss_fraction_after_duration(
            "openimcc",
            SimpleNamespace(),
            temperature_K=1673.15,
            source_document={},
            observation=observation,
            sample=sample,
            wt_pct={"SiO2": 50.0, "MgO": 50.0},
            duration_s=600.0,
            duration_source="identity.exposure.duration_s",
            provenance={},
            project_composition=True,
        )
    assert closed.value.reason == "sample_mass_not_stated"


def test_yield_worker_error_is_a_typed_row_refusal(monkeypatch, zhang_context) -> None:
    row = next(
        item
        for item in zhang_context.observations.values()
        if item.observation_id.rsplit("::", 1)[-1]
        == "zhang_si_table_s1_bas1200c10h_mass_loss"
    )
    experiment = zhang_context.experiments[row.experiment_id]

    def boom(*_args, **_kwargs):
        raise IsolatedOpenImccWorkerError(
            "ImccComponentOutsideDomainError", "Rb2O"
        )

    monkeypatch.setattr(
        "simulator.battery.residue.predict_mass_loss_fraction", boom
    )
    prediction = _predict_mass_loss_with_residue(
        Engine.OPENIMCC,
        row.identity,
        "mass_loss_fraction",
        (),
        experiment,
        row,
    )
    assert prediction.refusal_detail["reason"] == "imcc_component_outside_domain"
    assert prediction.refusal_detail["detail"] == "Rb2O"


def test_zhang_residue_and_yield_score_together(zhang_context) -> None:
    residue = next(
        item
        for item in zhang_context.observations.values()
        if "zhang_2021_table1_bas1200c10h_residue_composition" in item.observation_id
        and item.identity.species is not None
        and item.identity.species.formula == "SiO2"
    )
    yielded = next(
        item
        for item in zhang_context.observations.values()
        if item.observation_id.rsplit("::", 1)[-1]
        == "zhang_si_table_s1_bas1200c10h_mass_loss"
    )
    context = ScoreContext(
        works=zhang_context.works,
        experiments=zhang_context.experiments,
        observations={
            residue.observation_id: residue,
            yielded.observation_id: yielded,
        },
        root=zhang_context.root,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=None,
    )
    by_reference = {}
    for residual in residuals:
        by_reference.setdefault(residual.reference, []).append(residual)
    assert residue.observation_id in by_reference
    assert yielded.observation_id in by_reference
    for row in (residue, yielded):
        scored = by_reference[row.observation_id]
        assert scored
        assert any(
            item.numeric is not None or item.refusal is not None for item in scored
        )


def _material_charge_document() -> dict:
    """A printed material start plus a run whose composition_id names it."""

    def locator(row: str) -> dict:
        return {
            "page": 134,
            "published_page": 134,
            "table": "3.1",
            "row": row,
        }

    return {
        "source_id": "zhang-2024-alkali-evaporation-ti-thesis",
        "source": {
            "citation": "Zhang (2024) thesis fixture",
            "doi": "10.0000/zhang-thesis-fixture",
        },
        "species": {
            "SiO2": {
                "observations": [
                    {
                        "observation_id": "hchpm_initial_charge",
                        "type": "initial_composition",
                        "locator": locator("HCHPM"),
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "unheated starting-charge composition",
                            "method_class": "measured_direct",
                            "sample_id": "HCHPM",
                            "composition_wt_pct": {
                                "SiO2": "60.64",
                                "MgO": "5.93",
                            },
                        },
                    },
                    {
                        "observation_id": "hchpm_residue",
                        "type": "composition_series",
                        "locator": locator("HCHPM-1-1"),
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "residue_composition_vs_time",
                            "method_class": "measured_direct",
                            "series": [
                                {
                                    "sample_id": "HCHPM-1-1",
                                    "run_id": "HCHPM-1-1",
                                    "composition_id": "HCHPM",
                                    "SiO2_wt_pct": "58.0",
                                    "T_C": "1400",
                                    "duration_min": "60",
                                    "locator": locator("HCHPM-1-1"),
                                }
                            ],
                        },
                    },
                    {
                        "observation_id": "basalt_residue",
                        "type": "composition_series",
                        "locator": locator("Bas1400C0m2"),
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "residue_composition_vs_time",
                            "method_class": "measured_direct",
                            "series": [
                                {
                                    "sample_id": "Bas1400C0m2",
                                    "composition_id": "basaltic glass",
                                    "SiO2_wt_pct": "48.99",
                                    "T_C": "1400",
                                    "duration_min": "0",
                                    "locator": locator("Bas1400C0m2"),
                                }
                            ],
                        },
                    },
                ]
            }
        },
    }


def _sio2_rows(result):
    return [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.identity.species is not None
        and row.identity.species.formula == "SiO2"
    ]


def _note_row(row) -> str:
    note = str(getattr(row.locator, "note", "") or "")
    for part in note.replace(";", " ").split():
        if part.startswith("row="):
            return part.split("=", 1)[1]
    return note


def test_composition_id_joins_the_material_start(tmp_path: Path) -> None:
    result = _migrate_document(tmp_path, _material_charge_document())
    rows = {_note_row(row): row for row in _sio2_rows(result)}
    start = _start_map(rows["HCHPM-1-1"])
    assert start is not None
    assert start["SiO2"] == "60.64"
    assert start["MgO"] == "5.93"
    reasons = [notice.reason for notice in rows["HCHPM-1-1"].notices]
    assert "starting_composition supplied by composition_wt_pct" in reasons
    # An untokened glass name is not the HCHPM charge.
    assert _start_map(rows["Bas1400C0m2"]) is None


def _spaced_run_document() -> dict:
    """A run token with a space, a printed row, and a material id alone."""

    def locator(note: str) -> dict:
        return {
            "page": 146,
            "published_page": 146,
            "table": "3.3",
            "note": note,
        }

    return {
        "source_id": "spaced-run-fixture",
        "source": {
            "citation": "spaced run fixture",
            "doi": "10.0000/spaced-run",
        },
        "species": {
            "SiO2": {
                "observations": [
                    {
                        "observation_id": "spaced_residue",
                        "type": "composition_series",
                        "locator": locator("Table 3.3"),
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "residue_composition_vs_time",
                            "method_class": "measured_direct",
                            "series": [
                                {
                                    "sample_id": "HCHPM 1-1",
                                    "SiO2_wt_pct": "58.0",
                                    "T_C": "1400",
                                    "duration_min": "60",
                                    "locator": locator("Row HCHPM 1-1"),
                                },
                                {
                                    "sample": "SC12",
                                    "sample_id": "OTHER",
                                    "SiO2_wt_pct": "40.0",
                                    "T_C": "1400",
                                    "duration_min": "30",
                                    "locator": {
                                        "page": 4,
                                        "table": "1",
                                        "row": "SC12",
                                        "note": "printed row",
                                    },
                                },
                                {
                                    "composition_id": "HCHPM",
                                    "SiO2_wt_pct": "50.0",
                                    "T_C": "1500",
                                    "duration_min": "10",
                                    "locator": locator("glass without a run token"),
                                },
                            ],
                        },
                    }
                ]
            }
        },
    }


def _residue_tokens(result) -> list[str | None]:
    return [_residue_sample_token(row) for row in _sio2_rows(result)]


def test_sample_id_with_a_space_becomes_the_residue_row_token(tmp_path: Path) -> None:
    result = _migrate_document(tmp_path, _spaced_run_document())
    tokens = _residue_tokens(result)
    assert tokens.count("HCHPM 1-1") == 1
    assert tokens.count("SC12") == 1
    assert tokens.count(None) == 1


def test_score_sample_tokens_use_the_identity_owner(monkeypatch) -> None:
    calls: list[object] = []

    def owner(value: object) -> str:
        calls.append(value)
        return "owner-token"

    monkeypatch.setattr(identity_module, "_normalize_sample_token", owner)
    observation = SimpleNamespace(
        locator=Locator(page=1, note="row=HCHPM 1-1")
    )
    assert score_module._residue_sample_token(observation) == "owner-token"

    document = {
        "species": {
            "SiO2": {
                "context": [
                    {
                        "values": {
                            "rows": [
                                {
                                    "sample": "HCHPM−1−1",
                                    "starting_weight_g_as_printed": "5",
                                    "locator": {"page": 1, "table": "1"},
                                }
                            ]
                        }
                    }
                ]
            }
        }
    }
    monkeypatch.setattr(
        score_module, "_literature_extract", lambda _source_id: document
    )
    score_module._printed_run_inputs.cache_clear()
    try:
        inputs = score_module._printed_run_inputs("sample-token-owner-probe")
    finally:
        score_module._printed_run_inputs.cache_clear()
    assert inputs[0][0] == "owner-token"
    assert calls == ["HCHPM 1-1", "HCHPM−1−1"]


def test_sample_token_normalization_behavior_is_pinned() -> None:
    printed = " HCHPM−1—1 "
    expected = "HCHPM-1-1"

    assert identity_module._normalize_sample_token(printed) == expected
    observation = SimpleNamespace(
        locator=Locator(page=1, note=f"row={printed}")
    )
    assert score_module._residue_sample_token(observation) == expected
    assert identity_module._normalize_sample_token("") is None
    assert identity_module._normalize_sample_token(None) is None


def test_sample_token_consumer_copy_mutations_are_killed(
    monkeypatch, tmp_path: Path
) -> None:
    original = identity_module._normalize_sample_token
    calls: list[object] = []

    def owner(value: object) -> str | None:
        calls.append(value)
        return original(value)

    def legacy_copy(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        token = (
            value.replace("\u2013", "-")
            .replace("\u2014", "-")
            .replace("\u2212", "-")
            .strip()
        )
        return token or None

    monkeypatch.setattr(identity_module, "_normalize_sample_token", owner)
    printed = "HCHPM−1−1"
    observation = SimpleNamespace(
        locator=Locator(page=1, note=f"row={printed}")
    )

    def assert_score_uses_owner() -> None:
        calls.clear()
        assert score_module._residue_sample_token(observation) == "HCHPM-1-1"
        assert calls == [printed]

    assert_score_uses_owner()
    monkeypatch.setattr(
        score_module,
        "_identity",
        SimpleNamespace(_normalize_sample_token=legacy_copy),
    )
    with pytest.raises(AssertionError):
        assert_score_uses_owner()

    monkeypatch.setattr(score_module, "_identity", identity_module)

    def assert_migration_uses_owner(root_dir: Path) -> None:
        calls.clear()
        result = _migrate_document(root_dir, _spaced_run_document())
        assert calls
        assert "HCHPM 1-1" in _residue_tokens(result)

    assert_migration_uses_owner(tmp_path / "owner")
    monkeypatch.setattr(
        migrate_module,
        "_identity",
        SimpleNamespace(_normalize_sample_token=legacy_copy),
    )
    with pytest.raises(AssertionError):
        assert_migration_uses_owner(tmp_path / "mutated")


def test_without_the_sample_row_stamp_the_spaced_run_has_no_token(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "simulator.battery.migrate._locator_carrying_sample_row",
        lambda locator, _item: locator,
    )
    result = _migrate_document(tmp_path, _spaced_run_document())
    tokens = _residue_tokens(result)
    assert "HCHPM 1-1" not in tokens
    assert tokens.count("SC12") == 1
    assert tokens.count(None) == 2


def test_residue_sample_token_uses_the_only_experiment_sample(monkeypatch) -> None:
    _install_extract(
        monkeypatch,
        {
            "experiments": [
                {
                    "experiment_id": "single-run",
                    "sample": {"material_as_published": "basalt"},
                }
            ],
            "species": {},
        },
    )
    observation = _bare_observation()
    observation.experiment_id = "plumbing-fixture::single-run"
    observation.locator = Locator(page=1, note="Table 1")
    assert _residue_sample_token(observation) == "plumbing-fixture::single-run"


def test_residue_sample_token_keeps_multiple_experiment_samples_ambiguous(
    monkeypatch,
) -> None:
    _install_extract(
        monkeypatch,
        {
            "experiments": [
                {
                    "experiment_id": "multiple-runs",
                    "samples": [
                        {"sample_id": "run-a"},
                        {"sample_id": "run-b"},
                    ],
                }
            ],
            "species": {},
        },
    )
    observation = _bare_observation()
    observation.experiment_id = "plumbing-fixture::multiple-runs"
    observation.locator = Locator(page=1, note="Table 1")
    assert _residue_sample_token(observation) is None


def test_without_composition_id_the_run_token_does_not_join(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "simulator.battery.migrate._SAMPLE_START_LOOKUP_KEYS",
        ("sample", "sample_id", "run_id"),
    )
    result = _migrate_document(tmp_path, _material_charge_document())
    rows = [row for row in _sio2_rows(result) if _note_row(row) == "HCHPM-1-1"]
    assert rows
    assert all(_start_map(row) is None for row in rows)


def _context_charge_document() -> dict:
    """Production Zhang shape: the charge is context, not an observation."""

    def locator(row: str) -> dict:
        return {
            "page": 134,
            "published_page": 134,
            "table": "3.1",
            "row": row,
        }

    return {
        "source_id": "zhang-2024-alkali-evaporation-ti-thesis",
        "source": {
            "citation": "Zhang (2024) thesis context fixture",
            "doi": "10.0000/zhang-thesis-context",
        },
        "species": {
            "SiO2": {
                "context": [
                    {
                        "observation_id": "hchpm_initial_charge",
                        "type": "initial_composition",
                        "locator": locator("HCHPM"),
                        "values": {
                            "sample_id": "HCHPM",
                            "composition_wt_pct": {
                                "SiO2": "60.64",
                                "MgO": "5.93",
                            },
                        },
                    },
                    {
                        "observation_id": "glass_initial",
                        "type": "initial_composition",
                        "locator": locator("glass"),
                        "values": {
                            "composition_wt_pct": {
                                "SiO2": "45.94",
                                "MgO": "7.09",
                            },
                        },
                    },
                    {
                        "observation_id": "residue_reprint",
                        "type": "data",
                        "locator": locator("reprint"),
                        "values": {
                            "sample_id": "HCHPM",
                            "composition_wt_pct": {"SiO2": "99"},
                        },
                    },
                ],
                "observations": [
                    {
                        "observation_id": "hchpm_residue",
                        "type": "composition_series",
                        "locator": locator("HCHPM-1-1"),
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "residue_composition_vs_time",
                            "method_class": "measured_direct",
                            "series": [
                                {
                                    "sample_id": "HCHPM-1-1",
                                    "run_id": "HCHPM-1-1",
                                    "composition_id": "HCHPM",
                                    "SiO2_wt_pct": "58.0",
                                    "T_C": "1400",
                                    "duration_min": "60",
                                    "locator": locator("HCHPM-1-1"),
                                },
                                {
                                    "sample_id": "Bas1400C0m2",
                                    "composition_id": "basaltic glass",
                                    "SiO2_wt_pct": "48.99",
                                    "T_C": "1400",
                                    "duration_min": "0",
                                    "locator": locator("Bas1400C0m2"),
                                },
                            ],
                        },
                    }
                ],
            }
        },
    }


def test_context_initial_composition_joins_by_composition_id(tmp_path: Path) -> None:
    result = _migrate_document(tmp_path, _context_charge_document())
    rows = {_note_row(row): row for row in _sio2_rows(result)}
    start = _start_map(rows["HCHPM-1-1"])
    assert start is not None
    assert start["SiO2"] == "60.64"
    assert start["MgO"] == "5.93"
    assert "99" not in start.values()
    reasons = [notice.reason for notice in rows["HCHPM-1-1"].notices]
    assert "starting_composition supplied by composition_wt_pct" in reasons
    # No sample token on the glass charge, so the prose id does not join.
    assert _start_map(rows["Bas1400C0m2"]) is None


def test_without_context_rows_the_initial_charge_does_not_join(
    monkeypatch, tmp_path: Path
) -> None:
    real = _index_named_sample_starts

    def observations_only(rows, context_containers=()):
        return real(rows)

    monkeypatch.setattr(
        "simulator.battery.migrate._index_named_sample_starts",
        observations_only,
    )
    result = _migrate_document(tmp_path, _context_charge_document())
    rows = [row for row in _sio2_rows(result) if _note_row(row) == "HCHPM-1-1"]
    assert rows
    assert all(_start_map(row) is None for row in rows)


def _lu_context(extract_path: Path = LU_EXTRACT) -> ScoreContext:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(extract_path)
    migrator.finalize()
    result = migrator.result
    return ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=ROOT,
    )


def _lu_context_with_trace_ppm_in_start(tmp_path: Path) -> ScoreContext:
    document = yaml.safe_load(LU_EXTRACT.read_text(encoding="utf-8"))
    sample = document["experiments"][0]["sample"]
    start_map = sample["printed_composition"]["state"]["value"]
    trace_ppm = sample["initial_elemental_composition_ppm"]["state"]["value"]
    start_map.update({f"{element}_ppm": amount for element, amount in trace_ppm.items()})
    extract_path = tmp_path / LU_EXTRACT.name
    extract_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return _lu_context(extract_path)


def _lu_silica(context: ScoreContext):
    return next(
        item
        for item in context.observations.values()
        if "lu_2024_table1_residue_composition" in item.observation_id
        and item.identity.species is not None
        and item.identity.species.formula == "SiO2"
        and "M01" in (getattr(item.locator, "note", None) or item.observation_id)
    )


def test_lu_trace_ppm_stays_separate_from_the_oxide_charge() -> None:
    context = _lu_context()
    row = _lu_silica(context)
    weights, _locator, _field = _starting_oxide_weights(
        row, context.experiments.get(row.experiment_id)
    )
    assert "Nb" not in weights
    assert "Ta" not in weights
    oxides, omitted = _oxide_charge_omitting_printed_ppm(weights)
    assert oxides["SiO2"] == Decimal("63.26")
    assert omitted == ()
    assert Decimal("84") not in oxides.values()


def test_lu_trace_ppm_keys_are_omitted_from_the_oxide_charge(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "simulator.battery.residue.predict_mass_loss_fraction",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("ppm keys reached the integrator")
        ),
    )
    context = _lu_context_with_trace_ppm_in_start(tmp_path)
    row = _lu_silica(context)
    weights, _locator, _field = _starting_oxide_weights(
        row, context.experiments.get(row.experiment_id)
    )
    assert weights["Nb_ppm"] == Decimal("84")
    assert weights["Ta_ppm"] == Decimal("204")
    oxides, omitted = _oxide_charge_omitting_printed_ppm(weights)
    assert "Nb_ppm" not in oxides and "Ta_ppm" not in oxides
    assert oxides["SiO2"] == Decimal("63.26")
    assert omitted == ("Nb", "Ta")

    narrowed = ScoreContext(
        works=context.works,
        experiments=context.experiments,
        observations={row.observation_id: row},
        root=context.root,
    )
    residuals, _candidates = score_store(
        narrowed, engines=(Engine.OPENIMCC,), rail=None
    )
    scored = [item for item in residuals if item.reference == row.observation_id]
    assert scored
    assert any(
        item.refusal is not None
        and item.refusal.detail["reason"] == "sample_mass_not_stated"
        for item in scored
    )
    assert any(
        notice.reason == "printed_ppm_omitted_from_oxide_charge:Nb,Ta"
        for item in scored
        for notice in item.notices
    )


def test_without_the_ppm_predicate_lu_refuses_the_formula(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "simulator.battery.migrate._is_printed_ppm_amount_key",
        lambda _name: False,
    )
    monkeypatch.setattr(
        "simulator.battery.residue.predict_mass_loss_fraction",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("an unparsed ppm key reached the integrator")
        ),
    )
    context = _lu_context_with_trace_ppm_in_start(tmp_path)
    row = _lu_silica(context)
    narrowed = ScoreContext(
        works=context.works,
        experiments=context.experiments,
        observations={row.observation_id: row},
        root=context.root,
    )
    residuals, _candidates = score_store(
        narrowed, engines=(Engine.OPENIMCC,), rail=None
    )
    scored = [item for item in residuals if item.reference == row.observation_id]
    assert any(
        item.refusal is not None
        and item.refusal.detail["reason"] == "residue_formula_invalid"
        for item in scored
    )
