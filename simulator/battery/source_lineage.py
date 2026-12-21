"""Shared helpers for source assets, engine metadata, and ancestry ids."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
import unicodedata

from simulator.battery.enums import Engine, SourceRelation


OPENIMCC_PROVENANCE_PREFIXES: tuple[str, ...] = (
    "openimcc-pack-version:",
    "openimcc-pack-digest:",
    "openimcc-engine-binding:",
    "openimcc-melt-binding:",
    "openimcc-condensate-table:",
    "openimcc-gas-table:",
)

_OPENIMCC_ENGINE_IDENTITY_FIELDS: tuple[tuple[str, str], ...] = (
    ("openimcc-engine-binding", "engine_binding_digest"),
    ("openimcc-melt-binding", "melt_binding_digest"),
    ("openimcc-condensate-table", "condensate_table_digest"),
    ("openimcc-gas-table", "gas_table_digest"),
)


def _is_unknown_source_asset(asset_id: str) -> bool:
    """Identify the generated fallback asset for an unmatched INDEX layer."""

    return asset_id.startswith("unknown:")


def openimcc_engine_identity_sources(
    identity: Mapping[str, object] | None,
) -> tuple[str, ...]:
    """Format engine binding digests as scorer metadata, not ancestry IDs."""

    if not isinstance(identity, Mapping):
        return ()
    return tuple(
        f"{label}:sha256:{digest}"
        for label, field in _OPENIMCC_ENGINE_IDENTITY_FIELDS
        if isinstance((digest := identity.get(field)), str) and digest
    )


def openimcc_pack_coefficient_sources(pack_version: object) -> tuple[str, ...]:
    """Resolve coefficient ancestry from the version of the loaded pack."""

    if not isinstance(pack_version, str) or not pack_version:
        return ()
    return (f"openimcc-v{pack_version}",)


def coefficient_lineage_sources(sources: Sequence[str]) -> tuple[str, ...]:
    """Return store-resolvable coefficient ancestors, excluding run metadata."""

    return tuple(
        source
        for source in sources
        if not any(source.startswith(prefix) for prefix in OPENIMCC_PROVENANCE_PREFIXES)
    )


# d-445. These engines read a catalogue compiled from our own measured
# rows, so an unknown relation is known circularity, not an unmapped
# external calibration database. Their residuals stay ineligible unless
# the relation resolves independent.
ENGINES_REQUIRING_RESOLVED_INDEPENDENT_SOURCE: frozenset[Engine] = frozenset({
    Engine.CATALOG_EVALUATOR,
})

# Interim (t-1874). openimcc packs are fitted to sources that are in this
# corpus, and openimcc ships per-row coefficient ancestry, so an unknown
# relation is known-likely-in-sample rather than an unmapped external
# calibration database. The imported pin only knows SF04-era aliases;
# resolving that ancestry needs an openimcc pin >= 979adb2. Until t-1874
# wires that pin, unknown openimcc residuals stay ineligible and carry
# SOURCE_RELATION_SAME_INPUT_PENDING_LINEAGE. Delete this rule when
# t-1874 lands; openimcc then follows d-445 with real lineage.
ENGINES_SAME_INPUT_PENDING_LINEAGE: frozenset[Engine] = frozenset({
    Engine.OPENIMCC,
})
SOURCE_RELATION_SAME_INPUT_PENDING_LINEAGE = (
    "source_relation_same_input_pending_lineage"
)


def source_relation_not_same_input(
    relation: SourceRelation,
    *,
    engine: Engine | None = None,
) -> bool:
    """Whether this relation may enter score_eligible (d-445).

    Unknown origin does not block. A resolved ``same_input`` does.
    ``training``, ``quoted_overlap``, and ``correlated`` are resolved
    relations other than independent, so they stay out. The relation
    token itself is unchanged. ``catalog_evaluator`` stays ineligible
    unless the relation resolves independent.
    ``ENGINES_SAME_INPUT_PENDING_LINEAGE`` is the interim openimcc rule
    (t-1874): unknown stays ineligible there too.
    """

    if engine in ENGINES_REQUIRING_RESOLVED_INDEPENDENT_SOURCE:
        return relation is SourceRelation.INDEPENDENT
    if engine in ENGINES_SAME_INPUT_PENDING_LINEAGE:
        return relation is SourceRelation.INDEPENDENT
    return relation in {SourceRelation.INDEPENDENT, SourceRelation.UNKNOWN}


# Kress & Carmichael (1991), p. 87, Eq. (7), natural liquids only.
# Bibliography from kress-carmichael-1991-iron-redox-calibration. Table 6
# and the fixed Stebbins parameter are separate from the 228 quench points.
KRESS91 = "Kress and Carmichael 1991, doi:10.1007/BF00307328"
# Internal analytical table anchors, chemistry/melt_activity.py:105-177.
ACTIVITY_ANCHORS = {
    "Na2O": "10.1016/j.gca.2019.06.021",
    "K2O": "kems-022-demaria-1971",
    "CaO": "10.1016/s0016-7037(01)00751-7",
}
_CALIBRATION_WORKS = {
    KRESS91: (
        ("Kennedy", 1948, "Equilibrium between volatiles and iron oxides in igneous rocks", "10.2475/ajs.246.9.529"),
        ("Fudali", 1965, "Oxygen fugacities of basaltic and andesitic magmas"),
        ("Thornber", 1980, "The effect of composition on the ferric-ferrous ratio in basaltic liquids at atmospheric pressure"),
        ("Sack", 1980, "Ferric-ferrous equilibria in natural silicate liquids at 1 bar"),
        ("Kilinc", 1983, "The ferric-ferrous ratio of natural silicate liquids equilibrated in air", "10.1007/bf00373086"),
        ("Kress", 1988, "Stoichiometry of the iron oxidation reaction in silicate melts"),
        ("Kress", 1991, "The compressibility of silicate liquids containing Fe2O3 and the effect of composition, temperature, oxygen fugacity and pressure on their redox states"),
    ),
    ACTIVITY_ANCHORS["Na2O"]: (("Sossi", 2019, "Evaporation of moderately volatile elements from silicate melts: experiments and theory"),),
    ACTIVITY_ANCHORS["K2O"]: (("De Maria", 1971, "Mass spectrometric investigation of the vaporization process of Apollo 12 lunar samples"),),
    ACTIVITY_ANCHORS["CaO"]: (("Beckett", 2002, "Role of basicity and tetrahedral speciation in controlling the thermodynamic properties of silicate liquids, part 1: The system CaO-MgO-Al2O3-SiO2"),),
}


def _citation_key(text: str) -> str:
    return re.sub("[^a-z0-9]", "", unicodedata.normalize("NFKD", text.casefold().replace("ı", "i")))


def calibration_work_ids(works):
    """Match full article identities once per store, regardless of extract names."""
    matches = {}
    for work in works.values():
        citation = _citation_key(work.citation)
        doi = (work.doi or work.work_id).casefold()
        for alias, articles in _CALIBRATION_WORKS.items():
            if doi == alias.split("doi:")[-1].casefold() or alias in work.source_ids or any(
                doi in identifiers or (
                    str(year) in citation and _citation_key(author) in citation
                    and _citation_key(title) in citation
                )
                for author, year, title, *identifiers in articles
            ):
                matches.setdefault(alias, []).append(work.work_id)
    return matches
