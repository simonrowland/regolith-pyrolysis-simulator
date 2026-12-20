from copy import deepcopy
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/cardiff-2007-vacuum-pyrolysis-gsfc.yaml"


def _assert_model_rows(document: dict) -> None:
    rows = {
        row["observation_id"]: row
        for species in document["species"].values()
        for row in species.get("observations", [])
    }
    for observation_id in (
        "cardiff_2007_fig6_hsc_1e-1_Torr_figure_only",
        "cardiff_2007_fig7_hsc_1e-7_Torr_figure_only",
    ):
        row = rows[observation_id]
        assert row["values"]["method_class"] == "model_derived"
        assert row["values"]["admission_status"] == "figure_only"
        assert "derivation" not in row
        quote = row["source_quotes"][0]
        assert quote["locator"] == {
            "page": 49,
            "pdf_page_index": 5,
            "section": "MODELING",
        }
        assert quote["quote"] == (
            "minimization of the Gibbs free energy with the HSC analysis package"
        )


def test_hsc_equilibrium_outputs_are_model_derived_and_mutation_sensitive():
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    _assert_model_rows(document)

    mutated = deepcopy(document)
    row = next(
        row
        for species in mutated["species"].values()
        for row in species.get("observations", [])
        if row["observation_id"] == "cardiff_2007_fig6_hsc_1e-1_Torr_figure_only"
    )
    row["values"]["method_class"] = "quoted_attributed"
    with pytest.raises(AssertionError):
        _assert_model_rows(mutated)


def test_mls1a_starting_composition_is_only_cross_referenced() -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    row = next(
        observation
        for species in document["species"].values()
        for observation in species.get("observations", [])
        if observation["observation_id"]
        == "cardiff_2007_table1_fresnel_pyrolysis_log"
    )
    assert row["locator"]["table"] == "1"
    assert row["locator"]["pdf_page_index"] == 3
    values = row["values"]
    assert values["n_tests"] == 12
    assert values["feedstock_composition_table"] == {
        "status": "omitted",
        "reason": "not_printed_in_this_source",
        "cited": "Weiblen, Murawa and Reid 1990 for MLS-1A",
    }
    assert values["MLS-1A_as_printed"] == (
        "MLS-1A is derived from a high-titanium basalt that approximates the "
        "chemical composition of Apollo 11 soil (Fig. 9 caption)"
    )
    mls1a_tests = [
        item for item in values["tests"] if item["sample"].casefold() == "mls-1a"
    ]
    assert [(item["test"], item["duration_min"]) for item in mls1a_tests] == [
        (11, 52.0),
        (12, 9.0),
    ]
    assert all("composition" not in item for item in mls1a_tests)
