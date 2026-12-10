"""Nagahara 1996 residue rows, first two starts. NOT IMAGE-CHECKED.

~15 mg is the printed typical mass. No vacuum word survives on the
experiment, so unstated pressure is the ambient default.
"""

from __future__ import annotations

import sys
from pathlib import Path

from simulator.battery.enums import Engine, Quantity, Rail, ResidualStatus
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, score_store

ROOT = Path(__file__).resolve().parents[2]
EXTRACT = ROOT / "data/literature/extracts/nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
EXPERIMENTS = {"sio2-60-wt-pct-start", "sio2-62-wt-pct-start"}


def _is_local_experiment(experiment_id: str, local_ids: set[str]) -> bool:
    return any(
        experiment_id == local
        or str(experiment_id).endswith(f"::experiment::{local}")
        for local in local_ids
    )


def test_nagahara_typical_mass_and_ambient_pressure_are_flagged() -> None:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    result = migrator.result
    rows = [
        row
        for row in result.observations.values()
        if _is_local_experiment(row.experiment_id, EXPERIMENTS)
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    if not rows:
        residue_ids = sorted(
            {
                row.experiment_id
                for row in result.observations.values()
                if row.identity.quantity.is_value
                and row.identity.quantity.value
                is Quantity.RESIDUE_COMPONENT_COMPOSITION
            }
        )
        sys.__stdout__.write(f"residue_experiment_ids={residue_ids!r}\n")
        sys.__stdout__.flush()
    assert rows
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations={row.observation_id: row for row in rows},
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    by_id: dict[str, list] = {}
    for residual in residuals:
        by_id.setdefault(residual.reference, []).append(residual)
    lines = []
    produced = 0
    for row in rows:
        assert row.observation_id in by_id
        for residual in by_id[row.observation_id]:
            detail = {} if residual.refusal is None else residual.refusal.detail
            reason = str(detail.get("reason") or "")
            assert reason != "sample_mass_not_stated"
            notices = " ".join(notice.reason for notice in residual.notices)
            number = None if residual.numeric is None else residual.numeric.value
            lines.append(
                f"{row.observation_id}\t{residual.status.value}\t"
                f"{'numeric=' + str(number) if number is not None else 'refused=' + reason}"
            )
            if residual.numeric is not None:
                produced += 1
                assert residual.status in {
                    ResidualStatus.MATCH,
                    ResidualStatus.MISMATCH,
                    ResidualStatus.NO_BAND,
                }
                assert "sample_mass_default_from_printed_typical:" in notices
                assert "pressure_default_applied:" in notices
                assert "default=101325 Pa" in notices
    assert produced
    sys.__stdout__.write("\n".join(lines) + "\n")
    sys.__stdout__.flush()
