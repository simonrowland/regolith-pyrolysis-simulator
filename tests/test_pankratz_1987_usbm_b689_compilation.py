"""B689 image anchors, honest partial coverage, native tokens and public OCR guards."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import pathlib
from pathlib import Path

import pytest
import yaml

from simulator import reference_data
from simulator.reference_data import pankratz_1987_usbm_b689_loader as loader
from tests.helpers.corpus_paths import regolith_corpus_root, require_corpus_files
from tests.helpers.regression import (
    assert_regression_completes_without_skip,
    assert_regression_raises_assertion_without_skip,
)
from tools import ingest_pankratz_1987_usbm_b689 as harvest


ROOT = loader.COMPILATION_ROOT


def _require_b689_corpus_inputs(
    corpus_root: pathlib.Path,
    *,
    include_decode_chunks: bool,
    decode_chunks_before: str | None = None,
) -> None:
    pdf, sidecar, source_chunks = harvest._b689_source_inputs(corpus_root)
    required_paths = [pdf, sidecar]
    if decode_chunks_before is not None:
        chunk_names = [chunk for _, _, chunk, _ in source_chunks]
        boundary = chunk_names.index(decode_chunks_before)
        required_paths.extend(path for _, _, _, path in source_chunks[:boundary])
    elif include_decode_chunks:
        required_paths.extend(source_path for _, _, _, source_path in source_chunks)
    require_corpus_files(required_paths)


def _write_b689_raw_checksum(corpus_root: pathlib.Path) -> None:
    raw = corpus_root / "raw" / harvest.SOURCE_ID
    raw.mkdir(parents=True)
    pdf = raw / f"{harvest.SOURCE_ID}.pdf"
    pdf.write_bytes(b"review checksum fixture")
    (raw / "sidecar.yaml").write_text(
        yaml.safe_dump({"sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()})
    )


def test_published_curves_keep_equation_records_separate_from_source_cells():
    curves = loader.load_published_curves()
    assert curves == ()


def _jsonl_union(*names):
    """Read a base JSONL plus any sibling `-pNNNN-pNNNN` shards.

    Parallel page-range workers own disjoint printed pages, so each writes its own
    shard rather than appending to a shared file -- five concurrent appenders would
    collide. The coverage invariant is over the UNION, not over one file.
    """
    out = []
    for name in names:
        stem = name[:-len(".jsonl")]
        paths = [ROOT / name] + sorted(ROOT.glob(f"{stem}-p*.jsonl"))
        for path in paths:
            if not path.exists():
                continue
            out.extend(json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return out


def _shard_record_ids():
    """record_ids contributed by page-range shards, i.e. added since census.json was built.

    census.json is controller-maintained and regenerated at fold; a worker cannot update it
    (five concurrent writers would collide), so mid-flight it describes only the base audit.
    """
    ids = set()
    for path in sorted(ROOT.glob("source/formula-audit-p*.jsonl")):
        ids.update(json.loads(line)["record_id"] for line in path.read_text().splitlines() if line.strip())
    return ids


def _audits():
    return _jsonl_union("source/formula-audit.jsonl")


def _source_pages():
    return _jsonl_union("source/mineru-pages.jsonl")


def _records():
    return [json.loads(path.read_text()) for path in sorted((ROOT / "records").glob("*.json"))]


def _assert_b689_build_matches_committed(artifacts):
    for path, content in artifacts.items():
        record_path = pathlib.Path(path)
        if record_path.parent.name == "records" and record_path.suffix == ".json":
            assert json.loads(content) == json.loads((harvest.ROOT / path).read_text()), path

    manifest_path = str((ROOT / "manifest.yaml").relative_to(harvest.ROOT))
    rebuilt = yaml.safe_load(artifacts[manifest_path])
    stored = yaml.safe_load((harvest.ROOT / manifest_path).read_text())
    stored_entries = loader.load_manifest(include_ocr_suspect=True)["entries"]
    assert {entry["record_id"] for entry in stored_entries} == {
        record["record_id"] for record in _records()
    }
    assert rebuilt["corrections"] == stored["corrections"]
    image_verified = sum(
        not cell["ocr_suspect"]
        for record in _records()
        for row in record["rows"]
        for cell in row["cells"].values()
    )
    assert rebuilt["coverage"]["numeric_cells_image_verified"] == image_verified
    assert stored["coverage"]["numeric_cells_image_verified"] == image_verified
    assert image_verified == 110
    for field in ("coverage", "record_count", "substance_count", "entries"):
        rebuilt.pop(field, None)
        stored.pop(field, None)
    assert rebuilt == stored, "manifest diverges outside its controller-maintained tallies"


def _assert_image_anchors(records):
    by_id = {r["record_id"]: r for r in records}
    # Independently read original PDF7, PDF11–12 and PDF34, not derived from the audit sidecar.
    for record_id in ("page-0007", "page-0008"):
        assert by_id[record_id]["formula"] == "AlS"
        assert by_id[record_id]["formula_as_published"] == "AlS(g)"
        assert by_id[record_id]["name_as_published"] == "Aluminum Monosulfide (ideal gas)"
    cells = by_id["page-0003"]["rows"][0]["cells"]
    assert cells["temperature"]["value"] == 298.15
    assert cells["cp"]["value"] == 8.600
    assert cells["delta_h"]["value"] == 94.000
    assert cells["delta_g"]["value"] == 80.700
    assert cells["log_k"]["value"] == -59.154
    corrected = by_id["page-0030"]["rows"][14]["cells"]["log_k"]
    assert corrected["raw"] == "-.968"
    assert corrected["value"] == -0.968
    assert corrected["raw_ocr_token"] == "-968"
    sb4s3 = by_id["page-0342"]["rows"][0]["cells"]["log_k"]
    assert sb4s3["raw"] == "-16.861"
    assert sb4s3["value"] == -16.861
    assert sb4s3["raw_ocr_token"] == "416.861"
    tbs = by_id["page-0370"]["rows"][2]["cells"]["log_k"]
    assert tbs["raw"] == "-13.944"
    assert tbs["value"] == -13.944
    assert tbs["raw_ocr_token"] == "13.944"
    sis = by_id["page-0348"]["rows"][6]["cells"]["log_k"]
    assert sis["raw"] == "-4.841"
    assert sis["value"] == -4.841
    assert sis["raw_ocr_token"] == "4.841"
    for printed, formula, published, name, phase in [
        (37, "B2S", "B₂S(g)", "Diboron Sulfide (ideal gas)", "g"),
        (38, "B2S", "B₂S(g)", "Diboron Sulfide (ideal gas)", "g"),
        (39, "B2S3", "B₂S₃(c)", "Diboron Trisulfide", "c"),
        (40, "B2S3", "B₂S₃(c,l)", "Diboron Trisulfide", "c,l"),
        (41, "B2S3", "B₂S₃(g)", "Diboron Trisulfide (ideal gas)", "g"),
        (42, "B2S3", "B₂S₃(g)", "Diboron Trisulfide (ideal gas)", "g"),
        (43, "BaS", "BaS(c)", "Barium Sulfide", "c"),
        (44, "BaS", "BaS(c)", "Barium Sulfide", "c"),
    ]:
        record = by_id[f"page-{printed:04d}"]
        assert (record["formula"], record["formula_as_published"], record["name_as_published"], record["phase"]) == (
            formula, published, name, phase)
        assert record["pdf_page"] == printed + 4


def test_independent_image_anchors():
    _assert_image_anchors(_records())


def test_self_consistent_wrong_identity_and_audit_cannot_certify():
    records = _records()
    audits = _audits()
    for item in records + audits:
        if item["record_id"] == "page-0007":
            item["formula"] = "A1S"
            item["formula_as_published"] = "A1S(g)"
    assert next(a for a in audits if a["record_id"] == "page-0007")["formula"] == "A1S"
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )


def test_reverting_numeric_repair_is_detected():
    records = _records()
    record = next(r for r in records if r["record_id"] == "page-0030")
    record["rows"][14]["cells"]["log_k"].update(raw="-968", value=-968)
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )
    records = _records()
    record = next(r for r in records if r["record_id"] == "page-0342")
    record["rows"][0]["cells"]["log_k"].update(raw="416.861", value=416.861)
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )
    records = _records()
    record = next(r for r in records if r["record_id"] == "page-0370")
    record["rows"][2]["cells"]["log_k"].update(raw="13.944", value=13.944)
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )
    records = _records()
    record = next(r for r in records if r["record_id"] == "page-0348")
    record["rows"][6]["cells"]["log_k"].update(raw="4.841", value=4.841)
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )


def test_sf5_600k_formation_enthalpy_keeps_unverified_ocr_minus():
    fixture = json.loads((ROOT / "source/image-verified-fixture.json").read_text())
    assert not any(
        correction["record_id"] == "page-0302"
        and correction["source_row_index"] == 11
        and correction["column"] == "delta_h"
        for correction in fixture["numeric_corrections"]
    )
    record = next(record for record in _records() if record["record_id"] == "page-0302")
    row = next(row for row in record["rows"] if row["source_row_index"] == 11)
    cell = row["cells"]["delta_h"]
    assert row["raw"][5] == "-218.291"
    assert cell["raw"] == "-218.291"
    assert cell["value"] == -218.291
    assert cell["ocr_suspect"] is True
    assert cell["ocr_check"] == "not_image_verified"
    assert "raw_ocr_token" not in cell
    assert not record["corrections"]
    manifest = loader.load_manifest(include_ocr_suspect=True)
    assert not any(
        correction["record_id"] == "page-0302"
        and correction.get("source_row_index") == 11
        and correction.get("column") == "delta_h"
        for correction in manifest["corrections"]
    )


def test_complete_page_three_numeric_image_fixture():
    fixture = json.loads((ROOT / "source/image-verified-fixture.json").read_text())
    record = _records()[0]
    for row, expected in zip(record["rows"], fixture["complete_numeric_pages"]["7"], strict=True):
        assert [row["cells"][c]["raw"] for c in harvest.COLUMNS] == expected
        assert all(not c["ocr_suspect"] for c in row["cells"].values())


def test_numeric_records_match_pre_extension_golden_pin():
    payload = [
        [record["record_id"], [row["raw"] for row in record["rows"]]]
        for record in _records()
    ]
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    assert len(payload) == 421
    assert sum(len(record[1]) for record in payload) == 6804
    assert digest == "7364ebad96703bb1fa8b09c6c5b5a439a814077c5c2b75e66fd6b2badd790d86"


def test_native_tokens_notes_and_html_census():
    pages = _source_pages()
    # Baseline stays EXACT as a regression guard over the originally verified prefix;
    # totals only grow as parallel page-range workers add their shards.
    assert len(pages) >= 48
    assert sum(x["type"] == "table" for p in pages[:40] for x in p["items"]) == 59
    assert sum(x["type"] == "table" for p in pages for x in p["items"]) >= 70
    by_pdf_page = {p["pdf_page"]: p for p in pages} if "pdf_page" in pages[0] else {
        i + 1: p for i, p in enumerate(pages)
    }
    for record in _records():
        assert record["pdf_page"] in by_pdf_page, (
            f"{record['record_id']} cites PDF page {record['pdf_page']} with no source-page entry; "
            "a page-range worker must ship its source/mineru-pages-pAAAA-pBBBB.jsonl shard"
        )
        items = by_pdf_page[record["pdf_page"]]["items"]
        table_index = record["source_ref"]["item_index"]
        source_rows = harvest._rows(items[table_index]["table_body"])
        for row in record["rows"]:
            assert row["raw"] == source_rows[row["source_row_index"]]
            for column, raw in zip(harvest.COLUMNS, row["raw"]):
                cell = row["cells"][column]
                assert cell.get("raw_ocr_token", cell["raw"]) == raw
                assert cell["value"] == harvest._cell(cell["raw"])["value"]
        assert record["notes"]["blocks_raw"] == harvest._note_blocks(items, table_index)
        assert record["notes"]["raw"] == "\n".join(record["notes"]["blocks_raw"])
        for item in items[table_index:]:
            if item["type"] == "text":
                assert item["text"] in record["notes"]["blocks_raw"]
            for note in item.get("table_footnote", []):
                assert note in record["notes"]["blocks_raw"]


def test_coverage_and_nonoxide_policy():
    manifest = loader.load_manifest(include_ocr_suspect=True)
    coverage = manifest["coverage"]
    records = _records()
    shard_ids = _shard_record_ids()
    base = [r for r in records if r["record_id"] not in shard_ids]
    complete = coverage["status"] == "complete"
    # While the ingest is PARTIAL, census.json describes only the base: page-range workers are
    # forbidden from touching it (five concurrent writers would collide) and the controller
    # regenerates it at completion. Once COMPLETE it describes every record.
    scope = records if complete else base
    assert coverage["status"] in {"partial", "complete"}
    assert coverage["records_examined"] == len(scope)
    assert coverage["matched"] + coverage["corrected"] + coverage["unverified"] == coverage["records_examined"]
    assert coverage["decoded_pdf_pages"] == [1, 432]
    printed = sorted(r["printed_page"] for r in scope)
    assert coverage["ingested_printed_pages"] == [printed[0], printed[-1]]
    if complete:
        assert coverage["remaining_printed_pages"] in ([], None), "a complete ingest leaves nothing outstanding"
        assert printed == list(range(printed[0], printed[-1] + 1)), "complete ingest must have no page gaps"
    else:
        assert coverage["remaining_printed_pages"][1] == 427
    assert manifest["record_count"] == len(scope)
    assert manifest["substance_count"] <= manifest["record_count"]
    # Holds at every instant, base and shards alike: one coverage entry per record, no orphans.
    audit_ids = [a["record_id"] for a in _audits()]
    assert len(audit_ids) == len(set(audit_ids)), "duplicate coverage entries across shards"
    assert set(audit_ids) == {r["record_id"] for r in records}
    # Baselines from the originally verified prefix stay EXACT so silent data loss still fails.
    assert sum(r["row_count"] for r in records[:34]) == 506
    assert sum(r["row_count"] for r in records) >= 627
    assert coverage["numeric_cell_count"] >= 5016
    assert coverage["numeric_cells_image_verified"] == sum(
        not cell["ocr_suspect"]
        for record in records
        for row in record["rows"]
        for cell in row["cells"].values()
    )
    assert manifest["compilation_role"]["non_oxide_policy"] == "warn_not_fail_closed"
    assert not manifest["compilation_role"]["scoring_eligible"]
    assert not manifest["compilation_role"]["validation_measurement"]
    assert not manifest["compilation_role"]["oxide_rail_default"]
    audits = _audits()
    assert [a["pdf_page"] for a in audits[:34]] == list(range(7, 41))
    # Coverage must describe exactly the records present, contiguously and in order --
    # relational rather than a frozen page list, so page-range shards can extend it.
    audit_pages = sorted(a["pdf_page"] for a in audits)
    assert audit_pages == sorted(r["pdf_page"] for r in records)
    # NOT contiguous in general: parallel page-range workers own DISJOINT ranges, so a
    # partial ingest legitimately has gaps between the base and each shard. Contiguity is a
    # property of a FINISHED ingest only, and is asserted when the compilation declares itself
    # complete -- requiring it earlier contradicts the parallel design.
    if coverage["status"] == "complete":
        assert audit_pages == list(range(audit_pages[0], audit_pages[-1] + 1)), "gap in coverage pages"
    assert tuple(sum(a["status"] == status for a in audits[:34]) for status in ("matched", "corrected", "unverified")) == (20, 13, 1)
    assert {a["record_id"] for a in audits} == {r["record_id"] for r in _records()}
    assert json.loads((ROOT / "census.json").read_text()) == coverage
    assert all(a["printed_quote"] and a["image_evidence"]["render_dpi"] == 300 for a in audits)
    assert len(manifest["feedstock_element_coverage"]) > 0
    for correction in manifest["corrections"]:
        assert correction["kind"] in {"repair", "reconstruction"}
        assert correction["ocr_token"] and correction["printed_token"] and correction["image_quote"]
        assert correction["pdf_page"] == correction["printed_page"] + 4


def test_every_yaml_parses():
    for path in [*ROOT.rglob("*.yaml"), ROOT.parent / "access-status.yaml"]:
        assert isinstance(yaml.safe_load(path.read_text()), dict), path


def test_access_status_serialization_matches_stored_bytes_and_rejects_legacy_quote():
    path = ROOT.parent / "access-status.yaml"
    stored = path.read_bytes()
    access = yaml.safe_load(stored)
    emitted = harvest._serialize_access_status(access).encode("utf-8")
    assert emitted == stored

    emitted_text = emitted.decode("utf-8")
    start = emitted_text.index("    citation: ", emitted_text.index("  fastchem_v3_1_3:"))
    end = emitted_text.index("\n    access:", start)
    citation = emitted_text[start:end]
    mutated_citation = citation.replace("    citation: ", "    citation: '", 1).rstrip() + "'"
    mutated = emitted_text[:start] + mutated_citation + emitted_text[end:]
    mutated_access = yaml.safe_load(mutated)
    assert (
        mutated_access["sources"]["fastchem_v3_1_3"]["citation"]
        == access["sources"]["fastchem_v3_1_3"]["citation"]
    )
    with pytest.raises(AssertionError):
        assert mutated.encode("utf-8") == stored


def test_exact_grid_duplicate_rows_and_clean_lookup():
    rows = loader.lookup_temperature("page-0003", 368.3)
    assert len(rows) == 2
    assert [r["cells"]["delta_h"]["value"] for r in rows] == [93.785, 93.689]
    assert loader.lookup_temperature("page-0003", 298.15)[0]["cells"]["cp"]["value"] == 8.6
    with pytest.raises(loader.PrintedTemperatureUnavailable):
        loader.lookup_temperature("page-0003", 299)
    with pytest.raises(KeyError):
        loader.lookup_temperature("page-9999", 298.15)
    for opt_in in (False, True):
        with pytest.raises(KeyError):
            loader.lookup_temperature("page-0014", 298.15, include_ocr_suspect=opt_in)
    records = list(loader.load_records(include_ocr_suspect=True))
    # The base prefix stays EXACT as a regression guard; the total grows with the ingest, so
    # assert it against the manifest's substance count rather than a frozen number.
    assert len([r for r in records if r["printed_page"] <= 36]) == 33
    assert len(records) == loader.load_manifest(include_ocr_suspect=True)["substance_count"]


@pytest.fixture
def clean_root(tmp_path):
    record = copy.deepcopy(_records()[0])
    # Image-verified table-only fixture; unverified prose is not part of this positive-control record.
    record.pop("notes")
    record["ambiguities"] = []
    manifest = {"entries": [{"record_id": record["record_id"], "path": "record.json", "record_kind": "substance",
                              "metadata_ocr_suspect": False, "ocr_suspect_count": 0}]}
    (tmp_path / "record.json").write_text(json.dumps(record))
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    return tmp_path


PUBLIC = {
    "load_manifest": lambda root, **kw: loader.load_manifest(root, **kw),
    "load_records": lambda root, **kw: list(loader.load_records(root, **kw)),
    "lookup_temperature": lambda root, **kw: loader.lookup_temperature("page-0003", 298.15, root, **kw),
}


def test_public_surface_enumeration_including_package_reexports():
    public = {n for n, v in inspect.getmembers(loader, inspect.isfunction) if not n.startswith("_")}
    curve_loader = {"load_published_curves"}
    assert public == PUBLIC.keys() | curve_loader
    assert not [n for n, v in inspect.getmembers(reference_data, inspect.isfunction) if v.__module__ == loader.__name__]
    assert all("include_ocr_suspect" in inspect.signature(getattr(loader, n)).parameters
               for n in public - curve_loader)


@pytest.mark.parametrize("entry_point", PUBLIC)
def test_each_public_surface_clean_positive_and_manifest_mutation(clean_root, entry_point):
    call = PUBLIC[entry_point]
    assert call(clean_root)
    path = clean_root / "manifest.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["entries"][0]["metadata_ocr_suspect"] = True
    path.write_text(yaml.safe_dump(manifest))
    with pytest.raises(loader.OCRSuspectRow):
        call(clean_root)
    assert call(clean_root, include_ocr_suspect=True)


@pytest.mark.parametrize("entry_point", ["load_records", "lookup_temperature"])
@pytest.mark.parametrize("mutation", ["metadata", "cell", "record"])
def test_record_mutations_cannot_bypass_stale_manifest(clean_root, entry_point, mutation):
    path = clean_root / "record.json"
    record = json.loads(path.read_text())
    if mutation == "metadata":
        record["metadata_ocr_suspect"] = True
    elif mutation == "cell":
        record["rows"][0]["cells"]["cp"]["ocr_suspect"] = True
    else:
        record["ocr_suspect"] = True
    path.write_text(json.dumps(record))
    with pytest.raises(loader.OCRSuspectRow):
        PUBLIC[entry_point](clean_root)
    assert PUBLIC[entry_point](clean_root, include_ocr_suspect=True)


def test_nested_note_suspect_does_not_escape_load_records(clean_root):
    path = clean_root / "record.json"
    record = json.loads(path.read_text())
    record["notes"] = {"ocr_suspect": True, "transitions": [{"temperature_K": 450}]}
    path.write_text(json.dumps(record))
    with pytest.raises(loader.OCRSuspectRow):
        list(loader.load_records(clean_root))
    assert list(loader.load_records(clean_root, include_ocr_suspect=True))
    assert loader.lookup_temperature("page-0003", 298.15, clean_root)


@pytest.mark.parametrize("location", ["manifest", "record"])
@pytest.mark.parametrize("kind", ["section_continuation_header", "formula_continuation_prefix", "unverified_identity"])
def test_structural_refusal_at_every_substance_boundary(clean_root, location, kind):
    if location == "manifest":
        path = clean_root / "manifest.yaml"
        data = yaml.safe_load(path.read_text())
        data["entries"][0]["record_kind"] = kind
        path.write_text(yaml.safe_dump(data))
    else:
        path = clean_root / "record.json"
        data = json.loads(path.read_text())
        data["record_kind"] = kind
        path.write_text(json.dumps(data))
    for opt_in in (False, True):
        assert list(loader.load_records(clean_root, include_ocr_suspect=opt_in)) == []
        with pytest.raises(KeyError):
            loader.lookup_temperature("page-0003", 298.15, clean_root, include_ocr_suspect=opt_in)


@pytest.mark.parametrize("captions, expected", [
    (["Al", "S(g)", "Aluminum Monosulfide (ideal gas)"], "identity_line_wrap_or_merge"),
    (["AlS(g) BS(g)", "Merged substances"], "multiple_substance_tokens"),
    (["AlS(g)", "Aluminum Monosulfide [Reaction: Al + S]"], "identity_and_reaction_merged"),
])
def test_wrap_merge_detector_flags_without_repair(captions, expected):
    items = [{"type": "table", "table_caption": captions, "table_body": "<table></table>"}]
    before = copy.deepcopy(items)
    assert expected in {f["kind"] for f in harvest._structure_detectors(items, 0)}
    assert items == before


def test_numeric_detector_is_not_a_repair():
    record = next(r for r in _records() if r["record_id"] == "page-0030")
    rows = copy.deepcopy(record["rows"])
    rows[14]["cells"]["log_k"].update(raw="-968", value=-968)
    before = copy.deepcopy(rows)
    assert any(f["kind"] == "adjacent_factor_approximately_1000" for f in harvest._numeric_detectors(rows))
    assert rows == before


def test_printed_estimate_and_phase_note_anchors_are_preserved():
    records = {r["record_id"]: r for r in _records()}
    assert "Data except enthalpy of formation at 298 K estimated." in records["page-0003"]["notes"]["raw"]
    assert "933.61 K, melting point of Al" in records["page-0008"]["notes"]["raw"]
    assert "2.580" in records["page-0008"]["notes"]["raw"]
    assert "Sources: Enthalpy of formation at 298 K based on Kiukkola" in records["page-0006"]["notes"]["raw"]


def test_continuation_repair_and_prose_image_anchors():
    records = {r["record_id"]: r for r in _records()}
    correction, = records["page-0040"]["corrections"]
    assert correction["kind"] == "repair"
    assert correction["ocr_token"][0] == "$B_{2}S_{3}(c,1)$ "
    assert correction["printed_token"] == "B₂S₃(c,l) / Diboron Trisulfide"
    assert correction["image_quote"] == "B₂S₃(c,l)\nDiboron Trisulfide"
    audits = {a["record_id"]: a for a in _audits()}
    assert "*Data except enthalpy of formation at 298 K estimated." in audits["page-0039"]["notes"]
    assert "*Data except enthalpy of formation at 298 K and temperature and enthalpy of fusion estimated." in audits["page-0040"]["notes"]
    assert "Phase change: 836 K, melting point of B₂S₃; ΔH° = 11.500 kcal/mol." in audits["page-0040"]["notes"]
    assert "Source: Data from Chase (17) who estimated those above 298 K." in audits["page-0044"]["notes"]
    assert "768 K, β - γ transition point of Ba; ΔH° = 0 kcal/mol." in audits["page-0044"]["notes"]
    for printed in range(37, 45):
        record = records[f"page-{printed:04d}"]
        assert all(c["ocr_suspect"] for row in record["rows"] for c in row["cells"].values())
        with pytest.raises(loader.OCRSuspectRow):
            loader.lookup_temperature(record["record_id"], 298.15)
        assert loader.lookup_temperature(record["record_id"], 298.15, include_ocr_suspect=True)
        assert {s["printed_form_ocr"].strip() for s in record["structural_records"]} == {
            str(printed), "B" if printed < 43 else "Ba"}


def test_valid_but_wrong_continuation_formula_cannot_certify():
    records = _records()
    audits = _audits()
    for item in records + audits:
        if item["record_id"] == "page-0041":
            item.update(formula="B2S2", formula_as_published="B₂S₂(g)")
    assert next(a for a in audits if a["record_id"] == "page-0041")["formula"] == "B2S2"
    assert_regression_raises_assertion_without_skip(
        lambda: _assert_image_anchors(records)
    )


@pytest.fixture
def corpus():
    return regolith_corpus_root()


def test_partial_corpus_skips_b689_at_first_missing_input(tmp_path: pathlib.Path):
    corpus_root = tmp_path / "regolith-corpus"
    pdf = corpus_root / "raw" / harvest.SOURCE_ID / f"{harvest.SOURCE_ID}.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"seed")
    missing = pdf.parent / "sidecar.yaml"

    with pytest.raises(pytest.skip.Exception, match=str(missing)):
        _require_b689_corpus_inputs(corpus_root, include_decode_chunks=True)


def test_rebuild_preserves_native_chunk_offsets_and_artifacts(corpus):
    _require_b689_corpus_inputs(corpus, include_decode_chunks=True)
    artifacts = harvest.build(corpus)
    audited = {a["record_id"] for a in _audits()}
    checked = skipped_controller = 0
    for path, content in artifacts.items():
        name = pathlib.Path(path).name
        record_id = name[:-len(".json")] if name.startswith("page-") and name.endswith(".json") else None
        if name == "census.json":
            # Regenerated by the controller from the shards at completion; the tool sees only
            # its base chunk. Its consistency with the records is asserted in the coverage test.
            skipped_controller += 1
            continue
        if name == "manifest.yaml":
            # The manifest's coverage block is CONTROLLER-maintained: workers are forbidden
            # from touching it and it is regenerated from the shards at completion, so the
            # tool cannot reproduce it. Everything else in the manifest must still match.
            _assert_b689_build_matches_committed(artifacts)
            checked += 1
            continue
        assert (harvest.ROOT / path).read_text() == content, path
        checked += 1
    assert checked, "rebuild check degenerate: no tool-owned artifact compared"
    assert skipped_controller == 1, "expected exactly census.json to be controller-regenerated"
    tool_records = sum(
        1 for path in artifacts
        if pathlib.Path(path).name.startswith("page-") and pathlib.Path(path).name.endswith(".json")
    )
    # The tool emits its base chunk; the manifest ledger covers page-range records too.
    assert checked >= tool_records, "builder records were not all compared with committed output"
    assert audited == {r["record_id"] for r in _records()}, "stored records and coverage disagree"
    manifest = yaml.safe_load(artifacts[str((ROOT / "manifest.yaml").relative_to(harvest.ROOT))])
    assert len(manifest["source_files"]) == 12
    mutated = copy.deepcopy(artifacts)
    record_key = next(
        key for key, content in mutated.items()
        if pathlib.Path(key).parent.name == "records" and json.loads(content)["corrections"]
    )
    record = json.loads(mutated[record_key])
    record["corrections"].pop()
    mutated[record_key] = json.dumps(record)
    with pytest.raises(AssertionError):
        _assert_b689_build_matches_committed(mutated)
    pages = _source_pages()
    source = corpus / "text" / harvest.SOURCE_ID / "mineru/chunk-p041-p080" / f"{harvest.SOURCE_ID}-p041-p080_content_list.json"
    items = json.loads(source.read_text())
    for pdf_page in range(41, 49):
        by_page = {p["pdf_page"]: p for p in pages}
        assert by_page[pdf_page] == {"pdf_page": pdf_page, "items": [i for i in items if i["page_idx"] == pdf_page - 41]}


def test_rebuild_refuses_missing_later_decode(tmp_path):
    corpus = tmp_path / "corpus"
    missing_chunk = "p081-p120"
    missing_chunk_dir = f"chunk-{missing_chunk}"
    _write_b689_raw_checksum(corpus)
    _, _, source_chunks = harvest._b689_source_inputs(corpus)
    for first, last, _, source_path in source_chunks[:2]:
        source_path.parent.mkdir(parents=True)
        source_path.write_text(
            json.dumps([{"page_idx": page} for page in range(last - first + 1)])
        )

    def probe_missing_later_decode() -> None:
        _require_b689_corpus_inputs(
            corpus,
            include_decode_chunks=False,
            decode_chunks_before=missing_chunk,
        )
        (tmp_path / "raw").symlink_to(corpus / "raw", target_is_directory=True)
        decode = tmp_path / "text" / harvest.SOURCE_ID / "mineru"
        decode.mkdir(parents=True)
        for chunk in (corpus / "text" / harvest.SOURCE_ID / "mineru").glob("chunk-*"):
            if chunk.name != missing_chunk_dir:
                (decode / chunk.name).symlink_to(chunk, target_is_directory=True)
        with pytest.raises(FileNotFoundError, match=missing_chunk_dir):
            harvest.build(tmp_path)

    assert_regression_completes_without_skip(probe_missing_later_decode)


def _assert_rebuild_refuses_audit_gap(corpus_root, destination, monkeypatch):
    (destination / "source").mkdir(parents=True)
    audits = _audits()
    (destination / "source/formula-audit.jsonl").write_text(
        "\n".join(json.dumps(a) for a in audits if a["pdf_page"] != 41)
    )
    monkeypatch.setattr(harvest, "DEST", destination)
    with pytest.raises(ValueError, match="every table page"):
        harvest.build(corpus_root)


def test_rebuild_refuses_audit_gap(corpus, tmp_path, monkeypatch):
    _require_b689_corpus_inputs(corpus, include_decode_chunks=False)
    _assert_rebuild_refuses_audit_gap(corpus, tmp_path, monkeypatch)


def test_audit_gap_refusal_runs_without_decode_chunks(tmp_path, monkeypatch):
    corpus_root = tmp_path / "regolith-corpus"
    _write_b689_raw_checksum(corpus_root)

    def probe_audit_gap_without_decode_chunks() -> None:
        _require_b689_corpus_inputs(corpus_root, include_decode_chunks=False)
        _assert_rebuild_refuses_audit_gap(
            corpus_root, tmp_path / "audit-gap", monkeypatch
        )

    assert_regression_completes_without_skip(probe_audit_gap_without_decode_chunks)
