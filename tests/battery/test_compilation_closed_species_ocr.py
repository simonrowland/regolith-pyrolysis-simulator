import json
import re
from pathlib import Path

import pytest

from simulator.battery.migrate import Migrator
from simulator.battery.score import parse_species_formula
from simulator.reference_data import janaf as janaf_module


REPO_ROOT = Path(__file__).resolve().parents[2]

PANKRATZ_DECIMAL_FORMULA_PINS = (
    ("table-0426", "NbC.98", (("C", 0.98), ("Nb", 1.0)), 135, 139),
    ("table-0430", "PuC.82", (("C", 0.82), ("Pu", 1.0)), 135, 139),
    ("table-0431", "PuC.88", (("C", 0.88), ("Pu", 1.0)), 136, 140),
    ("table-0448", "VC.5", (("C", 0.5), ("V", 1.0)), 139, 143),
    ("table-0449", "VC.88", (("C", 0.88), ("V", 1.0)), 139, 143),
    ("table-1093", "MoN.5", (("Mo", 1.0), ("N", 0.5)), 256, 260),
)

B2131_FORMULA_PAGE_PINS = (
    (193, "Fe3O4"),
    (227, "ZnO"),
    (281, "NaNO3"),
    (290, "KAl3(OH)6(SO4)2"),
    (291, "K2Mg2(SO4)3"),
    (295, "Na2SO4"),
    (303, "Al2SiO4F2"),
    (307, "Al6Si2O13"),
    (311, "Be3Al2(Si6O18)"),
    (312, "Be4Si2O7(OH)2"),
    (313, "CaAl2Si2O7(OH)2·H2O"),
    (315, "Ca2Al3Si3O12(OH)"),
    (316, "Ca3Al2Si3O12"),
    (319, "Ca3Fe2Si3O12"),
    (327, "Ca3Si2O7"),
    (328, "Ca3Si3O8(OH)2"),
    (329, "Ca5(SiO4)2CO3"),
    (330, "Ca5Si2O7(CO3)2"),
    (333, "Fe3Al2Si3O12"),
    (336, "Mg3Al2Si3O12"),
    (337, "Mg3Al2Si3O12"),
    (348, "CaMgSi2O6"),
    (358, "Ca2Mg5Si8O22(OH)2"),
    (361, "Na2Mg3Al2Si8O22(OH)2"),
    (363, "CaAl2Si2O8"),
    (364, "Ca2Al2SiO6(OH)2"),
    (365, "Ca4Al6Si6O24CO3"),
    (381, "Al2Si2O5(OH)2"),
    (383, "Al2Si4O10(OH)2"),
    (384, "CaAl2[Al2Si2]O10(OH)2"),
    (385, "Ca2Al[AlSi3O10](OH)2"),
    (386, "KAl2[AlSi3O10](OH)2"),
    (387, "KAl2[AlSi3O10](OH)2"),
    (388, "KFe3[AlSi3O10](OH)2"),
    (389, "KMg3[AlSi3O10](OH)2"),
    (390, "KMg3[AlSi3O10](OH)2"),
    (393, "Mg3Si4O10(OH)2"),
    (396, "NaAl2[AlSi3O10](OH)2"),
)


def test_pankratz_oxygen_ocr_formula_migrates_as_closed_species() -> None:
    source = (
        REPO_ROOT
        / "data/literature/compilations/pankratz-1984-usbm-b677/records/table-0127.json"
    )
    migrator = Migrator(root=REPO_ROOT)

    migrator._migrate_compilation_file(source)

    observations = list(migrator.result.observations.values())
    assert [observation.observation_id for observation in observations] == [
        "pankratz-1984-usbm-b677:table-0127:cp",
        "pankratz-1984-usbm-b677:table-0127:S",
        "pankratz-1984-usbm-b677:table-0127:H_minus_H298",
    ]
    assert {
        observation.identity.species.formula for observation in observations
    } == {"O2"}
    assert parse_species_formula("O2") is not None


@pytest.mark.parametrize(
    (
        "source_id",
        "record_name",
        "expected_formula",
        "expected_atoms",
        "published_page",
        "pdf_page",
    ),
    [
        (
            "pankratz-1984-usbm-b677",
            "table-1174.json",
            "Fe.947O",
            (("Fe", 0.947), ("O", 1.0)),
            270,
            274,
        ),
        (
            "robie-hemingway-1995-usgs-b2131",
            "high-temperature-p190.json",
            "Fe.947O",
            (("Fe", 0.947), ("O", 1.0)),
            190,
            196,
        ),
        (
            "robie-hemingway-1995-usgs-b2131",
            "high-temperature-p184.json",
            "CeO2",
            (("Ce", 1.0), ("O", 2.0)),
            184,
            190,
        ),
        (
            "robie-hemingway-1995-usgs-b2131",
            "high-temperature-p191.json",
            "FeO",
            (("Fe", 1.0), ("O", 1.0)),
            191,
            197,
        ),
        (
            "robie-hemingway-1995-usgs-b2131",
            "high-temperature-p228.json",
            "ZrO2",
            (("O", 2.0), ("Zr", 1.0)),
            228,
            234,
        ),
    ],
)
def test_compilation_formula_pins_migrate_image_verified_formula(
    source_id: str,
    record_name: str,
    expected_formula: str,
    expected_atoms: tuple[tuple[str, float], ...],
    published_page: int,
    pdf_page: int,
) -> None:
    source = (
        REPO_ROOT
        / "data/literature/compilations"
        / source_id
        / "records"
        / record_name
    )
    record = json.loads(source.read_text(encoding="utf-8"))
    assert record["formula_as_published"] == expected_formula
    assert record["page"] == published_page
    assert record["pdf_page"] == pdf_page
    if source_id == "pankratz-1984-usbm-b677":
        assert record["formula_token"]["value"] == expected_formula
        assert record["formula_token"]["ocr_check"] == "image_proven_correction"
        assert record["formula_token"]["ocr_suspect"] is True
    elif record_name in {"high-temperature-p184.json", "high-temperature-p228.json"}:
        formula_token = next(
            token
            for section in record["metadata"]
            if section["section"] == "heading"
            for token in section["tokens"]
            if token.get("ocr_check") == "image_verified"
        )
        assert formula_token["value"] == expected_formula

    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_compilation_file(source)
    observations = tuple(migrator.result.observations.values())

    assert observations
    for observation in observations:
        species = observation.identity.species
        assert species.formula == expected_formula
        assert parse_species_formula(species.formula, species=species) == expected_atoms


def test_pankratz_vanadium_nitride_formula_name_conflict_stays_unknown() -> None:
    source = (
        REPO_ROOT
        / "data/literature/compilations/pankratz-1984-usbm-b677/records/table-1112.json"
    )
    record = json.loads(source.read_text(encoding="utf-8"))
    assert record["formula_as_published"] == "W.465"
    assert record["name_as_published"] == "Vanadium nitride"
    assert record["page"] == 259
    assert record["pdf_page"] == 263

    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_compilation_file(source)
    observations = tuple(migrator.result.observations.values())

    assert observations
    for observation in observations:
        species = observation.identity.species
        assert species.formula == "W.465"
        assert parse_species_formula(species.formula, species=species) is None
        location = observation.locator.note or ""
        assert record["source_locator"]["file"] in location
        assert f"table_index={record['source_locator']['table_index']}" in location


def test_pankratz_printed_decimal_formula_rows_migrate_without_rounding() -> None:
    source_dir = (
        REPO_ROOT
        / "data/literature/compilations/pankratz-1984-usbm-b677/records"
    )
    for record_id, expected_formula, expected_atoms, page, pdf_page in (
        PANKRATZ_DECIMAL_FORMULA_PINS
    ):
        record_path = source_dir / f"{record_id}.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["formula_as_published"] == expected_formula
        assert record["page"] == page
        assert record["pdf_page"] == pdf_page
        assert parse_species_formula(expected_formula) == expected_atoms

        migrator = Migrator(root=REPO_ROOT)
        migrator._migrate_compilation_file(record_path)
        observations = tuple(migrator.result.observations.values())

        assert observations
        for observation in observations:
            species = observation.identity.species
            assert species.formula == expected_formula
            assert parse_species_formula(species.formula, species=species) == expected_atoms


def test_pankratz_decimal_count_mutation_probe_detects_old_janaf_grammar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def assert_decimal_formulas_parse() -> None:
        for _record_id, formula, expected_atoms, _page, _pdf_page in (
            PANKRATZ_DECIMAL_FORMULA_PINS
        ):
            assert parse_species_formula(formula) == expected_atoms

    assert_decimal_formulas_parse()
    monkeypatch.setattr(
        janaf_module,
        "FORMULA_TOKEN_RE",
        re.compile(r"([A-Z][a-z]?)(\d+(?:\.\d+)?)?"),
    )
    with pytest.raises(AssertionError):
        assert_decimal_formulas_parse()


@pytest.mark.parametrize(("page", "expected_formula"), B2131_FORMULA_PAGE_PINS)
def test_b2131_missing_formula_records_use_image_verified_page_formula(
    page: int, expected_formula: str
) -> None:
    record_path = (
        REPO_ROOT
        / "data/literature/compilations/robie-hemingway-1995-usgs-b2131/records"
        / f"high-temperature-p{page}.json"
    )
    record = json.loads(record_path.read_text(encoding="utf-8"))

    assert record["page"] == page
    assert record["pdf_page"] == page + 6
    assert record["formula_as_published"] == expected_formula
    assert record["formula_token"] == {
        "raw": expected_formula,
        "value": expected_formula,
        "ocr_suspect": False,
        "ocr_check": "image_verified",
    }

    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_compilation_file(record_path)
    observations = tuple(migrator.result.observations.values())

    assert observations
    for observation in observations:
        species = observation.identity.species
        assert species.formula == expected_formula
        assert parse_species_formula(species.formula, species=species) is not None


@pytest.mark.parametrize(
    ("name", "printed_formula"),
    [
        ("Oxygen (ideal monatomic gas)", "0"),
        ("Oxygen, ozone (ideal triatomic gas)", "O3"),
        ("Niobium carbide", "NbC.98"),
        ("Sbullet", "Sbullet"),
        ("Fe(1-x)O", "Fe(1-x)O"),
    ],
)
def test_closed_species_ocr_rule_does_not_expand_to_unlisted_names(
    name: str, printed_formula: str
) -> None:
    record = {
        "name_as_published": name,
        "formula_token": {"ocr_suspect": True},
    }

    assert (
        Migrator._normalize_compilation_formula(record, printed_formula)
        == printed_formula
    )


def test_closed_species_ocr_rule_strips_formula_markup_before_matching() -> None:
    record = {
        "name_as_published": "Oxygen",
        "formula_token": {"ocr_suspect": True},
    }

    assert (
        Migrator._normalize_compilation_formula(record, r"$0_{2}(g)$")
        == "O2"
    )


def test_closed_species_ocr_rule_requires_ocr_suspicion() -> None:
    record = {
        "name_as_published": "Oxygen",
        "formula_token": {"ocr_suspect": False},
    }

    assert Migrator._normalize_compilation_formula(record, "02") == "02"


def test_closed_species_ocr_rule_requires_printed_formula_match() -> None:
    record = {
        "name_as_published": "Oxygen",
        "formula_token": {"ocr_suspect": True},
    }

    assert Migrator._normalize_compilation_formula(record, "O") == "O"
