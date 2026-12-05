"""Canonical (formula, printed qualifier) → Polymorph dictionary.

The key is always the pair. ``Alpha`` alone is not a substance. Ion, cis/trans,
and pressure qualifiers are classified here and are never crystal tokens.
"""

from __future__ import annotations

import ast
import re
from simulator.battery.enums import (
    Polymorph,
    PolymorphRejectionKind,
    PrintedQualifierKind,
    StateTag,
)
from simulator.state_types import State

_TRAILING_FORMULA_RE = re.compile(r"\s*\([^()]*(?:\([^()]*\)[^()]*)*\)\s*$")
_PRESSURE_QUALIFIER_RE = re.compile(r"^\d+ Bar$")
_ION_QUALIFIER = "Ion"
_ISOMER_QUALIFIERS = frozenset({"Cis", "Trans"})

# (formula_normalised, printed qualifier, canonical token, table ids).
# Census of every JANAF table that prints a crystal qualifier (74 tables, 73 keys).
# Al2O3 + Alpha is corundum so it identity-equals USGS B1544 Corundum.
_JANAF_CRYSTAL_ROWS: tuple[tuple[str, str, Polymorph, tuple[str, ...]], ...] = (
    ("Al2O3", "Alpha", Polymorph.CORUNDUM, ("Al-096",)),
    ("Al2O3", "Delta", Polymorph.DELTA, ("Al-097",)),
    ("Al2O3", "Gamma", Polymorph.GAMMA, ("Al-098",)),
    ("Al2O3", "Kappa", Polymorph.KAPPA, ("Al-099",)),
    ("Al2SiO5", "Andalusite", Polymorph.ANDALUSITE, ("Al-102",)),
    ("Al2SiO5", "Kyanite", Polymorph.KYANITE, ("Al-103",)),
    ("Al2SiO5", "Sillimanite", Polymorph.SILLIMANITE, ("Al-104",)),
    ("Al6Si2O13", "Mullite", Polymorph.MULLITE, ("Al-112",)),
    ("B", "Beta-Rhombohedral", Polymorph.BETA_RHOMBOHEDRAL, ("B-002",)),
    ("BaH2O2", "Alpha", Polymorph.ALPHA, ("Ba-025",)),
    ("Ca", "Alpha", Polymorph.ALPHA, ("Ca-002",)),
    ("Ca", "Beta", Polymorph.BETA, ("Ca-003",)),
    ("Cs2SO4", "I", Polymorph.I, ("Cs-022",)),
    ("Cs2SO4", "II", Polymorph.II, ("Cs-023",)),
    ("Fe", "Alpha-Delta", Polymorph.ALPHA_DELTA, ("Fe-004",)),
    ("Fe", "Gamma", Polymorph.GAMMA, ("Fe-005",)),
    ("Fe0.877S", "Pyrrhotite", Polymorph.PYRRHOTITE, ("Fe-002",)),
    ("Fe0.947O", "Wustite", Polymorph.WUSTITE, ("Fe-001",)),
    ("Fe2O3", "Hematite", Polymorph.HEMATITE, ("Fe-030",)),
    ("Fe3O4", "Magnetite", Polymorph.MAGNETITE, ("Fe-032",)),
    ("FeS", "Troilite", Polymorph.TROILITE, ("Fe-023", "Fe-025")),
    ("FeS2", "Marcasite", Polymorph.MARCASITE, ("Fe-027",)),
    ("FeS2", "Pyrite", Polymorph.PYRITE, ("Fe-028",)),
    ("H10O8S", "Tetrahydrate", Polymorph.TETRAHYDRATE, ("H-096",)),
    ("H15O10.5S", "Hemihexahydrate", Polymorph.HEMIHEXAHYDRATE, ("H-097",)),
    ("H4O5S", "Monohydrate", Polymorph.MONOHYDRATE, ("H-092",)),
    ("H6O6S", "Dihydrate", Polymorph.DIHYDRATE, ("H-094",)),
    ("H8O7S", "Trihydrate", Polymorph.TRIHYDRATE, ("H-095",)),
    ("Hf", "Alpha", Polymorph.ALPHA, ("Hf-002",)),
    ("Hf", "Beta", Polymorph.BETA, ("Hf-003",)),
    ("K2SO4", "Alpha", Polymorph.ALPHA, ("K-017",)),
    ("K2SO4", "Beta", Polymorph.BETA, ("K-018",)),
    ("Li2SO4", "Alpha", Polymorph.ALPHA, ("Li-026",)),
    ("Li2SO4", "Beta", Polymorph.BETA, ("Li-027",)),
    ("MoI2", "Alpha", Polymorph.ALPHA, ("I-034",)),
    ("Na2S2", "Beta", Polymorph.BETA, ("Na-034",)),
    ("Na2SO4", "Delta", Polymorph.DELTA, ("Na-019",)),
    ("Na2SO4", "I", Polymorph.I, ("Na-020",)),
    ("Na2SO4", "III", Polymorph.III, ("Na-021",)),
    ("Na2SO4", "IV", Polymorph.IV, ("Na-022",)),
    ("Na2SO4", "V", Polymorph.V, ("Na-023",)),
    ("Na3AlF6", "Alpha", Polymorph.ALPHA, ("Al-052",)),
    ("Na3AlF6", "Beta", Polymorph.BETA, ("Al-053",)),
    ("P", "Black", Polymorph.BLACK, ("P-007",)),
    ("P", "Red, IV", Polymorph.RED_IV, ("P-005",)),
    ("P", "Red, V", Polymorph.RED_V, ("P-006",)),
    ("P", "White", Polymorph.WHITE, ("P-002",)),
    ("PbF2", "Alpha", Polymorph.ALPHA, ("F-091",)),
    ("PbF2", "Beta", Polymorph.BETA, ("F-092",)),
    ("PbO", "Red", Polymorph.RED, ("O-005",)),
    ("PbO", "Yellow", Polymorph.YELLOW, ("O-006",)),
    ("S", "Monoclinic", Polymorph.MONOCLINIC, ("S-003",)),
    ("S", "Orthorhombic", Polymorph.ORTHORHOMBIC, ("S-002",)),
    ("Si3N4", "Alpha", Polymorph.ALPHA, ("N-035",)),
    ("SiC", "Alpha", Polymorph.ALPHA, ("C-100",)),
    ("SiC", "Beta", Polymorph.BETA, ("C-101",)),
    ("SiO2", "Cristobalite, High", Polymorph.CRISTOBALITE_HIGH, ("O-035",)),
    ("SiO2", "Cristobalite, Low", Polymorph.CRISTOBALITE_LOW, ("O-036",)),
    ("SiO2", "Quartz", Polymorph.QUARTZ, ("O-037",)),
    ("Sr", "Alpha", Polymorph.ALPHA, ("Sr-002",)),
    ("Sr", "Beta", Polymorph.BETA, ("Sr-003",)),
    ("Ti", "Alpha", Polymorph.ALPHA, ("Ti-002",)),
    ("Ti", "Beta", Polymorph.BETA, ("Ti-003",)),
    ("Ti3O5", "Alpha", Polymorph.ALPHA, ("O-080",)),
    ("Ti3O5", "Beta", Polymorph.BETA, ("O-081",)),
    ("TiO", "Alpha", Polymorph.ALPHA, ("O-018",)),
    ("TiO", "Beta", Polymorph.BETA, ("O-019",)),
    ("TiO2", "Anatase", Polymorph.ANATASE, ("O-042",)),
    ("TiO2", "Rutile", Polymorph.RUTILE, ("O-043",)),
    ("WCl6", "Alpha", Polymorph.ALPHA, ("Cl-189",)),
    ("WCl6", "Beta", Polymorph.BETA, ("Cl-190",)),
    ("Zr", "Alpha", Polymorph.ALPHA, ("Zr-002",)),
    ("Zr", "Beta", Polymorph.BETA, ("Zr-003",)),
)

JANAF_CRYSTAL_DICTIONARY: dict[tuple[str, str], Polymorph] = {
    (formula, qualifier): token for formula, qualifier, token, _ids in _JANAF_CRYSTAL_ROWS
}

JANAF_CRYSTAL_TABLE_IDS: dict[tuple[str, str], tuple[str, ...]] = {
    (formula, qualifier): ids for formula, qualifier, _token, ids in _JANAF_CRYSTAL_ROWS
}

# Transition-label sides that already split JANAF grids (ALPHA <--> GAMMA, I <--> II).
# IV/V/Kappa are closed dictionary tokens from table names; adding them here
# would newly split tables such as Na-020 (IV <--> I) and change series counts.
JANAF_TRANSITION_POLYMORPHS: dict[str, Polymorph] = {
    "ALPHA": Polymorph.ALPHA,
    "BETA": Polymorph.BETA,
    "GAMMA": Polymorph.GAMMA,
    "DELTA": Polymorph.DELTA,
    "I": Polymorph.I,
    "II": Polymorph.II,
    "III": Polymorph.III,
}

# Printed sides that name a closed polymorph but must not create a crystal-table
# boundary. Na-020/022/023 are single `cr` tables; treating IV/V as split points
# would invent segment observation ids. Labelling only.
JANAF_LABEL_POLYMORPHS: dict[str, Polymorph] = {
    "IV": Polymorph.IV,
    "V": Polymorph.V,
}

# (formula, transition-label token) → canonical token.
# JANAF O-037 prints "Silicon Oxide, Quartz" and splits on "I <--> II".
# B1544 prints Alpha quartz / Beta quartz. Roman I/II are JANAF's generic
# numbering of those two forms, not a different identity. Canonical is
# alpha/beta (the mineralogical names both compilations mean) keyed by
# formula so I/II on Na2SO4 or C-083 stay i/ii.
JANAF_TRANSITION_ALIASES: dict[tuple[str, Polymorph], Polymorph] = {
    ("SiO2", Polymorph.I): Polymorph.ALPHA,
    ("SiO2", Polymorph.II): Polymorph.BETA,
}

# CEA thermo.inp and BURCAT print Zr(a) / Zr(b) for the JANAF alpha / beta
# standard states (Chase 1998: alpha through 1135 K, beta 1135–2125 K).
# The letter is that element's card suffix. It is not a second allotrope
# and it is not an alias for any other formula.
# JANAF B-001 prints beta for the crystal B-002 stores as beta_rhombohedral.
# That pair is one allotrope for formula B. Phosphorus red and black stay
# distinct, and beta on any other formula stays beta.
# C-002 is crystal graphite. The token is formula-scoped so another
# formula's "graphite" string is not this allotrope.
CEA_ELEMENT_ALLOTROPE_ALIASES: dict[tuple[str, str], Polymorph] = {
    ("Zr", "a"): Polymorph.ALPHA,
    ("Zr", "b"): Polymorph.BETA,
    ("B", "beta"): Polymorph.BETA_RHOMBOHEDRAL,
    ("B", "beta_rhombohedral"): Polymorph.BETA_RHOMBOHEDRAL,
    ("C", "graphite"): Polymorph.GRAPHITE,
}

# Printed names / legacy free-form strings → closed token. Not a qualifier-only
# map: these names already identify a mineral or a previously stored token.
POLYMORPH_ALIASES: dict[str, Polymorph] = {
    "alpha": Polymorph.ALPHA,
    "α": Polymorph.ALPHA,
    "beta": Polymorph.BETA,
    "β": Polymorph.BETA,
    "gamma": Polymorph.GAMMA,
    "γ": Polymorph.GAMMA,
    "delta": Polymorph.DELTA,
    "kappa": Polymorph.KAPPA,
    "i": Polymorph.I,
    "ii": Polymorph.II,
    "iii": Polymorph.III,
    "iv": Polymorph.IV,
    "v": Polymorph.V,
    "alpha_delta": Polymorph.ALPHA_DELTA,
    "alpha-delta": Polymorph.ALPHA_DELTA,
    "beta_rhombohedral": Polymorph.BETA_RHOMBOHEDRAL,
    "beta-rhombohedral": Polymorph.BETA_RHOMBOHEDRAL,
    "quartz": Polymorph.QUARTZ,
    "alpha_quartz": Polymorph.ALPHA_QUARTZ,
    "alpha-quartz": Polymorph.ALPHA_QUARTZ,
    "tridymite": Polymorph.TRIDYMITE,
    "cristobalite_high": Polymorph.CRISTOBALITE_HIGH,
    "cristobalite, high": Polymorph.CRISTOBALITE_HIGH,
    "cristobalite_low": Polymorph.CRISTOBALITE_LOW,
    "cristobalite, low": Polymorph.CRISTOBALITE_LOW,
    "corundum": Polymorph.CORUNDUM,
    "andalusite": Polymorph.ANDALUSITE,
    "kyanite": Polymorph.KYANITE,
    "sillimanite": Polymorph.SILLIMANITE,
    "mullite": Polymorph.MULLITE,
    "wustite": Polymorph.WUSTITE,
    "pyrrhotite": Polymorph.PYRRHOTITE,
    "troilite": Polymorph.TROILITE,
    "marcasite": Polymorph.MARCASITE,
    "pyrite": Polymorph.PYRITE,
    "hematite": Polymorph.HEMATITE,
    "eskolaite": Polymorph.ESKOLAITE,
    "magnetite": Polymorph.MAGNETITE,
    "anatase": Polymorph.ANATASE,
    "rutile": Polymorph.RUTILE,
    "white": Polymorph.WHITE,
    "red": Polymorph.RED,
    "red_iv": Polymorph.RED_IV,
    "red, iv": Polymorph.RED_IV,
    "red_v": Polymorph.RED_V,
    "red, v": Polymorph.RED_V,
    "black": Polymorph.BLACK,
    "yellow": Polymorph.YELLOW,
    "orthorhombic": Polymorph.ORTHORHOMBIC,
    "monoclinic": Polymorph.MONOCLINIC,
    "monohydrate": Polymorph.MONOHYDRATE,
    "dihydrate": Polymorph.DIHYDRATE,
    "trihydrate": Polymorph.TRIHYDRATE,
    "tetrahydrate": Polymorph.TETRAHYDRATE,
    "hemihexahydrate": Polymorph.HEMIHEXAHYDRATE,
    "diaspore": Polymorph.DIASPORE,
    "boehmite": Polymorph.BOEHMITE,
    "gibbsite": Polymorph.GIBBSITE,
    "kaolinite": Polymorph.KAOLINITE,
    "pyrophyllite": Polymorph.PYROPHYLLITE,
    "aragonite": Polymorph.ARAGONITE,
    "low kaliophillite": Polymorph.KALIOPHILLITE_LOW,
    "kaliophillite low": Polymorph.KALIOPHILLITE_LOW,
    "high kaliophillite": Polymorph.KALIOPHILLITE_HIGH,
    "kaliophillite high": Polymorph.KALIOPHILLITE_HIGH,
    "anorthite": Polymorph.ANORTHITE,
    "gehlenite": Polymorph.GEHLENITE,
    "grossular": Polymorph.GROSSULAR,
    "grossulsr": Polymorph.GROSSULAR,
    "ca_al_pyroxene": Polymorph.CA_AL_PYROXENE,
    "ca-al pyroxene": Polymorph.CA_AL_PYROXENE,
    "margarite": Polymorph.MARGARITE,
    "prehnite": Polymorph.PREHNITE,
    "zoisite": Polymorph.ZOISITE,
    "wollastonite": Polymorph.WOLLASTONITE,
    "cyclowollastonite": Polymorph.CYCLOWOLLASTONITE,
    "cyclowollastonite (pseudowollastonite)": Polymorph.CYCLOWOLLASTONITE,
    "pseudowollastonite": Polymorph.PSEUDOWOLLASTONITE,
    "lime": Polymorph.LIME,
    "periclase": Polymorph.PERICLASE,
    "dickite": Polymorph.DICKITE,
    "halloysite": Polymorph.HALLOYSITE,
    "larnite": Polymorph.LARNITE,
    "rankinite": Polymorph.RANKINITE,
    "calcium olivine": Polymorph.CALCIUM_OLIVINE,
    "calcium_olivine": Polymorph.CALCIUM_OLIVINE,
    "bcc": Polymorph.BCC,
    "forsterite": Polymorph.FORSTERITE,
    "arsenolite": Polymorph.ARSENOLITE,
    "crystalline": Polymorph.CRYSTALLINE,
    "reference": Polymorph.REFERENCE,
    # Printed "graphite" is not an alias. The element-table owners stamp
    # that allotrope on the carbon reference species. An omitted graphite
    # product still matches it; a decoded diamond product does not.
    "diamond": Polymorph.DIAMOND,
    # B1452 record 0015, printed p. 41, captures DIAMOND as these spellings.
    # The token is the printed name. The formation value is not an input.
    "dlli!ond": Polymorph.DIAMOND,
    "oiaaond": Polymorph.DIAMOND,
}

# Named phases whose tokens are valid only beside their mineral formula.
# Diopside's two formulas are equivalent ways the cited compilations print
# CaMgSi2O6; the other labels have one formula here.
POLYMORPH_FORMULAS: dict[Polymorph, frozenset[str]] = {
    Polymorph.CLINOENSTATITE: frozenset({"MgSiO3"}),
    Polymorph.ARAGONITE: frozenset({"CaCO3"}),
    Polymorph.KALIOPHILLITE_LOW: frozenset({"KAlSiO4"}),
    Polymorph.KALIOPHILLITE_HIGH: frozenset({"KAlSiO4"}),
    Polymorph.DIOPSIDE: frozenset({"CaMgSi2O6", "CaMg(SiO3)2"}),
    Polymorph.ALBITE_HIGH: frozenset({"NaAlSi3O8"}),
    Polymorph.SANIDINE_HIGH: frozenset({"KAlSi3O8"}),
    Polymorph.GRAPHITE: frozenset({"C"}),
    Polymorph.DIAMOND: frozenset({"C"}),
}


def polymorph_matches_formula(formula: str, token: Polymorph) -> bool:
    """Whether a formula supports a formula-scoped named phase token."""

    allowed = POLYMORPH_FORMULAS.get(token)
    return allowed is None or formula in allowed

CROSS_SOURCE_EQUIVALENCES: tuple[tuple[str, str, str, Polymorph], ...] = (
    ("Al2O3", "Alpha", "Corundum", Polymorph.CORUNDUM),
    ("Al2SiO5", "Andalusite", "Andalusite", Polymorph.ANDALUSITE),
    ("Al2SiO5", "Kyanite", "Kyanite", Polymorph.KYANITE),
    ("Al2SiO5", "Sillimanite", "Sillimanite", Polymorph.SILLIMANITE),
)

_GENERIC_CRYSTAL_QUALIFIERS = frozenset(
    {
        Polymorph.ALPHA,
        Polymorph.BETA,
        Polymorph.GAMMA,
        Polymorph.DELTA,
        Polymorph.KAPPA,
        Polymorph.I,
        Polymorph.II,
        Polymorph.III,
        Polymorph.IV,
        Polymorph.V,
    }
)

# Named minerals in the JANAF dictionary are formula-specific. Keep this
# association beside the token aliases so prose resolution cannot bind a
# mineral to an unrelated endmember. Tridymite and alpha-quartz are not JANAF
# qualifier rows, but their formula is unambiguous.
NAMED_POLYMORPH_FORMULAS: dict[str, frozenset[str]] = {
    name: frozenset(
        formula
        for formula, _qualifier, row_token, _table_ids in _JANAF_CRYSTAL_ROWS
        if row_token is token and token not in _GENERIC_CRYSTAL_QUALIFIERS
    )
    for name, token in POLYMORPH_ALIASES.items()
    if token not in _GENERIC_CRYSTAL_QUALIFIERS
}
NAMED_POLYMORPH_FORMULAS["alpha_quartz"] = frozenset({"SiO2"})
NAMED_POLYMORPH_FORMULAS["alpha-quartz"] = frozenset({"SiO2"})
NAMED_POLYMORPH_FORMULAS["tridymite"] = frozenset({"SiO2"})
NAMED_POLYMORPH_FORMULAS.update(
    {
        "aragonite": POLYMORPH_FORMULAS[Polymorph.ARAGONITE],
        "low kaliophillite": POLYMORPH_FORMULAS[Polymorph.KALIOPHILLITE_LOW],
        "kaliophillite low": POLYMORPH_FORMULAS[Polymorph.KALIOPHILLITE_LOW],
        "high kaliophillite": POLYMORPH_FORMULAS[Polymorph.KALIOPHILLITE_HIGH],
        "kaliophillite high": POLYMORPH_FORMULAS[Polymorph.KALIOPHILLITE_HIGH],
    }
)
# No JANAF crystal row names diamond, so the builder above leaves an empty
# set and would refuse formula C. These spellings are carbon only.
NAMED_POLYMORPH_FORMULAS["diamond"] = frozenset({"C"})
NAMED_POLYMORPH_FORMULAS["dlli!ond"] = frozenset({"C"})
NAMED_POLYMORPH_FORMULAS["oiaaond"] = frozenset({"C"})


def classify_printed_qualifier(qualifier: str | None) -> PrintedQualifierKind:
    if not qualifier:
        return PrintedQualifierKind.NONE
    if qualifier == _ION_QUALIFIER:
        return PrintedQualifierKind.ION
    if qualifier in _ISOMER_QUALIFIERS:
        return PrintedQualifierKind.ISOMER
    if _PRESSURE_QUALIFIER_RE.fullmatch(qualifier):
        return PrintedQualifierKind.PRESSURE
    return PrintedQualifierKind.CRYSTAL


def printed_qualifier_from_name(name: str | None) -> str | None:
    text = str(name or "").strip()
    if ", " not in text:
        return None
    tail = text.split(", ", 1)[1].strip()
    tail = _TRAILING_FORMULA_RE.sub("", tail).strip()
    return tail or None


def printed_qualifier_from_title(title: str | None) -> str | None:
    left = str(title or "").split("|", 1)[0].strip()
    left = _TRAILING_FORMULA_RE.sub("", left).strip()
    return printed_qualifier_from_name(left)


_UNRECOGNISED_POLYMORPH_RE = re.compile(
    r"^unrecognised polymorph (.+) is not a closed Polymorph token$"
)
_UNCLOSED_PRINTED_RE = re.compile(
    r"^(?:name_as_published(?:/phase)? )(.+) is not a closed Polymorph token$"
)


def unrecognised_polymorph_reason(spelling: object) -> str:
    """Reason that preserves the original spelling for a later census."""

    return f"unrecognised polymorph {str(spelling)!r} is not a closed Polymorph token"


def unrecognised_polymorph_state(spelling: object) -> State[Polymorph]:
    return State.unknown(
        unrecognised_polymorph_reason(spelling),
        rejection_kind=PolymorphRejectionKind.UNRECOGNISED,
    )


def contradicting_polymorph_state(
    value: object, formula: str, *, quoted: bool = False
) -> State[Polymorph]:
    printed = repr(value) if quoted else str(value)
    return State.unknown(
        f"polymorph {printed} does not denote formula {formula}",
        rejection_kind=PolymorphRejectionKind.CONTRADICTS_FORMULA,
    )


def unrecognised_polymorph_spelling(reason: str | None) -> str | None:
    """Original spelling if ``reason`` is an unrecognised-token degradation."""

    if not reason:
        return None
    match = _UNRECOGNISED_POLYMORPH_RE.fullmatch(reason)
    if match is None:
        return None
    try:
        value = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def quoted_unclosed_polymorph(reason: str | None) -> str | None:
    """Printed label quoted by a generator that could not close a token.

    This is the USGS ``name_as_published`` reason. An unrecognised-token
    reason is a different sentence and stays unresolved.
    """

    if not reason:
        return None
    match = _UNCLOSED_PRINTED_RE.fullmatch(reason)
    if match is None:
        return None
    try:
        value = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def coerce_polymorph_token(value: object) -> Polymorph:
    if isinstance(value, Polymorph):
        return value
    text = str(value).strip()
    aliased = POLYMORPH_ALIASES.get(text) or POLYMORPH_ALIASES.get(text.lower())
    if aliased is not None:
        return aliased
    return Polymorph(text)


def canonicalize_janaf_transition(formula: str, token: Polymorph) -> Polymorph:
    """Map a JANAF transition-label token through the formula-keyed alias table."""

    return JANAF_TRANSITION_ALIASES.get((formula, token), token)


def canonical_element_allotrope(formula: str, token: str | None) -> str | None:
    """One allotrope identity for an elemental token.

    Formula-scoped aliases are applied first: CEA ``Zr(a)`` / ``Zr(b)``,
    boron ``beta`` / ``beta_rhombohedral``, and carbon ``graphite``. Other
    printed names use ``POLYMORPH_ALIASES``. An unrecognised token stays
    itself, so two distinct labels still compare as distinct. ``None`` is
    an omitted allotrope.
    """

    if token is None:
        return None
    key = token.strip().lower()
    if not key:
        return None
    aliased = CEA_ELEMENT_ALLOTROPE_ALIASES.get((formula, key))
    if aliased is not None:
        return aliased.value
    named = POLYMORPH_ALIASES.get(key)
    if named is not None:
        return named.value
    return key


def lookup_janaf_crystal(formula: str, qualifier: str) -> Polymorph | None:
    token = JANAF_CRYSTAL_DICTIONARY.get((formula, qualifier))
    if token is not None:
        return token
    from simulator.reference_data.janaf import formula_normalised

    return JANAF_CRYSTAL_DICTIONARY.get((formula_normalised(formula), qualifier))


def resolve_janaf_polymorph(
    *,
    formula: str,
    phase_is_crystal: bool,
    name: str,
    title: str,
    transition_token: Polymorph | None = None,
) -> tuple[StateTag, Polymorph | None, str]:
    """Resolve a JANAF polymorph from the fields the table actually prints.

    Returns ``(tag, value, reason)``. Transition-label sides win for a
    segment when present. Otherwise the printed name/title qualifier is
    looked up as (formula, qualifier). Ion / isomer / pressure qualifiers
    are not crystal types.
    """

    if not phase_is_crystal:
        qualifier = printed_qualifier_from_name(name) or printed_qualifier_from_title(
            title
        )
        kind = classify_printed_qualifier(qualifier)
        if kind is PrintedQualifierKind.ION:
            return (
                StateTag.NOT_APPLICABLE,
                None,
                "index_entry.name / title_as_published qualifier "
                f"{qualifier!r} is an ionization state, not a crystal type",
            )
        if kind is PrintedQualifierKind.ISOMER:
            return (
                StateTag.NOT_APPLICABLE,
                None,
                "index_entry.name / title_as_published qualifier "
                f"{qualifier!r} is a molecular isomer, not a crystal type",
            )
        if kind is PrintedQualifierKind.PRESSURE:
            return (
                StateTag.NOT_APPLICABLE,
                None,
                "index_entry.name / title_as_published qualifier "
                f"{qualifier!r} is a pressure qualifier, not a crystal polymorph",
            )
        return StateTag.NOT_APPLICABLE, None, "not crystal"
    if transition_token is not None:
        return StateTag.VALUE, transition_token, ""
    qualifier = printed_qualifier_from_name(name) or printed_qualifier_from_title(title)
    kind = classify_printed_qualifier(qualifier)
    consulted = f"index_entry.name {name!r} and title_as_published {title!r}"
    if kind is PrintedQualifierKind.NONE:
        return (
            StateTag.UNKNOWN,
            None,
            f"{consulted} do not name a crystal polymorph",
        )
    if kind is not PrintedQualifierKind.CRYSTAL:
        return (
            StateTag.UNKNOWN,
            None,
            f"{consulted} qualifier {qualifier!r} is {kind.value}, not a crystal type",
        )
    token = lookup_janaf_crystal(formula, qualifier)
    if token is None:
        return (
            StateTag.UNKNOWN,
            None,
            f"{consulted} qualifier {qualifier!r} is not in the "
            f"(formula, printed qualifier) dictionary for {formula}",
        )
    return StateTag.VALUE, token, ""


def resolve_printed_name_polymorph(name: str | None) -> Polymorph | None:
    """Canonical token for a printed mineral/polymorph name, or None."""

    text = str(name or "").strip()
    if not text:
        return None
    try:
        return coerce_polymorph_token(text)
    except ValueError:
        return None


def _printed_label_token(label: str) -> Polymorph | None:
    aliased = POLYMORPH_ALIASES.get(label) or POLYMORPH_ALIASES.get(label.lower())
    if aliased is not None:
        return aliased
    token = resolve_printed_name_polymorph(label)
    # The enum value ``graphite`` is the carbon reference allotrope. A
    # printed product that only spells that word stays omitted.
    if token is None or token is Polymorph.GRAPHITE:
        return None
    return token


def resolve_printed_label_polymorph(text: str | None) -> Polymorph | None:
    """Closed token for a USGS printed name or phase label.

    Walks the whole label, its first word, each parenthetical, and the
    hyphen-to-space spelling. ``reference state`` is the reference token.
    Printed graphite is not a product allotrope; the element-table owners
    stamp that token on the reference species.
    """

    stripped = re.sub(r"\s+", " ", str(text or "")).strip()
    parenthetical = re.findall(r"\(([^)]+)\)", stripped)
    candidates = [stripped]
    if stripped:
        candidates.append(stripped.split()[0])
    candidates.extend(parenthetical)
    for candidate in candidates:
        label = candidate.strip().lower()
        if not label or label in {"reference state", "ideal gas"}:
            continue
        token = _printed_label_token(label)
        if token is not None:
            return token
        token = _printed_label_token(label.replace("-", " "))
        if token is not None:
            return token
    if "reference state" in stripped.lower():
        return _printed_label_token("reference")
    return None


def resolve_formula_polymorph(
    formula: str, printed_name: str | None
) -> Polymorph | None:
    """Resolve a printed polymorph in its formula context.

    Generic qualifiers such as ``alpha`` are not identities by themselves;
    first resolve them through the formula-keyed JANAF dictionary. When that
    dictionary has no entry for the formula, preserve the existing generic
    token. Named minerals resolve only for their associated formulas in
    ``NAMED_POLYMORPH_FORMULAS``.
    """

    text = str(printed_name or "").strip()
    token = resolve_printed_name_polymorph(text)
    if token is None:
        return None
    if token not in _GENERIC_CRYSTAL_QUALIFIERS:
        formulas = NAMED_POLYMORPH_FORMULAS.get(text.casefold())
        if formulas is None or formula.casefold() not in {
            item.casefold() for item in formulas
        }:
            return None
        return token

    for _, qualifier in JANAF_CRYSTAL_DICTIONARY:
        if qualifier.casefold() == text.casefold():
            resolved = lookup_janaf_crystal(formula, qualifier)
            if resolved is not None:
                return resolved
    return token


def is_generic_polymorph_name(printed_name: str | None) -> bool:
    """Whether a printed name is a formula-dependent crystal qualifier."""

    token = resolve_printed_name_polymorph(printed_name)
    return token in _GENERIC_CRYSTAL_QUALIFIERS
