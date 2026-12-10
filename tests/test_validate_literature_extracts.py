from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tools import validate_literature_extracts as validator


def test_source_pin_accepts_a_complete_literal_caret_exponent(tmp_path: Path) -> None:
    source = "Pressure was 1 × 10^-2 torr."
    artifact = tmp_path / "tables" / "conditions.md"
    artifact.parent.mkdir()
    artifact.write_text(source, encoding="utf-8")
    locator = {
        "quotes_path": "tables/conditions.md",
        "source_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "line_range": "1",
    }
    sample = {
        "path": "species.X.observations[pressure].values.pressure_as_published",
        "value": "1 × 10^-2 torr",
        "locator": locator,
    }

    assert validator._locator_source_blind_reason(
        sample,
        artifact_root=tmp_path,
        corpus_root=None,
    ) is None
    sample["value"] = "10"
    assert validator._locator_source_blind_reason(
        sample,
        artifact_root=tmp_path,
        corpus_root=None,
    ) is not None


def test_value_field_locators_are_provenance_not_measured_leaves() -> None:
    observation = {
        "values": {
            "MgO_wt_pct": "28.05",
            "series": [
                {
                    "MgO_wt_pct": "28.62",
                    "locator": {
                        "page": 4,
                        "table": "1",
                        "row": "sample-1",
                        "line_range": "3",
                    },
                }
            ],
            "field_locators": {
                "MgO_wt_pct": {
                    "page": 4,
                    "table": "1",
                    "row": "sample-1",
                    "column": "MgO_wt_pct",
                    "line_range": "3",
                    "source_sha256": "a" * 64,
                }
            },
        }
    }

    assert validator._scored_measured_leaves(observation) == [
        ("values", "MgO_wt_pct"),
        ("values", "series", 0, "MgO_wt_pct"),
    ]


@pytest.mark.parametrize(
    ("filename", "expected_pin_count"),
    (
        ("king-1954-cafe2o4-ca2fe2o5-low-t-cp.yaml", 7),
        ("huang-furukawa-aoto-2003-sodium-iron-oxides-phase-diagram.yaml", 5),
    ),
)
def test_existing_path_pins_resolve_to_their_golden_values(
    filename: str, expected_pin_count: int
) -> None:
    """Pin every path sample in two fixed small extracts before parser changes."""
    extract = validator.load_extract_yaml(
        Path(__file__).resolve().parents[1]
        / "data"
        / "literature"
        / "extracts"
        / filename
    )
    samples = [
        sample
        for sample in extract["fidelity_samples"]
        if "path" in sample or "field_path" in sample
    ]

    assert len(samples) == expected_pin_count
    for sample in samples:
        assert validator.resolve_fidelity_sample(extract, sample) == sample["value"]


def _inline_path_pin(
    field_path: str, value: object, units: str | None = None
) -> tuple[dict, dict, validator._PinnedLeaf]:
    observation_id = "inline-row"
    values: dict = {}
    current = values
    keys = field_path.split(".")
    for key in keys[:-1]:
        current[key] = {}
        current = current[key]
    current[keys[-1]] = value
    observation = {
        "observation_id": observation_id,
        "type": "alpha",
        "values": values,
    }
    if units is not None:
        observation["units"] = units
    doc = {"species": {"Fe": {"observations": [observation]}}}
    path = f"species.Fe.observations[{observation_id}].values.{field_path}"
    sample = {"path": path, "value": value}
    leaves, error = validator._certification_scalar_leaves(sample, doc)
    assert error is None
    return doc, sample, leaves[0]


def _composite_cell_matches(leaf: validator._PinnedLeaf, cell: str) -> bool:
    return validator._pinned_leaf_certifies(
        leaf, cell, (cell,), allow_composite=True
    )


_LIAO_TABLE_II_CELLS = (
    ("1235 (± 10)", 1235, 10),
    ("1390 (± 5)", 1390, 5),
    ("1295 (± 3)", 1295, 3),
    ("1485 (± 5)", 1485, 5),
)


@pytest.mark.parametrize("cell,value,uncertainty", _LIAO_TABLE_II_CELLS)
def test_liao_parenthetical_cell_certifies_value_uncertainty_and_whole_text(
    cell: str, value: int, uncertainty: int
) -> None:
    """The 2023 Table II cell carries value, uncertainty, and its exact spelling."""
    _, _, value_leaf = _inline_path_pin("T_C", value, "°C")
    _, _, uncertainty_leaf = _inline_path_pin("uncertainty.value", uncertainty, "°C")
    _, _, printed_leaf = _inline_path_pin("uncertainty_as_printed", cell)

    assert _composite_cell_matches(value_leaf, cell)
    assert _composite_cell_matches(uncertainty_leaf, cell)
    assert _composite_cell_matches(printed_leaf, cell)


@pytest.mark.parametrize(
    "cell,value",
    (("1500℃", 1500), ("1520℃", 1520), ("1540℃", 1540), ("1600℃", 1600)),
)
def test_zheng_hu_attached_celsius_cells(cell: str, value: int) -> None:
    """CN108344838A's attached Celsius token certifies the T_C value role."""
    _, _, leaf = _inline_path_pin("T_C", value, "°C")

    assert _composite_cell_matches(leaf, cell)


@pytest.mark.parametrize(
    ("cell", "field", "value", "units"),
    (
        ("1500°C", "T_C", 1500, "℃"),
        ("1500K", "T_K", 1500, "K"),
        ("−1500℃", "T_C", -1500, "°C"),
    ),
)
def test_attached_unit_tokens_include_degree_c_and_kelvin(
    cell: str, field: str, value: int, units: str
) -> None:
    _, _, leaf = _inline_path_pin(field, value, units)

    assert _composite_cell_matches(leaf, cell)


def test_field_unit_precedes_unrelated_unit_in_observation_description() -> None:
    _, _, leaf = _inline_path_pin("T_C", 1500, "degrees Celsius, K/minute")

    assert _composite_cell_matches(leaf, "1500℃")


def test_as_printed_string_requires_the_whole_cell() -> None:
    _, _, leaf = _inline_path_pin("uncertainty_as_printed", "10")

    assert not _composite_cell_matches(leaf, "1235 (± 10)")


def test_zheng_2021_paired_unit_cell_certifies_both_roles() -> None:
    cell = "1600℃±2℃"
    _, _, value_leaf = _inline_path_pin("T_C", 1600, "°C")
    _, _, uncertainty_leaf = _inline_path_pin("uncertainty.value", 2, "°C")

    assert _composite_cell_matches(value_leaf, cell)
    assert _composite_cell_matches(uncertainty_leaf, cell)


@pytest.mark.parametrize(
    ("field_path", "value", "units", "cell"),
    (
        ("T_C", 10, "°C", "1235 (± 10)"),
        ("T_C", 1500, "K", "1500℃"),
        ("T_C", 1235, "°C", "1235 (± 10) a"),
        ("T_K", 1235, "K", "1235℃"),
        ("T_C", 1235, "°C", "1235 ± 10"),
    ),
    ids=(
        "uncertainty-is-not-value",
        "unit-mismatch",
        "extra-text",
        "no-kelvin-conversion",
        "non-grammar",
    ),
)
def test_composite_cells_refuse_role_unit_and_grammar_mismatches(
    field_path: str, value: object, units: str, cell: str
) -> None:
    _, _, leaf = _inline_path_pin(field_path, value, units)

    assert not _composite_cell_matches(leaf, cell)


def _html_source_document(
    tmp_path: Path,
    field_path: str,
    value: object,
    cell: str,
    units: str | None,
) -> dict:
    doc, sample, _leaf = _inline_path_pin(field_path, value, units)
    table_path = tmp_path / "tables" / "inline.md"
    table_path.parent.mkdir(parents=True, exist_ok=True)
    table_path.write_text(
        f"<table><tr><td>{cell}</td></tr></table>\n", encoding="utf-8"
    )
    sample.update(
        {
            "reviewed_by": "inline fixture reviewer",
            "reviewed_on": "2026-12-05",
            "locator": {
                "quotes_path": "tables/inline.md",
                "page": 1,
                "table_row": 1,
                "table_column": 1,
            },
        }
    )
    doc["fidelity_samples"] = [sample]
    return doc


def test_addressed_html_cell_certifies_composite_through_source_gate(
    tmp_path: Path,
) -> None:
    doc = _html_source_document(tmp_path, "T_C", 1235, "1235 (± 10)", "°C")

    assert validator.fidelity_source_warnings(doc, artifact_root=tmp_path) == []


@pytest.mark.parametrize(
    ("field_path", "value", "units", "cell"),
    (
        ("temperature", 1500, None, "1500℃"),
        ("temperature", 1500, None, "1500K"),
        ("delta_fS_J_mol_K", 9.496, "J mol^-1 K^-1", "9.496K"),
        ("N_over_C", 0.04, "wt%", "0.04℃"),
        (
            "temperature",
            1500,
            "degrees Celsius, K/minute",
            "1500K",
        ),
        (
            "RT_ln_gamma_J_mol_by_temperature_C",
            -6279,
            "J_mol^-1",
            "-6279℃",
        ),
        (
            "values_by_temperature_K.log10_K_star",
            -4.25,
            "log10 dimensionless (bar-based mass-action as published)",
            "-4.25K",
        ),
        (
            "log10_K_star_by_T_K",
            -4.25,
            "log10 dimensionless (bar-based mass-action as published)",
            "-4.25K",
        ),
    ),
    ids=(
        "unitless-temperature-celsius-cell",
        "unitless-temperature-kelvin-cell",
        "entropy-k-is-not-temperature-unit",
        "composition-c-is-not-temperature-unit",
        "compound-unit-description-is-not-exact-temperature-unit",
        "thermodynamic-quantity-name-is-not-temperature-field",
        "ancestor-temperature-path-is-not-leaf-unit",
        "temperature-looking-quantity-suffix-is-not-leaf-unit",
    ),
)
def test_unit_bearing_cells_refuse_absent_or_unrelated_units(
    tmp_path: Path,
    field_path: str,
    value: object,
    units: str | None,
    cell: str,
) -> None:
    doc = _html_source_document(tmp_path, field_path, value, cell, units)

    warnings = validator.fidelity_source_warnings(doc, artifact_root=tmp_path)
    source_blind = next(
        warning for warning in warnings if warning.kind == "source_blind_pin"
    )
    assert source_blind.count == 1
    assert source_blind.reason_codes_by_pin == (frozenset({"cited_token_absent"}),)


@pytest.mark.parametrize(
    ("value", "cell"),
    ((1500, "1500℃"), (1235, "1235 (± 10)")),
    ids=("temperature-with-attached-unit", "parenthetical-uncertainty"),
)
def test_temperature_cells_with_declared_units_still_certify(
    tmp_path: Path, value: int, cell: str
) -> None:
    doc = _html_source_document(tmp_path, "T_C", value, cell, "°C")

    assert validator.fidelity_source_warnings(doc, artifact_root=tmp_path) == []


def test_role_guard_mutation_would_fail_the_composite_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = "1235 (± 10)"
    _, _, value_leaf = _inline_path_pin("T_C", 10, "°C")

    def roleless_mutant(leaf: validator._PinnedLeaf, text: str) -> bool:
        components = validator._composite_cell_components(text)
        if components is None:
            return False
        value_text, uncertainty_text, _unit, _uncertainty_unit = components
        return any(
            validator._composite_component_matches(leaf.value, number)
            for number in (value_text, uncertainty_text)
            if number is not None
        )

    with monkeypatch.context() as mutation:
        mutation.setattr(validator, "_composite_cell_certifies_leaf", roleless_mutant)
        with pytest.raises(AssertionError):
            assert not _composite_cell_matches(value_leaf, cell)


def _nested_path_doc() -> dict:
    return {
        "species": {
            "Fe": {
                "observations": [
                    {
                        "observation_id": "series",
                        "values": {"points": [[10, 11, 12], [20, 21, 22]]},
                    }
                ]
            }
        }
    }


@pytest.mark.parametrize(
    ("path", "value", "address"),
    (
        (
            "species.Fe.observations[series].values.points[0][0]",
            10,
            ("values", "points", 0, 0),
        ),
        (
            "species.Fe.observations[series].values.points[1][2]",
            22,
            ("values", "points", 1, 2),
        ),
    ),
)
def test_repeated_brackets_resolve_nested_list_values_and_addresses(
    path: str, value: int, address: tuple[object, ...]
) -> None:
    doc = _nested_path_doc()
    sample = {"path": path, "value": value}

    assert validator.resolve_field_path(doc, path) == value
    assert validator.resolve_fidelity_sample(doc, sample) == value
    assert validator._path_is_observation_evidence(path)
    assert validator._path_evidence_address(doc, path) == address


@pytest.mark.parametrize(
    "tail",
    ("points[a]", "points[0", "points[-1]", "points[2][0]"),
    ids=("non-integer", "missing-close", "negative-index", "out-of-range"),
)
def test_malformed_and_out_of_range_nested_paths_raise_typed_errors(tail: str) -> None:
    path = f"species.Fe.observations[series].values.{tail}"

    with pytest.raises(KeyError):
        validator.resolve_field_path(_nested_path_doc(), path)
