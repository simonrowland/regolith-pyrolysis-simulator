"""Fresh-migration before/after census for marked JANAF reference conversions.

Run remotely with:
    python -m pytest -q tests/test_janaf_supercooled_migration_inventory.py

The probe archives the requested green base once, then runs the same inline
inventory in two fresh Python processes. `migrate(write=False)` rebuilds the
observations from source extracts in memory; no stored observations or engine
cache results are read as evidence.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path

BASE_SHA = "0ef47e3c09508b4b7a04e2fa09ac8098f77fafca"
REPO_ROOT = Path(__file__).resolve().parents[1]


_INVENTORY = r'''
import hashlib
import json
from decimal import Decimal
from pathlib import Path

root = Path.cwd()
from simulator.battery.migrate import migrate
from simulator.battery.enums import Engine
from simulator.battery.score import (
    fusion_comparison_reference,
    quantity_token,
    rail_for_quantity,
    temperature_of,
)
from simulator.reference_data import janaf

markers = {}
for oxide, (_solid, liquid) in janaf._FUSION_TABLES.items():
    table, _digest = janaf._checked_compiled_table_document(liquid)
    for ambiguity in table.get("parse_ambiguities") or ():
        raw = str(ambiguity.get("raw_line") or "")
        fields = raw.split("\t")
        if fields and fields[-1].strip().upper() == "GLASS <--> LIQUID":
            tg = Decimal(fields[0].strip())
            rows, _digest = janaf._checked_fusion_table_rows(liquid)
            first_liquid = min(
                Decimal(str(row["temperature"]["value"]))
                for row in rows
                if row.get("temperature", {}).get("value") is not None
                and Decimal(str(row["temperature"]["value"])) > tg
            )
            markers[oxide] = {"tg": tg, "first_liquid": first_liquid}
            break

migration = migrate(root=root, write=False)
observations = migration.observations
ids = sorted(observations)
id_digest = hashlib.sha256("\n".join(ids).encode()).hexdigest()
store_digest = hashlib.sha256()
for observation_id in ids:
    store_digest.update(observation_id.encode())
    store_digest.update(b"\0")
    store_digest.update(repr(observations[observation_id]).encode())
    store_digest.update(b"\n")
records = {}
for observation in observations.values():
    identity = observation.identity
    species = getattr(identity, "species", None)
    formula = getattr(species, "formula", None)
    temperature = temperature_of(identity)
    if (
        formula not in markers
        or temperature is None
        or temperature >= markers[formula]["first_liquid"]
    ):
        continue
    quantity = quantity_token(identity)
    rail = rail_for_quantity(quantity, species_formula=formula)
    for engine in (
        Engine.ALPHAMELTS,
        Engine.INTERNAL_ANALYTICAL,
        Engine.MAGEMIN,
        Engine.OPENIMCC,
        Engine.THERMOENGINE,
    ):
        try:
            converted = fusion_comparison_reference(observation, engine=engine)
        except Exception as exc:
            record = {"error": f"{type(exc).__name__}: {exc}"}
        else:
            reference_state = converted.identity.reference_state
            phase = None
            if reference_state is not None and reference_state.is_value:
                raw_phase = reference_state.value.endmember.phase
                phase = getattr(raw_phase, "value", raw_phase)
            reasons = [
                notice.reason
                for notice in converted.notices
                if "supercooled" in notice.reason
                or "invalid_janaf_marker" in notice.reason
            ]
            point = converted.value.point
            record = {
                "value": None if point is None else str(point),
                "has_numeric_reference": point is not None,
                "phase": phase,
                "flags": reasons,
            }
        key = f"{observation.observation_id}|{engine.value}"
        records[key] = {
            "source": observation.source_id or "",
            "rail": "" if rail is None else rail.value,
            "formula": formula,
            "temperature_K": str(temperature),
            **record,
        }

print(json.dumps({
    "observation_count": len(ids),
    "observation_id_sha256": id_digest,
    "observation_content_sha256": store_digest.hexdigest(),
    "eligible_observations": len({key.rsplit("|", 1)[0] for key in records}),
    "records": records,
}, sort_keys=True))
'''


def _run_inventory(root: Path) -> dict:
    completed = subprocess.run(
        [sys.executable, "-c", _INVENTORY],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
        timeout=1800,
    )
    return json.loads(completed.stdout.splitlines()[-1])


def test_fresh_migration_reference_inventory_by_source_rail_and_engine(tmp_path):
    archive_path = tmp_path / "base.tar"
    base_root = tmp_path / "base"
    base_root.mkdir()
    with archive_path.open("wb") as archive_file:
        subprocess.run(
            ["git", "archive", BASE_SHA],
            cwd=REPO_ROOT,
            stdout=archive_file,
            check=True,
        )
    with tarfile.open(archive_path) as archive:
        archive.extractall(base_root)

    before = _run_inventory(base_root)
    after = _run_inventory(REPO_ROOT)
    before_records = before["records"]
    after_records = after["records"]
    keys = sorted(set(before_records) | set(after_records))
    by_source_rail_engine = {}
    changes = []
    for key in keys:
        old = before_records.get(key)
        new = after_records.get(key)
        sample = new or old
        group = (sample["source"], sample["rail"], key.rsplit("|", 1)[1])
        summary = by_source_rail_engine.setdefault(
            group,
            {"rows": 0, "reference_values_moved": 0, "flags_added": 0,
             "flags_removed": 0, "numeric_references_gained": 0,
             "numeric_references_lost": 0},
        )
        summary["rows"] += 1
        old_value = None if old is None else old.get("value")
        new_value = None if new is None else new.get("value")
        old_flags = set() if old is None else set(old.get("flags") or ())
        new_flags = set() if new is None else set(new.get("flags") or ())
        if old_value != new_value:
            summary["reference_values_moved"] += 1
        summary["flags_added"] += len(new_flags - old_flags)
        summary["flags_removed"] += len(old_flags - new_flags)
        if old is not None and new is not None:
            old_reference = bool(old.get("has_numeric_reference"))
            new_reference = bool(new.get("has_numeric_reference"))
            summary["numeric_references_gained"] += int(
                not old_reference and new_reference
            )
            summary["numeric_references_lost"] += int(
                old_reference and not new_reference
            )
        if old != new:
            changes.append(
                {
                    "key": key,
                    "cause": "marked-liquid JANAF reference conversion changed",
                    "before": old,
                    "after": new,
                }
            )

    assert before["observation_count"] == after["observation_count"]
    assert before["observation_id_sha256"] == after["observation_id_sha256"]
    assert (
        before["observation_content_sha256"]
        == after["observation_content_sha256"]
    )
    print(
        "FRESH_MIGRATION_INVENTORY "
        + json.dumps(
            {
                "before_observations": before["observation_count"],
                "after_observations": after["observation_count"],
                "observation_content_sha256": after[
                    "observation_content_sha256"
                ],
                "migrated_observation_content_equal": (
                    before["observation_content_sha256"]
                    == after["observation_content_sha256"]
                ),
                "eligible_before": before["eligible_observations"],
                "eligible_after": after["eligible_observations"],
                "source_rail_engine": [
                    {"source": key[0], "rail": key[1], "engine": key[2], **value}
                    for key, value in sorted(by_source_rail_engine.items())
                ],
                "changed_rows": changes,
            },
            sort_keys=True,
        )
    )
