#!/usr/bin/env python3
"""Check compilation comparison pins against a scorer sidecar."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping
import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from simulator.battery.compilation_tier import _load_compilation_comparison_rows
from simulator.battery.pins import (
    PIN_COMPILATION_CHANNEL_ENGINES,
    _UNATTRIBUTED_PIN_COUNT_FIELD,
    load_pins,
    pin_failures,
)
from simulator.battery.reality_panel import (
    _build_identity_resolver,
    _load_reality_panel_observation_index,
)
from simulator.battery.score import load_residuals_jsonl


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--residuals",
        type=Path,
        default=Path.home()
        / "repos"
        / "ci-jobs"
        / "score-run"
        / "data"
        / "battery"
        / "residuals.jsonl",
        help="score output whose sibling compilation-comparisons.jsonl is checked",
    )
    parser.add_argument("--sidecar", type=Path, default=None)
    parser.add_argument(
        "--pins",
        type=Path,
        default=ROOT / "data" / "battery" / "pins.yaml",
    )
    args = parser.parse_args(argv)

    if not args.residuals.is_file():
        parser.error(f"residuals file does not exist: {args.residuals}")
    sidecar = args.sidecar or args.residuals.with_name(
        "compilation-comparisons.jsonl"
    )
    if not sidecar.is_file():
        parser.error(f"compilation comparison sidecar does not exist: {sidecar}")

    loaded = load_pins(args.pins)
    comparison_rows = _load_compilation_comparison_rows(sidecar)
    residual_rows = tuple(load_residuals_jsonl(args.residuals))
    live_keys = {
        str(row.get("key"))
        for row in residual_rows
        if isinstance(row, Mapping) and isinstance(row.get("key"), str)
    }
    observations, identity_index = _load_reality_panel_observation_index(ROOT)
    resolver = _build_identity_resolver(
        observations,
        comparison_rows=comparison_rows,
        identity_index=identity_index,
    )
    compilation_channels = {
        channel.value for channel in PIN_COMPILATION_CHANNEL_ENGINES
    }
    # Keep unresolved pins in the totals; pin_failures strips their details
    # through this same catalog-backed resolver.
    pins = tuple(
        record
        for record in loaded["pin_band_records"]
        if not record.tombstone
        and record.centre is not None
        and record.pin_band_value is not None
        and (
            record.key.rsplit("::", 1)[-1] in compilation_channels
            or resolver.source_class(record) != "public"
            or bool({record.key, *record.aliases, record.old_key} & live_keys)
        )
    )
    comparisons: list[dict[str, str]] = []
    failures = pin_failures(
        residual_rows,
        pins,
        compilation_comparisons=comparison_rows,
        catalog=observations,
        resolver=resolver,
        comparisons=comparisons,
    )
    in_band = [row for row in comparisons if row.get("within_pin_band") == "true"]
    out_of_band = [
        row for row in comparisons if row.get("within_pin_band") == "false"
    ]
    unbanded = [
        row
        for row in comparisons
        if row.get("within_pin_band") not in {"true", "false"}
    ]
    held_out = [row for row in failures if row["reason"] == "held_out_panel_pin"]
    unmapped = [row for row in failures if row["reason"] == "unmapped_pin_channel"]
    absent = [
        row
        for row in failures
        if row["reason"] == "no_compilation_comparison_for_reference"
    ]
    outside_failures = [
        row for row in failures if row["reason"] == "outside_pin_band"
    ]
    unmatched = [
        row
        for row in failures
        if row["reason"] not in {"outside_pin_band", "held_out_panel_pin"}
    ]
    unmatched_by_reason: Counter[str] = Counter()
    for row in unmatched:
        unmatched_by_reason[str(row["reason"])] += int(
            row.get(_UNATTRIBUTED_PIN_COUNT_FIELD) or 1
        )
    if unbanded:
        unmatched_by_reason["unbanded_comparison"] += len(unbanded)
    unbanded_count = unmatched_by_reason["unbanded_comparison"]
    unmatched_count = sum(unmatched_by_reason.values())
    held_out_count = sum(
        int(row.get(_UNATTRIBUTED_PIN_COUNT_FIELD) or 1) for row in held_out
    )
    unmapped_count = sum(
        int(row.get(_UNATTRIBUTED_PIN_COUNT_FIELD) or 1) for row in unmapped
    )
    absent_count = sum(
        int(row.get(_UNATTRIBUTED_PIN_COUNT_FIELD) or 1) for row in absent
    )
    outside_failures.sort(
        key=lambda row: Decimal(str(row.get("delta") or "0")),
        reverse=True,
    )

    print(f"residuals={args.residuals}")
    print(f"sidecar={sidecar}")
    print(
        f"pins_total={len(in_band) + len(out_of_band) + unmatched_count + held_out_count} "
        f"matched={len(in_band) + len(out_of_band)} "
        f"in_band={len(in_band)} outside_band={len(out_of_band)} "
        f"unmatched={unmatched_count} unbanded={unbanded_count} "
        f"held_out={held_out_count} unmapped={unmapped_count} "
        f"absent={absent_count}"
    )
    print(
        "unmatched_by_reason: "
        + json.dumps(dict(sorted(unmatched_by_reason.items())), sort_keys=True)
    )
    print(f"held_out_by_reason: {{\"held_out_panel_pin\": {held_out_count}}}")
    print("outside_band_worst_20:")
    for row in outside_failures[:20]:
        print(json.dumps(row, sort_keys=True, ensure_ascii=False))
    print("unmapped:")
    for row in unmapped:
        print(json.dumps(row, sort_keys=True, ensure_ascii=False))
    print("absent:")
    for row in absent:
        print(json.dumps(row, sort_keys=True, ensure_ascii=False))
    return int(bool(unmatched_count or outside_failures))


if __name__ == "__main__":
    raise SystemExit(main())
