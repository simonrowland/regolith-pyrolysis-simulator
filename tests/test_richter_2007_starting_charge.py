"""Richter et al. 2007, Table 1: every run starts from the one printed glass."""

from __future__ import annotations

from pathlib import Path

import yaml

EXTRACT = (
    Path(__file__).resolve().parents[1]
    / "data/literature/extracts/kems-010-richter-2007.yaml"
)
# Table 1, row "Starting" (p. 5549), wt%.
STARTING = {"MgO": 11.48, "SiO2": 46.00, "Al2O3": 19.39, "CaO": 23.12}


def test_every_cai_run_starts_from_the_printed_glass() -> None:
    document = yaml.load(
        EXTRACT.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    )
    starts = {
        experiment["experiment_id"]: experiment["sample"]["printed_composition"]["state"]["value"]
        for experiment in document["experiments"]
        if str(experiment["experiment_id"]).startswith("cai-")
        and "printed_composition" in (experiment.get("sample") or {})
    }
    # Nineteen runs once carried their own evaporated residue here.
    assert len(starts) == 51
    assert {run: start for run, start in starts.items() if start != STARTING} == {}
