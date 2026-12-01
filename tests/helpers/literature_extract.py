from collections.abc import Mapping
from pathlib import Path
import subprocess
from typing import Any

import yaml


GREEN_EXTRACT_BASE = "0ef47e3c09508b4b7a04e2fa09ac8098f77fafca"


def find_context_row(
    document: Mapping[str, Any], observation_id: str
) -> Mapping[str, Any]:
    return next(
        row
        for species in document["species"].values()
        for row in species.get("context", [])
        if row.get("observation_id") == observation_id
    )


def assert_measured_values_match_green(
    document: Mapping[str, Any],
    *,
    extract_path: Path,
    root: Path,
    observation_ids: set[str],
) -> None:
    relative_path = extract_path.relative_to(root).as_posix()
    baseline_text = subprocess.run(
        ["git", "show", f"{GREEN_EXTRACT_BASE}:{relative_path}"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    baseline = yaml.safe_load(baseline_text)

    def values_by_id(source: Mapping[str, Any]) -> dict[str, Any]:
        rows = {
            str(row["observation_id"]): row["values"]
            for species in source["species"].values()
            for row_type in ("observations", "context")
            for row in species.get(row_type, [])
            if row.get("observation_id")
            and isinstance(row.get("values"), Mapping)
        }
        return rows

    current_values = values_by_id(document)
    baseline_values = values_by_id(baseline)
    assert observation_ids <= current_values.keys()
    assert observation_ids <= baseline_values.keys()
    for observation_id in sorted(observation_ids):
        assert current_values[observation_id] == baseline_values[observation_id], (
            f"measured values changed from green for {observation_id}"
        )
