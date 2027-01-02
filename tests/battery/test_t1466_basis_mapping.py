"""Source-basis pins for VapoRock gas rows and internal formation rows.

The publication has to print the basis. A sample row from each family is
scored as a series cell. Rows whose publication does not print a basis stay
on the missing-input refusal.
"""

from __future__ import annotations

import json
import math
import tomllib
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from openvapour.install.pins import load_engine_lock
from simulator.battery import compilation_tier
from simulator.battery.compilation_tier import (
    _iter_compilation_series_cells,
    predict_thermo_attempt,
)
from simulator.battery.enums import (
    Authority,
    Engine,
    NoticeKind,
    PerBasis,
    Phase,
    Quantity,
    RefusalReason,
    ValueKind,
)
from simulator.battery.identity import (
    atm_to_pa,
    bar_to_pa,
    ideal_gas_entropy_pressure_shift_J_per_mol_K,
    quantity_token,
)
from simulator.physical_constants import GAS_CONSTANT
from simulator.battery.migrate import (
    REPO_ROOT,
    _identity_from_plain,
    _state_from_plain,
    compilation_column_series_from_record,
    compilation_formation_at_temperature,
    compilation_formation_windows,
    make_species,
    migrate,
    to_plain,
)
from simulator.battery.records import State, Value
from simulator.state_types import StateTag
from simulator.yaml_cache import load_cached_safe_yaml

from tests.battery.test_migrate import (
    _copy_compilation_record,
    _migrate_real_extract,
    _write_min_tree,
)

B677 = "pankratz-1984-usbm-b677"
B592 = "kelley-king-1961-usbm-b592"
B689 = "pankratz-1987-usbm-b689"
B696 = "pankratz-1994-usbm-b696"
B2131 = "robie-hemingway-1995-usgs-b2131"

_MISSING_GAS = "vaporock-gas-thermo-requires-mol-species-basis"
_MISSING_PER = "per-basis-unsupported"


def _migrate_record(tmp_path: Path, source_id: str, filename: str):
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, source_id, filename)
    return migrate(root, write=False)


def _observations(result, source_id: str, record_id: str, quantity: Quantity, *, contains: str | None = None):
    prefix = f"{source_id}:{record_id}"
    return [
        obs
        for obs in result.observations.values()
        if obs.observation_id.startswith(prefix)
        and quantity_token(obs.identity) is quantity
        and (contains is None or contains in obs.observation_id)
    ]


def _observation(result, source_id: str, record_id: str, quantity: Quantity, *, contains: str | None = None):
    found = _observations(result, source_id, record_id, quantity, contains=contains)
    assert len(found) == 1, [obs.observation_id for obs in found]
    return found[0]


def _observation_covering(result, source_id: str, record_id: str, quantity: Quantity, temperature: str):
    target = Decimal(temperature)
    found = [
        obs
        for obs in _observations(result, source_id, record_id, quantity)
        if obs.value.series is not None
        and any(point_temperature == target for point_temperature, _amount in obs.value.series)
    ]
    assert len(found) == 1, [obs.observation_id for obs in found]
    return found[0]


def _cell_at(observation, temperature: str):
    target = Decimal(temperature)
    found = [
        cell
        for cell in _iter_compilation_series_cells(observation)
        if isinstance(cell.identity.temperature_K, State)
        and cell.identity.temperature_K.is_value
        and cell.identity.temperature_K.value == target
    ]
    assert found, [
        (
            cell.observation_id,
            getattr(cell.identity.temperature_K, "value", None),
        )
        for cell in _iter_compilation_series_cells(observation)
    ]
    return found[0]


def _per_is_unknown(observation) -> bool:
    per = observation.identity.per
    return per is None or per.is_unknown


def _attempt(engine: Engine, cell):
    return predict_thermo_attempt(engine, cell)


def _record_doc(source_id: str, filename: str) -> dict:
    path = (
        REPO_ROOT
        / "data"
        / "literature"
        / "compilations"
        / source_id
        / "records"
        / filename
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def _printed_b677_token(document: dict, temperature: str, column: int) -> str:
    for row in document["source_table_rows_raw"]:
        if isinstance(row, list) and row and str(row[0]) == temperature:
            return str(row[column])
    raise AssertionError(temperature)


def _assert_cell_matches_reader(
    observation,
    document: dict,
    quantity: Quantity,
    temperature: str,
    *,
    printed_token: str,
    column: int,
) -> None:
    """Stored magnitude is the reader's lift of the printed cell, not a recomputed factor."""

    assert _printed_b677_token(document, temperature, column) == printed_token
    series = next(
        item
        for item in compilation_column_series_from_record(document)
        if item.quantity is quantity
    )
    assert series.value.series is not None
    magnitude = next(
        value
        for point_temperature, value in series.value.series
        if point_temperature == Decimal(temperature)
    )
    assert _cell_at(observation, temperature).value.point == magnitude


def test_janaf_intervals_belong_to_the_locked_vaporock(monkeypatch) -> None:
    table = json.loads(compilation_tier._JANAF_INTERVALS.read_text(encoding="utf-8"))
    vaporock = load_engine_lock().engines["vaporock"]
    assert (table["pin"], table["patches"]) == (vaporock.pin, list(vaporock.patches))
    assert len(bytes.fromhex(table["sha256"])) == 32

    load = compilation_tier._janaf_vapor_rows.__wrapped__
    assert load() == table["intervals"]
    for other in ({"pin": "0" * 40}, {"patches": []}):
        source = {"pin": vaporock.pin, "patches": list(vaporock.patches), **other}
        monkeypatch.setattr(compilation_tier, "_janaf_source", lambda: source)
        with pytest.raises(RuntimeError, match="another VapoRock"):
            load()


def test_janaf_intervals_ship_with_the_package() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]
    assert compilation_tier._JANAF_INTERVALS.name in data["simulator.battery"]


def test_janaf_intervals_match_registered_vaporock() -> None:
    if compilation_tier._installed_janaf_vapor_csv() is None:
        pytest.skip("No registered private VapoRock for the current pin")
    table = json.loads(compilation_tier._JANAF_INTERVALS.read_text(encoding="utf-8"))
    assert table == compilation_tier._registered_janaf_intervals()


@pytest.mark.parametrize(
    ("source", "records"),
    [
        (B677, ("table-0096", "table-0008")),
        (B592, ("table-006-0018", "table-006-0003")),
    ],
)
def test_gas_basis_matches_stored_rows_without_engine(
    tmp_path: Path, monkeypatch, source: str, records: tuple[str, ...]
) -> None:
    monkeypatch.setattr(compilation_tier, "_registered_vaporock", lambda: None)
    root = _write_min_tree(tmp_path)
    for record in records:
        _copy_compilation_record(root, source, f"{record}.json")
    result = migrate(root, write=False)
    path = REPO_ROOT / "data/literature/observations-v2" / f"compilations-{source}.yaml"
    stored = load_cached_safe_yaml(path.read_bytes())["observations"]

    prefixes = tuple(f"{source}:{r}:" for r in records)

    def bases(rows):
        return {
            row["observation_id"]: {
                field: row["identity"].get(field)
                for field in ("per", "standard_pressure_Pa", "subtype")
            }
            for row in rows
            if row["observation_id"].startswith(prefixes)
        }

    expected = bases(stored)
    assert all(any(key.startswith(prefix) for key in expected) for prefix in prefixes)
    assert bases(to_plain(obs) for obs in result.observations.values()) == expected


def test_b677_potassium_gas_uses_printed_ideal_gas_basis(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path / "ideal-gas-reference", B677, "table-0096.json")
    heat_capacity = _observation(result, B677, "table-0096", Quantity.CP)
    entropy = _observation(result, B677, "table-0096", Quantity.S)
    enthalpy = _observation(result, B677, "table-0096", Quantity.H_MINUS_H298)
    gibbs = _observation(result, B677, "table-0096", Quantity.DELTA_FG)
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert "pankratz-1984-usbm-b677-p001-p040.md:677" in heat_capacity.identity.per.reason
    assert "101325" in heat_capacity.identity.per.reason
    assert heat_capacity.identity.subtype.is_not_applicable
    assert entropy.identity.per.value is PerBasis.MOL_SPECIES
    assert entropy.identity.subtype.is_not_applicable
    assert entropy.identity.standard_pressure_Pa is not None
    assert entropy.identity.standard_pressure_Pa.is_value
    assert entropy.identity.standard_pressure_Pa.value == atm_to_pa(1)
    assert entropy.identity.standard_pressure_Pa.reason is not None
    assert "pankratz-1984-usbm-b677-p001-p040.md:677" in (
        entropy.identity.standard_pressure_Pa.reason
    )
    assert enthalpy.identity.subtype.value == "H(T)-H(298.15 K)"
    assert ":149" in enthalpy.identity.subtype.reason
    assert gibbs.identity.per is not None
    assert gibbs.identity.per.is_value
    assert gibbs.identity.per.value is PerBasis.MOL_SPECIES
    assert ":175-179" in gibbs.identity.per.reason
    # One series id. Crystal, liquid, and gas references are on the cells.
    assert gibbs.identity.reaction.is_unknown
    reactant_phases = set()
    for cell in _iter_compilation_series_cells(gibbs):
        reaction = cell.identity.reaction
        if reaction is None or not reaction.is_value or reaction.value is None:
            continue
        for term in reaction.value.terms:
            if term.species.formula == "K" and term.coefficient < 0:
                assert term.species.phase.is_value
                reactant_phases.add(term.species.phase.value)
    assert reactant_phases == {Phase.CR, Phase.L, Phase.G}
    document = _record_doc(B677, "table-0096.json")
    _assert_cell_matches_reader(
        heat_capacity, document, Quantity.CP, "1600", printed_token="4.975", column=1
    )
    _assert_cell_matches_reader(
        enthalpy, document, Quantity.H_MINUS_H298, "1600", printed_token="6.469", column=3
    )
    admitted_enthalpy = _attempt(Engine.VAPOROCK, _cell_at(enthalpy, "1600"))
    assert admitted_enthalpy.refusal_reason is None
    assert admitted_enthalpy.value is not None

    condensed_reference = _migrate_record(
        tmp_path / "condensed-reference", B677, "table-0095.json"
    )
    mismatched_enthalpy = _observation(
        condensed_reference, B677, "table-0095", Quantity.H_MINUS_H298
    )
    refused_enthalpy = _attempt(
        Engine.VAPOROCK, _cell_at(mismatched_enthalpy, "1600")
    )
    assert refused_enthalpy.value is None
    phase = mismatched_enthalpy.identity.species.phase
    assert phase.is_unknown
    # The record flags its "(c,1,g)" heading as OCR-suspect; the extract
    # prints K(c,l,g). Keep the mixed phase unknown (records/table-0095.json:6-27;
    # source/mineru/pankratz-1984-usbm-b677-p041-p080.md:863-876).
    # The new VapoRock phase default now lets this cell reach the H298 basis
    # gate. It must still refuse: the table-0095 source identity is mixed
    # phase, with its 298 K zero on condensed K; JANAF K-005 is the K(g)
    # ideal-gas reference. Those source-table and engine-table identities
    # differ, so K-005's H(T)-H(298) is not a valid value for this observation.
    assert refused_enthalpy.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert refused_enthalpy.refusal_detail["reason"] == "tabulated_table_basis_mismatch"
    assert mismatched_enthalpy.locator is not None
    assert mismatched_enthalpy.locator.source_path is not None
    assert mismatched_enthalpy.locator.source_path.endswith("/table-0095.json")
    assert refused_enthalpy.refusal_detail["observation_phase"] is None
    assert refused_enthalpy.refusal_detail["gas_table"] == "K-005"
    assert refused_enthalpy.refusal_detail["gas_phase"] == Phase.G.value

    restored = _identity_from_plain(to_plain(heat_capacity.identity))
    assert restored.per.reason == heat_capacity.identity.per.reason
    assert restored.standard_pressure_Pa.value == atm_to_pa(1)
    admitted = _attempt(Engine.VAPOROCK, _cell_at(heat_capacity, "1600"))
    assert admitted.refusal_reason is None
    assert admitted.value is not None
    outside = _attempt(Engine.VAPOROCK, _cell_at(heat_capacity, "298"))
    from simulator.battery.generators.janaf import janaf_tabulated_gas_thermo

    printed_cp = janaf_tabulated_gas_thermo("K", Decimal("298.15")).heat_capacity
    assert outside.refusal_reason is None
    assert outside.value == printed_cp
    assert outside.authority is Authority.BRIDGE
    assert len(outside.notices) == 1
    notice = outside.notices[0]
    assert notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
    assert notice.affected_quantities == (Quantity.CP,)
    assert notice.authority is Authority.BRIDGE
    assert "branch=table" in outside.call_evidence
    assert "coefficient_interval=outside" in outside.call_evidence
    assert "janaf_table_id=K-005" in outside.call_evidence
    assert _cell_at(heat_capacity, "298").identity.per.value is PerBasis.MOL_SPECIES


def test_b677_mgo_formation_uses_the_printed_magnesium_table(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B677, "table-1203.json")
    gibbs = _observation(result, B677, "table-1203", Quantity.DELTA_FG)
    heat_capacity = _observation(result, B677, "table-1203", Quantity.CP)
    assert gibbs.observation_id == f"{B677}:table-1203:delta_fG"
    assert gibbs.identity.per.value is PerBasis.MOL_SPECIES
    assert "pankratz-1984-usbm-b677-p001-p040.md:175" in gibbs.identity.per.reason
    assert "0.5" in gibbs.identity.per.reason
    assert gibbs.identity.standard_pressure_Pa.value == atm_to_pa(1)
    # The printed series crosses Mg(cr), Mg(l), and Mg(g). The id stays one
    # series; each cell carries the reference at its temperature.
    assert gibbs.identity.reaction.is_unknown
    liquid = _cell_at(gibbs, "1200")
    crystal = _cell_at(gibbs, "298")
    gas = _cell_at(gibbs, "1400")
    assert liquid.identity.reaction.is_value
    magnesium = {
        term.species.phase.value: term
        for term in liquid.identity.reaction.value.terms
        if term.species.formula == "Mg"
    }
    assert set(magnesium) == {Phase.L}
    crystal_magnesium = next(
        term.species.phase.value
        for term in crystal.identity.reaction.value.terms
        if term.species.formula == "Mg"
    )
    assert crystal_magnesium is Phase.CR
    gas_magnesium = next(
        term.species.phase.value
        for term in gas.identity.reaction.value.terms
        if term.species.formula == "Mg"
    )
    assert gas_magnesium is Phase.G
    assert heat_capacity.identity.per is not None
    assert heat_capacity.identity.per.is_value
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert heat_capacity.identity.per.reason is None
    document = _record_doc(B677, "table-1203.json")
    _assert_cell_matches_reader(
        gibbs,
        document,
        Quantity.DELTA_FG,
        "1200",
        printed_token="-112.322",
        column=5,
    )
    inside = _attempt(Engine.INTERNAL_ANALYTICAL, liquid)
    assert inside.refusal_reason is None
    # Independent of the engine. The 1100–1300 K Ellingham segment is
    # 2 Mg(l) + O2 -> 2 MgO(s), dH = -1216.985333 kJ/mol O2,
    # dS = -0.231080 kJ/mol/K/mol O2. Per mole of MgO that is half.
    # The reaction at 1200 K is Mg(l) + 1/2 O2(g) = MgO, so Δν_g = -1/2.
    # The fit is at 1 bar. The cell is at 1 atm:
    # ΔfG(1 atm) = ΔfG(1 bar) + Δν_g R T ln(101325/100000) / 1000.
    # About -469.910 kJ/mol.
    from simulator.physical_constants import GAS_CONSTANT_DECIMAL

    temperature = Decimal(1200)
    per_mole_oxide = (
        Decimal("-1216.985333") - temperature * Decimal("-0.231080")
    ) / 2
    ln_ratio = Decimal(str(math.log(float(Decimal(101325) / Decimal(100000)))))
    shift = (
        Decimal("-0.5") * GAS_CONSTANT_DECIMAL * temperature * ln_ratio / Decimal(1000)
    )
    assert inside.value == per_mole_oxide + shift
    below = _attempt(Engine.INTERNAL_ANALYTICAL, crystal)
    assert below.value is None
    assert below.refusal_detail["reason"] == "ellingham-formation-outside-segment"


def _magnesium_reactant_phase(cell):
    reactants = [
        term
        for term in cell.identity.reaction.value.terms
        if term.species.formula == "Mg" and term.coefficient < 0
    ]
    assert len(reactants) == 1
    return reactants[0].species.phase.value


def test_b677_mg_gas_cells_find_their_own_decision_band_keys(tmp_path: Path) -> None:
    """B677 Mg(g) changes reactant with T. Each cell's band key uses that reaction."""

    from simulator.battery.score import (
        DERIVED_BAND_INSUFFICIENT_SOURCES,
        ScoreContext,
        _group_token,
        _source_alignment_group_key,
        _source_band_catalog,
    )

    result = _migrate_record(tmp_path, B677, "table-0107.json")
    gibbs = _observation(result, B677, "table-0107", Quantity.DELTA_FG)
    cold = _cell_at(gibbs, "600")
    hot = _cell_at(gibbs, "1000")
    assert _magnesium_reactant_phase(cold) is Phase.CR
    assert _magnesium_reactant_phase(hot) is Phase.L
    cold_key = _source_alignment_group_key(cold, tier="compilation")
    hot_key = _source_alignment_group_key(hot, tier="compilation")
    assert cold_key is not None and hot_key is not None
    assert cold_key["axes"]["reaction"] != hot_key["axes"]["reaction"]
    context = ScoreContext(
        works={},
        experiments={},
        observations={gibbs.observation_id: gibbs},
        origins={},
        root=tmp_path,
        hostname="pin",
    )
    bands, _records, reasons = _source_band_catalog(context, {})
    cold_token = _group_token(cold_key)
    hot_token = _group_token(hot_key)
    assert reasons[cold_token] == DERIVED_BAND_INSUFFICIENT_SOURCES
    assert reasons[hot_token] == DERIVED_BAND_INSUFFICIENT_SOURCES
    assert cold_token not in bands
    assert hot_token not in bands
    stamped = dict(cold_key)
    stamped_axes = dict(cold_key["axes"])
    stamped_axes["temperature_K"] = hot_key["axes"]["temperature_K"]
    stamped["axes"] = stamped_axes
    stamped["aligned_T_K"] = hot_key["aligned_T_K"]
    stamped_token = _group_token(stamped)
    assert stamped_token != hot_token
    assert stamped_token not in reasons
    assert stamped_token not in bands


def _b592_printed_raw(document: dict, column: str) -> str:
    return str(document["rows"][0]["cells"][column]["raw"])


def _reader_magnitude(document: dict, quantity: Quantity, temperature: str, *, key: str | None = None):
    matched = [
        series
        for series in compilation_column_series_from_record(document)
        if series.quantity is quantity and (key is None or key in series.series_key)
    ]
    assert len(matched) == 1
    series = matched[0]
    target = Decimal(temperature)
    if series.value.kind is ValueKind.SERIES:
        assert series.value.series is not None
        return next(value for point_temperature, value in series.value.series if point_temperature == target)
    assert series.temperature_K.value == target
    return series.value.point


def test_b592_alo_uses_printed_table6_basis(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B592, "table-006-0018.json")
    heat_capacity = _observation(result, B592, "table-006-0018", Quantity.CP)
    entropy = _observation(
        result, B592, "table-006-0018", Quantity.S, contains="entropy_recommended"
    )
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert "kelley-king-1961-usbm-b592-p101-p120.md:263" in heat_capacity.identity.per.reason
    assert "Heat capacities" in heat_capacity.identity.per.reason
    # :793 states 1 atm for selected entropies only. Cp stays unmapped on pressure.
    assert "p001-p040.md:793" not in heat_capacity.identity.per.reason
    assert heat_capacity.identity.standard_pressure_Pa.is_unknown
    assert "kelley-king-1961-usbm-b592-p001-p040.md:793" in entropy.identity.per.reason
    assert "1 atm" in entropy.identity.per.reason
    assert "kelley-king-1961-usbm-b592-p101-p120.md:263" in entropy.identity.per.reason
    assert entropy.identity.standard_pressure_Pa.value == atm_to_pa(1)
    document = _record_doc(B592, "table-006-0018.json")
    assert _b592_printed_raw(document, "cp_298_15_k") == "7.37"
    assert _b592_printed_raw(document, "entropy_recommended") == "52.16±0.10"
    assert _cell_at(heat_capacity, "298.15").value.point == _reader_magnitude(
        document, Quantity.CP, "298.15"
    )
    assert entropy.value.point == _reader_magnitude(
        document, Quantity.S, "298.15", key="entropy_recommended"
    )
    admitted = _attempt(Engine.VAPOROCK, _cell_at(heat_capacity, "298.15"))
    assert admitted.refusal_reason is None
    assert admitted.value is not None


def _b2131_printed_raw(document: dict, temperature: str, column: str) -> str:
    for row in document["rows"]:
        cells = row.get("cells")
        if not isinstance(cells, dict):
            continue
        if str(cells.get("temperature", {}).get("raw")) == temperature:
            return str(cells[column]["raw"])
    raise AssertionError(temperature)


def test_b2131_cao_logkf_maps_mol_species_at_one_bar(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B2131, "high-temperature-p182.json")
    log_kf = _observation(result, B2131, "high-temperature-p182", Quantity.LOG10_KF)
    assert log_kf.observation_id == f"{B2131}:high-temperature-p182:log10_Kf"
    assert log_kf.identity.per.value is PerBasis.MOL_SPECIES
    assert "pdftotext-layout.txt:167-169" in log_kf.identity.per.reason
    assert ":170-171" in log_kf.identity.per.reason
    assert ":187-188" in log_kf.identity.per.reason
    assert ":313-315" in log_kf.identity.per.reason
    assert "pdftotext-layout.txt:340-341" in log_kf.identity.per.reason
    assert "101325" in log_kf.identity.per.reason
    assert "1 bar" in log_kf.identity.per.reason
    assert log_kf.identity.standard_pressure_Pa.value == bar_to_pa(1)
    # Ca(alpha), Ca(beta), Ca(l), and Ca(g) share this printed series.
    assert log_kf.identity.reaction.is_unknown
    assert "element reference reaction changes inside this series" in (
        log_kf.identity.reaction.reason or ""
    )
    assert _cell_at(log_kf, "298.15").identity.reaction.is_value
    document = _record_doc(B2131, "high-temperature-p182.json")
    assert _b2131_printed_raw(document, "298.15", "log_kf") == "105.66"
    assert _cell_at(log_kf, "298.15").value.point == _reader_magnitude(
        document, Quantity.LOG10_KF, "298.15"
    )
    gibbs = _observation_covering(
        result, B2131, "high-temperature-p182", Quantity.DELTA_FG, "298.15"
    )
    assert gibbs.identity.per.value is PerBasis.MOL_SPECIES
    assert ":313-315" in gibbs.identity.per.reason
    assert gibbs.identity.standard_pressure_Pa.value == bar_to_pa(1)
    heat = _observation(result, B2131, "high-temperature-p182", Quantity.CP)
    assert heat.identity.per.value is PerBasis.MOL_SPECIES
    assert heat.identity.per.reason is None
    assert heat.identity.standard_pressure_Pa.is_unknown
    # Cubic crystals are one window, so the cell is generic-solid CaO.
    # 298.15 K is below the Ca(s) segment, so the fit refuses the clamp.
    attempt = _attempt(Engine.INTERNAL_ANALYTICAL, _cell_at(log_kf, "298.15"))
    assert log_kf.identity.species.phase.value is Phase.CR
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "ellingham-formation-outside-segment"
    assert "generic-solid" in (attempt.call_evidence or "")
    assert "outside-segment" in (attempt.call_evidence or "")


def test_b689_ags_cp_converter_basis_is_independent_of_enthalpy(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B689, "page-0003.json")
    enthalpy = _observation(result, B689, "page-0003", Quantity.H_MINUS_H298)
    # Green declares the 298.15 K, mol-species basis for B689 H(T)-H(298.15 K).
    assert enthalpy.identity.per.value is PerBasis.MOL_SPECIES
    assert enthalpy.identity.subtype.value == "H(T)-H(298.15 K)"
    cell = _cell_at(enthalpy, "298.15")
    attempt = _attempt(Engine.VAPOROCK, cell)
    # With the declared basis, VapoRock reaches its AgS(g) lookup and refuses
    # the absent species as OUTSIDE_SUPPORTED_SPECIES
    # (compilation_tier.py:2467-2476).
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert attempt.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"

    # Cp gets its molar basis from its own converter trail, not the H298 row.
    heat_capacity = _observation(result, B689, "page-0003", Quantity.CP)
    assert heat_capacity.identity.per is not None
    assert heat_capacity.identity.per.is_value
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert heat_capacity.identity.per.reason is None
    assert heat_capacity.identity.subtype.is_not_applicable
    cp_attempt = _attempt(Engine.VAPOROCK, _cell_at(heat_capacity, "298.15"))
    assert cp_attempt.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert cp_attempt.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"


def test_b696_ago_gas_converter_basis_reaches_unsupported_species(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B696, "page-0006.json")
    heat_capacity = _observation(result, B696, "page-0006", Quantity.CP)
    assert heat_capacity.identity.per is not None
    assert heat_capacity.identity.per.is_value
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert heat_capacity.identity.per.reason is None
    cell = _cell_at(heat_capacity, "1000")
    attempt = _attempt(Engine.VAPOROCK, cell)
    assert attempt.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert attempt.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"


def test_b677_silver_converter_basis_reaches_model_refusals(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B677, "table-0008.json")
    heat_capacity = _observation(result, B677, "table-0008", Quantity.CP)
    gibbs = _observation(result, B677, "table-0008", Quantity.DELTA_FG)
    assert heat_capacity.identity.per is not None
    assert heat_capacity.identity.per.is_value
    assert heat_capacity.identity.per.value is PerBasis.MOL_SPECIES
    assert heat_capacity.identity.per.reason is None
    assert gibbs.observation_id == f"{B677}:table-0008:delta_fG"
    assert gibbs.identity.per.value is PerBasis.MOL_SPECIES
    assert ":175-179" in gibbs.identity.per.reason
    # Ag(cr) and Ag(l) are different references. The 1000 K cell is liquid.
    formation_cell = _cell_at(gibbs, "1000")
    assert formation_cell.identity.reaction.is_value
    gas = _attempt(Engine.VAPOROCK, _cell_at(heat_capacity, "1000"))
    formation = _attempt(Engine.INTERNAL_ANALYTICAL, formation_cell)
    assert gas.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert gas.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"
    assert formation.refusal_reason is RefusalReason.UNSUPPORTED
    assert formation.refusal_detail["reason"] == "engine-thermo-does-not-emit"


def test_b592_aluminum_gas_outside_interval_uses_converter_basis(tmp_path: Path) -> None:
    result = _migrate_record(tmp_path, B592, "table-006-0003.json")
    entropy = _observation(
        result,
        B592,
        "table-006-0003",
        Quantity.S,
        contains="entropy_recommended",
    )
    assert entropy.identity.per is not None
    assert entropy.identity.per.is_value
    assert entropy.identity.per.value is PerBasis.MOL_SPECIES
    assert (
        entropy.identity.per.reason is not None
        and "kelley-king-1961-usbm-b592-p001-p040.md:793"
        in entropy.identity.per.reason
    )
    assert entropy.identity.standard_pressure_Pa is not None
    assert entropy.identity.standard_pressure_Pa.is_value
    assert entropy.identity.standard_pressure_Pa.value == Decimal("101325")
    attempt = _attempt(Engine.VAPOROCK, _cell_at(entropy, "298.15"))
    expected = Decimal("164.553") + ideal_gas_entropy_pressure_shift_J_per_mol_K(
        Decimal("100000"), Decimal("101325")
    )
    assert expected == Decimal("164.4435568405839830022768960")
    assert attempt.value == expected
    assert attempt.refusal_reason is None
    assert attempt.call_evidence is not None
    assert "branch=table" in attempt.call_evidence
    assert "coefficient_interval=outside" in attempt.call_evidence
    assert "janaf_table_id=Al-005" in attempt.call_evidence


def test_b2131_silver_formation_cites_one_bar_and_the_reaction_stays_unknown(
    tmp_path: Path,
) -> None:
    result = _migrate_record(tmp_path, B2131, "high-temperature-p067.json")
    liquid = _observation(
        result,
        B2131,
        "high-temperature-p067",
        Quantity.LOG10_KF,
        contains="log10_Kf:w1",
    )
    crystal = _observation(
        result,
        B2131,
        "high-temperature-p067",
        Quantity.LOG10_KF,
        contains="log10_Kf:w0",
    )
    for observation in (liquid, crystal):
        assert observation.identity.per.value is PerBasis.MOL_SPECIES
        assert ":313-315" in observation.identity.per.reason
        assert observation.identity.standard_pressure_Pa.value == bar_to_pa(1)
        # Ag has no unique JANAF (ref) table, so the stated default names no phase.
        assert observation.identity.reaction.is_unknown
    assert liquid.identity.species.phase.value is Phase.L
    assert Decimal("1600") in {point[0] for point in liquid.value.series}
    assert Decimal("1600") not in {point[0] for point in crystal.value.series}
    attempt = _attempt(Engine.INTERNAL_ANALYTICAL, _cell_at(liquid, "1600"))
    assert attempt.refusal_detail["reason"] == "engine-thermo-does-not-emit"


def _point_windows(source_id: str, formula: str, phase: Phase, temperature: str):
    product = make_species(formula, State.of(phase))
    return compilation_formation_windows(
        source_id=source_id,
        formula=formula,
        product=product,
        quantity=Quantity.DELTA_FG,
        value=Value(kind=ValueKind.POINT, point=Decimal("1")),
        temperature_K=Decimal(temperature),
        origin=f"{source_id}:{formula}",
    )


def test_b677_sodium_formation_uses_the_printed_element_table() -> None:
    """Na2O at 1173 K is liquid sodium on the B677 table, not the shifted JANAF gas."""

    from simulator.battery.generators.janaf import _element_reference_state

    formed = compilation_formation_at_temperature(
        B677,
        "Na2O",
        make_species("Na2O", State.of(Phase.CR)),
        Decimal("1173"),
    )
    assert formed is not None
    assert formed.stated_default is False
    assert "table-0115" in formed.note
    assert "table-0127" in formed.note
    assert formed.reaction.is_value
    terms = {
        (term.species.formula, term.species.phase.value, term.coefficient)
        for term in formed.reaction.value.terms
    }
    assert ("Na2O", Phase.CR, Fraction(1)) in terms
    assert ("Na", Phase.L, Fraction(-2)) in terms
    assert ("O2", Phase.G, Fraction(-1, 2)) in terms
    # JANAF at this bulletin's 1 atm has already boiled sodium (about 1172.07 K).
    janaf = _element_reference_state("Na", Decimal("1173"), atm_to_pa(1))
    assert janaf.species.value.phase.value is Phase.G


def test_b677_reactant_resolver_mutation_breaks_the_source_basis_pin(
    monkeypatch,
) -> None:
    from simulator.battery import migrate as migrate_module

    def assert_printed_b677_basis(formed) -> None:
        assert formed is not None
        assert formed.stated_default is False
        terms = {
            (term.species.formula, term.species.phase.value, term.coefficient)
            for term in formed.reaction.value.terms
        }
        assert ("Na", Phase.L, Fraction(-2)) in terms

    expected = compilation_formation_at_temperature(
        B677,
        "Na2O",
        make_species("Na2O", State.of(Phase.CR)),
        Decimal("1173"),
    )
    assert_printed_b677_basis(expected)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            migrate_module,
            "_b677_formation_reactant",
            lambda *_args, **_kwargs: None,
        )
        mutated = compilation_formation_at_temperature(
            B677,
            "Na2O",
            make_species("Na2O", State.of(Phase.CR)),
            Decimal("1173"),
        )
    with pytest.raises(AssertionError):
        assert_printed_b677_basis(mutated)


def test_defaulted_b689_row_flags_the_stated_janaf_schedule() -> None:
    """AlS(g) has no B689 element table. The row uses JANAF at 1 atm and says so."""

    windows = _point_windows(B689, "AlS", Phase.G, "298.15")
    assert windows is not None and len(windows) == 1
    window = windows[0]
    assert window.reaction.is_value
    flags = [
        notice.reason
        for notice in window.notices
        if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    ]
    assert flags == [
        "element_reference_schedule=stated_default_janaf; pressure_basis=1 atm = 101325 Pa"
    ]
    assert "stated_default_janaf" in window.relation_note


def test_near_reference_transition_flag_within_25_K() -> None:
    """1160 K is 10.525 K under the 1 bar sodium boil. 1000 K is not."""

    near = _point_windows(B2131, "Na2O", Phase.CR, "1160")
    assert near is not None and len(near) == 1
    reasons = [notice.reason for notice in near[0].notices]
    assert any(
        reason.startswith("element_reference_schedule=stated_default_janaf")
        and "pressure_basis=1 bar = 100000 Pa" in reason
        for reason in reasons
    )
    assert any(
        reason.startswith("near_reference_transition")
        and "element=Na" in reason
        and "transition_K=1170.525" in reason
        and "|T-Ttrans|=10.525 K" in reason
        for reason in reasons
    )
    far = _point_windows(B2131, "Na2O", Phase.CR, "1000")
    assert far is not None and len(far) == 1
    assert not any(
        notice.reason.startswith("near_reference_transition") for notice in far[0].notices
    )
    assert any(
        notice.reason.startswith("element_reference_schedule=stated_default_janaf")
        for notice in far[0].notices
    )


def test_b677_chalcogen_compounds_form_from_the_diatomic_gas() -> None:
    """Cu2S, Cu2Se, and Cu2Te use S2/Se2/Te2 at every T, including 298.15 K.

    The diatomic element's own table (S2) keeps the condensed element.
    """

    def coefficients(formula: str, phase: Phase) -> set[tuple[str, Phase, Fraction]]:
        formed = compilation_formation_at_temperature(
            B677,
            formula,
            make_species(formula, State.of(phase)),
            Decimal("298.15"),
        )
        assert formed is not None
        assert formed.stated_default is False
        assert formed.reaction.is_value
        return {
            (term.species.formula, term.species.phase.value, term.coefficient)
            for term in formed.reaction.value.terms
        }

    cu2s = coefficients("Cu2S", Phase.CR)
    assert ("Cu2S", Phase.CR, Fraction(1)) in cu2s
    assert ("Cu", Phase.CR, Fraction(-2)) in cu2s
    assert ("S2", Phase.G, Fraction(-1, 2)) in cu2s
    assert ("S", Phase.CR, Fraction(-1)) not in cu2s
    cu2se = coefficients("Cu2Se", Phase.CR)
    assert ("Se2", Phase.G, Fraction(-1, 2)) in cu2se
    assert ("Cu", Phase.CR, Fraction(-2)) in cu2se
    cu2te = coefficients("Cu2Te", Phase.CR)
    assert ("Te2", Phase.G, Fraction(-1, 2)) in cu2te
    assert ("Cu", Phase.CR, Fraction(-2)) in cu2te
    sulfur_gas = coefficients("S2", Phase.G)
    assert ("S2", Phase.G, Fraction(1)) in sulfur_gas
    assert ("S", Phase.CR, Fraction(-2)) in sulfur_gas
    assert ("S2", Phase.G, Fraction(-1)) not in sulfur_gas
    # The same page: ΔHf of S(c) is S(c) = 0.5 S2(g), not S(c) = S(c).
    sulfur = coefficients("S", Phase.CR)
    assert ("S", Phase.CR, Fraction(1)) in sulfur
    assert ("S2", Phase.G, Fraction(-1, 2)) in sulfur


def test_stated_default_and_near_transition_are_flagged_strata() -> None:
    """Either fact leaving the stratum set puts the row back in the clean tier."""

    from simulator.battery.records import Notice
    from simulator.battery.score import (
        FLAGGED_STRATUM_NEAR_REFERENCE_TRANSITION,
        FLAGGED_STRATUM_STATED_DEFAULT_JANAF,
        flagged_strata,
    )

    defaulted = _point_windows(B689, "AlS", Phase.G, "298.15")
    assert defaulted is not None
    default_strata = flagged_strata(defaulted[0].notices)
    assert FLAGGED_STRATUM_STATED_DEFAULT_JANAF in default_strata
    assert FLAGGED_STRATUM_NEAR_REFERENCE_TRANSITION not in default_strata
    near = _point_windows(B2131, "Na2O", Phase.CR, "1160")
    assert near is not None
    near_strata = flagged_strata(near[0].notices)
    assert FLAGGED_STRATUM_STATED_DEFAULT_JANAF in near_strata
    assert FLAGGED_STRATUM_NEAR_REFERENCE_TRANSITION in near_strata
    other = Notice(
        kind=NoticeKind.ENGINE_MODEL_CAVEAT,
        affected_quantities=(Quantity.DELTA_FG,),
        reason="engine applies a documented limit that is not an element-reference default",
        origin="test",
    )
    assert flagged_strata((other,)) == ()


def test_cited_value_reason_survives_plain_reload() -> None:
    cited = State(StateTag.VALUE, value=PerBasis.MOL_SPECIES, reason="quoted basis")
    restored = _state_from_plain(to_plain(cited), lambda value: PerBasis(str(value)))
    assert restored.value is PerBasis.MOL_SPECIES
    assert restored.reason == "quoted basis"
    bare = _state_from_plain(
        to_plain(State.of(PerBasis.MOL_SPECIES)),
        lambda value: PerBasis(str(value)),
    )
    assert bare.reason is None


def test_shornikov_solid_k2o_stays_missing_per_basis(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "shornikov-2013-potassium-silicate-thermodynamics.yaml",
    )
    found = [
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith("shornikov_2013_t3_solid_k2o")
        and quantity_token(obs.identity) is Quantity.DELTA_FG
    ]
    assert len(found) == 1
    oxide = found[0]
    assert _per_is_unknown(oxide)
    assert oxide.value.point == Decimal("-161.387")
    attempt = _attempt(Engine.INTERNAL_ANALYTICAL, oxide)
    assert attempt.refusal_detail["reason"] == _MISSING_PER


def _at_pressure(cell, pressure_Pa: Decimal):
    return replace(
        cell,
        identity=replace(cell.identity, standard_pressure_Pa=State.of(pressure_Pa)),
    )


def test_catalog_entropy_shifts_between_one_atm_and_one_bar(tmp_path: Path) -> None:
    """S°(1 atm) − S°(1 bar) = −R ln(1.01325). Cp and H−H298 do not move.

    R is the project constant. The expected difference is not taken from
    the shift helper under test.
    """

    result = _migrate_record(tmp_path, B677, "table-0096.json")
    entropy = _cell_at(_observation(result, B677, "table-0096", Quantity.S), "1600")
    heat = _cell_at(_observation(result, B677, "table-0096", Quantity.CP), "1600")
    enthalpy = _cell_at(
        _observation(result, B677, "table-0096", Quantity.H_MINUS_H298), "1600"
    )
    assert entropy.identity.standard_pressure_Pa.value == atm_to_pa(1)
    one_bar = bar_to_pa(1)
    entropy_atm = _attempt(Engine.VAPOROCK, entropy)
    entropy_bar = _attempt(Engine.VAPOROCK, _at_pressure(entropy, one_bar))
    assert entropy_atm.refusal_reason is None
    assert entropy_bar.refusal_reason is None
    expected = -Decimal(str(GAS_CONSTANT)) * Decimal(str(math.log(1.01325)))
    # The shift is added to an entropy of about 195 J/mol/K under the default
    # 28-digit Decimal context, so (raw + shift) - raw drops digits past ~1e-25.
    # 1e-12 J/mol/K still rejects a missing 0.109 J/mol/K correction.
    assert abs(entropy_atm.value - entropy_bar.value - expected) < Decimal("1e-12")
    for cell in (heat, enthalpy):
        at_atm = _attempt(Engine.VAPOROCK, cell)
        at_bar = _attempt(Engine.VAPOROCK, _at_pressure(cell, one_bar))
        assert at_atm.refusal_reason is None
        assert at_bar.refusal_reason is None
        assert at_atm.value == at_bar.value
