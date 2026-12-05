from __future__ import annotations

from pathlib import Path

import pytest

from tools import validate_literature_extracts as validator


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
