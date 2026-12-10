"""d-460 builtin re-probe for sources that print no mass.

Yakovlev-Parfenova 1980 and Ulyanov-Yakovlev 1981 stay
sample_mass_not_stated. Yakovlev-Kosolapov 1972 prints a point mass.
Steer seq 1: that source prints ~1e-6 torr, so it is not the
unstated-pressure example. Its columns have no step duration.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

from simulator.battery.enums import Engine, Quantity, Rail
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, _pressure_is_usable, score_store

ROOT = Path(__file__).resolve().parents[2]
EXTRACTS = {
    "yakovlev-parfenova-1980": ROOT
    / "data/literature/extracts/yakovlev-parfenova-1980-impactite-melt-vaporization.yaml",
    "ulyanov-yakovlev-1981": ROOT
    / "data/literature/extracts/ulyanov-yakovlev-1981-basalt-isothermal-vacuum.yaml",
    "yakovlev-kosolapov-1972": ROOT
    / "data/literature/extracts/yakovlev-kosolapov-1972-basalt-fractional-vaporization.yaml",
}


def _context(path: Path) -> ScoreContext:
    migrator = Migrator(ROOT)
    migrator._migrate_extract(path)
    migrator.finalize()
    result = migrator.result
    return ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=ROOT,
    )


def _residue_rows(context: ScoreContext) -> list:
    return [
        row
        for row in context.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]


def _reason(residual) -> str:
    if residual.refusal is None:
        return ""
    detail = residual.refusal.detail or {}
    return str(detail.get("reason") or residual.refusal.reason.value)


def _score(context: ScoreContext, rows: list):
    narrowed = ScoreContext(
        works=context.works,
        experiments=context.experiments,
        observations={row.observation_id: row for row in rows},
        root=context.root,
    )
    residuals, _candidates = score_store(
        narrowed,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    by_id: dict[str, list] = {}
    for residual in residuals:
        by_id.setdefault(residual.reference, []).append(residual)
    return by_id


# A partial oxide map, or an oxide the printed start does not contain,
# is refused before the mass owner runs. That is an earlier typed
# refusal, not a failed case (d). A duration refusal is not in this
# set: it means the mass owner already admitted a mass.
_EARLIER_THAN_MASS = frozenset({
    "initial_composition_not_stated",
    "oxide_not_in_starting_charge",
})


def test_case_d_sources_stay_refused_and_yk_is_not_the_pressure_example() -> None:
    lines = []
    for label, path in EXTRACTS.items():
        context = _context(path)
        rows = _residue_rows(context)
        assert rows, label
        scored = _score(context, rows)
        assert set(scored) == {row.observation_id for row in rows}
        mass_refused = 0
        earlier = 0
        pressure_usable = 0
        for row in rows:
            if _pressure_is_usable(
                (row.point_conditions or {}).get("total_pressure_Pa")
            ):
                pressure_usable += 1
            for residual in scored[row.observation_id]:
                reason = _reason(residual)
                number = None if residual.numeric is None else residual.numeric.value
                line = (
                    f"{label}\t{row.observation_id}\t{residual.status.value}\t"
                    f"{'numeric=' + str(number) if number is not None else 'refused=' + reason}"
                )
                lines.append(line)
                sys.__stdout__.write(line + "\n")
                sys.__stdout__.flush()
                if label == "yakovlev-kosolapov-1972":
                    # Printed 400 mg. Duration is unassigned, so the row
                    # stays refused. Pressure is not the claim: the page
                    # prints ~1e-6 torr and this extract has not landed it.
                    assert reason != "total_pressure_not_stated"
                    assert reason != "sample_mass_not_stated"
                    assert "sample_mass_default_" not in " ".join(
                        notice.reason for notice in residual.notices
                    )
                else:
                    assert residual.numeric is None
                    if reason == "sample_mass_not_stated":
                        mass_refused += 1
                    else:
                        assert reason in _EARLIER_THAN_MASS, (
                            label,
                            row.observation_id,
                            reason,
                        )
                        earlier += 1
        census = (
            f"{label}\tresidue_rows={len(rows)}\t"
            f"sample_mass_not_stated={mass_refused}\t"
            f"earlier_than_mass={earlier}\t"
            f"point_pressure_usable={pressure_usable}"
        )
        lines.append(census)
        sys.__stdout__.write(census + "\n")
        sys.__stdout__.flush()
        if label != "yakovlev-kosolapov-1972":
            assert mass_refused >= 1, (label, mass_refused, earlier)
    census_lines = [line for line in lines if "\tresidue_rows=" in line]
    warnings.warn(
        "D460-CASED " + " || ".join(census_lines),
        UserWarning,
        stacklevel=1,
    )
