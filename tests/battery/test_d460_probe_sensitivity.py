"""d-460 case (d) sensitivity. No default mass is written.

One Yakovlev-Parfenova 1980 series is scored at 1 mg and at 100 mg.
A pressure default flag is required only when that score is numeric:
a typed refusal has no price, so an empty notice list is not a silent
default. Ulyanov-Yakovlev 1981 is the second series. The table is the
probe output. Nothing here picks a mass for the owner.
"""

from __future__ import annotations

import sys
import warnings
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from simulator.battery.enums import Engine, Quantity, Rail
from simulator.battery.migrate import Migrator
from simulator.battery.records import Located, State, Value, ValueKind
from simulator.battery.residue import _duration_seconds_with_source
from simulator.battery.score import ScoreContext, _pressure_is_usable, score_store

ROOT = Path(__file__).resolve().parents[2]
YP = ROOT / "data/literature/extracts/yakovlev-parfenova-1980-impactite-melt-vaporization.yaml"
UY = ROOT / "data/literature/extracts/ulyanov-yakovlev-1981-basalt-isothermal-vacuum.yaml"
MASSES = (Decimal("0.000001"), Decimal("0.0001"))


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


def _with_mass(context: ScoreContext, row, mass_kg: Decimal) -> ScoreContext:
    experiment = context.experiments[row.experiment_id]
    located = getattr(experiment.sample, "mass_kg", None)
    updated = replace(
        experiment,
        sample=replace(
            experiment.sample,
            mass_kg=Located(
                State.of(Value(ValueKind.POINT, point=mass_kg)),
                None if located is None else located.locator,
            ),
        ),
    )
    return ScoreContext(
        works=context.works,
        experiments={**context.experiments, updated.experiment_id: updated},
        observations={row.observation_id: row},
        root=context.root,
    )


def _one(context: ScoreContext, row):
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    found = [item for item in residuals if item.reference == row.observation_id]
    assert len(found) == 1
    return found[0]


def _reason(residual) -> str:
    if residual.refusal is None:
        return ""
    detail = residual.refusal.detail or {}
    return str(detail.get("reason") or residual.refusal.reason.value)


def _is_local_experiment(experiment_id: str, local_id: str) -> bool:
    return experiment_id == local_id or str(experiment_id).endswith(
        f"::experiment::{local_id}"
    )


def _clock(context: ScoreContext, row) -> tuple[float | None, str]:
    """The duration owner, not a second clock rule."""

    return _duration_seconds_with_source(
        context.experiments[row.experiment_id], row
    )


def _priced_pressure_note(residual, *, pressure_usable: bool) -> str:
    """Require the pressure flag only on a numeric residual.

    A refusal inside the integrator never reaches the notice builder.
    An empty notice list on that refusal is not an unflagged price.
    """

    reason = _reason(residual)
    assert reason != "sample_mass_not_stated", reason
    flags = [
        notice.reason
        for notice in residual.notices
        if str(notice.reason).startswith("pressure_default_applied:")
    ]
    notices = [str(notice.reason) for notice in residual.notices]
    if residual.numeric is None:
        assert reason, notices
        return f"refused={reason}\tnot-priced\tnotices={notices!r}"
    if pressure_usable:
        assert flags == [], (residual.numeric.value, notices)
        flag = "printed-row-pressure"
    else:
        assert flags, (residual.numeric.value, notices)
        flag = flags[0]
    return f"numeric={residual.numeric.value}\t{flag}\tnotices={notices!r}"


def test_mass_sensitivity_over_1_to_100_mg() -> None:
    lines = [
        "source\tobservation\tmass_mg\tstatus\tclock_s\tclock_source\toutcome\tpressure"
    ]
    yp = _context(YP)
    yp_rows = _residue_rows(yp)
    # Table 3 prints a full oxide start and 10^-5 Torr on each series
    # point. Migration does not copy Po_Torr onto point_conditions, so
    # the residue owner sees that pressure as unstated unless some other
    # located pressure landed. A usable located pressure must win and
    # carry no default flag. Prefer a SiO2 row whose duration owner
    # admits a positive clock, so a refusal is not just a missing clock.
    si_rows = [
        row
        for row in yp_rows
        if _is_local_experiment(row.experiment_id, "table3-amphib-gneiss")
        and row.identity.species is not None
        and row.identity.species.formula == "SiO2"
    ]
    assert si_rows
    clocked = [
        row
        for row in si_rows
        if (_clock(yp, row)[0] or 0) > 0
    ]
    yp_row = clocked[0] if clocked else si_rows[0]
    pressure_usable = _pressure_is_usable(
        (yp_row.point_conditions or {}).get("total_pressure_Pa")
    )
    bare = _one(
        ScoreContext(
            works=yp.works,
            experiments=yp.experiments,
            observations={yp_row.observation_id: yp_row},
            root=yp.root,
        ),
        yp_row,
    )
    assert _reason(bare) == "sample_mass_not_stated"
    yp_clock_s, yp_clock_source = _clock(yp, yp_row)
    for mass in MASSES:
        residual = _one(_with_mass(yp, yp_row, mass), yp_row)
        lines.append(
            "yakovlev-parfenova-1980\t"
            f"{yp_row.observation_id}\t{mass * Decimal(1000000)}\t"
            f"{residual.status.value}\t{yp_clock_s}\t{yp_clock_source}\t"
            + _priced_pressure_note(residual, pressure_usable=pressure_usable)
        )

    uy = _context(UY)
    uy_rows = [
        row
        for row in _residue_rows(uy)
        if row.identity.species is not None
        and row.identity.species.formula == "SiO2"
    ]
    assert uy_rows
    uy_clocked = [
        row for row in uy_rows if (_clock(uy, row)[0] or 0) > 0
    ]
    uy_row = uy_clocked[0] if uy_clocked else uy_rows[0]
    uy_pressure_usable = _pressure_is_usable(
        (uy_row.point_conditions or {}).get("total_pressure_Pa")
    )
    bare_uy = _one(
        ScoreContext(
            works=uy.works,
            experiments=uy.experiments,
            observations={uy_row.observation_id: uy_row},
            root=uy.root,
        ),
        uy_row,
    )
    assert _reason(bare_uy) == "sample_mass_not_stated"
    uy_clock_s, uy_clock_source = _clock(uy, uy_row)
    for mass in MASSES:
        residual = _one(_with_mass(uy, uy_row, mass), uy_row)
        lines.append(
            "ulyanov-yakovlev-1981\t"
            f"{uy_row.observation_id}\t{mass * Decimal(1000000)}\t"
            f"{residual.status.value}\t{uy_clock_s}\t{uy_clock_source}\t"
            + _priced_pressure_note(
                residual, pressure_usable=uy_pressure_usable
            )
        )
    text = "\n".join(lines)
    sys.__stdout__.write(text + "\n")
    sys.__stdout__.flush()
    # xdist keeps a passing test's stdout off the controller receipt.
    # One warning is the table the report has to quote.
    warnings.warn("D460-SENS " + " || ".join(lines), UserWarning, stacklevel=1)
