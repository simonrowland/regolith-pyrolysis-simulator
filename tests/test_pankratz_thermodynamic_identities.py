"""Cross-check printed thermodynamic columns in Pankratz/Kelley records."""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path

from simulator.physical_constants import GAS_CONSTANT_10SIG

ROOT = Path(__file__).resolve().parents[1]
COMPILATIONS = ROOT / "data/literature/compilations"


def _last_digit(token: str) -> float:
    """Return the unit in the final printed place, including exponent notation."""
    text = str(token).strip().replace("*", "")
    match = re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE]([+-]?\d+))?", text)
    if not match:
        return 0.0
    exponent = int(match.group(1) or 0)
    mantissa = text.lower().split("e", 1)[0]
    decimals = len(mantissa.partition(".")[2])
    return 10.0 ** (exponent - decimals)


def _numeric(cell: object) -> tuple[float, str] | None:
    if not isinstance(cell, dict) or not isinstance(cell.get("value"), (int, float)):
        return None
    return float(cell["value"]), str(cell.get("raw", ""))


def _energy_to_joules(unit: str) -> float:
    normalized = unit.lower().replace(" ", "")
    if normalized.startswith("kj/"):
        return 1000.0
    if normalized.startswith("kcal/"):
        return 4184.0
    if normalized.startswith("cal/"):
        return 4.184
    if normalized.startswith("j/"):
        return 1.0
    raise AssertionError(f"unsupported printed energy unit: {unit}")


def _rows_with_named_cells(record: dict) -> list[dict]:
    columns = record.get("columns", [])
    if columns and isinstance(columns[0], str):
        return [row["cells"] for row in record.get("rows", [])]
    return []


def identity_violations(compilation_root: Path = COMPILATIONS, records=None) -> list[dict]:
    """Find per-cell logK/Gibbs-function contradictions, with printed-place bounds.

    log10(K) = -ΔG/(R T ln 10). R is J/(mol K), T is K, and ΔG is
    converted to J/mol (for example, kJ/mol × 1000 or kcal/mol × 4184),
    so the quotient is dimensionless. ΔG=0 gives logK=0; ΔG=-19.145
    kJ/mol at 1000 K gives logK≈1.000.

    The uncertainty bound sums half of each final printed-place unit for the
    displayed operand and result, propagated through the identity.
    Pankratz's header defines the Gibbs function as “−(G°−H°₂₉₈)/T”; using
    G°=H°−TS gives the printed-column identity GibbsFunction = S°−(H°−H°₂₉₈)/T.
    """
    violations: list[dict] = []
    if records is None:
        records = (
            (compilation, path, json.loads(path.read_text()))
            for compilation in sorted(compilation_root.iterdir())
            if any(name in compilation.name.lower() for name in ("pankratz", "kelley"))
            for path in sorted((compilation / "records").glob("*.json"))
        )
    for compilation, path, record in records:
        columns = record.get("columns", [])
        rows = _rows_with_named_cells(record)
        units = record.get("units", {})
        if not rows:
            continue
        factor = _energy_to_joules(units["delta_g"]) if {"log_k", "delta_g"} <= set(columns) else None
        enthalpy_factor = None
        if {"gibbs_function", "entropy", "enthalpy_increment"} <= set(columns):
            enthalpy_factor = _energy_to_joules(units["enthalpy_increment"]) / _energy_to_joules(units["entropy"])
        for row_index, cells in enumerate(rows):
            temperature = _numeric(cells.get("temperature"))
            if temperature is None or temperature[0] <= 0:
                continue
            t, t_raw = temperature
            if factor is not None:
                delta_g = _numeric(cells.get("delta_g"))
                log_k = _numeric(cells.get("log_k"))
                if delta_g is not None and log_k is not None:
                    dg, dg_raw = delta_g
                    observed, observed_raw = log_k
                    expected = -dg * factor / (GAS_CONSTANT_10SIG * t * math.log(10.0))
                    tolerance = 0.5 * (
                        _last_digit(observed_raw)
                        + factor * _last_digit(dg_raw) / (GAS_CONSTANT_10SIG * t * math.log(10.0))
                        + abs(expected) * _last_digit(t_raw) / t
                    )
                    if abs(observed - expected) > tolerance + 1e-12:
                        violations.append(
                            _violation(compilation, path, record, row_index, cells, "log_k", observed_raw, expected, tolerance)
                        )
            if {"gibbs_function", "entropy", "enthalpy_increment"} <= set(columns):
                gibbs = _numeric(cells.get("gibbs_function"))
                entropy = _numeric(cells.get("entropy"))
                enthalpy = _numeric(cells.get("enthalpy_increment"))
                if gibbs is None or entropy is None or enthalpy is None:
                    continue
                g, g_raw = gibbs
                s, s_raw = entropy
                h, h_raw = enthalpy
                expected = s - h * enthalpy_factor / t
                tolerance = 0.5 * (
                    _last_digit(g_raw)
                    + _last_digit(s_raw)
                    + enthalpy_factor * _last_digit(h_raw) / t
                    + abs(h * enthalpy_factor / (t * t)) * _last_digit(t_raw)
                )
                if abs(g - expected) > tolerance + 1e-12:
                    violations.append(
                        _violation(compilation, path, record, row_index, cells, "gibbs_function", g_raw, expected, tolerance)
                    )
    return violations


def identity_coverage(compilation_root: Path = COMPILATIONS) -> dict[str, dict[str, int]]:
    """Count printed identity rows and records that have no comparable columns."""
    coverage = {}
    for compilation in sorted(compilation_root.iterdir()):
        if not any(name in compilation.name.lower() for name in ("pankratz", "kelley")):
            continue
        counts = {
            "records": 0,
            "rows": 0,
            "comparable_records": 0,
            "comparable_rows": 0,
            "not_comparable_records": 0,
            "not_comparable_rows": 0,
        }
        for path in sorted((compilation / "records").glob("*.json")):
            record = json.loads(path.read_text())
            columns = record.get("columns", [])
            columns = set(columns) if columns and isinstance(columns[0], str) else set()
            rows = record.get("rows", [])
            comparable = (
                {"log_k", "delta_g"} <= columns
                or {"gibbs_function", "entropy", "enthalpy_increment"} <= columns
            )
            counts["records"] += 1
            counts["rows"] += len(rows)
            key = "comparable" if comparable else "not_comparable"
            counts[f"{key}_records"] += 1
            counts[f"{key}_rows"] += len(rows)
        coverage[compilation.name] = counts
    return coverage


def _violation(compilation, path, record, row_index, cells, field, printed, expected, tolerance):
    temperature = _numeric(cells["temperature"])
    return {
        "compilation": compilation.name,
        "record": path.name,
        "record_id": record.get("record_id"),
        "row_index": row_index,
        "source_row_index": record["rows"][row_index].get("source_row_index"),
        "temperature": temperature[0] if temperature else None,
        "field": field,
        "printed": printed,
        "expected": expected,
        "residual": abs(float(cells[field]["value"]) - expected),
        "tolerance": tolerance,
    }


def test_compilation_identity_sweep_has_only_image_checked_exceptions():
    violations = identity_violations()
    assert len(violations) == 62
    assert {(v["record"], v["source_row_index"], v["field"]) for v in violations} == {
        ("page-0003.json", 3, "gibbs_function"),
        ("page-0004.json", 3, "gibbs_function"),
        ("page-0015.json", 13, "log_k"),
        ("page-0029.json", 3, "gibbs_function"),
        ("page-0030.json", 3, "gibbs_function"),
        ("page-0039.json", 3, "gibbs_function"),
        ("page-0040.json", 3, "gibbs_function"),
        ("page-0077.json", 13, "log_k"),
        ("page-0093.json", 3, "gibbs_function"),
        ("page-0094.json", 3, "gibbs_function"),
        ("page-0095.json", 3, "gibbs_function"),
        ("page-0096.json", 3, "gibbs_function"),
        ("page-0097.json", 3, "gibbs_function"),
        ("page-0098.json", 3, "gibbs_function"),
        ("page-0107.json", 3, "gibbs_function"),
        ("page-0108.json", 3, "gibbs_function"),
        ("page-0109.json", 3, "gibbs_function"),
        ("page-0110.json", 3, "gibbs_function"),
        ("page-0149.json", 13, "log_k"),
        ("page-0151.json", 13, "log_k"),
        ("page-0153.json", 13, "log_k"),
        ("page-0155.json", 13, "log_k"),
        ("page-0157.json", 13, "log_k"),
        ("page-0178.json", 24, "log_k"),
        ("page-0189.json", 15, "log_k"),
        ("page-0229.json", 3, "gibbs_function"),
        ("page-0230.json", 3, "gibbs_function"),
        ("page-0199.json", 3, "gibbs_function"),
        ("page-0200.json", 3, "gibbs_function"),
        ("page-0201.json", 3, "gibbs_function"),
        ("page-0202.json", 3, "gibbs_function"),
        ("page-0203.json", 13, "log_k"),
        ("page-0217.json", 13, "log_k"),
        ("page-0245.json", 3, "gibbs_function"),
        ("page-0245.json", 13, "log_k"),
        ("page-0246.json", 3, "gibbs_function"),
        ("page-0249.json", 3, "gibbs_function"),
        ("page-0249.json", 13, "log_k"),
        ("page-0250.json", 3, "gibbs_function"),
        ("page-0251.json", 3, "gibbs_function"),
        ("page-0252.json", 3, "gibbs_function"),
        ("page-0292.json", 13, "log_k"),
        ("page-0300.json", 13, "log_k"),
        ("page-0302.json", 13, "log_k"),
        ("page-0304.json", 13, "log_k"),
        ("page-0308.json", 13, "log_k"),
        ("page-0310.json", 13, "log_k"),
        ("page-0324.json", 13, "log_k"),
        ("page-0346.json", 3, "gibbs_function"),
        ("page-0347.json", 3, "gibbs_function"),
        ("page-0350.json", 3, "gibbs_function"),
        ("page-0350.json", 13, "log_k"),
        ("page-0351.json", 3, "gibbs_function"),
        ("page-0388.json", 3, "gibbs_function"),
        ("page-0389.json", 3, "gibbs_function"),
        ("page-0249.json", 13, "log_k"),
        ("page-0310.json", 13, "log_k"),
        ("page-0364.json", 13, "log_k"),
        ("page-0376.json", 13, "log_k"),
        ("page-0378.json", 13, "log_k"),
        ("page-0398.json", 13, "log_k"),
        ("page-0414.json", 3, "gibbs_function"),
        ("page-0415.json", 3, "gibbs_function"),
        ("page-0422.json", 13, "log_k"),
    }


def test_compilation_identity_coverage_counts_comparable_and_uncomparable_sources():
    coverage = identity_coverage()
    assert coverage == {
        "kelley-1960-usbm-b584": {
            "records": 893, "rows": 13047, "comparable_records": 0, "comparable_rows": 0,
            "not_comparable_records": 893, "not_comparable_rows": 13047,
        },
        "kelley-king-1961-usbm-b592": {
            "records": 1418, "rows": 1538, "comparable_records": 0, "comparable_rows": 0,
            "not_comparable_records": 1418, "not_comparable_rows": 1538,
        },
        "pankratz-1984-usbm-b677": {
            "records": 1571, "rows": 15825, "comparable_records": 0, "comparable_rows": 0,
            "not_comparable_records": 1571, "not_comparable_rows": 15825,
        },
        "pankratz-1987-usbm-b689": {
            "records": 421, "rows": 6804, "comparable_records": 421, "comparable_rows": 6804,
            "not_comparable_records": 0, "not_comparable_rows": 0,
        },
        "pankratz-1994-usbm-b696": {
            "records": 27, "rows": 602, "comparable_records": 27, "comparable_rows": 602,
            "not_comparable_records": 0, "not_comparable_rows": 0,
        },
    }


def test_image_verified_numeric_repairs_keep_the_ocr_token_and_printed_cell():
    expected = {
        "pankratz-1984-usbm-b677": 6,
        "pankratz-1987-usbm-b689": 10,
    }
    for compilation, count in expected.items():
        source = COMPILATIONS / compilation / "source/image-verified-fixture.json"
        fixture = json.loads(source.read_text())
        additions = fixture["numeric_corrections"][-count:]
        assert len(additions) == count
        for correction in additions:
            record_path = COMPILATIONS / compilation / "records" / f"{correction['record_id']}.json"
            record = json.loads(record_path.read_text())
            row = next(r for r in record["rows"] if r.get("source_row_index") == correction["source_row_index"])
            column = correction.get("column_index", correction["column"])
            if isinstance(row["cells"], list):
                cell = row["cells"][column]
            else:
                cell = row["cells"][column]
            assert cell["raw"] == correction["printed_token"]
            assert cell["value"] == float(correction["printed_token"])
            assert cell["raw_ocr_token"] == correction["ocr_token"]
            assert any(
                    entry.get("source_row_index") == correction["source_row_index"]
                and entry.get("column_index", entry.get("column")) == column
                and entry["printed_token"] == correction["printed_token"]
                for entry in record["corrections"]
            )


def test_identity_sweep_mutation_catches_the_original_dropped_decimal():
    path = COMPILATIONS / "pankratz-1987-usbm-b689/records/page-0030.json"
    record = json.loads(path.read_text())
    mutated = copy.deepcopy(record)
    cell = mutated["rows"][15]["cells"]["log_k"]
    cell.update(raw="-613", value=-613.0)
    violations = identity_violations(
        records=[(COMPILATIONS / "pankratz-1987-usbm-b689", path, mutated)]
    )
    assert any(item["field"] == "log_k" and item["printed"] == "-613" for item in violations)
