"""NIST-JANAF 4th edition compilation loader.

Reads ``data/literature/compilations/janaf/`` (one YAML/JSON file per
table). Numbers stay as published tokens; there is no unit conversion,
smoothing, phase merging, or integer rewrite of printed formulas.

Source ``.txt`` bytes are not in git. Source round-trip tests re-parse
available original downloads and compare complete printed-token rows;
unavailable sources are explicitly unverified. The same native parser
supports the harvester, preserving blank cells by header position.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Sequence,
)

from simulator.physical_constants import NASA_CEA_R_J_MOL_K
from simulator.yaml_cache import load_cached_safe_yaml

ROOT = Path(__file__).resolve().parents[2]
COMPILATION_ROOT = ROOT / "data" / "literature" / "compilations" / "janaf"
TABLES_DIR = COMPILATION_ROOT / "tables"
MANIFEST_PATH = COMPILATION_ROOT / "manifest.yaml"
FEEDSTOCKS_PATH = ROOT / "data" / "feedstocks.yaml"
SOURCE_CACHE_REL = "data/literature/compilations/janaf/source-cache"
SOURCE_CACHE_DIR = ROOT / "data" / "literature" / "compilations" / "janaf" / "source-cache"
SIDECAR_PATH = COMPILATION_ROOT / "source" / "sidecar.yaml"
SCHEMA_VERSION = "literature_compilation.v1"
MANIFEST_SCHEMA = "literature_compilation_manifest.v1"
SOURCE_ID = "nist-janaf-4th"

VALUE_KEYS = (
    "temperature",
    "heat_capacity",
    "entropy",
    "negative_gibbs_enthalpy_function",
    "enthalpy_increment",
    "formation_enthalpy",
    "formation_gibbs_energy",
    "log10_formation_equilibrium_constant",
)
VALUE_COLUMNS = (
    ("temperature", "T/K"),
    ("heat_capacity", "Cp°"),
    ("entropy", "S°"),
    ("negative_gibbs_enthalpy_function", "-[G°-H°(Tr)]/T"),
    ("enthalpy_increment", "H-H°(Tr)"),
    ("formation_enthalpy", "ΔfH°"),
    ("formation_gibbs_energy", "ΔfG°"),
    ("log10_formation_equilibrium_constant", "log Kf"),
)
HEADER_ALIASES = ("T/K", "T(K)")
NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?$")
# After taking the first eight column positions and stripping trailing
# empty fields, numeric-first structured rows in this corpus have one of
# these content counts (1=T-only placeholder, 2=T+Cp only, 5=empty
# formation tail, 6=partial formation tail, 7=blank log Kf, 8=full row).
STRUCTURED_CONTENT_COUNTS = frozenset({1, 2, 5, 6, 7, 8})
NON_DATA_MARKER_KIND = "non_data_marker"
NON_DATA_MARKER_REASON = (
    "non-data marker line; no numeric thermochemical token"
)
REFUSED_LAYOUT_KIND = "refused_layout"
TRAILING_EMPTY_LAYOUT_REASON = (
    "row reaches the expected field count through trailing empty fields alone"
)
STRUCTURED_LAYOUT_REASON = (
    "stripped field count is not a printed structured layout"
)
INCONSISTENT_LAYOUT_REASON = (
    "raw field count does not match the table's printed layout for this row shape"
)
# 10 K is gcd(20, 50, 100): H-063 prints 20 K inserts (280–480), many
# tables print 250/350/450, and the 100 K ladder is universal. Structured
# rows never print a non-integer T other than the 298.15 K reference.
PRINTED_GRID_QUANTUM_K = Decimal("10")
REFERENCE_TEMPERATURE_K = Decimal("298.15")
# Max consecutive 100 K-ladder gap in the 1,655-table corpus is 400 K
# (Ta-003/Ta-004: 5600 → 6000). 616 tables skip 200 K around a labelled
# transition; five skip 300 K; two skip 400 K. A jump larger than 400 K
# is not a printed structured spacing of any table.
PRINTED_GRID_MAX_STEP_K = Decimal("400")
GRID_RANGE_REASON = (
    "temperature is not in this table's printed temperature set"
)
GRID_ORDER_REASON = (
    "temperature is not ordered within the printed table grid"
)
NIST_TAIL_PARSE_REPAIR = "nist_tail_whitespace_signs_restored"
NIST_TAIL_DFH_ABSENCE_REPAIR = "nist_tail_dfh_sign_undetermined"
NIST_TAIL_UNRESOLVED_KIND = "nist_tail_whitespace_signs_unresolved"
PAGE_READ_SIGNS = (
    {
        "table_id": "Cu-020",
        "temperature_as_published": "1600",
        "column": "delta-f H",
        "printed_token": "-123.836",
        "page_locator": (
            "https://janaf.nist.gov/pdf/JANAF-FourthEd-1998-Copper.pdf#page=20; "
            "SHA-256 d161dc6535ffa6c579357f7489573f402610fbbf94018d703b6aa350c59d3773; "
            "printed p. 1024"
        ),
        "crop_note": (
            "https://janaf.nist.gov/pdf/JANAF-FourthEd-1998-Copper.pdf#page=20; "
            "SHA-256 d161dc6535ffa6c579357f7489573f402610fbbf94018d703b6aa350c59d3773; "
            "printed p. 1024 / PDF p. 20, Table Cu-020, rows 1500, 1600, and 1700 K; "
            "crop shows the ΔfH° header and row signs."
        ),
    },
    {
        "table_id": "O-007",
        "temperature_as_published": "1200",
        "column": "delta-f H",
        "printed_token": "-189.588",
        "page_locator": (
            "https://janaf.nist.gov/pdf/JANAF-FourthEd-1998-Oxygen.pdf#page=7; "
            "SHA-256 6c786ff5ec1c66c7c9bed29e0c358843ca677bccd8e09a7a19e5db3584ae5d3c; "
            "printed p. 1723"
        ),
        "crop_note": (
            "https://janaf.nist.gov/pdf/JANAF-FourthEd-1998-Oxygen.pdf#page=7; "
            "SHA-256 6c786ff5ec1c66c7c9bed29e0c358843ca677bccd8e09a7a19e5db3584ae5d3c; "
            "printed p. 1723 / PDF p. 7, Table O-007, rows 1100, 1159 transition, "
            "1200, 1300 K; crop shows PbO(l) header, ΔfH° column, and those rows"
        ),
    },
)
PAGE_READ_SIGN_MAGNITUDE_MISMATCH_KIND = "page_read_sign_magnitude_mismatch"
PAGE_READ_SIGN_MAGNITUDE_MISMATCH_REASON = (
    "page-read sign magnitude does not match the text-layer magnitude"
)
JANAF_R_J_MOL_K = Decimal("8.31441")


def _janaf_rt_j_per_mol_K(temperature_K: Decimal) -> Decimal:
    """Return JANAF R*T in J/mol for a temperature in kelvin."""

    return JANAF_R_J_MOL_K * temperature_K


def _janaf_rt_ln_10_j_per_mol_K(temperature_K: Decimal) -> Decimal:
    """Return JANAF R*T*ln(10), the Gibbs-to-dex denominator in J/mol."""

    # ΔG (J/mol) divided by R*T*ln(10) (J/mol) gives a dimensionless dex value.
    return _janaf_rt_j_per_mol_K(temperature_K) * Decimal(10).ln()


# Decimal subscripts are retained. Charge is optional.
FORMULA_TOKEN_RE = re.compile(r"([A-Z][a-z]?)(\d+(?:\.\d+)?)?")
CHARGE_RE = re.compile(r"[+\-\u2212]$")
PHASE_SUFFIX_RE = re.compile(r"\((ref|cr|l|cr,l|g|l,g|fl)\)$")
SUBSCRIPT_ONE_RE = re.compile(r"([A-Z][a-z]?)1(?=[A-Z]|[+-]|$)")

# Review F2: these eleven printed formulas were integerised in c35ea8e1.
NON_STOICHIOMETRIC_TABLES: dict[str, dict[str, str]] = {
    "C-001": {
        "formula_as_published": "NbC0.98",
        "previous_integerised_formula": "CNb",
    },
    "Fe-001": {
        "formula_as_published": "Fe0.947O",
        "previous_integerised_formula": "FeO",
    },
    "Fe-002": {
        "formula_as_published": "Fe0.877S",
        "previous_integerised_formula": "FeS",
    },
    "H-097": {
        "formula_as_published": "H15O10.5S1",
        "previous_integerised_formula": "H15O10S",
    },
    "Mo-011": {
        "formula_as_published": "MoO2.750",
        "previous_integerised_formula": "MoO2",
    },
    "Mo-012": {
        "formula_as_published": "MoO2.875",
        "previous_integerised_formula": "MoO2",
    },
    "Mo-013": {
        "formula_as_published": "MoO2.889",
        "previous_integerised_formula": "MoO2",
    },
    "N-001": {
        "formula_as_published": "VN0.465",
        "previous_integerised_formula": "NV",
    },
    "O-049": {
        "formula_as_published": "WO2.72",
        "previous_integerised_formula": "O2W",
    },
    "O-050": {
        "formula_as_published": "WO2.90",
        "previous_integerised_formula": "O2W",
    },
    "O-051": {
        "formula_as_published": "WO2.96",
        "previous_integerised_formula": "O2W",
    },
}

# JANAF has no {El}-index.html for these feedstock elements (HTTP 404).
PINNED_JANAF_ABSENT_ELEMENTS = (
    "Ag", "As", "Au", "Bi", "Cd", "Ce", "Dy", "Er", "Eu", "Gd", "Ge",
    "In", "La", "Lu", "Nd", "Pt", "Sb", "Sc", "Se", "Sm", "Sn", "Te",
    "Th", "U", "Y", "Yb",
)

NON_STOICH_AMBIGUITY_REASON = (
    "Printed formula has non-integer subscripts; formula_as_published "
    "retained verbatim. formula_normalised keeps decimal coefficients; "
    "integer rewrite forbidden."
)
FORMULA_NORMALISED_RULE = (
    "formula_normalised is formula_as_published with trailing ion charge "
    "stripped, LaTeX-style _{n} subscripts flattened to n, and integer "
    "subscript-1 dropped. Decimal coefficients are kept exactly; they are "
    "never rounded to integers."
)

COMPILATION_SOURCE = {
    "database": "NIST Standard Reference Database 13",
    "citation": (
        "Chase, M. W. Jr., NIST-JANAF Thermochemical Tables, 4th Edition, "
        "J. Phys. Chem. Ref. Data Monograph 9 (1998)"
    ),
    "doi": "10.18434/T42S31",
    "official_url": "https://janaf.nist.gov/",
    "formula_index_url": "https://janaf.nist.gov/formula.html",
    "licence": (
        'Quoted from NIST SRD 13 (https://data.nist.gov/od/id/'
        "ECBCC1C1301D2ED9E04306570681B10735): \"These data are public.\" "
        "Quoted from https://www.nist.gov/copyrights-disclaimers: "
        '"With the exception of material marked as copyrighted, information '
        "presented on NIST sites are considered public information and may "
        'be distributed or copied."'
    ),
}

COMPILATION_ROLE = {
    "kind": "assessed_thermodynamic_functions",
    "engine_reference_input": True,
    "validation_measurement": False,
    "scoring_eligible": False,
    "battery_refusal": "gibbs_table_not_runtime_observable",
    "circularity_warning": (
        "Do not validate an engine against a compilation it consumes."
    ),
    # Declared engine_point disposition. Copied onto each generated row.
    # Peer pure-mineral Gibbs tables share the role flags above and do not
    # set this; readiness selects on the row field, not on a source id.
    "pure_substance_reference": True,
}

_NON_FORMULA_FEEDSTOCK_KEYS = frozenset(
    {
        "carbonaceous_organic",
        "carbonate_salts",
        "organics",
        "CH4_NH3_HCN",
        "CO_CO2",
    }
)
_FEEDSTOCK_COMPOSITION_SECTIONS = (
    "composition_wt_pct",
    "elemental_composition",
    "non_oxide_components",
    "bulk_additions",
    "structural_water",
    "trace_elements",
    "solar_wind_volatiles",
)
_FORMULA_KEY_RE = re.compile(r"^(?:[A-Z][a-z]?(?:\d+(?:\.\d+)?)?)+$")
ELEMENT_SYMBOLS = frozenset(
    {
        "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne",
        "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar", "K", "Ca",
        "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn",
        "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb", "Sr", "Y", "Zr",
        "Nb", "Mo", "Tc", "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn",
        "Sb", "Te", "I", "Xe", "Cs", "Ba", "La", "Ce", "Pr", "Nd",
        "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb",
        "Lu", "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg",
        "Tl", "Pb", "Bi", "Po", "At", "Rn", "Fr", "Ra", "Ac", "Th",
        "Pa", "U", "Np", "Pu",
    }
)


class JanafParseError(ValueError):
    """Unrecoverable JANAF table parse defect."""


@dataclass
class ParsedTxtTable:
    """Native NIST ``.txt`` parse: 8-column rows plus short-row ambiguities."""

    title_lines: list[str]
    header_as_published: str
    values: list[dict[str, Any]]
    parse_ambiguities: list[dict[str, Any]] = field(default_factory=list)


def parse_published_number(token: str) -> float | None:
    """Parse a JANAF cell token. Non-numeric cells stay None, never guessed."""

    cleaned = str(token).strip()
    if cleaned == "" or cleaned.upper() == "INFINITE":
        return None
    if NUMBER_RE.fullmatch(cleaned):
        return float(cleaned)
    return None


def _looks_like_concatenated_numbers(token: str) -> bool:
    return token.count(".") >= 2 and re.fullmatch(r"[0-9Ee+.-]+", token) is not None


def _is_thermo_token(token: str) -> bool:
    cleaned = token.strip()
    return cleaned.upper() == "INFINITE" or NUMBER_RE.fullmatch(cleaned) is not None


def _strip_trailing_empty(fields: list[str]) -> list[str]:
    content = list(fields)
    while content and content[-1] == "":
        content.pop()
    return content


def _ambiguity_record(
    *,
    line_number: int,
    line: str,
    reason: str,
    table_id: str,
    url: str,
    kind: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "line_number": line_number,
        "raw_line": line,
        "reason": reason,
        "locator": {"table_id": table_id, "url": url},
    }
    if kind is not None:
        record["kind"] = kind
    return record


@dataclass
class _LineCandidate:
    line_number: int
    line: str
    raw_n: int
    content: list[str]
    first_is_number: bool
    concatenated: bool
    all_thermo_tokens: bool
    temperature: float | None
    whitespace_tail: tuple[str, str, str] | None = None


def _line_candidate(line_number: int, line: str) -> _LineCandidate:
    raw_fields = [field.strip() for field in line.split("\t")]
    raw_n = len(raw_fields)
    head = raw_fields[: len(VALUE_COLUMNS)] if raw_n >= len(VALUE_COLUMNS) else raw_fields
    content = _strip_trailing_empty(head)
    first = content[0] if content else ""
    first_is_number = NUMBER_RE.fullmatch(first) is not None
    concatenated = _looks_like_concatenated_numbers(first)
    temperature = parse_published_number(first) if first_is_number else None
    return _LineCandidate(
        line_number=line_number,
        line=line,
        raw_n=raw_n,
        content=content,
        first_is_number=first_is_number,
        concatenated=concatenated,
        all_thermo_tokens=bool(content) and all(_is_thermo_token(token) for token in content),
        temperature=temperature,
    )


def _whitespace_tail_candidate(line_number: int, line: str) -> _LineCandidate | None:
    """Recognize five tab-separated columns followed by three space-separated numbers."""

    fields = [field.strip() for field in line.split("\t")]
    if len(fields) != 6 or not all(_is_thermo_token(token) for token in fields[:5]):
        return None
    tail = fields[5].split()
    if len(tail) != 3 or not all(NUMBER_RE.fullmatch(token) for token in tail):
        return None
    content = fields[:5] + tail
    temperature = parse_published_number(content[0])
    if temperature is None:
        return None
    return _LineCandidate(
        line_number=line_number,
        line=line,
        raw_n=len(fields),
        content=content,
        first_is_number=True,
        concatenated=False,
        all_thermo_tokens=True,
        temperature=temperature,
        whitespace_tail=tuple(tail),
    )


def _continuity_sign(
    candidates: list[_LineCandidate],
    temperature: Decimal,
    *,
    line_number: int,
    transition_marker_lines: list[int],
) -> tuple[int | None, str | None]:
    neighbors: list[tuple[Decimal, Decimal, int]] = []
    for candidate in candidates:
        candidate_temperature = _candidate_temperature_decimal(candidate)
        if candidate_temperature is None or len(candidate.content) <= 5:
            continue
        value = parse_published_number(candidate.content[5])
        if value is not None:
            neighbors.append(
                (candidate_temperature, Decimal(str(value)), candidate.line_number)
            )
    before = [item for item in neighbors if item[0] < temperature]
    after = [item for item in neighbors if item[0] > temperature]
    if not before or not after:
        return None, "formation sign is not resolved by neighboring rows"
    left = max((item[0], item[1]) for item in before)
    right = min((item[0], item[1]) for item in after)
    left_line = next(item[2] for item in before if item[:2] == left)
    right_line = next(item[2] for item in after if item[:2] == right)
    if any(
        min(line_number, neighbor_line) < marker_line < max(line_number, neighbor_line)
        for neighbor_line in (left_line, right_line)
        for marker_line in transition_marker_lines
    ):
        return None, "formation enthalpy neighbors span a transition marker"
    _left_t, left_value = left
    _right_t, right_value = right
    if left_value == 0 or right_value == 0:
        return None, "formation enthalpy neighbor is zero"
    if (left_value > 0) != (right_value > 0):
        return None, "formation enthalpy neighbors have opposite signs"
    return (1 if left_value > 0 else -1), None


def _gibbs_sign_from_neighbors(left: Decimal, right: Decimal) -> int | None:
    """Return a formation-Gibbs sign only when both neighbors pin it."""

    if left == 0 or right == 0 or (left > 0) != (right > 0):
        return None
    if min(abs(left), abs(right)) <= abs(right - left):
        return None
    return 1 if left > 0 else -1


def _element_reference_gibbs_sign(
    formula: str, state: str, *, has_zero_reference_interval: bool
) -> int | None:
    composition = formula_composition(formula)
    if (
        composition is None
        or len(composition) != 1
        or state not in {"cr", "l", "cr,l", "fl"}
        or not has_zero_reference_interval
    ):
        return None
    # Premise: an element's reference phase is the stable phase at each T.
    # Algebra: G_ref is the minimum Gibbs energy among its phases, so for any
    # other phase ΔfG = G_phase - G_ref >= 0 (equality at a reference-state
    # interval or transition). Values are kJ/mol. Sanity: parsed rows after
    # transitions in the 17 audited element tables all have ΔfG > 0.
    return 1


def _title_formula_and_state(title_lines: list[str]) -> tuple[str, str, str]:
    """Return (name, printed formula, state) from a NIST JANAF title line."""

    if not title_lines:
        return "", "", ""
    line = title_lines[0]
    left, _separator, right = line.partition("\t")
    name = left.strip()
    state = ""
    published = ""
    paren = re.search(r"\(([^()]*)\)\s*$", name)
    if paren:
        published = paren.group(1).strip()
        name = name[: paren.start()].strip()
    if right:
        right = right.strip()
        state_match = re.search(r"\((ref|cr|l|cr,l|g|l,g|fl)\)$", right)
        if state_match:
            state = state_match.group(1)
            hill = right[: state_match.start()]
            if not published or formula_composition(published) != formula_composition(hill):
                published = hill
    return name, published, state


def _is_nist_typed_absent_enthalpy_cell(cell: object) -> bool:
    if not isinstance(cell, Mapping) or cell.get("value") is not None:
        return False
    token = str(cell.get("as_published") or "")
    locator = cell.get("locator")
    if not isinstance(locator, Mapping):
        return False
    tokens = locator.get("raw_tail_tokens")
    return bool(
        locator.get("parse_repair") == NIST_TAIL_DFH_ABSENCE_REPAIR
        and isinstance(locator.get("parse_repair_reason"), str)
        and locator.get("parse_repair_reason", "").strip()
        and isinstance(tokens, list)
        and len(tokens) == 3
        and all(isinstance(item, str) and NUMBER_RE.fullmatch(item) for item in tokens)
        and token == tokens[0]
    )


def is_nist_tail_signed_repair_cell(cell: object) -> bool:
    """Whether a published numeric cell stores the sign-restored magnitude."""

    if not isinstance(cell, Mapping):
        return False
    token = cell.get("as_published")
    stored = cell.get("value")
    locator = cell.get("locator")
    if (
        not isinstance(token, str)
        or not NUMBER_RE.fullmatch(token.strip())
        or stored is None
        or not isinstance(locator, Mapping)
        or locator.get("parse_repair") != NIST_TAIL_PARSE_REPAIR
        or not isinstance(locator.get("raw_line"), str)
        or not locator.get("raw_line", "").strip()
    ):
        return False
    try:
        return abs(Decimal(token.strip())) == abs(Decimal(str(stored)))
    except InvalidOperation:
        return False


def _restore_whitespace_tail_signs(
    candidate: _LineCandidate,
    parsed_neighbors: list[_LineCandidate],
    transition_marker_lines: list[int],
    *,
    formula: str,
    state: str,
    has_zero_reference_interval: bool,
) -> tuple[tuple[float | None, float, float] | None, str | None, str | None]:
    """Restore signs only when magnitudes and structurally valid neighbors agree."""

    assert candidate.whitespace_tail is not None
    temperature = _decimal_temperature_token(candidate.content[0])
    assert temperature is not None
    enthalpy_magnitude, gibbs_magnitude, log_magnitude = (
        abs(Decimal(token)) for token in candidate.whitespace_tail
    )
    if enthalpy_magnitude == gibbs_magnitude == log_magnitude == 0:
        return (0.0, 0.0, 0.0), None, None

    # Premise -> algebra -> units: JANAF prints log10(Kf)=-ΔfG/(R T ln 10),
    # so the identity fixes only the relative signs (always opposite) and
    # checks the printed ΔfG/log Kf magnitudes; it says nothing about ΔfH or
    # their absolute signs. Convert ΔfG from kJ/mol to J/mol with 1000 J/kJ,
    # then compare dimensionless log values using R=8.31441 J/(mol K), T in K,
    # and ln(10). JANAF used several gas constants (8.3143, 8.31441,
    # 8.314510 J/(mol K); older tables used calories), so the allowed miss is
    # scale-aware in printed 0.001 log units: 2 + 3e-5*|log Kf|/log_quantum.
    # ΔfG is continuous through a first-order transition because the two
    # phases have equal G at equilibrium. Its sign is assigned from the
    # nearest parsed rows on both sides only when both are nonzero, agree in
    # sign, and min(|G_left|, |G_right|) > |G_right-G_left|; otherwise a zero
    # crossing remains possible and the sign is refused. For a condensed
    # single-element table with a parsed all-zero reference-state interval,
    # ΔfG = G_phase-G_ref >= 0 because G_ref is the stable (minimum-G) phase.
    # This exception does not cover gases. log Kf has the opposite sign by
    # the identity above. ΔfH has no such continuity across transitions, so
    # its sign uses same-phase neighbors only; when those are unavailable,
    # keep the raw numeric token and locator evidence but represent its value
    # as a typed absence. Units for ΔfG/ΔfH are kJ/mol; log Kf is dimensionless.
    # Sanity: O-038 at 1700 K has ΔfG=-609.059 kJ/mol and log Kf=18.714.
    log_quantum = abs(
        Decimal(1).scaleb(Decimal(candidate.whitespace_tail[2]).as_tuple().exponent)
    )
    predicted_log_magnitude = gibbs_magnitude * Decimal(1000) / (
        _janaf_rt_ln_10_j_per_mol_K(temperature)
    )
    relation_miss = abs(predicted_log_magnitude - log_magnitude) / log_quantum
    allowed_miss = Decimal(2) + Decimal("3e-5") * log_magnitude / log_quantum
    if relation_miss > allowed_miss:
        return None, (
            "formation Gibbs/log Kf identity misses by "
            f"{relation_miss:.3f} printed log Kf units with R=8.31441 "
            f"(allowed {allowed_miss:.3f})"
        ), None

    enthalpy_sign, enthalpy_reason = (
        _continuity_sign(
            parsed_neighbors,
            temperature,
            line_number=candidate.line_number,
            transition_marker_lines=transition_marker_lines,
        )
        if enthalpy_magnitude
        else (0, None)
    )
    gibbs_sign: int | None = 0
    gibbs_reason: str | None = None
    if gibbs_magnitude:
        ordered_gibbs = sorted(
            (
                (
                    _candidate_temperature_decimal(row),
                    parse_published_number(row.content[6]),
                )
                for row in parsed_neighbors
                if len(row.content) > 6
            ),
            key=lambda item: item[0] or Decimal("-Infinity"),
        )
        before = [
            item
            for item in ordered_gibbs
            if item[0] is not None and item[0] < temperature and item[1] is not None
        ]
        after = [
            item
            for item in ordered_gibbs
            if item[0] is not None and item[0] > temperature and item[1] is not None
        ]
        if before and after:
            left = max(before, key=lambda item: item[0])
            right = min(after, key=lambda item: item[0])
            gibbs_sign = _gibbs_sign_from_neighbors(Decimal(str(left[1])), Decimal(str(right[1])))
        if gibbs_sign is None:
            gibbs_sign = _element_reference_gibbs_sign(
                formula, state, has_zero_reference_interval=has_zero_reference_interval
            )
        if gibbs_sign is None:
            gibbs_reason = "formation Gibbs neighbors do not structurally pin a sign"
    if gibbs_sign is None:
        return None, gibbs_reason, None
    if gibbs_magnitude == 0 and log_magnitude != 0:
        return None, "zero formation Gibbs with nonzero log Kf has no sign assignment", None

    signed_enthalpy = (
        enthalpy_magnitude * enthalpy_sign if enthalpy_sign is not None else None
    )
    signed_gibbs = gibbs_magnitude * gibbs_sign
    signed_log = -gibbs_sign * log_magnitude if log_magnitude else Decimal(0)
    return (
        (
            None if signed_enthalpy is None else float(signed_enthalpy),
            float(signed_gibbs),
            float(signed_log),
        ),
        None,
        enthalpy_reason if enthalpy_sign is None else None,
    )


def is_printed_grid_temperature(temperature: Decimal) -> bool:
    """True for 298.15 K or an integer-valued multiple of 10 K."""

    if temperature == REFERENCE_TEMPERATURE_K:
        return True
    if temperature < 0:
        return False
    return (
        temperature == temperature.to_integral_value()
        and temperature % PRINTED_GRID_QUANTUM_K == 0
    )


def _decimal_temperature_token(token: str) -> Decimal | None:
    cleaned = token.strip()
    if NUMBER_RE.fullmatch(cleaned) is None:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def table_printed_temperatures(tokens: Iterable[str]) -> frozenset[Decimal]:
    """Printed T set of THIS table, from its own structured-row T tokens.

    Grid-like T (298.15 K or an integer-valued multiple of 10 K) are
    connected when consecutive unique values differ by at most
    ``PRINTED_GRID_MAX_STEP_K``. The printed set is the largest connected
    component. A 4000 K row in B-133 (printed max 3000 K) is a 1000 K jump
    and does not join. This is membership in the table's printed T set,
    not a global [0, 6000] K range.
    """

    values: list[Decimal] = []
    for token in tokens:
        parsed = _decimal_temperature_token(str(token))
        if parsed is None or not is_printed_grid_temperature(parsed):
            continue
        values.append(parsed)
    unique = sorted(set(values))
    if not unique:
        return frozenset()
    parent = {item: item for item in unique}

    def find(item: Decimal) -> Decimal:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: Decimal, right: Decimal) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for left, right in zip(unique, unique[1:]):
        if right - left <= PRINTED_GRID_MAX_STEP_K:
            union(left, right)
    components: dict[Decimal, set[Decimal]] = defaultdict(set)
    for item in unique:
        components[find(item)].add(item)
    largest = max(components.values(), key=lambda group: (len(group), -min(group)))
    return frozenset(largest)


def _candidate_temperature_decimal(candidate: _LineCandidate) -> Decimal | None:
    if not candidate.content:
        return None
    return _decimal_temperature_token(candidate.content[0])


def _refuse_uncorroborated_temperatures(
    rows: list[_LineCandidate],
) -> tuple[list[_LineCandidate], list[_LineCandidate], list[str]]:
    """Keep rows whose T is in this table's printed T set and non-decreasing."""

    printed = table_printed_temperatures(
        candidate.content[0] for candidate in rows if candidate.content
    )
    kept: list[_LineCandidate] = []
    refused: list[_LineCandidate] = []
    reasons: list[str] = []
    for candidate in rows:
        parsed = _candidate_temperature_decimal(candidate)
        if parsed is None or parsed not in printed:
            refused.append(candidate)
            reasons.append(GRID_RANGE_REASON)
            continue
        kept.append(candidate)
    changed = True
    while changed:
        changed = False
        for index in range(len(kept) - 1):
            current_t = _candidate_temperature_decimal(kept[index])
            following_t = _candidate_temperature_decimal(kept[index + 1])
            if current_t is None or following_t is None:
                continue
            if current_t <= following_t:
                continue
            previous_t = (
                _candidate_temperature_decimal(kept[index - 1]) if index else None
            )
            drop_index = (
                index
                if previous_t is None or previous_t <= following_t
                else index + 1
            )
            refused.append(kept[drop_index])
            reasons.append(GRID_ORDER_REASON)
            del kept[drop_index]
            changed = True
            break
    return kept, refused, reasons


def flatten_subscripts(value: str) -> str:
    value = re.sub(r"_\{([^}]*)\}", r"\1", value)
    value = re.sub(r"\\mathrm\{([^{}]*)\}", r"\1", value)
    if value.startswith("$") and value.endswith("$"):
        value = value[1:-1]
    return value.replace("{", "").replace("}", "").replace(" ", "")


def strip_charge(formula: str) -> str:
    return CHARGE_RE.sub("", formula)


def formula_normalised(formula_as_published: str) -> str:
    """Apply FORMULA_NORMALISED_RULE. Decimal coefficients are kept."""

    formula = flatten_subscripts(str(formula_as_published or ""))
    formula = PHASE_SUFFIX_RE.sub("", formula)
    formula = strip_charge(formula)
    formula = SUBSCRIPT_ONE_RE.sub(r"\1", formula)
    return formula


def formula_composition(value: str) -> tuple[tuple[str, float], ...] | None:
    """Parse a formula into (element, count) pairs. Decimals kept.

    Returns None when the string is not a composition (after charge strip).
    """

    raw = str(value or "").strip()
    if (raw.startswith("$") and raw.endswith("$")) or r"\mathrm{" in raw:
        wrapped_formula = raw.strip("$")
        wrapped_formula = flatten_subscripts(wrapped_formula)
        if PHASE_SUFFIX_RE.search(wrapped_formula):
            return None
    formula = formula_normalised(value)
    if not formula:
        return None

    def parse_group(
        text: str, index: int, *, nested: bool
    ) -> tuple[dict[str, float], int] | None:
        counts: dict[str, float] = defaultdict(float)
        while index < len(text):
            if text[index] == ")":
                return (counts, index + 1) if nested and counts else None
            if text[index] == "(":
                parsed_group = parse_group(text, index + 1, nested=True)
                if parsed_group is None:
                    return None
                group_counts, index = parsed_group
                multiplier = re.match(r"\d+(?:\.\d+)?", text[index:])
                factor = 1.0 if multiplier is None else float(multiplier.group())
                if multiplier is not None:
                    index += len(multiplier.group())
                for element, count in group_counts.items():
                    counts[element] += count * factor
                continue
            token = FORMULA_TOKEN_RE.match(text, index)
            if token is None:
                return None
            element, raw_count = token.groups()
            counts[element] += float(raw_count or "1")
            index = token.end()
        return (counts, index) if not nested and counts else None

    parsed = parse_group(formula, 0, nested=False)
    if parsed is None or parsed[1] != len(formula):
        return None
    counts = parsed[0]
    return tuple(sorted(counts.items()))


def formula_elements(value: str) -> tuple[str, ...]:
    composition = formula_composition(value)
    if composition is None:
        return ()
    return tuple(element for element, _count in composition)


def non_stoich_ambiguity(table_id: str) -> dict[str, str]:
    meta = NON_STOICHIOMETRIC_TABLES[table_id]
    return {
        "kind": "non_stoichiometric_formula_not_rewritten",
        "formula_as_published": meta["formula_as_published"],
        "formula_normalised": formula_normalised(meta["formula_as_published"]),
        "previous_integerised_formula": meta["previous_integerised_formula"],
        "reason": NON_STOICH_AMBIGUITY_REASON,
    }


def _header_index(lines: list[str]) -> int:
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(HEADER_ALIASES):
            return index
    raise JanafParseError("missing T/K or T(K) column header")


def parse_janaf_txt(
    payload: bytes | str,
    *,
    table_id: str,
    url: str,
    download_url: str,
) -> ParsedTxtTable:
    """Parse a live NIST-JANAF ``.txt`` download (tab-delimited, ``T(K)`` header)."""

    source = payload.decode("utf-8", errors="strict") if isinstance(payload, bytes) else payload
    source = source.replace("\r\n", "\n")
    lines = source.splitlines()
    header_index = _header_index(lines)
    header_as_published = lines[header_index].strip()
    header_fields = [field.strip() for field in lines[header_index].split("\t")]
    while header_fields and not header_fields[-1]:
        header_fields.pop()
    if len(header_fields) != len(VALUE_COLUMNS):
        raise JanafParseError(f"{table_id}: expected eight native header columns")
    values: list[dict[str, Any]] = []
    ambiguities: list[dict[str, Any]] = []
    structured_candidates: list[_LineCandidate] = []
    whitespace_tail_candidates: list[_LineCandidate] = []
    transition_marker_lines: list[int] = []
    title_lines = [line.strip() for line in lines[:header_index] if line.strip()]
    _title_name, title_formula, title_state = _title_formula_and_state(title_lines)
    for line_number, line in enumerate(lines[header_index + 1 :], start=header_index + 2):
        if not line.strip():
            continue
        if "<-->" in line:
            transition_marker_lines.append(line_number)
        whitespace_candidate = _whitespace_tail_candidate(line_number, line)
        if whitespace_candidate is not None:
            whitespace_tail_candidates.append(whitespace_candidate)
            continue
        candidate = _line_candidate(line_number, line)
        if not candidate.content:
            continue
        legacy_fields = [field.strip() for field in line.split("\t")]
        while len(legacy_fields) > len(header_fields) and legacy_fields[-1] == "":
            legacy_fields.pop()
        legacy_n = len(legacy_fields)
        if not candidate.first_is_number and not candidate.concatenated:
            ambiguities.append(
                _ambiguity_record(
                    line_number=line_number,
                    line=line,
                    reason=NON_DATA_MARKER_REASON,
                    table_id=table_id,
                    url=url,
                    kind=NON_DATA_MARKER_KIND,
                )
            )
            continue
        if candidate.concatenated or not candidate.first_is_number:
            reason = (
                f"expected {len(VALUE_COLUMNS)} tab-separated values; "
                f"found {legacy_n}"
                if legacy_n != len(header_fields)
                else "first field is not one published number"
            )
            ambiguities.append(
                _ambiguity_record(
                    line_number=line_number,
                    line=line,
                    reason=reason,
                    table_id=table_id,
                    url=url,
                )
            )
            continue
        if (
            candidate.raw_n >= len(VALUE_COLUMNS)
            and len(candidate.content) in STRUCTURED_CONTENT_COUNTS
            and candidate.all_thermo_tokens
        ):
            structured_candidates.append(candidate)
            continue
        if candidate.all_thermo_tokens and candidate.raw_n > len(VALUE_COLUMNS):
            reason = TRAILING_EMPTY_LAYOUT_REASON
            kind: str | None = REFUSED_LAYOUT_KIND
        else:
            reason = (
                f"expected {len(VALUE_COLUMNS)} tab-separated values; "
                f"found {legacy_n}"
                if legacy_n != len(header_fields)
                else STRUCTURED_LAYOUT_REASON
            )
            kind = REFUSED_LAYOUT_KIND if candidate.all_thermo_tokens else None
        ambiguities.append(
            _ambiguity_record(
                line_number=line_number,
                line=line,
                reason=reason,
                table_id=table_id,
                url=url,
                kind=kind,
            )
        )

    by_content: dict[int, list[_LineCandidate]] = defaultdict(list)
    for candidate in structured_candidates:
        by_content[len(candidate.content)].append(candidate)
    layout_consistent: list[_LineCandidate] = []
    for group in by_content.values():
        mode_raw_n = Counter(item.raw_n for item in group).most_common(1)[0][0]
        for candidate in group:
            if candidate.raw_n != mode_raw_n:
                ambiguities.append(
                    _ambiguity_record(
                        line_number=candidate.line_number,
                        line=candidate.line,
                        reason=INCONSISTENT_LAYOUT_REASON,
                        table_id=table_id,
                        url=url,
                        kind=REFUSED_LAYOUT_KIND,
                    )
                )
            else:
                layout_consistent.append(candidate)
    layout_consistent.sort(key=lambda item: item.line_number)
    candidates_on_grid = sorted(
        [*layout_consistent, *whitespace_tail_candidates],
        key=lambda item: item.line_number,
    )
    corroborated, uncorroborated, grid_reasons = _refuse_uncorroborated_temperatures(
        candidates_on_grid
    )
    for candidate, reason in zip(uncorroborated, grid_reasons, strict=True):
        ambiguities.append(
            _ambiguity_record(
                line_number=candidate.line_number,
                line=candidate.line,
                reason=reason,
                table_id=table_id,
                url=url,
                kind=(
                    NIST_TAIL_UNRESOLVED_KIND
                    if candidate.whitespace_tail is not None
                    else REFUSED_LAYOUT_KIND
                ),
            )
        )
    corroborated.sort(key=lambda item: item.line_number)
    parsed_neighbors = [
        candidate
        for candidate in corroborated
        if candidate.whitespace_tail is None
    ]
    has_zero_reference_interval = any(
        len(candidate.content) >= 8
        and all(parse_published_number(candidate.content[index]) == 0 for index in (5, 6, 7))
        for candidate in parsed_neighbors
    )
    repaired_values: dict[int, tuple[float | None, float, float]] = {}
    enthalpy_absence_reasons: dict[int, str] = {}
    page_read_signs_by_line: dict[int, Mapping[str, str]] = {}
    corroborated_lines = {candidate.line_number for candidate in corroborated}
    for candidate in whitespace_tail_candidates:
        if candidate.line_number not in corroborated_lines:
            continue
        restored, reason, enthalpy_absence_reason = _restore_whitespace_tail_signs(
            candidate,
            parsed_neighbors,
            transition_marker_lines,
            formula=title_formula,
            state=title_state,
            has_zero_reference_interval=has_zero_reference_interval,
        )
        page_read_sign = next(
            (
                entry
                for entry in PAGE_READ_SIGNS
                if entry["table_id"] == table_id
                and entry["temperature_as_published"] == candidate.content[0]
                and entry["column"] == header_fields[5]
            ),
            None,
        )
        if page_read_sign is not None:
            printed_token = page_read_sign["printed_token"]
            text_layer_token = candidate.whitespace_tail[0]
            if (
                not NUMBER_RE.fullmatch(printed_token)
                or not NUMBER_RE.fullmatch(text_layer_token)
                or abs(Decimal(printed_token)) != abs(Decimal(text_layer_token))
            ):
                ambiguities.append(
                    _ambiguity_record(
                        line_number=candidate.line_number,
                        line=candidate.line,
                        reason=PAGE_READ_SIGN_MAGNITUDE_MISMATCH_REASON,
                        table_id=table_id,
                        url=url,
                        kind=PAGE_READ_SIGN_MAGNITUDE_MISMATCH_KIND,
                    )
                )
                continue
            if restored is not None:
                restored = (float(Decimal(printed_token)), restored[1], restored[2])
                enthalpy_absence_reason = None
                page_read_signs_by_line[candidate.line_number] = page_read_sign
        if restored is None:
            ambiguities.append(
                _ambiguity_record(
                    line_number=candidate.line_number,
                    line=candidate.line,
                    reason=f"refused JANAF tail sign restoration: {reason}",
                    table_id=table_id,
                    url=url,
                    kind=NIST_TAIL_UNRESOLVED_KIND,
                )
            )
        else:
            repaired_values[candidate.line_number] = restored
            if enthalpy_absence_reason:
                enthalpy_absence_reasons[candidate.line_number] = enthalpy_absence_reason
    ambiguities.sort(key=lambda item: (item.get("line_number") is None, item.get("line_number") or 0))
    for candidate in corroborated:
        repaired_tail = repaired_values.get(candidate.line_number)
        if candidate.whitespace_tail is not None and repaired_tail is None:
            continue
        fields = candidate.content + [""] * (len(VALUE_COLUMNS) - len(candidate.content))
        temperature_token = fields[0]
        row: dict[str, Any] = {}
        for index, ((key, default_column), token) in enumerate(
            zip(VALUE_COLUMNS, fields, strict=True)
        ):
            column = header_fields[index] if index < len(header_fields) else default_column
            page_read_sign = (
                page_read_signs_by_line.get(candidate.line_number)
                if index == 5
                else None
            )
            if page_read_sign is not None:
                token = page_read_sign["printed_token"]
            locator = {
                "table_id": table_id,
                "url": url,
                "download_url": download_url,
                "row_temperature_as_published": temperature_token,
                "column": column,
            }
            value = parse_published_number(token)
            if repaired_tail is not None and index >= 5:
                value = repaired_tail[index - 5]
                if index == 5 and value is None:
                    locator.update(
                        {
                            "parse_repair": NIST_TAIL_DFH_ABSENCE_REPAIR,
                            "parse_repair_reason": enthalpy_absence_reasons[
                                candidate.line_number
                            ],
                            "raw_tail_tokens": list(candidate.whitespace_tail or ()),
                            "line_number": candidate.line_number,
                            "raw_line": candidate.line,
                        }
                    )
                else:
                    locator.update(
                        {
                            "parse_repair": NIST_TAIL_PARSE_REPAIR,
                            "line_number": candidate.line_number,
                            "raw_line": candidate.line,
                        }
                    )
                    if page_read_sign is not None:
                        locator.update(
                            {
                                "page_read_sign": page_read_sign["printed_token"],
                                "page_locator": page_read_sign["page_locator"],
                                "crop_note": page_read_sign["crop_note"],
                            }
                        )
            row[key] = {
                "value": value,
                "as_published": token,
                "locator": locator,
            }
        values.append(row)
    if not values:
        raise JanafParseError(f"{table_id}: no unambiguous thermodynamic rows parsed")
    return ParsedTxtTable(
        title_lines=title_lines,
        header_as_published=header_as_published,
        values=values,
        parse_ambiguities=ambiguities,
    )


def iter_table_paths(directory: Path | None = None) -> Iterator[Path]:
    root = directory or TABLES_DIR
    yield from sorted(root.glob("*.yaml"))


def load_table_document(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    if raw.lstrip().startswith(b"{"):
        document = json.loads(raw.decode("utf-8"))
    else:
        document = load_cached_safe_yaml(raw)
    if not isinstance(document, Mapping):
        raise JanafParseError(f"{path}: expected a mapping")
    return dict(document)


def _janaf_sidecar_hashes(path: Path = SIDECAR_PATH) -> dict[str, str]:
    """Return source hashes declared by the JANAF harvest sidecar."""
    payload = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping) or not isinstance(payload.get("files"), list):
        raise ValueError(f"{path}: invalid JANAF source sidecar")
    return {
        str(row["name"]): str(row["sha256"])
        for row in payload["files"]
        if isinstance(row, Mapping) and row.get("name") and row.get("sha256")
    }


def _checked_compiled_table_document(
    table_id: str,
    *,
    document_loader: Callable[[Path], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Load one compiled JANAF table after checking its raw-source hash."""
    loader = load_table_document if document_loader is None else document_loader
    document = loader(TABLES_DIR / f"{table_id}.yaml")
    extraction = document.get("extraction")
    table = document.get("table")
    if not isinstance(extraction, Mapping) or not isinstance(table, Mapping):
        raise ValueError(f"{table_id}: JANAF cached table is incomplete")
    if table.get("table_id") != table_id:
        raise JanafParseError(f"{table_id}: compiled table metadata is missing")
    digest = str(extraction.get("source_sha256") or "")
    expected = _janaf_sidecar_hashes().get(f"{table_id}.txt")
    if not digest or digest != expected:
        raise ValueError(f"{table_id}: JANAF cache hash does not match source sidecar")
    if not isinstance(table.get("values"), list):
        raise ValueError(f"{table_id}: JANAF table values are missing")
    return dict(table), digest


def _interpolate_table_points(
    points: Sequence[tuple[Decimal, Decimal]],
    temperature_K: Decimal,
    *,
    extrapolate: bool = False,
) -> Decimal:
    """Linearly interpolate JANAF points, optionally extending an endpoint chord."""
    if temperature_K < points[0][0]:
        if not extrapolate:
            raise ValueError(f"{temperature_K} K is outside the JANAF table range")
        left, right = points[0], points[1]
    elif temperature_K > points[-1][0]:
        if not extrapolate:
            raise ValueError(f"{temperature_K} K is outside the JANAF table range")
        left, right = points[-2], points[-1]
    else:
        left, right = next(
            (a, b)
            for a, b in zip(points, points[1:])
            if a[0] <= temperature_K <= b[0]
        )
    # Adjacent printed G points define the chord: G(T)=G0+(G1-G0)
    # *(T-T0)/(T1-T0). The K/K ratio is dimensionless, leaving kJ/mol;
    # at either endpoint this returns the printed G. Extrapolation uses
    # that same slope and the caller must retain its authority flag.
    return left[1] + (right[1] - left[1]) * (temperature_K - left[0]) / (
        right[0] - left[0]
    )


def _missing_node_for_interpolation(
    points: Sequence[tuple[Decimal, Decimal]],
    missing_nodes: Sequence[Decimal],
    temperature_K: Decimal,
) -> Decimal | None:
    """Return an absent required JANAF 100 K grid node in the active bracket."""
    if any(node_temperature == temperature_K for node_temperature, _ in points):
        return None
    temperatures = tuple(temperature for temperature, _ in points)
    gaps = tuple(right - left for left, right in zip(temperatures, temperatures[1:]))
    for gap_index, ((left, _), (right, _)) in enumerate(zip(points, points[1:])):
        if left < temperature_K < right:
            absent_grid_nodes = tuple(
                Decimal(candidate)
                for candidate in range(
                    int(left // 100) * 100 + 100,
                    int(right // 100) * 100 + 1,
                    100,
                )
                if left < Decimal(candidate) < right
            )
            for node in sorted(
                {node for node in missing_nodes if left < node < right}
                | set(absent_grid_nodes)
            ):
                run_start = gap_index
                run_end = gap_index + 1
                while run_start > 0 and gaps[run_start - 1] in (
                    Decimal("200"),
                    Decimal("400"),
                ):
                    run_start -= 1
                while run_end < len(gaps) and gaps[run_end] in (
                    Decimal("200"),
                    Decimal("400"),
                ):
                    run_end += 1
                sparse_ladder = (
                    left >= Decimal("3000")
                    and right - left in (Decimal("200"), Decimal("400"))
                    and run_end - run_start >= 2
                )
                reference_interval = (
                    left == Decimal("298.15") and right == Decimal("500")
                )
                if not sparse_ladder and not reference_interval:
                    return node
            return None
    return None


def _interpolate_formation_gibbs(
    points: Sequence[tuple[Decimal, Decimal]],
    temperature_K: Decimal,
    missing_temperatures: Sequence[Decimal] = (),
    *,
    extrapolate: bool = False,
    quantity: str = "formation Gibbs",
) -> Decimal:
    """Interpolate printed ΔfG°; endpoint continuation requires explicit opt-in.

    The wall-law caller flags an extrapolated result. Existing callers keep
    strict in-range admission. Both paths use this owner's one chord law.
    """
    outside = temperature_K < points[0][0] or temperature_K > points[-1][0]
    if outside and not extrapolate:
        raise ValueError(f"{temperature_K} K is outside the JANAF table range")
    # For endpoint continuation the active chord must itself be complete.
    # Checking its midpoint subjects it to the same missing-node rule as
    # an interior query, rather than bridging a gap past the printed band.
    check_temperature = temperature_K
    if outside:
        left, right = points[:2] if temperature_K < points[0][0] else points[-2:]
        check_temperature = (left[0] + right[0]) / 2
    missing_node = _missing_node_for_interpolation(
        points, missing_temperatures, check_temperature
    )
    if missing_node is not None:
        raise ValueError(
            f"JANAF {quantity} interpolation spans missing grid node "
            f"{missing_node} K at {temperature_K} K"
        )
    return _interpolate_table_points(points, temperature_K, extrapolate=extrapolate)


def table_delta_fh_298_uncertainty_kj_per_mol(
    table: Mapping[str, Any],
) -> Decimal | None:
    """Return a table's printed ΔfH°(298.15 K) uncertainty in kJ/mol."""

    metadata = table.get("delta_fH_298_uncertainty")
    if metadata is None:
        return None
    if not isinstance(metadata, Mapping):
        raise JanafParseError("delta_fH_298_uncertainty must be a mapping")
    if metadata.get("unit") != "kJ mol^-1":
        raise JanafParseError(
            "delta_fH_298_uncertainty unit must be 'kJ mol^-1'"
        )
    try:
        value = Decimal(str(metadata.get("value")))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise JanafParseError(
            "delta_fH_298_uncertainty value must be a decimal"
        ) from exc
    if not value.is_finite() or value < 0:
        raise JanafParseError(
            "delta_fH_298_uncertainty value must be finite and non-negative"
        )
    return value


def table_fusion_transition(
    table: Mapping[str, Any],
) -> dict[str, Decimal | str] | None:
    """Return printed liquid-element fusion values and uncertainties.

    The optional metadata uses the same unit-and-locator shape for its
    temperature and enthalpy entries. Missing values or uncertainties remain
    unavailable; they are never replaced with zero.
    """

    metadata = table.get("fusion_transition")
    if metadata is None:
        return None
    if not isinstance(metadata, Mapping):
        raise JanafParseError("fusion_transition must be a mapping")

    def value_and_uncertainty(
        name: str, unit: str
    ) -> tuple[Decimal, Decimal, str]:
        entry = metadata.get(name)
        if not isinstance(entry, Mapping):
            raise JanafParseError(f"fusion_transition.{name} must be a mapping")
        if entry.get("unit") != unit:
            raise JanafParseError(
                f"fusion_transition.{name} unit must be {unit!r}"
            )
        try:
            value = Decimal(str(entry.get("value")))
            uncertainty = Decimal(str(entry.get("uncertainty")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise JanafParseError(
                f"fusion_transition.{name} value and uncertainty must be decimals"
            ) from exc
        locator = entry.get("locator")
        if not isinstance(locator, str) or not locator.strip():
            raise JanafParseError(f"fusion_transition.{name} needs a locator")
        if (
            not value.is_finite()
            or value <= 0
            or not uncertainty.is_finite()
            or uncertainty < 0
        ):
            raise JanafParseError(
                f"fusion_transition.{name} values must be finite and non-negative"
            )
        return value, uncertainty, locator

    temperature, temperature_uncertainty, temperature_locator = (
        value_and_uncertainty("temperature", "K")
    )
    enthalpy, enthalpy_uncertainty, enthalpy_locator = value_and_uncertainty(
        "enthalpy", "kJ mol^-1"
    )
    return {
        "temperature_K": temperature,
        "temperature_uncertainty_K": temperature_uncertainty,
        "enthalpy_kJ_per_mol": enthalpy,
        "enthalpy_uncertainty_kJ_per_mol": enthalpy_uncertainty,
        "temperature_locator": temperature_locator,
        "enthalpy_locator": enthalpy_locator,
    }


@lru_cache(maxsize=None)
def _compiled_table_by_id(table_id: str) -> dict[str, Any]:
    document = load_table_document(TABLES_DIR / f"{table_id}.yaml")
    table = document.get("table")
    if not isinstance(table, Mapping) or table.get("table_id") != table_id:
        raise JanafParseError(f"{table_id}: compiled table metadata is missing")
    return dict(table)


@lru_cache(maxsize=None)
def _formation_gibbs_rows_kj_per_mol(
    table_id: str,
) -> tuple[tuple[tuple[Decimal, Decimal], ...], tuple[Decimal, ...]]:
    """Return printed ΔfG° points and missing nodes, in kJ/mol."""
    table, _digest = _checked_compiled_table_document(table_id)
    return _formation_gibbs_rows_from_table(table_id, table)


def _formation_gibbs_rows_from_table(
    table_id: str, table: Mapping[str, Any],
) -> tuple[tuple[tuple[Decimal, Decimal], ...], tuple[Decimal, ...]]:
    """Prepare printed cells from a checked table, retaining missing nodes.

    Shared by the table-id reader and the wall reader, whose existing
    source-path/file-version cache supplies the checked table.
    """
    units = table.get("units_as_published")
    if (
        not isinstance(units, Mapping)
        or units.get("formation_gibbs_energy") != "kJ mol^-1"
    ):
        raise JanafParseError(
            f"{table_id}: formation_gibbs_energy is not published in kJ mol^-1"
        )
    values = table.get("values")
    if not isinstance(values, list):
        raise JanafParseError(f"{table_id}: compiled values are missing")

    rows_by_temperature: dict[Decimal, Decimal] = {}
    missing_temperatures: set[Decimal] = set()
    for item in values:
        if not isinstance(item, Mapping):
            continue
        temperature = item.get("temperature")
        gibbs = item.get("formation_gibbs_energy")
        if not isinstance(temperature, Mapping):
            continue
        try:
            row_temperature = Decimal(str(temperature.get("as_published")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not row_temperature.is_finite():
            continue
        try:
            # Keep the published token as provenance; value carries validated sign repairs.
            formation_gibbs = Decimal(
                str(gibbs.get("value") if isinstance(gibbs, Mapping) else None)
            )
        except (InvalidOperation, TypeError, ValueError):
            missing_temperatures.add(row_temperature)
            continue
        if not formation_gibbs.is_finite():
            missing_temperatures.add(row_temperature)
            continue
        previous = rows_by_temperature.get(row_temperature)
        if previous is not None and previous != formation_gibbs:
            raise JanafParseError(
                f"{table_id}: conflicting ΔfG° rows at {row_temperature} K"
            )
        rows_by_temperature[row_temperature] = formation_gibbs
    rows = tuple(sorted(rows_by_temperature.items()))
    if len(rows) < 2:
        raise JanafParseError(f"{table_id}: fewer than two printed ΔfG° rows")
    return rows, tuple(sorted(missing_temperatures))


def _formation_gibbs_energy_kj_per_mol_at(
    table_id: str, temperature_K: float | Decimal
) -> Decimal:
    """Interpolate JANAF ΔfG° in T between printed rows, without extrapolation."""
    try:
        temperature = Decimal(str(temperature_K))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise JanafParseError("temperature_K must be a finite positive number") from exc
    if not temperature.is_finite() or temperature <= 0:
        raise JanafParseError("temperature_K must be a finite positive number")

    rows, missing_temperatures = _formation_gibbs_rows_kj_per_mol(table_id)
    if temperature < rows[0][0] or temperature > rows[-1][0]:
        raise JanafParseError(
            f"{table_id}: {temperature} K is outside printed ΔfG° rows "
            f"[{rows[0][0]}, {rows[-1][0]}] K"
        )
    return _interpolate_formation_gibbs(rows, temperature, missing_temperatures)


# Columns whose printed unit is fixed by the JANAF harvest. Formation Gibbs
# stays on ``_formation_gibbs_energy_kj_per_mol_at``; these are the element
# reference columns the apparent-G conversion reads. No new cache: each call
# re-reads the checked table and uses the formation chord above.
_PUBLISHED_COLUMN_UNITS = {
    "enthalpy_increment": "kJ mol^-1",
    "entropy": "J K^-1 mol^-1",
}


def _published_column_rows(
    table_id: str, column: str,
) -> tuple[tuple[tuple[Decimal, Decimal], ...], tuple[Decimal, ...]]:
    """Printed (T, value) points and missing nodes for one JANAF column."""

    unit = _PUBLISHED_COLUMN_UNITS.get(column)
    if unit is None:
        raise JanafParseError(f"{column}: not an interpolable JANAF column")
    table, _digest = _checked_compiled_table_document(table_id)
    units = table.get("units_as_published")
    if not isinstance(units, Mapping) or units.get(column) != unit:
        raise JanafParseError(
            f"{table_id}: {column} is not published in {unit}"
        )
    values = table.get("values")
    if not isinstance(values, list):
        raise JanafParseError(f"{table_id}: compiled values are missing")

    rows_by_temperature: dict[Decimal, Decimal] = {}
    missing_temperatures: set[Decimal] = set()
    for item in values:
        if not isinstance(item, Mapping):
            continue
        temperature = item.get("temperature")
        cell = item.get(column)
        if not isinstance(temperature, Mapping):
            continue
        try:
            row_temperature = Decimal(str(temperature.get("as_published")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not row_temperature.is_finite():
            continue
        try:
            published = Decimal(
                str(cell.get("value") if isinstance(cell, Mapping) else None)
            )
        except (InvalidOperation, TypeError, ValueError):
            missing_temperatures.add(row_temperature)
            continue
        if not published.is_finite():
            missing_temperatures.add(row_temperature)
            continue
        previous = rows_by_temperature.get(row_temperature)
        if previous is not None and previous != published:
            raise JanafParseError(
                f"{table_id}: conflicting {column} rows at {row_temperature} K"
            )
        rows_by_temperature[row_temperature] = published
    rows = tuple(sorted(rows_by_temperature.items()))
    if len(rows) < 2:
        raise JanafParseError(
            f"{table_id}: fewer than two printed {column} rows"
        )
    return rows, tuple(sorted(missing_temperatures))


def interpolated_published_column(
    table_id: str,
    column: str,
    temperature_K: float | Decimal,
) -> Decimal:
    """Chord-interpolate one printed JANAF column, without extrapolation.

    The chord and the missing-node rule are ``_interpolate_formation_gibbs``.
    An endpoint returns the printed value. A gap that spans an absent 100 K
    node is a refusal, not a bridge across the hole.
    """

    try:
        temperature = Decimal(str(temperature_K))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise JanafParseError(
            "temperature_K must be a finite positive number"
        ) from exc
    if not temperature.is_finite() or temperature <= 0:
        raise JanafParseError("temperature_K must be a finite positive number")
    rows, missing_temperatures = _published_column_rows(table_id, column)
    if temperature < rows[0][0] or temperature > rows[-1][0]:
        raise JanafParseError(
            f"{table_id}: {temperature} K is outside printed {column} rows "
            f"[{rows[0][0]}, {rows[-1][0]}] K"
        )
    return _interpolate_formation_gibbs(
        rows,
        temperature,
        missing_temperatures,
        quantity=column.replace("_", " "),
    )


def table_delta_fh_298_uncertainty_for_table_id(
    table_id: str,
) -> Decimal | None:
    """Load one table's optional printed ΔfH°(298.15 K) uncertainty."""

    return table_delta_fh_298_uncertainty_kj_per_mol(
        _compiled_table_by_id(table_id)
    )


def table_fusion_transition_for_table_id(
    table_id: str,
) -> dict[str, Decimal | str] | None:
    """Load one table's optional printed fusion transition metadata."""

    return table_fusion_transition(_compiled_table_by_id(table_id))


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    payload = load_cached_safe_yaml(
        (path or MANIFEST_PATH).read_text(encoding="utf-8")
    )
    if not isinstance(payload, Mapping):
        raise JanafParseError("manifest is not a mapping")
    return dict(payload)


def table_formula_as_published(table: Mapping[str, Any]) -> str:
    index_entry = table.get("index_entry") or {}
    published = index_entry.get("formula_as_published")
    if published:
        return str(published)
    formula = index_entry.get("formula")
    if formula:
        return str(formula)
    raise JanafParseError("table missing formula_as_published")


def table_formula_normalised_value(table: Mapping[str, Any]) -> str:
    index_entry = table.get("index_entry") or {}
    stored = index_entry.get("formula_normalised")
    if stored:
        return str(stored)
    return formula_normalised(table_formula_as_published(table))


def round_trip_failures(document: Mapping[str, Any]) -> list[str]:
    """Every stored number must re-parse from its ``as_published`` token."""

    table = document.get("table") or {}
    table_id = str(table.get("table_id") or "")
    failures: list[str] = []
    rows = table.get("values") or []
    for row_number, row in enumerate(rows):
        if not isinstance(row, Mapping):
            failures.append(f"{table_id} row {row_number}: not a mapping")
            continue
        for key in VALUE_KEYS:
            cell = row.get(key)
            if not isinstance(cell, Mapping) or "as_published" not in cell:
                failures.append(f"{table_id} row {row_number} {key}: missing as_published")
                continue
            token = cell.get("as_published")
            stored = cell.get("value")
            parsed = parse_published_number("" if token is None else str(token))
            if parsed != stored:
                locator = cell.get("locator")
                if (
                    key == "formation_enthalpy"
                    and stored is None
                    and _is_nist_typed_absent_enthalpy_cell(cell)
                ):
                    continue
                if is_nist_tail_signed_repair_cell(cell):
                    continue
                failures.append(
                    f"{table_id} row {row_number} {key}: "
                    f"as_published={token!r} stored={stored!r} parsed={parsed!r}"
                )
    return failures


def feedstock_element_symbols(feedstocks_path: Path | None = None) -> list[str]:
    """Element symbols declared in ``data/feedstocks.yaml`` compositions."""

    path = feedstocks_path or FEEDSTOCKS_PATH
    payload = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise JanafParseError(f"{path}: expected mapping")
    found: set[str] = set()

    def add_formula(token: str) -> None:
        raw = token.strip()
        raw = re.sub(r"_(ppm|wt_pct|kg_per_tonne)$", "", raw)
        if raw in _NON_FORMULA_FEEDSTOCK_KEYS:
            if raw == "CH4_NH3_HCN":
                found.update({"C", "H", "N"})
            elif raw == "CO_CO2":
                found.update({"C", "O"})
            return
        if raw in ELEMENT_SYMBOLS:
            found.add(raw)
            return
        composition = formula_composition(raw)
        if composition:
            found.update(element for element, _count in composition)
            return
        if _FORMULA_KEY_RE.fullmatch(flatten_subscripts(raw)):
            for element, _count in FORMULA_TOKEN_RE.findall(flatten_subscripts(raw)):
                found.add(element)

    def walk_mapping(node: Mapping[str, Any]) -> None:
        for key, child in node.items():
            add_formula(str(key))
            if isinstance(child, Mapping):
                walk_mapping(child)

    def walk_stage0(node: Mapping[str, Any]) -> None:
        for entry in node.values():
            if not isinstance(entry, Mapping):
                continue
            atoms = entry.get("atoms")
            if isinstance(atoms, Mapping):
                for element, count in atoms.items():
                    try:
                        if float(count) > 0.0:
                            found.add(str(element))
                    except (TypeError, ValueError):
                        continue

    for entry in payload.values():
        if not isinstance(entry, Mapping):
            continue
        for section in _FEEDSTOCK_COMPOSITION_SECTIONS:
            body = entry.get(section)
            if isinstance(body, Mapping):
                walk_mapping(body)
        stage0 = entry.get("stage0_formula_inventory")
        if isinstance(stage0, Mapping):
            walk_stage0(stage0)
    return sorted(found)


def coverage_by_element(
    documents: Iterable[Mapping[str, Any]],
    elements: Iterable[str],
) -> dict[str, dict[str, Any]]:
    present: dict[str, list[str]] = defaultdict(list)
    for document in documents:
        table = document.get("table") or document
        table_id = str(table.get("table_id") or "")
        published = table_formula_as_published(table)
        for element in formula_elements(published):
            present[element].append(table_id)
    table: dict[str, dict[str, Any]] = {}
    for element in elements:
        ids = present.get(element, [])
        table[element] = {
            "element": element,
            "has_record": bool(ids),
            "table_count": len(ids),
            "table_ids_head": ids[:8],
        }
    return table


def harvest_era(document: Mapping[str, Any]) -> str:
    extraction = document.get("extraction") or {}
    method = str(extraction.get("method") or "")
    if "HTML" in method or "html table" in method.lower():
        return "html"
    if extraction.get("source_sha256"):
        return "txt"
    return "unknown"


def _janaf_fusion_entropy_j_per_mol_K(
    delta_h_fus_kJ_per_mol: Decimal,
    accepted_melting_temperature_K: Decimal,
) -> Decimal:
    """Convert fusion enthalpy at the accepted JANAF melting marker to entropy."""

    # Premise: at the accepted melting marker, ΔS_fus = ΔH_fus / T_fus.
    # Convert kJ/mol to J/mol before dividing by the temperature in kelvin.
    return delta_h_fus_kJ_per_mol * Decimal(1000) / accepted_melting_temperature_K


def _janaf_fusion_gibbs_kJ_per_mol(
    delta_h_fus_kJ_per_mol: Decimal,
    temperature_K: Decimal,
    accepted_melting_temperature_K: Decimal,
) -> Decimal:
    """Compute ΔG_fus(T) in kJ/mol from the accepted melting marker.

    Premise: ΔS_fus = ΔH_fus / T_fus, so ΔG_fus(T) = ΔH_fus − TΔS_fus.
    Substitution gives ΔH_fus × (1 − T/T_fus), retaining kJ/mol throughout.
    At T = T_fus the factor is zero, the expected melting-point limit.
    """

    return delta_h_fus_kJ_per_mol * (
        Decimal(1) - temperature_K / accepted_melting_temperature_K
    )


def _nasa7_enthalpy_over_r(
    coefficients: tuple[Decimal, ...], temperature_K: Decimal
) -> Decimal:
    """NASA-7 H/R. H/R = a1 T + a2 T^2/2 + a3 T^3/3 + a4 T^4/4 + a5 T^5/5 + a6."""

    a1, a2, a3, a4, a5, a6, _a7 = coefficients
    temperature = temperature_K
    return (
        a1 * temperature
        + a2 * temperature**2 / 2
        + a3 * temperature**3 / 3
        + a4 * temperature**4 / 4
        + a5 * temperature**5 / 5
        + a6
    )


def _cited_fusion_enthalpy_J_per_mol(
    solid: tuple[Decimal, ...],
    liquid: tuple[Decimal, ...],
    melting_K: Decimal,
) -> Decimal:
    """dH_fus = R * (H_liquid/R - H_solid/R) at Tm, with the NASA CEA R."""

    return (
        _nasa7_enthalpy_over_r(liquid, melting_K)
        - _nasa7_enthalpy_over_r(solid, melting_K)
    ) * NASA_CEA_R_J_MOL_K


# K2O(a) and K2O(L) in NASA Glenn thermo.inp share every Cp coefficient
# (a3 = 12.02716696, the rest zero), so dCp_fus is 0 in that fit and
# dH_fus/R is b1(L) - b1(a). This enthalpy is the solid-to-liquid
# measurement conversion only. Liquid K2O parent μ° is the K2O(L)
# polynomial itself, not this ΔH added to JANAF K-012.
_K2O_FUSION_ENTHALPY_J_PER_MOL = (
    Decimal("-4.389860860E+04") - Decimal("-4.714594370E+04")
) * NASA_CEA_R_J_MOL_K
# Burcat BU-2745 MnO(S) high interval (1000 K to 2115 K) and BU-2746 MnO(L)
# high interval (2115 K to 2500 K). Barin 1989. Evaluated at the shared bound.
_MNO_SOLID_NASA7 = (
    Decimal("1.35627103E+01"),
    Decimal("-2.23122322E-02"),
    Decimal("2.45011706E-05"),
    Decimal("-1.09793320E-08"),
    Decimal("1.74986515E-12"),
    Decimal("-5.02522690E+04"),
    Decimal("-6.60188273E+01"),
)
_MNO_LIQUID_NASA7 = (
    Decimal("-2.63748329E+01"),
    Decimal("5.81346781E-02"),
    Decimal("-3.75984688E-05"),
    Decimal("1.07961809E-08"),
    Decimal("-1.16134596E-12"),
    Decimal("-2.88800210E+04"),
    Decimal("1.56912584E+02"),
)
_MNO_MELTING_K = Decimal("2115")
_MNO_FUSION_ENTHALPY_J_PER_MOL = _cited_fusion_enthalpy_J_per_mol(
    _MNO_SOLID_NASA7, _MNO_LIQUID_NASA7, _MNO_MELTING_K
)


@dataclass(frozen=True)
class _FusionEnthalpyEstimate:
    """dH_fus(Tm) for an oxide JANAF 4th does not tabulate as both phases."""

    melting_K: Decimal
    delta_h_fus_J_per_mol: Decimal
    solid_id: str
    liquid_id: str
    citation: str


# Not a second fusion table. _FUSION_TABLES remains the only JANAF pair map.
# These two oxides have no liquid JANAF table (K2O) or no JANAF table (MnO).
_FUSION_ENTHALPY_ESTIMATES: Mapping[str, _FusionEnthalpyEstimate] = {
    "K2O": _FusionEnthalpyEstimate(
        melting_K=Decimal("1013"),
        delta_h_fus_J_per_mol=_K2O_FUSION_ENTHALPY_J_PER_MOL,
        solid_id="K2O(a)",
        liquid_id="K2O(L)",
        citation=(
            "Gurvich 1982 pt1 p377 pt2 p406, carried by McBride, Zehe and "
            "Gordon, NASA/TP-2002-211556 thermo.inp K2O(a)/K2O(L); "
            "Tm=1013 K; dH_fus/R = b1(L)-b1(a)"
        ),
    ),
    "MnO": _FusionEnthalpyEstimate(
        melting_K=_MNO_MELTING_K,
        delta_h_fus_J_per_mol=_MNO_FUSION_ENTHALPY_J_PER_MOL,
        solid_id="BU-2745",
        liquid_id="BU-2746",
        citation=(
            "Burcat BU-2745 MnO(S) and BU-2746 MnO(L), Barin 1989; "
            "Tm=2115 K; NASA-7 H/R at Tm with R=8.314510 J/(mol K)"
        ),
    ),
}


# NASA/TP-2002-211556 thermo.inp K2O(L), NG-1599. New-format exponents
# -2, -1, 0, 1, 2, 3, 4. Only a3, b1, and b2 are nonzero. The interval
# is the card's interval. R is the NASA CEA gas constant the fit used.
_K2O_LIQUID_NASA_T_MIN_K = Decimal("1013")
_K2O_LIQUID_NASA_T_MAX_K = Decimal("6000")
_K2O_LIQUID_NASA_A3 = Decimal("1.202716696E+01")
_K2O_LIQUID_NASA_B1 = Decimal("-4.389860860E+04")
_K2O_LIQUID_NASA_B2 = Decimal("-5.443771306E+01")
_K2O_LIQUID_NASA_CITATION = (
    "Gurvich 1982 pt1 p377 pt2 p406, carried by McBride, Zehe and "
    "Gordon, NASA/TP-2002-211556 thermo.inp K2O(L); "
    "interval 1013-6000 K; apparent G = H-T*S with R=8.314510 J/(mol K)"
)


def _k2o_liquid_nasa_apparent_gibbs_kJ_per_mol(temperature_K: Decimal) -> Decimal:
    """Apparent Gibbs energy of liquid K2O from the cited K2O(L) polynomial.

    Premise: the cited liquid standard is NASA thermo.inp K2O(L), not
    JANAF K-012 plus ΔH_fus(1−T/Tm). K2O(L) and K2O(a) share Cp, so that
    fusion correction recovers the NASA liquid only when the crystal
    curve is the NASA crystal. JANAF K-012 has a different Cp, and the
    gap is about 9 kJ/mol at 1889 K.

    Algebra. New-format exponents (−2,−1,0,1,2,3,4) with only a3, b1,
    and b2 nonzero: Cp/R = a3, H/R = a3·T + b1, S/R = a3·ln T + b2,
    G = H − T·S = R·(a3·T + b1 − T·(a3·ln T + b2)). b1 is the
    integration constant that makes H(298.15) = ΔfH(298.15). S is
    absolute. Elements are referenced at 298.15 K, which is the
    apparent-G frame. Do not add Σ n_el·g_ref on top of this G.

    Units. The coefficients are the published H/R and S/R numbers. R is
    ``NASA_CEA_R_J_MOL_K`` (8.314510 J/(mol·K)), the R of this fit, not
    the R in the bridge exponent. T is kelvin. The return value is
    kJ/mol.

    Sanity. At 1889.11 K, G = −746.148 kJ/mol and Cp = a3·R = 100
    J/(mol·K). At 1013 K the liquid and K2O(a) polynomials meet, so
    ΔG_fus(Tm) = 0 inside the NASA fit. Outside 1013–6000 K this
    raises. It does not extrapolate.
    """

    if not isinstance(temperature_K, Decimal):
        raise ValueError(
            "K2O(L) temperature must be Decimal kelvin, "
            f"got {type(temperature_K).__name__}"
        )
    if (
        temperature_K < _K2O_LIQUID_NASA_T_MIN_K
        or temperature_K > _K2O_LIQUID_NASA_T_MAX_K
    ):
        raise ValueError(
            "NASA thermo.inp K2O(L) is tabulated from "
            f"{_K2O_LIQUID_NASA_T_MIN_K} K to {_K2O_LIQUID_NASA_T_MAX_K} K; "
            f"{temperature_K} K is outside that interval"
        )
    ln_t = temperature_K.ln()
    g_over_r = (
        _K2O_LIQUID_NASA_A3 * temperature_K
        + _K2O_LIQUID_NASA_B1
        - temperature_K * (_K2O_LIQUID_NASA_A3 * ln_t + _K2O_LIQUID_NASA_B2)
    )
    return g_over_r * NASA_CEA_R_J_MOL_K / Decimal(1000)


@dataclass(frozen=True)
class JANAFFusionEnergy:
    """One pair-specific JANAF fusion verdict and its source values.

    The accepted melting marker, band relation, liquid status, and diagnostics
    stay together so consumers cannot silently choose different anchors or
    reconstruct different prose from the same pair.
    """

    delta_g_fus_kJ_per_mol: Decimal
    melting_temperature_K: Decimal
    accepted_melting_temperature_K: Decimal
    crystal_table: str
    liquid_table: str
    source_sha256: tuple[str, str]
    temperature_K: Decimal
    accepted_melting_temperature_uncertainty_K: Decimal | None = None
    delta_h_fus_uncertainty_kJ_per_mol: Decimal | None = None
    delta_s_fus_uncertainty_J_per_mol_K: Decimal | None = None
    sigma_delta_g_fus_kJ_per_mol: Decimal | None = None
    uncertainty_locator: tuple[
        int | str | None, int | str | None, str | None, str | None
    ] | None = None

    def __post_init__(self) -> None:
        uncertainty_fields = (
            "accepted_melting_temperature_uncertainty_K",
            "delta_h_fus_uncertainty_kJ_per_mol",
            "delta_s_fus_uncertainty_J_per_mol_K",
            "sigma_delta_g_fus_kJ_per_mol",
        )
        for name in uncertainty_fields:
            value = getattr(self, name)
            if value is None:
                continue
            uncertainty = Decimal(str(value))
            if not uncertainty.is_finite() or uncertainty < 0:
                raise ValueError("JANAF fusion uncertainty must be finite and non-negative")
            object.__setattr__(self, name, uncertainty)
        if any(
            getattr(self, name) is not None
            for name in uncertainty_fields[1:]
        ):
            if self.uncertainty_locator is None or not (
                self.uncertainty_locator[0]
                or self.uncertainty_locator[1]
                or self.uncertainty_locator[2]
            ):
                raise ValueError("JANAF fusion uncertainty requires a page/table locator")
        elif self.uncertainty_locator is not None:
            raise ValueError("JANAF fusion uncertainty locator requires a printed uncertainty")

    @property
    def table_pair(self) -> tuple[str, str]:
        return self.crystal_table, self.liquid_table

    @property
    def crossing_K(self) -> Decimal:
        return self.melting_temperature_K

    @property
    def accepted_band_K(self) -> tuple[Decimal, Decimal] | None:
        half_width = self.accepted_melting_temperature_uncertainty_K
        if half_width is None:
            return None
        return (
            self.accepted_melting_temperature_K - half_width,
            self.accepted_melting_temperature_K + half_width,
        )

    @property
    def _printed_delta_h_fus_bounds_kJ_per_mol(
        self,
    ) -> tuple[Decimal, Decimal] | None:
        enthalpy = self._printed_delta_h_fus_kJ_per_mol
        if enthalpy is None:
            return None
        uncertainty = self.delta_h_fus_uncertainty_kJ_per_mol
        if uncertainty is None:
            return enthalpy, enthalpy
        return enthalpy - uncertainty, enthalpy + uncertainty

    @property
    def _printed_delta_h_fus_kJ_per_mol(self) -> Decimal | None:
        return _FUSION_ENTHALPY_KJ_PER_MOL_BY_TABLE_PAIR.get(self.table_pair)

    @property
    def _printed_delta_s_fus_J_per_mol_K(self) -> Decimal | None:
        enthalpy = self._printed_delta_h_fus_kJ_per_mol
        if enthalpy is None:
            return None
        return _janaf_fusion_entropy_j_per_mol_K(
            enthalpy, self.accepted_melting_temperature_K
        )

    @property
    def _printed_delta_s_fus_band_J_per_mol_K(
        self,
    ) -> tuple[Decimal, Decimal] | None:
        enthalpy_bounds = self._printed_delta_h_fus_bounds_kJ_per_mol
        temperature_bounds = self.accepted_band_K
        if enthalpy_bounds is None or temperature_bounds is None:
            return None
        values = tuple(
            _janaf_fusion_entropy_j_per_mol_K(enthalpy, temperature)
            for enthalpy in enthalpy_bounds
            for temperature in temperature_bounds
        )
        return min(values), max(values)

    @property
    def _printed_delta_g_fus_kJ_per_mol(self) -> Decimal | None:
        enthalpy = self._printed_delta_h_fus_kJ_per_mol
        if enthalpy is None:
            return None
        return _janaf_fusion_gibbs_kJ_per_mol(
            enthalpy,
            self.temperature_K,
            self.accepted_melting_temperature_K,
        )

    @property
    def _printed_delta_g_fus_band_kJ_per_mol(
        self,
    ) -> tuple[Decimal, Decimal] | None:
        enthalpy_bounds = self._printed_delta_h_fus_bounds_kJ_per_mol
        temperature_bounds = self.accepted_band_K
        if enthalpy_bounds is None or temperature_bounds is None:
            return None
        values = tuple(
            _janaf_fusion_gibbs_kJ_per_mol(
                enthalpy, self.temperature_K, temperature
            )
            for enthalpy in enthalpy_bounds
            for temperature in temperature_bounds
        )
        return min(values), max(values)

    @property
    def _printed_transition_band_complete(self) -> bool:
        return (
            self._printed_delta_h_fus_kJ_per_mol is not None
            and self.delta_h_fus_uncertainty_kJ_per_mol is not None
            and self.accepted_melting_temperature_uncertainty_K is not None
        )

    @property
    def band_relation(self) -> Literal["unbanded", "below", "inside", "above"]:
        band = self.accepted_band_K
        if band is None:
            return "unbanded"
        if self.crossing_K < band[0]:
            return "below"
        if self.crossing_K > band[1]:
            return "above"
        return "inside"

    @property
    def liquid_status(self) -> Literal["natural", "metastable"]:
        return "natural" if self.temperature_K >= self.crossing_K else "metastable"

    @property
    def offset_from_nominal_K(self) -> Decimal:
        return self.crossing_K - self.accepted_melting_temperature_K

    @property
    def offset_from_band_K(self) -> Decimal | None:
        band = self.accepted_band_K
        if band is None:
            return None
        if self.band_relation == "below":
            return self.crossing_K - band[0]
        if self.band_relation == "above":
            return self.crossing_K - band[1]
        return None

    @property
    def mismatch_interpretation(self) -> str:
        """JANAF-owned interpretation of the crossing relative to its marker."""

        if self.band_relation == "inside":
            return "JANAF table crossing is within the printed accepted melting-point band"
        if self.band_relation == "unbanded" and self.liquid_status == "natural":
            return "liquid is stable above the JANAF fusion crossing"
        return (
            "table/accepted melting-point mismatch adds uncertainty to the "
            f"{self.liquid_status}-liquid reference"
        )

    @property
    def band_diagnostic(self) -> str:
        band = self.accepted_band_K
        band_text = (
            "unbanded"
            if band is None
            else f"[{band[0]},{band[1]}] K"
        )
        offset_from_band = self.offset_from_band_K
        offset_from_band_text = (
            ""
            if offset_from_band is None
            else f"JANAF_from_accepted_Tm_band={offset_from_band} K; "
        )
        liquid_band = self.liquid_standard_certified_band_K
        uncertainty = self.uncertainty_diagnostic
        uncertainty_text = "" if not uncertainty else f"; {uncertainty}"
        return (
            f"JANAF fusion crossing {self.crossing_K} K; "
            f"JANAF_minus_accepted_Tm={self.offset_from_nominal_K} K; "
            f"accepted_Tm_band={band_text}; "
            f"band_relation={self.band_relation}; "
            f"liquid_status={self.liquid_status}; "
            f"{offset_from_band_text}"
            f"liquid_standard_certification={self.liquid_standard_certification}; "
            f"certified_band_K=[{liquid_band[0]},{liquid_band[1]}]; "
            f"mismatch_interpretation={self.mismatch_interpretation}; "
            f"tables={self.crystal_table}/{self.liquid_table}"
            f"{uncertainty_text}"
        )

    @property
    def uncertainty_diagnostic(self) -> str:
        parts = []
        if self._printed_delta_h_fus_kJ_per_mol is not None:
            enthalpy_band = (
                "unbanded"
                if self.delta_h_fus_uncertainty_kJ_per_mol is None
                else f"±{self.delta_h_fus_uncertainty_kJ_per_mol} kJ/mol"
            )
            parts.append(f"dfusH={self._printed_delta_h_fus_kJ_per_mol} kJ/mol")
            parts.append(f"dfusH_band={enthalpy_band}")
            entropy = self._printed_delta_s_fus_J_per_mol_K
            if entropy is not None:
                parts.append(f"dS_fus=dfusH/T_fus={entropy} J/(mol K)")
            entropy_band = self._printed_delta_s_fus_band_J_per_mol_K
            if entropy_band is not None:
                parts.append(
                    f"dS_fus_band=[{entropy_band[0]},{entropy_band[1]}] J/(mol K); "
                    f"complete={self._printed_transition_band_complete}"
                )
            gibbs = self._printed_delta_g_fus_kJ_per_mol
            if gibbs is not None:
                parts.append(
                    f"dG_fus(T={self.temperature_K})={gibbs} kJ/mol"
                )
            gibbs_band = self._printed_delta_g_fus_band_kJ_per_mol
            if gibbs_band is not None:
                parts.append(
                    f"dG_fus_band(T={self.temperature_K})="
                    f"[{gibbs_band[0]},{gibbs_band[1]}] kJ/mol; "
                    f"complete={self._printed_transition_band_complete}"
                )
        if self.delta_h_fus_uncertainty_kJ_per_mol is not None:
            parts.append(
                "dH_fus_sigma="
                f"{self.delta_h_fus_uncertainty_kJ_per_mol} kJ/mol"
            )
        if self.delta_s_fus_uncertainty_J_per_mol_K is not None:
            parts.append(
                "dS_fus_sigma="
                f"{self.delta_s_fus_uncertainty_J_per_mol_K} J/(mol K)"
            )
        if self.sigma_delta_g_fus_kJ_per_mol is not None:
            parts.append(
                "dG_fus_sigma="
                f"{self.sigma_delta_g_fus_kJ_per_mol} kJ/mol"
            )
        if self.uncertainty_locator is not None:
            source = self.uncertainty_locator[3]
            if source:
                parts.append(source)
        return "; ".join(parts)

    @property
    def liquid_standard_low_K(self) -> Decimal:
        """First temperature covered by the certified liquid standard."""

        return max(self.crossing_K, self.accepted_melting_temperature_K)

    @property
    def liquid_standard_certified_band_K(self) -> tuple[Decimal, Decimal]:
        """Temperature range where this pair's liquid standard is certified."""

        liquid, _ = _fusion_table_points(self.liquid_table)
        return self.liquid_standard_low_K, liquid[-1][0]

    @property
    def liquid_standard_certification(self) -> Literal["inside", "outside"]:
        low, high = self.liquid_standard_certified_band_K
        return (
            "inside"
            if low <= self.temperature_K <= high
            else "outside"
        )


@dataclass(frozen=True)
class JANAFFusionConversionUncertaintyComponent:
    role: Literal["fusion", "source", "target"]
    table_pair: tuple[str, str]
    sigma_delta_g_fus_kJ_per_mol: Decimal | None
    standard_uncertainty_dex: Decimal | None


@dataclass(frozen=True)
class JANAFFusionConversionUncertaintyFlag:
    reason: Literal[
        "conversion_uncertainty_partially_unprinted",
        "conversion_uncertainty_unprinted",
    ]
    unprinted_table_pairs: tuple[tuple[str, str], ...]
    printed_table_pairs: tuple[tuple[str, str], ...]
    crystal_table: str | None = None


@dataclass(frozen=True)
class JANAFFusionConversionSigmaConfidenceFlag:
    """Source and stated-default metadata for a printed fusion sigma."""

    reason: Literal["conversion_sigma_confidence_unstated"]
    janaf_table_id: str
    printed_uncertainty_kJ_per_mol: Decimal
    reading: Literal["1sigma_default"]
    verdict_stable_if_half_sigma: bool | None = None

    @property
    def diagnostic(self) -> str:
        verdict = (
            "uncomputed"
            if self.verdict_stable_if_half_sigma is None
            else str(self.verdict_stable_if_half_sigma)
        )
        return (
            f"{self.reason}(table={self.janaf_table_id}; "
            f"printed=±{self.printed_uncertainty_kJ_per_mol} kJ/mol; "
            f"reading={self.reading}; "
            f"verdict_stable_if_half_sigma={verdict})"
        )


@dataclass(frozen=True)
class JANAFFusionConversionUncertainty:
    components: tuple[JANAFFusionConversionUncertaintyComponent, ...]
    flags: tuple[JANAFFusionConversionUncertaintyFlag, ...]
    combination: Literal[
        "exact_pair_cancellation",
        "single_component",
        "independent_quadrature",
        "unavailable",
    ]
    standard_uncertainty_dex: Decimal | None
    confidence_flags: tuple[JANAFFusionConversionSigmaConfidenceFlag, ...] = ()


def _combine_independent_standard_uncertainties(
    first: Decimal,
    second: Decimal,
) -> Decimal:
    """Combine independent standard uncertainties by GUM quadrature."""
    return (first**2 + second**2).sqrt()


def _fusion_conversion_uncertainty_for_pairs(
    pairs: Sequence[JANAFFusionEnergy],
) -> JANAFFusionConversionUncertainty:
    """Resolve cancellation, completeness, and combined sigma for one conversion."""

    if len(pairs) not in {1, 2}:
        raise ValueError("a JANAF conversion needs one or two fusion pairs")
    roles: tuple[Literal["fusion", "source", "target"], ...] = (
        ("source", "target") if len(pairs) == 2 else ("fusion",)
    )
    components_list: list[JANAFFusionConversionUncertaintyComponent] = []
    for role, pair in zip(roles, pairs):
        sigma_delta_g = pair.sigma_delta_g_fus_kJ_per_mol
        sigma_dex = (
            None
            if sigma_delta_g is None
            else sigma_delta_g
            * Decimal(1000)
            / _janaf_rt_ln_10_j_per_mol_K(pair.temperature_K)
        )
        components_list.append(
            JANAFFusionConversionUncertaintyComponent(
                role=role,
                table_pair=pair.table_pair,
                sigma_delta_g_fus_kJ_per_mol=sigma_delta_g,
                standard_uncertainty_dex=sigma_dex,
            )
        )
    components = tuple(components_list)
    if len(pairs) == 2 and pairs[0].table_pair == pairs[1].table_pair:
        return JANAFFusionConversionUncertainty(
            components=components,
            flags=(),
            combination="exact_pair_cancellation",
            standard_uncertainty_dex=Decimal(0),
        )

    missing = tuple(
        component for component in components
        if component.standard_uncertainty_dex is None
    )
    printed = tuple(
        component for component in components
        if component.standard_uncertainty_dex is not None
    )
    if missing:
        flags = (
            JANAFFusionConversionUncertaintyFlag(
                reason=(
                    "conversion_uncertainty_partially_unprinted"
                    if printed
                    else "conversion_uncertainty_unprinted"
                ),
                unprinted_table_pairs=tuple(
                    component.table_pair for component in missing
                ),
                printed_table_pairs=tuple(
                    component.table_pair for component in printed
                ),
                crystal_table=(
                    components[0].table_pair[0]
                    if len(components) == 1
                    else None
                ),
            ),
        )
        return JANAFFusionConversionUncertainty(
            components=components,
            flags=flags,
            combination="unavailable",
            standard_uncertainty_dex=None,
        )

    standard_uncertainty_dex = components[0].standard_uncertainty_dex
    assert standard_uncertainty_dex is not None
    combination: Literal["single_component", "independent_quadrature"] = (
        "single_component"
    )
    if len(components) == 2:
        second_sigma = components[1].standard_uncertainty_dex
        assert second_sigma is not None
        standard_uncertainty_dex = _combine_independent_standard_uncertainties(
            standard_uncertainty_dex, second_sigma
        )
        combination = "independent_quadrature"
    confidence_flags_list: list[JANAFFusionConversionSigmaConfidenceFlag] = []
    for pair in pairs:
        printed_uncertainty = pair.delta_h_fus_uncertainty_kJ_per_mol
        if printed_uncertainty is None:
            continue
        locator = pair.uncertainty_locator
        if locator is None or not locator[2]:
            raise ValueError(
                "JANAF conversion sigma confidence flag requires its source table"
            )
        confidence_flags_list.append(
            JANAFFusionConversionSigmaConfidenceFlag(
                reason="conversion_sigma_confidence_unstated",
                janaf_table_id=locator[2],
                printed_uncertainty_kJ_per_mol=printed_uncertainty,
                reading="1sigma_default",
            )
        )
    return JANAFFusionConversionUncertainty(
        components=components,
        flags=(),
        combination=combination,
        standard_uncertainty_dex=standard_uncertainty_dex,
        confidence_flags=tuple(confidence_flags_list),
    )


_FUSION_TABLES = {
    "FeO": ("Fe-018", "Fe-019"),
    "Cr2O3": ("Cr-014", "Cr-015"),
    "TiO2": ("O-043", "O-044"),
    # O-039's Ellingham solid branch is quartz-II, whereas battery SiO2
    # defaults to high cristobalite. These are distinct phase references.
    "SiO2(II)": ("O-037", "O-038"),
    "CaO": ("Ca-027", "Ca-028"),
    "Al2O3": ("Al-096", "Al-100"),
    # Mg-009 is the MgO(l) Gibbs function; like Al-100 and Ca-028, its
    # observation series is phase-unknown around JANAF's GLASS <--> LIQUID row.
    "MgO": ("Mg-008", "Mg-009"),
    # High cristobalite is the high-temperature solid branch immediately
    # below the accepted SiO2 melting point; the quartz table is metastable.
    "SiO2": ("O-035", "O-038"),
    # Chase 1998 JANAF Na-012 (crystal) and Na-013 (liquid). Na-012 prints
    # ALPHA <--> LIQUID at 1405.200 K. The Gibbs difference has one sign
    # change, at 1405.192 K. Na-014 is the combined cr,l table and is not
    # this pair.
    "Na2O": ("Na-012", "Na-013"),
    # Chase 1998 JANAF O-013 (crystal) and O-014 (liquid). O-013 prints
    # CRYSTAL <--> LIQUID at 2938.000 K. O-014 also prints GLASS <--> LIQUID
    # at 2000.010 K; G_liquid - G_crystal still changes sign once, at
    # 2938.056 K.
    "SrO": ("O-013", "O-014"),
}

# The source hashes identify the JANAF text; pin the extracted temperature-node
# sets too so a dropped compiled row cannot silently widen interpolation.
_FUSION_NODE_SET_SHA256 = {
    "Cr-014": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "Cr-015": "4a9048a895bd8b3e499110d27edbbbe984c8c130881687ee8654a2f750afb765",
    "Fe-018": "26bd2778c67db2938646629673d132f619c12e1ee9e9f32a1e90923e1bf80522",
    "Fe-019": "e7c4becbfe7033b2b739a3b12f1404808d4fa05c33c4ee04d15cc1e5c114d8d4",
    "O-043": "d231eea23e8ba366462064cece26816dd7bbf837eddc77d98a1af859f811bbf1",
    "O-044": "b61dfea8f1da3f3a90ba7c7ceedc7b1cd04048c46fb4cf20bf5e5c3c4f0c0b18",
    "O-037": "26bd2778c67db2938646629673d132f619c12e1ee9e9f32a1e90923e1bf80522",
    "Al-096": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "Al-097": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "Al-098": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "Al-099": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "Al-100": "b61dfea8f1da3f3a90ba7c7ceedc7b1cd04048c46fb4cf20bf5e5c3c4f0c0b18",
    "Ca-027": "0b4adb5cf7b86a053c456688e9e635947ca38276f7b703cb00062ca5f00dbb5c",
    "Ca-028": "4a9048a895bd8b3e499110d27edbbbe984c8c130881687ee8654a2f750afb765",
    "Mg-008": "b61dfea8f1da3f3a90ba7c7ceedc7b1cd04048c46fb4cf20bf5e5c3c4f0c0b18",
    "Mg-009": "e7c4becbfe7033b2b739a3b12f1404808d4fa05c33c4ee04d15cc1e5c114d8d4",
    "O-035": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "O-038": "4a9048a895bd8b3e499110d27edbbbe984c8c130881687ee8654a2f750afb765",
    "Na-012": "26bd2778c67db2938646629673d132f619c12e1ee9e9f32a1e90923e1bf80522",
    "Na-013": "86986e6bc3d75c0fec4c3a034a1deab91e966c42d5e0f1cb4080a33d10aa6bed",
    "O-013": "d53e5993158eb4f22e3289299e21729953646127f0dd67579b9f758fb01064dc",
    "O-014": "e7c4becbfe7033b2b739a3b12f1404808d4fa05c33c4ee04d15cc1e5c114d8d4",
}

_ACCEPTED_MELTING_K = {
    # Chase 1998 JANAF Cr-015/O-044/Fe-019/O-038 transition rows (K).
    "Cr2O3": Decimal("2603"),
    "TiO2": Decimal("2130"),
    "FeO": Decimal("1650"),
    "SiO2(II)": Decimal("1696"),
    # Chase 1998 JANAF Ca-027/Ca-028 prints T_fus = 3200 +/- 50 K.
    "CaO": Decimal("3200"),
    "Al2O3": Decimal("2327"),
    # Chase 1998 JANAF Mg-008/Mg-009 prints T_fus = 3105 +/- 30 K.
    "MgO": Decimal("3105"),
    # Chase 1998, JANAF O-038 fusion data prints 1996 +/- 5 K for
    # high cristobalite -> liquid; this value is read from the page, not computed.
    "SiO2": Decimal("1996"),
    # Chase 1998 JANAF Na-012 prints ALPHA <--> LIQUID at 1405.200 K.
    "Na2O": Decimal("1405.200"),
    # Chase 1998 JANAF O-013 prints CRYSTAL <--> LIQUID at 2938.000 K.
    "SrO": Decimal("2938"),
}
_ACCEPTED_MELTING_K_BY_TABLE_PAIR = {
    _FUSION_TABLES[oxide]: temperature_K
    for oxide, temperature_K in _ACCEPTED_MELTING_K.items()
}
_ACCEPTED_MELTING_TEMPERATURE_UNCERTAINTY_K_BY_TABLE_PAIR = {
    _FUSION_TABLES["SiO2"]: Decimal("5"),
    # Chase 1998 JANAF Ca-027/Ca-028 and Mg-008/Mg-009 fusion data.
    _FUSION_TABLES["CaO"]: Decimal("50"),
    _FUSION_TABLES["MgO"]: Decimal("30"),
    # O-037 p. 37 (folio 1753) and O-038 prose print high-quartz fusion as
    # 1696 +/- 50 K; O-038 separately prints high-cristobalite at 1996 +/- 5 K.
    _FUSION_TABLES["SiO2(II)"]: Decimal("50"),
}
_FUSION_ENTHALPY_KJ_PER_MOL_BY_TABLE_PAIR = {
    # Chase 1998 JANAF Ca-027/Ca-028 prints Δ_fus H°=79.5 kJ/mol, unbanded.
    _FUSION_TABLES["CaO"]: Decimal("79.5"),
    # Chase 1998 JANAF Mg-008/Mg-009 prints Δ_fus H°=77.822 +/- 16.7 kJ/mol.
    _FUSION_TABLES["MgO"]: Decimal("77.822"),
}
_FUSION_ENTHALPY_UNCERTAINTY_KJ_PER_MOL_BY_TABLE_PAIR = {
    _FUSION_TABLES["SiO2(II)"]: Decimal("0.8"),
    # Chase 1998 JANAF Mg-008/Mg-009 fusion data prints 77.822 +/- 16.7 kJ/mol.
    _FUSION_TABLES["MgO"]: Decimal("16.7"),
}
_FUSION_ENTHALPY_UNCERTAINTY_LOCATOR_BY_TABLE_PAIR = {
    _FUSION_TABLES["SiO2(II)"]: (
        37,
        1753,
        "O-037",
        "O-037 p. 37 (folio 1753) high-quartz fusion; printed Δ_fus H°=7.699 +/- 0.8 kJ/mol",
    ),
    _FUSION_TABLES["MgO"]: (
        None,
        1537,
        "Mg-009",
        "Chase 1998 JANAF Mg-009 (folio 1537) MgO fusion; printed Δ_fus H°=77.822 +/- 16.7 kJ/mol",
    ),
}


@lru_cache(maxsize=2 * len(_FUSION_TABLES))
def _fusion_table_points(table_id: str) -> tuple[tuple[tuple[Decimal, Decimal], ...], str]:
    rows, digest = _checked_fusion_table_rows(table_id)
    points: list[tuple[Decimal, Decimal]] = []
    temperatures: set[Decimal] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        temperature = row.get("temperature")
        gibbs = row.get("formation_gibbs_energy")
        if not isinstance(temperature, Mapping):
            continue
        t_value = temperature.get("value")
        if t_value is None:
            continue
        t = Decimal(str(t_value))
        temperatures.add(t)
        g_value = gibbs.get("value") if isinstance(gibbs, Mapping) else None
        if g_value is not None:
            points.append((t, Decimal(str(g_value))))
    node_set_sha256 = hashlib.sha256(
        "\n".join(
            str(temperature.normalize()) for temperature in sorted(temperatures)
        ).encode()
    ).hexdigest()
    expected_node_set_sha256 = _FUSION_NODE_SET_SHA256.get(table_id)
    if (
        expected_node_set_sha256 is not None
        and node_set_sha256 != expected_node_set_sha256
    ):
        raise ValueError(f"{table_id}: needed JANAF table node row missing or changed")
    points.sort()
    if len(points) < 2:
        raise ValueError(f"{table_id}: JANAF table has fewer than two Gibbs points")
    return tuple(points), digest

def _checked_fusion_table_rows(table_id: str) -> tuple[list[Mapping], str]:
    table, digest = _checked_compiled_table_document(table_id)
    return table["values"], digest

@lru_cache(maxsize=2 * len(_FUSION_TABLES))
def _fusion_missing_gibbs_temperatures(table_id: str) -> tuple[Decimal, ...]:
    """Return table nodes with a temperature but no formation-Gibbs value."""

    document = load_table_document(TABLES_DIR / f"{table_id}.yaml")
    table = document.get("table")
    if not isinstance(table, Mapping):
        raise ValueError(f"{table_id}: JANAF cached table is incomplete")
    rows = table.get("values")
    if not isinstance(rows, list):
        raise ValueError(f"{table_id}: JANAF table values are missing")
    missing: set[Decimal] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        temperature = row.get("temperature")
        gibbs = row.get("formation_gibbs_energy")
        if not isinstance(temperature, Mapping):
            continue
        temperature_value = temperature.get("value")
        gibbs_value = gibbs.get("value") if isinstance(gibbs, Mapping) else None
        if temperature_value is not None and gibbs_value is None:
            missing.add(Decimal(str(temperature_value)))
    return tuple(sorted(missing))

def janaf_fusion_energy(oxide: str, temperature_K: Decimal) -> JANAFFusionEnergy:
    """Read ΔG_fus and its own cr/l table crossing from hash-checked JANAF rows."""

    try:
        crystal_table, liquid_table = _FUSION_TABLES[oxide]
    except KeyError as exc:
        raise ValueError(f"no JANAF fusion table pair for {oxide}") from exc
    return _janaf_fusion_energy_for_pair(
        oxide, crystal_table, liquid_table, temperature_K
    )

def _bracketed_signed_roots(
    difference: Callable[[Decimal], Decimal],
    grid: Sequence[Decimal],
) -> tuple[Decimal, ...]:
    """Linear roots of ``difference`` on a sorted grid, including endpoint zeros.

    The same bracket the crystal/liquid fusion crossing uses: a sign change
    is interpolated, and a grid node where the difference is already zero is
    itself a root. This is table arithmetic, not a second stability rule.
    """

    roots: list[Decimal] = []
    for left, right in zip(grid, grid[1:]):
        d_left = difference(left)
        d_right = difference(right)
        if d_left == 0:
            roots.append(left)
        elif d_left * d_right < 0:
            roots.append(left - d_left * (right - left) / (d_right - d_left))
    if grid and difference(grid[-1]) == 0:
        roots.append(grid[-1])
    return tuple(roots)


def _janaf_fusion_energy_for_pair(
    oxide: str,
    solid_table: str,
    liquid_table: str,
    temperature_K: Decimal,
) -> JANAFFusionEnergy:
    """Return coherent fusion data for a selected JANAF solid/liquid pair."""

    pair = (solid_table, liquid_table)
    accepted_tm = _ACCEPTED_MELTING_K_BY_TABLE_PAIR.get(pair)
    if accepted_tm is None:
        # Preserve the existing formula-level anchor for selected polymorph
        # pairs that have no pair-specific accepted marker in this owner.
        try:
            accepted_tm = _ACCEPTED_MELTING_K[oxide]
        except KeyError as exc:
            raise ValueError(f"no JANAF fusion table pair for {oxide}") from exc
    temperature_K = Decimal(str(temperature_K))
    fusion_enthalpy_uncertainty = (
        _FUSION_ENTHALPY_UNCERTAINTY_KJ_PER_MOL_BY_TABLE_PAIR.get(pair)
    )
    sigma_delta_g: Decimal | None = None
    uncertainty_locator: tuple[
        int | str | None, int | str | None, str | None, str | None
    ] | None = None
    if fusion_enthalpy_uncertainty is not None:
        # The source's printed Δ_fus H uncertainty feeds the existing JANAF
        # entropy and Gibbs sigma fields. Both terms derive from that same
        # reading, so sigma_dG(T)=sigma_dH*|1-T/T_fus|; do not combine them as
        # independent uncertainties. The owner then carries sigma_dG through
        # the shared R*T*ln(10) dex scale into conversion decision bands.
        # O-037 p. 37 (folio 1753) prints high-quartz Δ_fus H°=7.699 +/- 0.8
        # kJ/mol and T_fus=1696 +/- 50 K. Those terms share the printed
        # enthalpy uncertainty and remain correlated in the Gibbs uncertainty.
        uncertainty_locator = (
            _FUSION_ENTHALPY_UNCERTAINTY_LOCATOR_BY_TABLE_PAIR.get(pair)
        )
        sigma_delta_g = abs(
            _janaf_fusion_gibbs_kJ_per_mol(
                fusion_enthalpy_uncertainty, temperature_K, accepted_tm
            )
        )
    crystal_table = solid_table
    crystal, crystal_sha = _fusion_table_points(solid_table)
    liquid, liquid_sha = _fusion_table_points(liquid_table)
    overlap = sorted(
        {t for t, _ in crystal if liquid[0][0] <= t <= liquid[-1][0]}
        | {t for t, _ in liquid if crystal[0][0] <= t <= crystal[-1][0]}
    )
    if len(overlap) < 2:
        raise ValueError(f"{oxide}: JANAF crystal/liquid tables do not overlap")
    crystal_missing = _fusion_missing_gibbs_temperatures(crystal_table)
    liquid_missing = _fusion_missing_gibbs_temperatures(liquid_table)
    overlap = [
        temperature
        for temperature in overlap
        if _missing_node_for_interpolation(
            crystal, crystal_missing, temperature
        ) is None
        and _missing_node_for_interpolation(liquid, liquid_missing, temperature) is None
    ]
    if len(overlap) < 2:
        raise ValueError(f"{oxide}: JANAF tables have fewer than two complete overlap nodes")

    def difference(t: Decimal) -> Decimal:
        return _interpolate_formation_gibbs(
            liquid, t
        ) - _interpolate_formation_gibbs(crystal, t)

    crossings = _bracketed_signed_roots(difference, overlap)
    if len(crossings) != 1:
        raise ValueError(f"{oxide}: expected one JANAF cr/l crossing, got {crossings}")
    tm = crossings[0]
    for table_id, points, missing_nodes in (
        (crystal_table, crystal, crystal_missing),
        (liquid_table, liquid, liquid_missing),
    ):
        for interpolation_temperature in (temperature_K, tm):
            missing_node = _missing_node_for_interpolation(
                points, missing_nodes, interpolation_temperature
            )
            if missing_node is not None:
                raise ValueError(
                    f"{table_id}: needed JANAF formation Gibbs row missing at "
                    f"{missing_node} K for interpolation at "
                    f"{interpolation_temperature} K"
                )
    try:
        delta_g = difference(temperature_K)
    except ValueError as exc:
        raise ValueError(
            f"{oxide}: {exc}; JANAF table ranges: "
            f"{crystal_table} [{crystal[0][0]}, {crystal[-1][0]}] K; "
            f"{liquid_table} [{liquid[0][0]}, {liquid[-1][0]}] K"
        ) from exc
    return JANAFFusionEnergy(
        delta_g_fus_kJ_per_mol=delta_g,
        melting_temperature_K=tm,
        accepted_melting_temperature_K=accepted_tm,
        crystal_table=crystal_table,
        liquid_table=liquid_table,
        source_sha256=(crystal_sha, liquid_sha),
        temperature_K=temperature_K,
        accepted_melting_temperature_uncertainty_K=(
            _ACCEPTED_MELTING_TEMPERATURE_UNCERTAINTY_K_BY_TABLE_PAIR.get(pair)
        ),
        delta_h_fus_uncertainty_kJ_per_mol=fusion_enthalpy_uncertainty,
        delta_s_fus_uncertainty_J_per_mol_K=(
            None
            if fusion_enthalpy_uncertainty is None
            else _janaf_fusion_entropy_j_per_mol_K(
                fusion_enthalpy_uncertainty, accepted_tm
            )
        ),
        sigma_delta_g_fus_kJ_per_mol=sigma_delta_g,
        uncertainty_locator=uncertainty_locator,
    )

_sidecar_hashes = _janaf_sidecar_hashes
