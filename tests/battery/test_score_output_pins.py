"""Byte pins for the scorer's residual JSONL, summary JSON, and report Markdown.

The fixture is ``tests.battery.test_score._streaming_score_fixture``, the
existing small in-memory scoring set. Engines are not dispatched:
``_compile_residual_with_lineage`` returns those fixture residuals.

Direct path: ``score_store``, ``write_residuals_jsonl``,
``write_headline_summary_json``, ``render_score_report``.
Streamed path: ``_score_store_to_jsonl``,
``_write_headline_summary_from_accumulator_json``,
``_render_score_report_from_payloads_legacy``.
Serialized-row path: ``write_headline_summary_from_payloads_json``,
``render_score_report_from_payloads``. That writer is a separate entry
with its own prose and decimal text, so it has its own pins.

No clock, host, or absolute path is rewritten. The fixture hostname is the
literal ``test`` from the fixture's ``ScoreContext``, not this machine. A
fixed test store stamp keeps the pins independent of corpus regeneration while
covering stamp serialization; live stamp derivation has its own test in
``tests.battery.test_score``.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import wait
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery.enums import (
    AdmissionStatus,
    Engine,
    EvidenceClass,
    Phase,
    Quantity,
    Rail,
    ResidualStatus,
)
from simulator.battery.identity import State
from simulator.battery.records import CandidateRequest, Species, Value
import simulator.battery.score as score_mod
from tests.battery import factories as F
from tests.battery.test_score import _predict, _streaming_score_fixture

HEADING = "# Battery score report (schema v2.1)"
FIXTURE_STORE_STAMP = {
    "experiments": 7001,
    "hard_issues": 1685,
    "kind": "battery_store_stamp",
    "observations": 186648,
    "queue": 124428,
    "revision": "2043bca61",
    "rows_in": 91208,
    "works": 785,
}
_CERTIFIED_COUNT_FIELD = re.compile(r'(?m)^[ \t]*"n_certified":\s*\d+,\n')


def _without_certified_counts(text: str) -> str:
    """Keep prior byte pins focused on report content outside inserted tables."""

    text = _CERTIFIED_COUNT_FIELD.sub("", text)
    census_heading = "## Eligibility conjunct failure census"
    if census_heading in text:
        before, _separator, after = text.partition(census_heading)
        next_headings = ("## Measured tier", "## Per rail × engine headline")
        next_heading = min(
            (heading for heading in next_headings if heading in after),
            key=after.index,
            default=None,
        )
        if next_heading is None:
            text = before
        else:
            _census, _separator, remainder = after.partition(next_heading)
            text = before + next_heading + remainder
    lines = text.splitlines(keepends=True)
    output: list[str] = []
    removed_columns: set[int] = set()
    for line in lines:
        if not line.startswith("|"):
            removed_columns = set()
            output.append(line)
            continue
        cells = line.split("|")
        labels = {cell.strip(): index for index, cell in enumerate(cells)}
        if "n certified" in labels:
            removed_columns = {
                labels[label]
                for label in (
                    "n certified",
                    "unique observations",
                    "unique source_ids",
                    "flag classes",
                    "top 3 flag classes",
                )
                if label in labels
            }
            if "numeric events" in labels:
                cells[labels["numeric events"]] = " n "
        if removed_columns:
            cells = [cell for index, cell in enumerate(cells) if index not in removed_columns]
        output.append("|".join(cells))
    return "".join(output)


def _without_reality_panels(text: str) -> str:
    payload = json.loads(text)
    payload.pop("reality_panels", None)
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n"


def _expected_fixture_certified_counts() -> tuple[
    dict[tuple[str, str], int], dict[tuple[str, str, str], int]
]:
    context, engine, fixture_residuals, _candidates = _streaming_score_fixture()
    certified = {
        residual.reference
        for residual in score_mod._measured_residuals(
            tuple(fixture_residuals.values()),
            context,
            include_engine_out_of_band=True,
        )
        if residual.numeric is not None and residual.rail is not None
    }
    # Empty thermochemistry routes now reach the writer. They are numeric
    # membership of the all-numeric tier and are not measured-certified.
    numeric = [
        residual
        for residual in fixture_residuals.values()
        if residual.numeric is not None and residual.rail is not None
    ]
    aggregate_counts = {
        (rail.value, engine.value): sum(
            residual.rail is rail and residual.reference in certified
            for residual in numeric
        )
        for rail in Rail
    }
    source_keys = {
        (
            residual.rail.value,
            engine.value,
            context.observations[residual.reference].source_id
            or residual.reference,
        )
        for residual in numeric
    }
    source_counts = {
        key: sum(
            (
                residual.rail.value,
                engine.value,
                context.observations[residual.reference].source_id
                or residual.reference,
            )
            == key
            and residual.reference in certified
            for residual in numeric
        )
        for key in source_keys
    }
    return aggregate_counts, source_counts


def _summary_certified_counts(
    text: str,
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str, str], int]]:
    payload = json.loads(text)
    records = payload.get("records")
    assert isinstance(records, list)
    all_numeric = [
        record
        for record in records
        if isinstance(record, dict) and record.get("tier") == "all_numeric"
    ]
    assert all_numeric, "summary omitted all-numeric records"
    aggregate_counts: dict[tuple[str, str], int] = {}
    source_counts: dict[tuple[str, str, str], int] = {}
    for record in all_numeric:
        assert "n_certified" in record, (
            "all-numeric summary schema omitted certified count"
        )
        aggregate_key = (record["rail"], record["engine"])
        aggregate_counts[aggregate_key] = record["n_certified"]
        sources = record.get("sources")
        assert isinstance(sources, list), "all-numeric summary schema omitted sources"
        for source in sources:
            assert "n_certified" in source, (
                "source summary schema omitted certified count"
            )
            source_key = (*aggregate_key, source["source_id"])
            source_counts[source_key] = source["n_certified"]
    return aggregate_counts, source_counts


def _report_certified_counts(
    text: str,
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str, str], int]]:
    section = text.split("## All-numeric tier", 1)[1].split("\n## ", 1)[0]
    lines = section.splitlines()
    header_index = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("|") and "n certified" in line
    )
    table_lines = []
    for line in lines[header_index:]:
        if not line.startswith("|"):
            break
        table_lines.append(line)
    header = [cell.strip() for cell in table_lines[0].split("|")[1:-1]]
    assert "n certified" in header, (
        "all-numeric report schema omitted certified column"
    )
    rail_column = header.index("rail")
    engine_column = header.index("engine")
    certified_column = header.index("n certified")
    sources_column = header.index("sources")
    aggregate_counts: dict[tuple[str, str], int] = {}
    source_counts: dict[tuple[str, str, str], int] = {}
    source_pattern = re.compile(r"([^(),]+)\(n=\d+,cert=(\d+),flag=\d+\)")
    for line in table_lines[2:]:
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        aggregate_key = (cells[rail_column], cells[engine_column])
        aggregate_counts[aggregate_key] = int(cells[certified_column])
        for source_id, count in source_pattern.findall(cells[sources_column]):
            source_counts[(*aggregate_key, source_id.strip())] = int(count)
    assert aggregate_counts, "all-numeric report omitted aggregate rows"
    return aggregate_counts, source_counts


def _assert_certified_counts_match_fixture(
    actual: tuple[dict[tuple[str, str], int], dict[tuple[str, str, str], int]],
    expected: tuple[dict[tuple[str, str], int], dict[tuple[str, str, str], int]],
) -> None:
    assert actual[0] == expected[0], (
        "aggregate certified counts differ from fixture membership"
    )
    assert actual[1] == expected[1], (
        "source certified counts differ from fixture membership"
    )


# Empty thermochemistry routes reach the writer. This fixture stubs compile,
# so those rows are the authored residuals, not an engine result.
PIN_RESIDUAL_JSONL = """\
{"experiments":7001,"hard_issues":1685,"kind":"battery_store_stamp","observations":186648,"queue":124428,"revision":"2043bca61","rows_in":91208,"works":785}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-00::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"0"},"rail":"thermochemistry","reference":"fixture-derived-00","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-01::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"0"},"rail":"thermochemistry","reference":"fixture-derived-01","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-02::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"0"},"rail":"thermochemistry","reference":"fixture-derived-02","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-03::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"1"},"rail":"thermochemistry","reference":"fixture-derived-03","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-04::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"1"},"rail":"thermochemistry","reference":"fixture-derived-04","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-05::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"2"},"rail":"thermochemistry","reference":"fixture-derived-05","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-06::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"2"},"rail":"thermochemistry","reference":"fixture-derived-06","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-07::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"3"},"rail":"thermochemistry","reference":"fixture-derived-07","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-08::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"4"},"rail":"thermochemistry","reference":"fixture-derived-08","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-derived-09::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"50"},"rail":"thermochemistry","reference":"fixture-derived-09","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-no-band::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"7"},"rail":"thermochemistry","reference":"fixture-no-band","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-non-dex-dimensionless-band::internal-analytical","notices":[],"numeric":{"decision_band":{"band_basis":"derived_scatter","rule":"printed_1sigma: source-printed uncertainty","unit":"dimensionless","value":"0.231"},"operation":"absolute","unit":"dimensionless","value":"3"},"rail":"thermochemistry","reference":"fixture-non-dex-dimensionless-band","score_eligible":false,"source_relation":"unknown","status":"match"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-printed::internal-analytical","notices":[],"numeric":{"decision_band":{"band_basis":"derived_scatter","rule":"printed_1sigma: source-printed uncertainty","unit":"kJ_per_declared_mol_basis","value":"2"},"operation":"absolute","unit":"kJ_per_declared_mol_basis","value":"1"},"rail":"thermochemistry","reference":"fixture-printed","score_eligible":false,"source_relation":"unknown","status":"match"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-scaled-max-first::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"J_per_declared_mol_basis_per_K","value":"0.24"},"rail":"thermochemistry","reference":"fixture-scaled-max-first","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-scaled-max-second::internal-analytical","notices":[],"numeric":{"operation":"absolute","unit":"J_per_declared_mol_basis_per_K","value":"-0.24"},"rail":"thermochemistry","reference":"fixture-scaled-max-second","score_eligible":false,"source_relation":"unknown","status":"no_band"}
{"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-measured-refusal::internal-analytical","notices":[],"rail":"vapour","reference":"fixture-measured-refusal","refusal":{"check_refs":[],"detail":{"reason":"fixture_unavailable"},"reason":"unsupported"},"score_eligible":false,"source_relation":"unknown","status":"refused"}
{"candidate":"fixture-vapour-candidate","candidate_observation":{"admission":{"decided_by":{"date":"2026-09-13","evidence":{"page":1,"table":"I"},"worker":"test"},"reason":"canonical","status":"admitted"},"derivation":{"inputs":["raw-1"],"output_unit":"Pa","parameters":[],"references":[],"relation":"model"},"derived_from":["raw-1"],"evidence":{"class":{"tag":"value","value":"model_derived"},"model":"gibbs-duhem"},"experiment_id":"exp-1","identity":{"composition":{"reason":"pure-component p_sat","tag":"not_applicable"},"exposure":{"reason":"pure-component p_sat","tag":"not_applicable"},"fO2_Pa":{"reason":"pure-component p_sat","tag":"not_applicable"},"formation_elements":{"reason":"pure-component p_sat","tag":"not_applicable"},"per":{"reason":"pure-component p_sat","tag":"not_applicable"},"quantity":{"tag":"value","value":"p_sat"},"reaction":{"reason":"pure-component p_sat","tag":"not_applicable"},"reference_state":{"reason":"pure-component p_sat","tag":"not_applicable"},"reservoir":{"tag":"value","value":{"charge":{"tag":"value","value":0},"formula":"Na","phase":{"tag":"value","value":"l"}}},"sample_mass_kg":{"reason":"pure-component p_sat","tag":"not_applicable"},"species":{"charge":{"tag":"value","value":0},"formula":"Na","phase":{"tag":"value","value":"g"}},"standard_pressure_Pa":{"reason":"pure-component p_sat","tag":"not_applicable"},"subtype":{"reason":"pure-component p_sat","tag":"not_applicable"},"sweep_gas":{"reason":"pure-component p_sat","tag":"not_applicable"},"temperature_K":{"tag":"value","value":"1156"},"total_pressure_Pa":{"reason":"pure-component p_sat","tag":"not_applicable"},"wall":{"reason":"pure-component p_sat","tag":"not_applicable"}},"locator":{"page":1,"table":"I"},"notices":[],"observation_id":"fixture-vapour-candidate","point_conditions":{"temperature_K":{"locator":{"page":1,"table":"I"},"state":{"tag":"value","value":"1156"}}},"read_from":"pdf-1","source_id":"work-1","uncertainty":{"kind":"none"},"value":{"approximate":false,"kind":"point","point":"0.6"}},"exclusions":[],"execution":{"state":"not_probed"},"key":"fixture::fixture-measured-vapour::internal-analytical","notices":[],"numeric":{"decision_band":{"band_basis":"derived_scatter","rule":"measured fixture band","unit":"dimensionless","value":"1"},"operation":"dex","unit":"dimensionless","value":"0.5"},"rail":"vapour","reference":"fixture-measured-vapour","score_eligible":true,"source_relation":"unknown","status":"match"}
"""

# Empty thermochemistry routes reach the writer. Certified-count columns
# are stripped before comparison.
PIN_SUMMARY_JSON = """\
{
  "assumed_band": {
    "label": "assumed band — literature method precision; confidence not stated",
    "records": [],
    "refusal_counts": {}
  },
  "kind": "battery_headline_summary",
  "records": [
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "redox",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {
        "unflagged": 15
      },
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [
        {
          "iqr": "0.24000",
          "label": "absolute (J_per_declared_mol_basis_per_K)",
          "median": "0.000",
          "median_abs": "0.240",
          "n": 2,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "0.240",
          "unit": "J_per_declared_mol_basis_per_K"
        },
        {
          "iqr": null,
          "label": "absolute (dimensionless)",
          "median": "3",
          "median_abs": "3",
          "n": 1,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "3",
          "unit": "dimensionless"
        },
        {
          "iqr": "2.50",
          "label": "absolute (kJ_per_declared_mol_basis)",
          "median": "1.5",
          "median_abs": "1.5",
          "n": 12,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "14.67707963685782644757773530",
          "unit": "kJ_per_declared_mol_basis"
        }
      ],
      "n": 15,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 2,
      "n_no_band": 13,
      "n_score_eligible": 0,
      "rail": "thermochemistry",
      "rms_dex": null,
      "sources": [
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 14,
          "source_id": "nist-janaf-4th"
        },
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 1,
          "source_id": "other-compilation"
        }
      ],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {
        "unflagged": 1
      },
      "iqr_dex": null,
      "median_abs_dex": "0.5",
      "median_dex": "0.5",
      "metric_strata": [
        {
          "iqr": null,
          "label": "dex",
          "median": "0.5",
          "median_abs": "0.5",
          "n": 1,
          "operation": "dex",
          "quantity": "quantity_unknown",
          "rms": "0.5",
          "unit": "dimensionless"
        }
      ],
      "n": 1,
      "n_dex": 1,
      "n_flagged": 0,
      "n_inside_band": 1,
      "n_no_band": 0,
      "n_score_eligible": 1,
      "rail": "vapour",
      "rms_dex": "0.5",
      "sources": [
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 1,
          "source_id": "work-1"
        }
      ],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "redox",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "thermochemistry",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": "1",
      "data_scatter_ratio": "0.5",
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": 1.0,
      "match_rate_label": "band membership",
      "median_abs_dex": "0.5",
      "median_dex": "0.5",
      "n": 1,
      "n_candidates": 2,
      "n_definitional": 0,
      "n_eligible_references": 2,
      "n_inside_band": 1,
      "n_match": 1,
      "n_no_band": 0,
      "n_refused": 1,
      "n_score_eligible": 1,
      "n_scored": 1,
      "rail": "vapour",
      "rms_dex": "0.5",
      "rms_over_band": "0.5",
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "redox",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [
        {
          "band_derived_n": null,
          "band_kind": "no_band",
          "band_value": [],
          "bias_to_scatter_ratio": null,
          "engine": "internal-analytical",
          "family": "compilations-janaf",
          "mad": "0.240",
          "match_count": 0,
          "max_abs_residual": "0.240",
          "mismatch_count": 0,
          "n": 2,
          "no_band_count": 2,
          "no_band_reason": null,
          "quantity": "S",
          "relation": "unknown",
          "signed_median_residual": "0.000",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": "J_per_declared_mol_basis_per_K"
        },
        {
          "band_derived_n": null,
          "band_kind": "printed_1sigma",
          "band_value": [
            "0.231",
            "2"
          ],
          "bias_to_scatter_ratio": "1",
          "engine": "internal-analytical",
          "family": "compilations-janaf",
          "mad": "1.5",
          "match_count": 2,
          "max_abs_residual": "50",
          "mismatch_count": 0,
          "n": 12,
          "no_band_count": 10,
          "no_band_reason": null,
          "quantity": "delta_fG",
          "relation": "unknown",
          "signed_median_residual": "1.5",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": [
            "dimensionless",
            "kJ_per_declared_mol_basis"
          ]
        },
        {
          "band_derived_n": null,
          "band_kind": "no_band",
          "band_value": [],
          "bias_to_scatter_ratio": null,
          "engine": "internal-analytical",
          "family": "compilations-other",
          "mad": "0",
          "match_count": 0,
          "max_abs_residual": "7",
          "mismatch_count": 0,
          "n": 1,
          "no_band_count": 1,
          "no_band_reason": null,
          "quantity": "delta_fG",
          "relation": "unknown",
          "signed_median_residual": "7",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": "kJ_per_declared_mol_basis"
        }
      ],
      "engine": "internal-analytical",
      "match_rate": 1.0,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 15,
      "n_candidates": 15,
      "n_definitional": 0,
      "n_eligible_references": 15,
      "n_inside_band": 2,
      "n_match": 2,
      "n_no_band": 13,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 15,
      "rail": "thermochemistry",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "vapour",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_eligible_references": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    }
  ],
  "schema_version": "v1",
  "store": {
    "experiments": 7001,
    "hard_issues": 1685,
    "kind": "battery_store_stamp",
    "observations": 186648,
    "queue": 124428,
    "revision": "2043bca61",
    "rows_in": 91208,
    "works": 785
  }
}
"""

# Empty thermochemistry routes reach the writer. This fixture stubs
# compile, so those rows are the authored residuals, not engine output.
PIN_REPORT = """\
# Battery score report (schema v2.1)

Generated only. Pins are an independent baseline and are never
re-centred from these residuals. Refusals are diagnostics, never hidden.
The measured tier keeps numeric rows visible; its headline reports
n, n inside band, RMS dex, signed and absolute median dex, band width,
RMS/band, and score_eligible separately. The compilation tier is beside
it and is never added to it. Match rate is banded rows only.

Hostname: `test`.

This report measured store `2043bca61`: 91208 rows in, 186648 observations, 785 works, 7001 experiments, queue 124428, 1685 hard issues.

Engines: internal-analytical.

## Live candidate census

Comparison candidates are measured rows admitted or pending.
Admitted is split from pending. Counts are observations, not
residuals, so they are not multiplied by the engine set.
A vapour candidate is only `p_sat`, `p_partial`, or `p_reference`.

| rail | candidates | admitted | pending | points |
|---|---:|---:|---:|---:|
| vapour | 2 | 2 | 0 | 2 |
| melt_activity | 0 | 0 | 0 | 0 |
| thermochemistry | 0 | 0 | 0 | 0 |
| SiO_evolution | 0 | 0 | 0 | 0 |
| pyrolysis_yield | 0 | 0 | 0 | 0 |
| wall_deposition | 0 | 0 | 0 | 0 |
| redox | 0 | 0 | 0 | 0 |
| alkali_shuttle | 0 | 0 | 0 | 0 |
| residue_composition | 0 | 0 | 0 | 0 |

### No headline rail

These quantities are not vapour candidates and not SiO_evolution
candidates. The reason is the refusal, not a borrowed rail.

| reason | candidates | admitted | pending | points |
|---|---:|---:|---:|---:|
| (none) | 0 | 0 | 0 | 0 |

## All-numeric tier

Co-equal descriptive headline (A) over every priced residual, certified and flagged. Every rail × engine cell is printed, n = 0 included. Dex statistics use DEX residuals only; every other metric stays in its own quantity / operation / unit stratum below and is never labelled dex. n certified is the measured (B) membership decision, consumed rather than recomputed. Does not change the measured/certified table.

| rail | engine | numeric events | unique observations | unique source_ids | n certified | n flagged | n dex | median dex | IQR dex | top 3 flag classes | sources |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| SiO_evolution | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| alkali_shuttle | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| melt_activity | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| pyrolysis_yield | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| redox | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| residue_composition | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| thermochemistry | internal-analytical | 15 | 15 | 2 | 0 | 0 | 0 | — | — | — | nist-janaf-4th(n=14,cert=0,flag=0), other-compilation(n=1,cert=0,flag=0) |
| vapour | internal-analytical | 1 | 1 | 1 | 1 | 0 | 1 | 0.5 | — | — | work-1(n=1,cert=1,flag=0) |
| wall_deposition | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |

### All-numeric metric strata

| rail | engine | quantity | metric | n | median | IQR |
|---|---|---|---|---:|---:|---:|
| thermochemistry | internal-analytical | quantity_unknown | absolute (J_per_declared_mol_basis_per_K) | 2 | 0.000 | 0.24000 |
| thermochemistry | internal-analytical | quantity_unknown | absolute (dimensionless) | 1 | 3 | — |
| thermochemistry | internal-analytical | quantity_unknown | absolute (kJ_per_declared_mol_basis) | 12 | 1.5 | 2.50 |
| vapour | internal-analytical | quantity_unknown | dex | 1 | 0.5 | — |

## Eligibility conjunct failure census

Numeric residual events and unique observations where each current score_eligible conjunct is false. First failure follows the declared conjunct order; those event counts sum to numeric events minus eligible events.

| rail | engine | first failing conjunct | first failing events | conjunct | failure events | unique observations |
|---|---|---|---:|---|---:|---:|
| thermochemistry | internal-analytical | — | 0 | status_match_or_mismatch | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | finite_numeric_point_endpoints | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | valid_metric_domain | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | reference_measured_evidence | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | admission_admitted | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | extract_review_permits_use | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | validity_gates_pass | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | identity_equal | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | source_relation_not_same_input | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | candidate_engine_prediction_authority_allowed | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | no_blocking_qualification | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | selected_independent_lineage_level | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | not_flagged_stratum | 0 | 0 |
| vapour | internal-analytical | — | 0 | status_match_or_mismatch | 0 | 0 |
| vapour | internal-analytical | — | 0 | finite_numeric_point_endpoints | 0 | 0 |
| vapour | internal-analytical | — | 0 | valid_metric_domain | 0 | 0 |
| vapour | internal-analytical | — | 0 | reference_measured_evidence | 0 | 0 |
| vapour | internal-analytical | — | 0 | admission_admitted | 0 | 0 |
| vapour | internal-analytical | — | 0 | extract_review_permits_use | 0 | 0 |
| vapour | internal-analytical | — | 0 | validity_gates_pass | 0 | 0 |
| vapour | internal-analytical | — | 0 | identity_equal | 0 | 0 |
| vapour | internal-analytical | — | 0 | source_relation_not_same_input | 0 | 0 |
| vapour | internal-analytical | — | 0 | candidate_engine_prediction_authority_allowed | 0 | 0 |
| vapour | internal-analytical | — | 0 | no_blocking_qualification | 0 | 0 |
| vapour | internal-analytical | — | 0 | selected_independent_lineage_level | 0 | 0 |
| vapour | internal-analytical | — | 0 | not_flagged_stratum | 0 | 0 |

## Measured tier

Numeric measured rows stay visible. score_eligible and inside-band counts are reported separately. Compilation rows are not in this table.

| rail | engine | population / source relation | n candidates | n refused | n definitional | n scored | n score eligible | n inside band | RMS dex | median dex | median abs dex | band width dex | RMS/band | n no band | match rate |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| SiO_evolution | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| alkali_shuttle | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| melt_activity | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| pyrolysis_yield | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| redox | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| residue_composition | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| thermochemistry | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| vapour | internal-analytical | — | 2 | 1 | 0 | 1 | 1 | 1 | 0.5 | 0.5 | 0.5 | 1 | 0.5 | 0 | 1.000 |
| wall_deposition | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |

## Flagged strata

These numeric diagnostics carry an explicit source or apparatus flag. Flagged rows do not derive measurement bands or enter unflagged headlines. Cell-material-inferred residuals are still judged against the band; other flag kinds retain their existing scoring rules. A row carrying both flags appears in both strata.

| stratum | rail | engine | n | median dex | RMS dex |
|---|---|---|---:|---:|---:|
| (none) | — | — | 0 | — | — |

## Condition hull per rail × engine

Min–max of the stored (T, P, composition) of the numeric rows behind each per rail × engine statistic: the measured and compilation headlines (the n scored column) and each flagged stratum (its n). T and total pressure are the reference row's own (a compilation cell's printed T); composition is the row's stated composition per amount basis. Nothing is filled in: bracketed counts are rows carrying a value. Total P is the stored total pressure only; a table's standard-state pressure (standard_pressure_Pa) is not a total pressure and is not shown. A compilation row pools every compilation table on that rail × engine, so its T span is not one table's window. Six significant figures. Presentation only; no residual or statistic reads this table.

| tier / stratum | rail | engine | n | T K (n) | total P Pa (n) | composition (n) |
|---|---|---|---:|---|---|---|
| measured | vapour | internal-analytical | 1 | 1156 (1) | — (0) | — (0) |
| compilation | thermochemistry | internal-analytical | 15 | 298.15 (15) | — (0) | — (0) |

## Compilation tier

Compilation comparisons: assessed tables and quoted rows stored
under a compilation. Not part of the measured tier and not added
to it. Same-source residuals measure implementation fidelity, not
independent physics; the engine coefficients resolve to this
compilation (JANAF-4th refit versus JANAF; NASA CEA thermo.inp
versus the Glenn coefficient database). Pending admission is
unchanged. Printed uncertainty is the reference observation's
uncertainty (often none on a grid). Otherwise, exact-alignment
source scatter sets a 95% ticket line; membership is tested around
zero: |residual| ≤ ticket line.

| compilation | rail | engine | relation | quantity | unit | n | signed median residual | MAD | bias-to-scatter ratio | max |residual| | median abs residual | RMS residual | band value | band kind | band source n | no-band reason | in-band | out-of-band | n no band | n same-source |
|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| compilations-janaf | thermochemistry | internal-analytical | unknown | S | J_per_declared_mol_basis_per_K | 2 | 0.000 | 0.240 | — | 0.240 | 0.240 | 0.240 | — | no_band | — | — | no_band in-band=0 | no_band out-of-band=0 | 2 | 0 |
| compilations-janaf | thermochemistry | internal-analytical | unknown | delta_fG | dimensionless | 1 | 3 | 0 | — | 3 | 3 | 3 | 0.231 | printed_1sigma | — | — | printed_1sigma in-band=1 | printed_1sigma out-of-band=0 | 0 | 0 |
| compilations-janaf | thermochemistry | internal-analytical | unknown | delta_fG | kJ/mol | 11 | 1 | 1 | 1 | 50 | 1 | 15.18372334262760944930524278 | 2 | no_band,printed_1sigma | — | — | no_band in-band=0; printed_1sigma in-band=1 | no_band out-of-band=0; printed_1sigma out-of-band=0 | 10 | 0 |
| compilations-other | thermochemistry | internal-analytical | unknown | delta_fG | kJ/mol | 1 | 7 | 0 | — | 7 | 7 | 7 | — | no_band | — | — | no_band in-band=0 | no_band out-of-band=0 | 1 | 0 |

| engine | comparisons | definitional | refused | numeric | same-source | independent | match same-source | match independent |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| internal-analytical | 15 | 0 | 0 | 15 | 0 | 0 | 0 | 0 |

| compilation | quantity | reachable | predicted | definitional | refused | median abs residual | uncertainty |
|---|---|---:|---:|---:|---:|---:|---|
| `compilations-janaf` | `S` | 2 | 2 | 0 | 0 | 0.240 | none |
| `compilations-janaf` | `delta_fG` | 12 | 12 | 0 | 0 | 1.5 | none |
| `compilations-other` | `delta_fG` | 1 | 1 | 0 | 0 | 7 | none |


### Unrouted compilation engine pairs

Each row summarizes compilation cells skipped before engine scoring.

| engine | quantity | phase | skipped cells |
|---|---|---|---:|
| internal-analytical | S | g | 2 |
| internal-analytical | delta_fG | g | 13 |

## Refusal census

Measured tier only. Compilation refusals are in the compilation table.

| reason | n |
|---|---:|
| `unsupported:fixture_unavailable` | 1 |

## Admission

score_eligible requires canonical admission admitted. Pending rows
stay in the comparison set as diagnostics (flagged and priced when
numeric, never the empirical headline). The admission rule is unchanged.

| count | n |
|---|---:|
| comparison candidates pending | 0 |
| comparison candidates admitted | 2 |
| residuals with admission_admitted exclusion | 0 |
| residuals that die on admission alone | 0 |
| unique observations that die on admission alone | 0 |

## Notice backlog (certification projects)

| notice kind | n |
|---|---:|
| (none) | 0 |

## Internal-consistency diagnostics

species_rail_differential_ledger and gibbs_battery_residual_ledger
are internal-consistency instruments, not scoring ledgers. They do
not enter either headline tier. Compilation rows are scored in the
compilation tier above, still COMPILATION_ASSESSED, and never added
to the measured tier. Do not validate an engine against a compilation it consumes.

Diagnostic residuals in this file: 15.

## Pin failures

None.

## status_diff vs old scorers

No mapped outcome changes.

All mapped legacy keys have a v2.1 comparison slot.

## Eligible rows by source relation

d-445 counts of score_eligible rows. Unknown stays unknown and stays visible. This section does not change eligibility.

| engine | n eligible independent | n eligible unknown | n same-input pending lineage |
|---|---:|---:|---:|
| internal-analytical | 0 | 1 | 0 |

Total score_eligible rows in this breakdown: independent 0, unknown 1. Same-input pending lineage is the interim openimcc population (t-1874) and is not eligible: 0.

## Suspected calibration overlap

Diagnostic only. `SUSPECTED_CALIBRATION_OVERLAP` requires at least 10 eligible numeric residuals, a median absolute residual below 0.10 of the median decision-band half-width, and at least 0.80 of those rows inside 0.10 of their own band. Diagnostic heuristic; no physics claim. Does not change eligibility. A pair with a missing band is not flagged.

None.
"""

# Empty thermochemistry routes reach the payload writer. Certified-count columns
# are stripped before comparison.
PIN_PAYLOAD_SUMMARY_JSON = """\
{
  "assumed_band": {
    "label": "assumed band — literature method precision; confidence not stated",
    "records": [],
    "refusal_counts": {}
  },
  "kind": "battery_headline_summary",
  "records": [
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "redox",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {
        "unflagged": 15
      },
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [
        {
          "iqr": "0.2400",
          "label": "absolute (J_per_declared_mol_basis_per_K)",
          "median": "0.00",
          "median_abs": "0.24",
          "n": 2,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "0.24",
          "unit": "J_per_declared_mol_basis_per_K"
        },
        {
          "iqr": null,
          "label": "absolute (dimensionless)",
          "median": "3",
          "median_abs": "3",
          "n": 1,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "3",
          "unit": "dimensionless"
        },
        {
          "iqr": "2.50",
          "label": "absolute (kJ_per_declared_mol_basis)",
          "median": "1.5",
          "median_abs": "1.5",
          "n": 12,
          "operation": "absolute",
          "quantity": "quantity_unknown",
          "rms": "14.67707963685782644757773530",
          "unit": "kJ_per_declared_mol_basis"
        }
      ],
      "n": 15,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 2,
      "n_no_band": 13,
      "n_score_eligible": 0,
      "rail": "thermochemistry",
      "rms_dex": null,
      "sources": [
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 14,
          "source_id": "nist-janaf-4th"
        },
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 1,
          "source_id": "other-compilation"
        }
      ],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {
        "unflagged": 1
      },
      "iqr_dex": null,
      "median_abs_dex": "0.5",
      "median_dex": "0.5",
      "metric_strata": [
        {
          "iqr": null,
          "label": "dex",
          "median": "0.5",
          "median_abs": "0.5",
          "n": 1,
          "operation": "dex",
          "quantity": "quantity_unknown",
          "rms": "0.5",
          "unit": "dimensionless"
        }
      ],
      "n": 1,
      "n_dex": 1,
      "n_flagged": 0,
      "n_inside_band": 1,
      "n_no_band": 0,
      "n_score_eligible": 1,
      "rail": "vapour",
      "rms_dex": "0.5",
      "sources": [
        {
          "flag_class_counts": {},
          "n_flagged": 0,
          "n_numeric": 1,
          "source_id": "work-1"
        }
      ],
      "tier": "all_numeric"
    },
    {
      "engine": "internal-analytical",
      "flag_class_counts": {},
      "iqr_dex": null,
      "median_abs_dex": null,
      "median_dex": null,
      "metric_strata": [],
      "n": 0,
      "n_dex": 0,
      "n_flagged": 0,
      "n_inside_band": 0,
      "n_no_band": 0,
      "n_score_eligible": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "sources": [],
      "tier": "all_numeric"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "redox",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "thermochemistry",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": "1",
      "data_scatter_ratio": "0.5",
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": 1.0,
      "match_rate_label": "band membership",
      "median_abs_dex": "0.5",
      "median_dex": "0.5",
      "n": 1,
      "n_candidates": 2,
      "n_definitional": 0,
      "n_inside_band": 1,
      "n_match": 1,
      "n_no_band": 0,
      "n_refused": 1,
      "n_score_eligible": 1,
      "n_scored": 1,
      "rail": "vapour",
      "rms_dex": "0.5",
      "rms_over_band": "0.5",
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "measured"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "SiO_evolution",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "alkali_shuttle",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "melt_activity",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "pyrolysis_yield",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "redox",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "residue_composition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [
        {
          "band_derived_n": null,
          "band_kind": "no_band",
          "band_value": [],
          "bias_to_scatter_ratio": null,
          "engine": "internal-analytical",
          "family": "compilations-janaf",
          "mad": "0.24",
          "match_count": 0,
          "max_abs_residual": "0.24",
          "mismatch_count": 0,
          "n": 2,
          "no_band_count": 2,
          "no_band_reason": null,
          "quantity": "S",
          "relation": "unknown",
          "signed_median_residual": "0.00",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": "J_per_declared_mol_basis_per_K"
        },
        {
          "band_derived_n": null,
          "band_kind": "printed_1sigma",
          "band_value": [
            "0.231",
            "2"
          ],
          "bias_to_scatter_ratio": "1",
          "engine": "internal-analytical",
          "family": "compilations-janaf",
          "mad": "1.5",
          "match_count": 2,
          "max_abs_residual": "50",
          "mismatch_count": 0,
          "n": 12,
          "no_band_count": 10,
          "no_band_reason": null,
          "quantity": "delta_fG",
          "relation": "unknown",
          "signed_median_residual": "1.5",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": [
            "dimensionless",
            "kJ_per_declared_mol_basis"
          ]
        },
        {
          "band_derived_n": null,
          "band_kind": "no_band",
          "band_value": [],
          "bias_to_scatter_ratio": null,
          "engine": "internal-analytical",
          "family": "compilations-other",
          "mad": "0",
          "match_count": 0,
          "max_abs_residual": "7",
          "mismatch_count": 0,
          "n": 1,
          "no_band_count": 1,
          "no_band_reason": null,
          "quantity": "delta_fG",
          "relation": "unknown",
          "signed_median_residual": "7",
          "tail_in_count": null,
          "tail_out_count": null,
          "unit": "kJ_per_declared_mol_basis"
        }
      ],
      "engine": "internal-analytical",
      "match_rate": 1.0,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 15,
      "n_candidates": 15,
      "n_definitional": 0,
      "n_inside_band": 2,
      "n_match": 2,
      "n_no_band": 13,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 15,
      "rail": "thermochemistry",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "vapour",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    },
    {
      "band_width_dex": null,
      "data_scatter_ratio": null,
      "decision_strata": [],
      "engine": "internal-analytical",
      "match_rate": null,
      "match_rate_label": "band membership",
      "median_abs_dex": null,
      "median_dex": null,
      "n": 0,
      "n_candidates": 0,
      "n_definitional": 0,
      "n_inside_band": 0,
      "n_match": 0,
      "n_no_band": 0,
      "n_refused": 0,
      "n_score_eligible": 0,
      "n_scored": 0,
      "rail": "wall_deposition",
      "rms_dex": null,
      "rms_over_band": null,
      "tier": "compilation"
    }
  ],
  "schema_version": "v1",
  "store": {
    "experiments": 7001,
    "hard_issues": 1685,
    "kind": "battery_store_stamp",
    "observations": 186648,
    "queue": 124428,
    "revision": "2043bca61",
    "rows_in": 91208,
    "works": 785
  }
}
"""

# Payload reports count routed-away pairs only for references present in their rows.
PIN_PAYLOAD_REPORT = """\
# Battery score report (schema v2.1)

Generated only. Pins are an independent baseline and are never
re-centred from these residuals. Refusals are diagnostics, never hidden.
Headline accuracy per rail reports numeric n, inside-band n, RMS dex,
median dex, band width, and RMS/band. Measured and compilation tiers
are separate and never summed; match rate is secondary.

Hostname: `test`.

This report measured store `2043bca61`: 91208 rows in, 186648 observations, 785 works, 7001 experiments, queue 124428, 1685 hard issues.

Engines: internal-analytical.

## All-numeric tier

Co-equal descriptive headline (A) over every priced residual, certified and flagged. Every rail × engine cell is printed, n = 0 included. Dex statistics use DEX residuals only; every other metric stays in its own quantity / operation / unit stratum below and is never labelled dex. n certified is the measured (B) membership decision, consumed rather than recomputed. Does not change the measured/certified table.

| rail | engine | numeric events | unique observations | unique source_ids | n certified | n flagged | n dex | median dex | IQR dex | top 3 flag classes | sources |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| SiO_evolution | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| alkali_shuttle | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| melt_activity | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| pyrolysis_yield | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| redox | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| residue_composition | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |
| thermochemistry | internal-analytical | 15 | 15 | 2 | 0 | 0 | 0 | — | — | — | nist-janaf-4th(n=14,cert=0,flag=0), other-compilation(n=1,cert=0,flag=0) |
| vapour | internal-analytical | 1 | 1 | 1 | 1 | 0 | 1 | 0.5 | — | — | work-1(n=1,cert=1,flag=0) |
| wall_deposition | internal-analytical | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — |

### All-numeric metric strata

| rail | engine | quantity | metric | n | median | IQR |
|---|---|---|---|---:|---:|---:|
| thermochemistry | internal-analytical | quantity_unknown | absolute (J_per_declared_mol_basis_per_K) | 2 | 0.00 | 0.2400 |
| thermochemistry | internal-analytical | quantity_unknown | absolute (dimensionless) | 1 | 3 | — |
| thermochemistry | internal-analytical | quantity_unknown | absolute (kJ_per_declared_mol_basis) | 12 | 1.5 | 2.50 |
| vapour | internal-analytical | quantity_unknown | dex | 1 | 0.5 | — |

## Eligibility conjunct failure census

Numeric residual events and unique observations where each current score_eligible conjunct is false. First failure follows the declared conjunct order; those event counts sum to numeric events minus eligible events.

| rail | engine | first failing conjunct | first failing events | conjunct | failure events | unique observations |
|---|---|---|---:|---|---:|---:|
| thermochemistry | internal-analytical | — | 0 | status_match_or_mismatch | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | finite_numeric_point_endpoints | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | valid_metric_domain | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | reference_measured_evidence | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | admission_admitted | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | extract_review_permits_use | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | validity_gates_pass | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | identity_equal | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | source_relation_not_same_input | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | candidate_engine_prediction_authority_allowed | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | no_blocking_qualification | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | selected_independent_lineage_level | 0 | 0 |
| thermochemistry | internal-analytical | — | 0 | not_flagged_stratum | 0 | 0 |
| vapour | internal-analytical | — | 0 | status_match_or_mismatch | 0 | 0 |
| vapour | internal-analytical | — | 0 | finite_numeric_point_endpoints | 0 | 0 |
| vapour | internal-analytical | — | 0 | valid_metric_domain | 0 | 0 |
| vapour | internal-analytical | — | 0 | reference_measured_evidence | 0 | 0 |
| vapour | internal-analytical | — | 0 | admission_admitted | 0 | 0 |
| vapour | internal-analytical | — | 0 | extract_review_permits_use | 0 | 0 |
| vapour | internal-analytical | — | 0 | validity_gates_pass | 0 | 0 |
| vapour | internal-analytical | — | 0 | identity_equal | 0 | 0 |
| vapour | internal-analytical | — | 0 | source_relation_not_same_input | 0 | 0 |
| vapour | internal-analytical | — | 0 | candidate_engine_prediction_authority_allowed | 0 | 0 |
| vapour | internal-analytical | — | 0 | no_blocking_qualification | 0 | 0 |
| vapour | internal-analytical | — | 0 | selected_independent_lineage_level | 0 | 0 |
| vapour | internal-analytical | — | 0 | not_flagged_stratum | 0 | 0 |

## Measured tier

Numeric measured rows stay visible. score_eligible and inside-band counts are reported separately.

| rail | engine | population / source relation | n candidates | n refused | n definitional | n scored | n score eligible | n inside band | RMS dex | median dex | median abs dex | band width dex | RMS/band | n no band | match rate |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| SiO_evolution | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| alkali_shuttle | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| melt_activity | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| pyrolysis_yield | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| redox | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| residue_composition | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| thermochemistry | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |
| vapour | internal-analytical | — | 2 | 1 | 0 | 1 | 1 | 1 | 0.5 | 0.5 | 0.5 | 1 | 0.5 | 0 | 1.000 |
| wall_deposition | internal-analytical | — | 0 | 0 | 0 | 0 | 0 | 0 | — | — | — | — | — | 0 | — |

## Flagged strata

Flagged numeric diagnostics are excluded from the measured headline, bands, and band statistics.

| stratum | rail | engine | n | median dex | RMS dex |
|---|---|---|---:|---:|---:|
| (none) | — | — | 0 | — | — |

## Condition hull per rail × engine

Min–max of the stored (T, P, composition) of the numeric rows behind each per rail × engine statistic: the measured and compilation headlines (the n scored column) and each flagged stratum (its n). T and total pressure are the reference row's own (a compilation cell's printed T); composition is the row's stated composition per amount basis. Nothing is filled in: bracketed counts are rows carrying a value. Total P is the stored total pressure only; a table's standard-state pressure (standard_pressure_Pa) is not a total pressure and is not shown. A compilation row pools every compilation table on that rail × engine, so its T span is not one table's window. Six significant figures. Presentation only; no residual or statistic reads this table.

| tier / stratum | rail | engine | n | T K (n) | total P Pa (n) | composition (n) |
|---|---|---|---:|---|---|---|
| measured | vapour | internal-analytical | 1 | 1156 (1) | — (0) | — (0) |
| compilation | thermochemistry | internal-analytical | 15 | 298.15 (15) | — (0) | — (0) |

## Compilation tier

Compilation comparisons: assessed tables and quoted rows stored
under a compilation. Not part of the measured tier and not added
to it. Same-source residuals measure implementation fidelity, not
independent physics; the engine coefficients resolve to this
compilation (JANAF-4th refit versus JANAF; NASA CEA thermo.inp
versus the Glenn coefficient database). Pending admission is
unchanged. Printed uncertainty is the reference observation's
uncertainty (often none on a grid). Otherwise, exact-alignment
source scatter sets a 95% ticket line; membership is tested around
zero: |residual| ≤ ticket line.

| compilation | rail | engine | relation | quantity | unit | n | signed median residual | MAD | bias-to-scatter ratio | max |residual| | median abs residual | RMS residual | band value | band kind | band source n | no-band reason | in-band | out-of-band | n no band | n same-source |
|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| compilations-janaf | thermochemistry | internal-analytical | unknown | S | J_per_declared_mol_basis_per_K | 2 | 0.00 | 0.24 | — | 0.24 | 0.24 | 0.24 | — | no_band | — | — | no_band in-band=0 | no_band out-of-band=0 | 2 | 0 |
| compilations-janaf | thermochemistry | internal-analytical | unknown | delta_fG | dimensionless | 1 | 3 | 0 | — | 3 | 3 | 3 | 0.231 | printed_1sigma | — | — | printed_1sigma in-band=1 | printed_1sigma out-of-band=0 | 0 | 0 |
| compilations-janaf | thermochemistry | internal-analytical | unknown | delta_fG | kJ/mol | 11 | 1 | 1 | 1 | 50 | 1 | 15.18372334262760944930524278 | 2 | no_band,printed_1sigma | — | — | no_band in-band=0; printed_1sigma in-band=1 | no_band out-of-band=0; printed_1sigma out-of-band=0 | 10 | 0 |
| compilations-other | thermochemistry | internal-analytical | unknown | delta_fG | kJ/mol | 1 | 7 | 0 | — | 7 | 7 | 7 | — | no_band | — | — | no_band in-band=0 | no_band out-of-band=0 | 1 | 0 |

| engine | comparisons | definitional | refused | numeric | same-source | independent | match same-source | match independent |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| internal-analytical | 15 | 0 | 0 | 15 | 0 | 0 | 0 | 0 |

| compilation | quantity | reachable | predicted | definitional | refused | median abs residual | uncertainty |
|---|---|---:|---:|---:|---:|---:|---|
| `compilations-janaf` | `S` | 2 | 2 | 0 | 0 | 0.24 | none |
| `compilations-janaf` | `delta_fG` | 12 | 12 | 0 | 0 | 1.5 | none |
| `compilations-other` | `delta_fG` | 1 | 1 | 0 | 0 | 7 | none |


### Unrouted compilation engine pairs

Each row summarizes compilation cells skipped before engine scoring.

| engine | quantity | phase | skipped cells |
|---|---|---|---:|
| internal-analytical | S | g | 2 |
| internal-analytical | delta_fG | g | 13 |

## Refusal census

Measured tier only. Compilation refusals are in the compilation table.

| reason | n |
|---|---:|
| `unsupported:fixture_unavailable` | 1 |

## Admission

score_eligible requires canonical admission admitted. Pending rows
stay in the comparison set as diagnostics (flagged and priced when
numeric, never the empirical headline). The admission rule is unchanged.

| count | n |
|---|---:|
| residuals with admission_admitted exclusion | 0 |
| residuals that die on admission alone | 0 |
| unique observations that die on admission alone | 0 |

## Notice backlog (certification projects)

| notice kind | n |
|---|---:|
| (none) | 0 |

## Internal-consistency / compilation diagnostics

species_rail_differential_ledger and gibbs_battery_residual_ledger
are internal-consistency instruments, not scoring ledgers. Compilation
observations are engine reference inputs. Neither population enters
the empirical headline. Do not validate an engine against a compilation it consumes.

Diagnostic residuals in this file: 0.

## Pin failures

None.

## status_diff vs old scorers

No mapped outcome changes.

All mapped legacy keys have a v2.1 comparison slot.

## Eligible rows by source relation

d-445 counts of score_eligible rows. Unknown stays unknown and stays visible. This section does not change eligibility.

| engine | n eligible independent | n eligible unknown | n same-input pending lineage |
|---|---:|---:|---:|
| internal-analytical | 0 | 1 | 0 |

Total score_eligible rows in this breakdown: independent 0, unknown 1. Same-input pending lineage is the interim openimcc population (t-1874) and is not eligible: 0.

## Suspected calibration overlap

Diagnostic only. `SUSPECTED_CALIBRATION_OVERLAP` requires at least 10 eligible numeric residuals, a median absolute residual below 0.10 of the median decision-band half-width, and at least 0.80 of those rows inside 0.10 of their own band. Diagnostic heuristic; no physics claim. Does not change eligibility. A pair with a missing band is not flagged.

None.
"""

PIN_ASSUMED_BAND_SECTION = """\
## Assumed band

assumed band — literature method precision; confidence not stated

Separate diagnostics; existing headline counts and bands are unchanged.

| rail | engine | quantity | metric | unit | class | evidence | n | observations | inside band | eligible | citation |
|---|---|---|---|---|---|---|---:|---:|---:|---:|---|
| (none) | — | — | — | — | — | — | 0 | 0 | 0 | 0 | — |

Applicability / conversion refusals:

None.
"""
PIN_REPORT += "\n" + PIN_ASSUMED_BAND_SECTION
PIN_PAYLOAD_REPORT += "\n" + PIN_ASSUMED_BAND_SECTION

PIN_ELEMENT_RETENTION_SECTION = """\
## Element retention diagnostics

Observed loss is 1 − FM; printed uncertainty is shown without rescaling.
Loss bins are reporting diagnostics and do not affect residual weights.

| observation | engine | status | FM observed | observed loss | printed uncertainty | residual (dex) |
|---|---|---|---:|---:|---|---:|
| fixture-element-retention | internal-analytical | match | 0.995 | 0.005 | not printed | 0.5 |

### Observed loss bins

| observed loss | n rows |
|---|---:|
| negative (FM > 1) | 0 |
| 0–1% | 1 |
| >1–10% | 0 |
| >10–50% | 0 |
| >50% | 0 |
"""

EMPTY_LEDGER_SENTENCES = (
    "No engine residuals were regenerated for this store revision.",
    "Pins were not compared; no residuals ledger was regenerated for this store revision.",
    "status_diff was not run; no residuals ledger was regenerated for this store revision.",
)
PIN_FAILURE_TRUNCATION_ROW = "| … | 1 more | | | |"


def _score_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    residual_delta: Decimal | None = None,
    include_retention: bool = False,
    pin_failures: tuple[dict[str, str], ...] = (),
) -> dict[str, str]:
    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    if include_retention:
        reference = context.observations["fixture-measured-vapour"]
        retention_id = "fixture-element-retention"
        retention = replace(
            reference,
            observation_id=retention_id,
            identity=replace(
                reference.identity,
                quantity=Quantity.ELEMENT_RETENTION_RATIO,
                subtype=State.of("concentration_retention"),
            ),
            value=Value.point_of(Decimal("0.995")),
        )
        context = replace(
            context,
            observations={**context.observations, retention_id: retention},
        )
        fixture_residuals[retention_id] = replace(
            fixture_residuals["fixture-measured-vapour"],
            key=f"fixture::{retention_id}::{engine.value}",
            reference=retention_id,
            rail=Rail.VAPOUR,
            candidate=None,
            candidate_request=CandidateRequest(
                retention.experiment_id,
                Quantity.ELEMENT_RETENTION_RATIO,
                engine,
                engine.value,
            ),
        )
    if residual_delta is not None:
        key = "fixture-measured-vapour"
        row = fixture_residuals[key]
        assert row.numeric is not None
        fixture_residuals[key] = replace(
            row,
            numeric=replace(row.numeric, value=row.numeric.value + residual_delta),
        )

    def compile_stub(reference, engine, **_kwargs):
        residual = fixture_residuals[reference.observation_id]
        candidate = fixture_candidates.get(residual.candidate or "")
        return residual, candidate

    monkeypatch.setattr(score_mod, "_compile_residual_with_lineage", compile_stub)
    monkeypatch.setattr(
        score_mod,
        "derive_store_stamp",
        lambda _root=None: dict(FIXTURE_STORE_STAMP),
    )
    engines = (engine,)
    root = score_mod.REPO_ROOT
    residuals, candidates = score_mod.score_store(context, engines=engines)
    direct_jsonl_path = tmp_path / "direct-residuals.jsonl"
    score_mod.write_residuals_jsonl(
        residuals, candidates, direct_jsonl_path, root=root
    )
    streamed_path = tmp_path / "residuals.jsonl"
    _written, metadata = score_mod._score_store_to_jsonl(
        context, streamed_path, root=root, engines=engines
    )
    partial = streamed_path.with_name(streamed_path.name + ".partial")
    direct_summary = tmp_path / "direct-summary.json"
    streamed_summary = tmp_path / "streamed-summary.json"
    score_mod.write_headline_summary_json(
        residuals, direct_summary, context=context, engines=engines, root=root
    )
    stamp = score_mod.derive_store_stamp(root)
    assert metadata.aggregate is not None
    score_mod._write_headline_summary_from_accumulator_json(
        metadata.aggregate, streamed_summary, store_stamp=stamp
    )
    direct_report = score_mod.render_score_report(
        residuals,
        context=context,
        engines=engines,
        pin_failures=pin_failures,
        root=root,
    )
    streamed_report = score_mod._render_score_report_from_payloads_legacy(
        score_mod._ResidualJsonlRows(partial, metadata=metadata),
        context=context,
        engines=engines,
        pin_failures=pin_failures,
        store_stamp=stamp,
        _aggregate=metadata.aggregate,
    )
    payload_rows = score_mod._ResidualJsonlRows(partial)
    payload_summary = tmp_path / "payload-summary.json"
    score_mod.write_headline_summary_from_payloads_json(
        payload_rows,
        payload_summary,
        engines=engines,
        observations=context.observations,
        origins=context.origins,
        store_stamp=stamp,
    )
    payload_report = score_mod.render_score_report_from_payloads(
        payload_rows,
        engines=engines,
        hostname=context.hostname,
        pin_failures=pin_failures,
        store_stamp=stamp,
        observations=context.observations,
        origins=context.origins,
    )
    return {
        "direct_jsonl": direct_jsonl_path.read_text(encoding="utf-8"),
        "streamed_jsonl": partial.read_text(encoding="utf-8"),
        "direct_summary": direct_summary.read_text(encoding="utf-8"),
        "streamed_summary": streamed_summary.read_text(encoding="utf-8"),
        "direct_report": direct_report,
        "streamed_report": streamed_report,
        "payload_summary": payload_summary.read_text(encoding="utf-8"),
        "payload_report": payload_report,
    }


def test_predictor_sentinel_and_replacement_keyword_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import Engine, Fo2Mode

    context, _engine, _fixture_residuals, _fixture_candidates = (
        _streaming_score_fixture()
    )
    reference = context.observations["fixture-measured-vapour"]
    experiment = context.experiments[reference.experiment_id]
    handles: dict[str, object] = {}
    bench = object()
    siblings = {"SiO2": Decimal("1")}
    prediction = _predict(Decimal("5"), reference.identity)
    calls: list[tuple[object, ...]] = []

    original_predictor = score_mod.predict_with_engine
    assert score_mod._BUILTIN_SCORE_PREDICTOR is original_predictor

    def builtin_predictor(
        engine,
        observation,
        *,
        handles,
        experiment,
        bench,
        fo2_mode,
        phase_siblings,
        phase_sibling_refusal,
        isolated,
    ):
        calls.append(
            (
                engine,
                observation,
                handles,
                experiment,
                bench,
                fo2_mode,
                phase_siblings,
                phase_sibling_refusal,
                isolated,
            )
        )
        return prediction

    monkeypatch.setattr(score_mod, "predict_with_engine", builtin_predictor)
    monkeypatch.setattr(score_mod, "_BUILTIN_SCORE_PREDICTOR", builtin_predictor)
    produced = score_mod._score_predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        reference,
        handles=handles,
        experiment=experiment,
        bench=bench,
        fo2_mode=Fo2Mode.SHARED_LADDER,
        phase_siblings=siblings,
        phase_sibling_refusal="fixture refusal",
    )

    assert produced is prediction
    assert calls == [
        (
            Engine.INTERNAL_ANALYTICAL,
            reference,
            handles,
            experiment,
            bench,
            Fo2Mode.SHARED_LADDER,
            siblings,
            "fixture refusal",
            True,
        )
    ]

    calls.clear()

    def replacement_predictor(engine, observation, *, handles, experiment):
        calls.append((engine, observation, handles, experiment))
        return prediction

    monkeypatch.setattr(score_mod, "_BUILTIN_SCORE_PREDICTOR", original_predictor)
    monkeypatch.setattr(score_mod, "predict_with_engine", replacement_predictor)
    produced = score_mod._score_predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        reference,
        handles=handles,
        experiment=experiment,
        bench=bench,
        fo2_mode=Fo2Mode.SHARED_LADDER,
        phase_siblings=siblings,
        phase_sibling_refusal="fixture refusal",
    )

    assert produced is prediction
    assert calls == [(Engine.INTERNAL_ANALYTICAL, reference, handles, experiment)]


def test_score_store_calls_injected_predictor_once_and_pins_its_result() -> None:
    context, engine, _fixture_residuals, _fixture_candidates = (
        _streaming_score_fixture()
    )
    reference = context.observations["fixture-measured-vapour"]
    context = replace(context, observations={reference.observation_id: reference})
    experiment = context.experiments[reference.experiment_id]
    calls: list[tuple[object, ...]] = []

    def predict(engine, observation, *, handles, experiment):
        calls.append((engine, observation, handles, experiment))
        return _predict(Decimal("5"), observation.identity)

    residuals, _candidates = score_mod.score_store(
        context,
        engines=(engine,),
        include_diagnostics=False,
        predict=predict,
    )

    assert calls == [(engine, reference, {}, experiment)]
    assert len(residuals) == 1
    numeric = residuals[0].numeric
    assert numeric is not None
    assert numeric.value == Decimal("1")


def test_direct_and_streamed_score_outputs_match_byte_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct and streamed writers share one pin; the serialized-row writer has its own."""

    got = _score_outputs(tmp_path, monkeypatch)
    expected_counts = _expected_fixture_certified_counts()
    for key in ("direct_summary", "streamed_summary", "payload_summary"):
        _assert_certified_counts_match_fixture(
            _summary_certified_counts(got[key]), expected_counts
        )
        assert "reality_panels" not in json.loads(got[key])
    for key in ("direct_report", "streamed_report", "payload_report"):
        _assert_certified_counts_match_fixture(
            _report_certified_counts(got[key]), expected_counts
        )
        assert "## Reality panel:" not in got[key]
    assert got["direct_jsonl"].encode("utf-8") == got["streamed_jsonl"].encode(
        "utf-8"
    )
    assert _without_certified_counts(got["direct_jsonl"]) == PIN_RESIDUAL_JSONL
    assert got["direct_summary"].encode("utf-8") == got["streamed_summary"].encode(
        "utf-8"
    )
    assert _without_reality_panels(
        _without_certified_counts(got["direct_summary"])
    ) == PIN_SUMMARY_JSON
    assert got["direct_report"].encode("utf-8") == got["streamed_report"].encode(
        "utf-8"
    )
    assert _without_certified_counts(got["direct_report"]) == _without_certified_counts(
        PIN_REPORT
    )
    assert _without_certified_counts(got["payload_summary"]) == PIN_PAYLOAD_SUMMARY_JSON
    assert _without_certified_counts(got["payload_report"]) == _without_certified_counts(
        PIN_PAYLOAD_REPORT
    )
    assert (
        _without_certified_counts(got["direct_jsonl"]).encode("utf-8")
        == PIN_RESIDUAL_JSONL.encode("utf-8")
    )
    assert (
        _without_certified_counts(got["direct_report"]).encode("utf-8")
        == _without_certified_counts(PIN_REPORT).encode("utf-8")
    )


def test_streamed_report_preserves_typed_decimal_zero_in_pin_band(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    original = fixture_residuals["fixture-measured-vapour"]
    assert original.numeric is not None
    assert original.numeric.decision_band is not None
    residual = replace(
        original,
        numeric=replace(
            original.numeric,
            decision_band=replace(
                original.numeric.decision_band, value=Decimal("0.30")
            ),
        ),
    )
    engines = (engine,)
    root = score_mod.REPO_ROOT
    monkeypatch.setattr(
        score_mod, "derive_store_stamp", lambda _root=None: dict(FIXTURE_STORE_STAMP)
    )
    direct_jsonl = tmp_path / "decimal-band-direct.jsonl"
    score_mod.write_residuals_jsonl(
        (residual,), fixture_candidates, direct_jsonl, root=root
    )
    direct_summary = tmp_path / "decimal-band-direct-summary.json"
    score_mod.write_headline_summary_json(
        (residual,), direct_summary, context=context, engines=engines, root=root
    )
    direct_report = score_mod.render_score_report(
        (residual,), context=context, engines=engines, root=root
    )

    streamed_path = tmp_path / "decimal-band-streamed.jsonl"
    stream = score_mod._ResidualJsonlStream(
        streamed_path,
        root=root,
        store_stamp=FIXTURE_STORE_STAMP,
        observations=context.observations,
        identity_index=context._reality_panel_identity_index,
    )
    try:
        stream.append(
            residual,
            fixture_candidates.get(residual.candidate or ""),
        )
        stream.finalize(context=context, engines=engines)
        assert stream.report_aggregate is not None
        partial = streamed_path.with_name(streamed_path.name + ".partial")
        streamed_summary = tmp_path / "decimal-band-streamed-summary.json"
        score_mod._write_headline_summary_from_accumulator_json(
            stream.report_aggregate,
            streamed_summary,
            store_stamp=FIXTURE_STORE_STAMP,
        )
        streamed_report = score_mod._render_score_report_from_payloads_legacy(
            score_mod._ResidualJsonlRows(partial),
            context=context,
            engines=engines,
            store_stamp=FIXTURE_STORE_STAMP,
            _aggregate=stream.report_aggregate,
        )
        assert direct_jsonl.read_bytes() == partial.read_bytes()
        assert direct_summary.read_bytes() == streamed_summary.read_bytes()
        assert direct_report == streamed_report
        assert "0.30" in streamed_summary.read_text(encoding="utf-8") or "0.30" in streamed_report
    finally:
        stream.close()


def _green_decimal_band_residual_pin() -> bytes:
    lines: list[str] = []
    changed = False
    for line in PIN_RESIDUAL_JSONL.splitlines():
        payload = json.loads(line)
        if payload.get("reference") == "fixture-measured-vapour":
            decision_band = payload["numeric"]["decision_band"]
            assert decision_band["value"] == "1"
            # Residual JSONL uses the canonical Decimal text; reports retain
            # the original typed token through the shard-order sidecar.
            decision_band["value"] = "0.3"
            line = json.dumps(
                payload,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            changed = True
        lines.append(line)
    assert changed
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_parallel_merge_and_recovery_preserve_green_decimal_band_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery import score_run

    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    original = fixture_residuals["fixture-measured-vapour"]
    assert original.numeric is not None
    assert original.numeric.decision_band is not None
    fixture_residuals["fixture-measured-vapour"] = replace(
        original,
        numeric=replace(
            original.numeric,
            decision_band=replace(
                original.numeric.decision_band, value=Decimal("0.30")
            ),
        ),
    )
    engines = (engine,)
    root = score_mod.REPO_ROOT
    monkeypatch.setattr(
        score_mod, "derive_store_stamp", lambda _root=None: dict(FIXTURE_STORE_STAMP)
    )
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda reference, _engine, **_kwargs: (
            fixture_residuals[reference.observation_id],
            fixture_candidates.get(
                fixture_residuals[reference.observation_id].candidate or ""
            ),
        ),
    )

    def run_parallel(
        path: Path, *, recover: bool
    ) -> tuple[bytes, bytes, str, object]:
        with monkeypatch.context() as scoped:
            scoped.setattr(score_run, "_score_fork_blockers", lambda **_kwargs: ())
            scoped.setattr(
                score_mod,
                "_partition_score_refs",
                lambda refs, workers: (tuple(refs[::2]), tuple(refs[1::2])),
            )

            def run_inline(
                tasks,
                worker,
                *,
                max_workers,
                initializer=None,
                initargs=(),
                worker_args=(),
                wait_fn=wait,
                mp_context=None,
                max_inflight_per_worker=1,
                timeout_seconds=None,
                has_started=None,
                before_submit=None,
                handle_result=None,
                handle_timeout=None,
                handle_worker_error=None,
                task_label=repr,
                requeue_key=None,
                executor_factory=None,
                abort_executor=None,
                is_unavailable=None,
            ):
                initializer(*initargs)
                results = [worker(task, *worker_args) for task in tasks]
                assert len(results) == 2
                if recover:
                    scoped.setattr(
                        score_mod,
                        "_score_store_with_decisions",
                        lambda *_args, **_kwargs: ((), {}, []),
                    )
                    results[0] = replace(
                        results[0], failure="RuntimeError: simulated shard recovery"
                    )
                return results

            scoped.setattr(score_mod, "supervised_process_map", run_inline)
            written, metadata = score_mod._score_store_to_jsonl(
                context,
                path,
                root=root,
                engines=engines,
                workers=2,
            )
            # Residual lines only; the stamp is not in this count. Empty
            # routes now reach the stub, so the merge is the whole pin.
            expected_rows = sum(
                1
                for line in PIN_RESIDUAL_JSONL.splitlines()
                if line and '"kind":"battery_store_stamp"' not in line
            )
            assert written == expected_rows
            assert metadata.aggregate is not None
            partial = path.with_name(path.name + ".partial")
            summary = path.with_suffix(".summary.json")
            score_mod._write_headline_summary_from_accumulator_json(
                metadata.aggregate,
                summary,
                store_stamp=FIXTURE_STORE_STAMP,
            )
            report = score_mod._render_score_report_from_payloads_legacy(
                score_mod._ResidualJsonlRows(partial, metadata=metadata),
                context=context,
                engines=engines,
                store_stamp=FIXTURE_STORE_STAMP,
                _aggregate=metadata.aggregate,
            )
            return (
                partial.read_bytes(),
                summary.read_bytes(),
                report,
                metadata.aggregate.reality_panel,
            )

    green_bytes = _green_decimal_band_residual_pin()
    merged = run_parallel(tmp_path / "decimal-band-merged.jsonl", recover=False)
    recovered = run_parallel(tmp_path / "decimal-band-recovered.jsonl", recover=True)

    assert merged[0] == green_bytes
    assert recovered[0] == green_bytes
    merged_summary = json.loads(merged[1])
    recovered_summary = json.loads(recovered[1])
    assert "reality_panels" not in merged_summary
    assert "reality_panels" not in recovered_summary
    assert merged_summary == recovered_summary
    assert merged[2] == recovered[2]
    assert merged[3] is None
    assert recovered[3] is None
    assert '"band_width_dex": "0.3"' in merged[1].decode("utf-8")
    assert '"band_width_dex": "0.30"' not in merged[1].decode("utf-8")
    assert "0.3" in merged[2]
    assert "0.30" not in merged[2]
    assert score_run._parse_score_shard_order_record(["ref", 0, 0, 0]) == (
        "ref",
        0,
        0,
        0,
    )
    assert score_run._parse_score_shard_order_record(
        ["ref", 0, 0, 0, "0.30", "0.30"]
    ) is None


def test_retained_nasa_liquid_thermo_rows_keep_numeric_output_and_bands(
    tmp_path: Path,
) -> None:
    """All output writers retain real NASA-9 liquid Cp score rows and bands."""

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    identity = replace(
        F.o2_identity(Decimal("298.15")),
        quantity=Quantity.CP,
        species=Species("H2O", Phase.L),
        reaction=State.not_applicable("pure standard-state thermo"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    observations = tuple(
        F.observation(
            f"output-pin-h2o-liquid-cp-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            admission=AdmissionStatus.PENDING,
            source_id=f"output-pin-source-{index}",
        )
        for index, value in enumerate(("75", "75.3", "76"))
    )
    context = score_mod.ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={row.observation_id: row for row in observations},
        origins={
            row.observation_id: f"compilations-janaf/{row.observation_id}.yaml"
            for row in observations
        },
        extract_review={row.source_id: None for row in observations},
        hostname="test",
    )
    bands, _band_records, _no_band_reasons = score_mod._source_band_catalog(
        context, {}
    )
    assert len(bands) == 1
    expected_band = next(iter(bands.values()))
    engines = (Engine.NASA_CEA_9,)
    residuals, candidates = score_mod.score_store(context, engines=engines)
    expected_values = {
        observations[0].observation_id: Decimal("0.35055745293062"),
        observations[1].observation_id: Decimal("0.05055745293062"),
        observations[2].observation_id: Decimal("-0.64944254706938"),
    }
    by_reference = {row.reference: row for row in residuals}
    assert set(by_reference) == set(expected_values)
    for reference, expected_value in expected_values.items():
        residual = by_reference[reference]
        assert residual.numeric is not None
        assert residual.numeric.value == expected_value
        assert residual.numeric.unit == "J_per_declared_mol_basis_per_K"
        assert residual.numeric.decision_band is not None
        assert residual.numeric.decision_band.rule.startswith("derived_scatter:")
        assert residual.status is ResidualStatus.MATCH
        assert score_mod.flagged_strata(residual.notices) == ()

    root = score_mod.REPO_ROOT
    direct_jsonl = tmp_path / "retained-direct.jsonl"
    score_mod.write_residuals_jsonl(residuals, candidates, direct_jsonl, root=root)
    streamed_jsonl = tmp_path / "retained-streamed.jsonl"
    written, metadata = score_mod._score_store_to_jsonl(
        context, streamed_jsonl, root=root, engines=engines
    )
    partial = streamed_jsonl.with_name(streamed_jsonl.name + ".partial")
    assert written == 3
    assert partial.read_bytes() == direct_jsonl.read_bytes()
    jsonl_rows = [
        json.loads(line)
        for line in partial.read_text(encoding="utf-8").splitlines()
    ]
    numeric_rows = {
        row["reference"]: row
        for row in jsonl_rows
        if row.get("reference") in expected_values
    }
    assert set(numeric_rows) == set(expected_values)
    for reference, expected_value in expected_values.items():
        row = numeric_rows[reference]
        numeric = row["numeric"]
        assert numeric["value"] == str(expected_value)
        assert numeric["unit"] == "J_per_declared_mol_basis_per_K"
        assert numeric["operation"] == "absolute"
        assert numeric["decision_band"]["band_basis"] == "derived_scatter"
        assert numeric["decision_band"]["unit"] == "J_per_declared_mol_basis_per_K"
        assert numeric["decision_band"]["value"] == str(expected_band.value)
        assert row["status"] == ResidualStatus.MATCH.value

    stamp = score_mod.derive_store_stamp(root)
    direct_summary = tmp_path / "retained-direct-summary.json"
    streamed_summary = tmp_path / "retained-streamed-summary.json"
    score_mod.write_headline_summary_json(
        residuals, direct_summary, context=context, engines=engines, root=root
    )
    assert metadata.aggregate is not None
    score_mod._write_headline_summary_from_accumulator_json(
        metadata.aggregate, streamed_summary, store_stamp=stamp
    )
    assert direct_summary.read_bytes() == streamed_summary.read_bytes()
    direct_report = score_mod.render_score_report(
        residuals, context=context, engines=engines, root=root
    )
    streamed_report = score_mod._render_score_report_from_payloads_legacy(
        score_mod._ResidualJsonlRows(partial, metadata=metadata),
        context=context,
        engines=engines,
        store_stamp=stamp,
        _aggregate=metadata.aggregate,
    )
    assert streamed_report == direct_report
    payload_rows = score_mod._ResidualJsonlRows(partial)
    payload_summary = tmp_path / "retained-payload-summary.json"
    score_mod.write_headline_summary_from_payloads_json(
        payload_rows,
        payload_summary,
        engines=engines,
        observations=context.observations,
        origins=context.origins,
        store_stamp=stamp,
    )
    payload_report = score_mod.render_score_report_from_payloads(
        payload_rows,
        engines=engines,
        hostname=context.hostname,
        store_stamp=stamp,
        observations=context.observations,
        origins=context.origins,
    )
    for output in (
        direct_report,
        streamed_report,
        payload_report,
    ):
        assert "0.05055745293062" in output
        assert "nasa_cea_9" in output
        assert "derived_scatter" in output
        assert str(expected_band.value) in output
    payload_summary_doc = json.loads(payload_summary.read_text(encoding="utf-8"))
    direct_summary_doc = json.loads(direct_summary.read_text(encoding="utf-8"))
    for summary in (payload_summary_doc, direct_summary_doc):
        thermo_records = [
            record
            for record in summary["records"]
            if record.get("tier") == "all_numeric"
            and record.get("rail") == Rail.THERMOCHEMISTRY.value
            and record.get("engine") == Engine.NASA_CEA_9.value
        ]
        assert thermo_records
        assert sum(record["n"] for record in thermo_records) == 3


def test_corrupt_certified_aggregates_miss_fixture_assertions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = _score_outputs(tmp_path, monkeypatch)
    payload = json.loads(got["direct_summary"])
    for record in payload["records"]:
        if record.get("tier") != "all_numeric":
            continue
        record["n_certified"] = 999
        for source in record["sources"]:
            source["n_certified"] = 999

    expected_counts = _expected_fixture_certified_counts()
    with pytest.raises(AssertionError, match="certified counts differ"):
        _assert_certified_counts_match_fixture(
            _summary_certified_counts(json.dumps(payload)), expected_counts
        )


def test_changed_residual_value_misses_the_output_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One changed residual numeric value makes every pinned writer miss."""

    got = _score_outputs(tmp_path, monkeypatch, residual_delta=Decimal("1"))
    assert got["direct_jsonl"] == got["streamed_jsonl"]
    assert _without_certified_counts(got["direct_jsonl"]) != PIN_RESIDUAL_JSONL
    assert got["direct_summary"] == got["streamed_summary"]
    assert _without_certified_counts(got["direct_summary"]) != PIN_SUMMARY_JSON
    assert got["direct_report"] == got["streamed_report"]
    assert _without_certified_counts(got["direct_report"]) != _without_certified_counts(
        PIN_REPORT
    )
    assert _without_certified_counts(got["payload_summary"]) != PIN_PAYLOAD_SUMMARY_JSON
    assert got["payload_summary"] != PIN_PAYLOAD_SUMMARY_JSON
    assert _without_certified_counts(got["payload_report"]) != _without_certified_counts(PIN_PAYLOAD_REPORT)


def test_element_retention_report_aggregation_is_byte_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = _score_outputs(tmp_path, monkeypatch, include_retention=True)
    direct = got["direct_report"].split("## Element retention diagnostics", 1)[1]
    payload = got["payload_report"].split("## Element retention diagnostics", 1)[1]
    expected = PIN_ELEMENT_RETENTION_SECTION.split(
        "## Element retention diagnostics", 1
    )[1]
    assert direct == payload == expected


def test_empty_ledger_sentences_are_pinned_on_live_and_streamed_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, engine, _fixture_residuals, _fixture_candidates = _streaming_score_fixture()
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    direct = score_mod.render_score_report(
        (), context=context, engines=(engine,), root=score_mod.REPO_ROOT
    )
    streamed = score_mod._render_score_report_from_payloads_legacy(
        (), context=context, engines=(engine,), store_stamp=stamp
    )
    assert direct == streamed
    assert all(sentence in direct for sentence in EMPTY_LEDGER_SENTENCES)


def test_pin_failure_truncation_row_is_pinned_on_all_report_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = tuple(
        {
            "key": f"fixture-pin-{index:02d}",
            "reason": "outside_pin_band",
            "live": "1",
            "centre": "0",
            "pin_band": "0.1",
        }
        for index in range(51)
    )
    got = _score_outputs(tmp_path, monkeypatch, pin_failures=failures)
    for key in ("direct_report", "streamed_report", "payload_report"):
        assert PIN_FAILURE_TRUNCATION_ROW in got[key]


def test_changed_report_heading_misses_the_output_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score_report as report_mod

    monkeypatch.setattr(report_mod, "REPORT_HEADING", HEADING + " changed")
    got = _score_outputs(tmp_path, monkeypatch)
    assert _without_certified_counts(got["direct_report"]) != _without_certified_counts(
        PIN_REPORT
    )
    assert _without_certified_counts(got["streamed_report"]) != _without_certified_counts(
        PIN_REPORT
    )
    assert _without_certified_counts(got["payload_report"]) != _without_certified_counts(
        PIN_PAYLOAD_REPORT
    )
