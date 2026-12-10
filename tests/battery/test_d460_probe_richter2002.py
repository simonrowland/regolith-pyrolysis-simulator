"""Richter 2002 mass interval on the migrated experiments.

This extract has no residue-composition observations. The 5-70 mg
interval is still the owner's input. The geometric mean is checked
against sqrt(low * high), not against the helper. A residue row, if
one appears, is scored.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from simulator.battery.enums import Engine, Quantity, Rail
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, _resolved_mass_kg, score_store

ROOT = Path(__file__).resolve().parents[2]
EXTRACT = ROOT / "data/literature/extracts/kems-037-richter-2002.yaml"
LOW = Decimal("0.000005")
HIGH = Decimal("0.000070")
LOCAL_IDS = (
    "b-133-evaporation",
    "b-113-evaporation",
    "bcai-evaporation",
)


def _migrated_experiment(result, local_id: str):
    """The registry qualifies a local id as ``<work>::experiment::<local>``."""

    suffix = f"::experiment::{local_id}"
    matches = [
        experiment
        for experiment in result.experiments.values()
        if experiment.experiment_id == local_id
        or str(experiment.experiment_id).endswith(suffix)
    ]
    assert len(matches) == 1, (
        local_id,
        sorted(result.experiments),
    )
    return matches[0]


def test_richter_2002_interval_is_the_geometric_mean() -> None:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    result = migrator.result
    residue = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    sys.__stdout__.write(f"residue_rows={len(residue)}\n")
    seen = 0
    for local_id in LOCAL_IDS:
        experiment = _migrated_experiment(result, local_id)
        linked = [
            item
            for item in result.observations.values()
            if item.experiment_id == experiment.experiment_id
        ]
        # This extract's scored observations list is empty. The interval
        # lives on the experiment sample, which the owner reads when the
        # row itself has no printed mass point.
        row = linked[0] if linked else SimpleNamespace(
            point_conditions={},
            identity=None,
            source_id="",
        )
        resolved = _resolved_mass_kg(row, "row", experiment)
        assert resolved.amount == (LOW * HIGH).sqrt()
        assert resolved.endpoint_low_kg == LOW
        assert resolved.endpoint_high_kg == HIGH
        assert resolved.flag is not None
        assert resolved.flag.startswith("sample_mass_default_from_printed_range:")
        assert "5-70 mg" in resolved.flag
        seen += 1
        sys.__stdout__.write(
            f"{experiment.experiment_id}\tgeometric_mean_kg={resolved.amount}\t"
            f"low={resolved.endpoint_low_kg}\thigh={resolved.endpoint_high_kg}\n"
        )
    assert seen == 3
    if not residue:
        return
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations={residue[0].observation_id: residue[0]},
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    matched = [
        item for item in residuals if item.reference == residue[0].observation_id
    ]
    assert matched
    notices = " ".join(notice.reason for item in matched for notice in item.notices)
    detail = {} if matched[0].refusal is None else matched[0].refusal.detail
    if matched[0].numeric is not None:
        assert "sample_mass_default_from_printed_range:" in notices
        sys.__stdout__.write(
            f"scored {residue[0].observation_id} "
            f"{matched[0].status.value} numeric={matched[0].numeric.value}\n"
        )
    else:
        sys.__stdout__.write(
            f"scored {residue[0].observation_id} refused={detail.get('reason')}\n"
        )
    sys.__stdout__.flush()
