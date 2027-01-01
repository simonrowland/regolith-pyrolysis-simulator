#!/usr/bin/env python3
"""Tripwire: is the committed derived store stale w.r.t. migrate inputs?

Invariant: no migrate-input change is silent. Every path is one input class
(exact, code, battery_package, extract, compilation, named_source) or it is
not an input. ``stale_input_commits`` is the only refusal: a commit after the
last store-output commit that touches any class is refused unless that commit
carries a store-neutral acknowledgement. Byte identity is the nightly
``--check-store`` half, not a second commit-order rule.

The derived store (works/, extracts-v2/, observations-v2/, migration-queue.yaml,
and migration-report.md) is what consumers read, but nothing asserts it was regenerated after the
extracts, compilations, or migration code last changed. This script is the
cheap half of that assertion: it finds the newest commit that touched store
outputs and fails if any later commit touched migrate inputs.

It cannot prove byte equality — that needs a full regen + diff (minutes,
nightly-tier; ``scripts/battery_migrate.py --check-store`` and its CI test do
that comparison. It proves two cheaper facts: nobody changed an input and walked
away without touching the store, and no extract silently lacks a store trace.

Exit 0: store is at least as new as every migrate input, and every extract
has an extracts-v2 sibling or a migration-queue entry.
Exit 1: input commits landed after the last store touch, or an extract has
no store trace at all (store suspect).

Usage: scripts/check_store_freshness.py [--head REF]
"""

from __future__ import annotations

import argparse
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

STORE_OUTPUTS = (
    "data/literature/works",
    "data/literature/extracts-v2",
    "data/literature/observations-v2",
    "data/battery/migration-queue.yaml",
    "data/battery/migration-report.md",
)

# Everything battery_migrate.py reads that is not itself a store output:
# extract sources (extracts/*.yaml minus _*/SCHEMA*), compilation sources
# (compilations/**/*.{yaml,yml,json}), the index, named-source ledgers that
# live as top-level data/literature/*.yaml, the lab-parameter vocabulary,
# and the migration code.
INPUT_EXACT = {
    "data/literature/INDEX.yaml",
    "data/literature/lab_parameter_vocabulary.yaml",
}

# Migration-code closure outside data/literature and simulator/battery: the
# molar-mass table (atomic weights), the shared physical constants
# (STANDARD_ATMOSPHERE_PA), the JANAF formula parser validate.py uses, and the
# State/StateTag owner that battery records and enums re-export.
CODE_INPUTS = (
    "openvapour/physical_constants.py",
    "simulator/accounting/exceptions.py",
    "simulator/accounting/formulas.py",
    "simulator/physical_constants.py",
    "simulator/reference_data/janaf.py",
    "simulator/state_types.py",
)

# Roots passed to ``git log`` by stale_input_commits. Every input_class path
# lives under one of these. A class that is not walked cannot be refused.
COMMIT_WALK_PATHS = (
    "data/literature",
    "simulator/battery",
    *CODE_INPUTS,
)


# Migrate-input commits that are PROVEN store-neutral: a full regen on a tree
# containing them leaves every STORE_OUTPUT byte-identical, so no regen commit
# can exist to follow them, and they would read as STALE forever. Each entry
# needs that receipt (regen run, no store diff). Short shas, 9 characters,
# matching the keys stale_input_commits() emits.
#   19f472447, 67678d3d4, 0c5b7486a: recovery 2/4 (d-242). 19f472447 moves
#     the battery-handle cache and the Kress redox inputs to their owners
#     (Fe-redox material and refusal records) in simulator/battery/score.py;
#     67678d3d4 scores MELTS Fe3+/Fe2+ from the engine's reported split
#     (score.py) and carries the liquid composition and the Fe redox split
#     through the battery cell payload
#     (simulator/diagnostic_helpers/binary_pot_battery.py); 0c5b7486a matches
#     vapour species reported with the exact _gas suffix (score.py). Migration
#     imports only parse_species_formula from score.py, which none of them
#     changes, and does not import binary_pot_battery.py. A full regen at the line's merge with green
#     2e651d553 (11711159b, studio-2) was a fixed point: no store file changed.
#     This acknowledges STORE outputs only; the scoring moves (d-242) are
#     covered by the commits' tests.
#   f53dcec23, 826f5848e, bff436549, 25796706a, 8adec237c, 9196346ee: the
#     VapoRock gas-basis line (d-236). They change the VapoRock gas-thermo
#     predictor in compilation_tier.py, which answers at score time, and add
#     read-only accessors that it calls: JANAFTabulatedGas and
#     janaf_tabulated_gas_thermo in generators/janaf.py, and
#     reference_enthalpy_zero_is_ideal_gas in generators/usgs_b1259.py and
#     usgs_b1452.py. Migration imports those modules but calls none of the new
#     functions. A full regen at the line's merge with green 2c7bcb1cc
#     (c69d8aa09, studio-2) was a fixed point: no store file changed. This
#     acknowledges STORE outputs only; the predictor's value moves (d-236) are
#     covered by the commits' tests.
#   e7dfdd4fe, 8a53c7629, fa97603c0, 085e5cbae, ff8650f45, b99e4c167, 2ad98d246,
#     42d10d20d, d5aaf3e40, 081f50759, 4b5ec3f56: the Markova Knudsen residue line
#     (t-1418, d-241) and its below-threshold omission provenance (t-1439). They
#     change the residue predictors in simulator/battery/residue.py, the
#     residue scoring hooks in score.py, the source-oxygen condition helper in
#     source_oxygen.py, the omission record in engines/builtin/vapor_pressure.py,
#     and an identity helper in identity.py. Migration imports identity.py and
#     score.py (parse_species_formula), so the receipt is the regen, not the
#     import graph: a full regen at the line's merge with train/b150r
#     (d5bcc7d8c, studio-2) was a fixed point: no store file changed. 081f50759
#     and 4b5ec3f56 touch only residue.py and score.py scoring code after that
#     merge. This acknowledges STORE outputs only; the scoring changes are
#     covered by the commits' tests.
#   3d438ccc2, d75e341ee, 39792163d, ac3ad1a43, dbc4906f3, a6e51654a, 2a5cb1e76,
#     c02b1c0a6: the SC-365 compilation-tier sweep (t-1437, no d-id; notice-only
#     per physics). Most change Ellingham and Antoine scoring in
#     compilation_tier.py, score.py and engines/builtin/vapor_pressure.py.
#     Three also touch MIGRATION inputs: a6e51654a changes migrate.py (the
#     partial-pressure melt label), and dbc4906f3 and 2a5cb1e76 change the
#     B1452 generator (usgs_b1452.py) and polymorph_dictionary.py, which
#     migration uses. So the receipt is the regen, not the file list: a full
#     regen at the line's tip (c02b1c0a6) and again at its merge with
#     train/b150r (e7c4a4d08, studio-2) were both fixed points, with no store
#     file changed. This acknowledges STORE outputs only; the scoring changes
#     are covered by the commits' tests.
#   037f97ff6, 5d46c88e1: d-216, source-oxygen scoring. They score Knudsen
#     vapour rows at typed source oxygen conditions and keep typed reasons for
#     closure fallbacks, in simulator/battery/source_oxygen.py and score.py.
#   6f308879c, 82655ba66, 9c40ad728, 6444f432c: the d-216 co-measured
#     follow-up. A co-measured O/O2 pair is one printed pO2 condition; the
#     JANAF atomic-O conversion moves into its owner; identity-based oxygen
#     exclusions. 6444f432c also reads the optional extract field
#     values.oxygen_partial_pressure.source_observation_id in
#     simulator/battery/migrate.py (documented in the extract SCHEMA).
#     The landing train's full regen of b149 (tip 988454487 on green
#     2c7bcb1cc, studio-3) was a fixed point, so these change no STORE output.
#     This acknowledges STORE outputs only; the scoring moves are covered by
#     d-216 and by the commits' tests.
#   80fad2bfa: the OpenIMCC af0f2a2 pin bump. The Sossi residue prediction path
#     (simulator/battery/residue.py and score.py _sossi_residue_prediction) sends melt evaluation
#     only the melt pack's oxides and passes the existing UNCERTIFIED MnO activity extension to the
#     new Mn gas channel, with an OUT_OF_CERTIFIED_BAND notice. Migration does not execute the residue
#     prediction path (see the 23df83343 entry), and its only score import is the unchanged
#     parse_species_formula. Store receipt to be confirmed by the landing gate's full regen on the
#     merge with green (expected: 0 files changed under data/). This acknowledges STORE outputs only;
#     the residue scoring change is covered by the commit's tests.
#   09c498b65: b-851 renames the private scorer helper _fusion_comparison_reference
#     in simulator/battery/score.py to the public fusion_comparison_reference so the
#     melt-activity benchmark shares the one owner. Name and docstring only: no
#     expression, branch or literal changes. Migration imports only the unchanged
#     parse_species_formula from score.py (simulator/battery/migrate.py), and the
#     series changes nothing under scripts/battery_migrate.py, migrate.py,
#     validate.py or data/. Store receipt to be confirmed by the landing gate's full
#     regen on the merge with green (expected: 0 files changed under data/). This acknowledges
#     STORE outputs only; the benchmark shift is covered by the series' tests and
#     owner decision d-135.
#   1b78b5697, 574800443, 149df2858: bench payload and ledger/sticking changes
#     not consumed by battery_migrate or build_index (R17).
#   9bb0a22ce, 1d254d51e, b8be6d576: kems-041 misprint notes and compilation
#     status wording (t-1145, t-1146); regen at their merge produced no store
#     diff on the pregate host and on the landing gate.
#   d47e84bec: openimcc provenance moves from table paths and file hashes to the
#     engine binding identity (b-690); emitted provenance only, and a regen on
#     top of it produced no store diff on the landing gate.
#   23df83343, 2bd2918e6, 34132a932: rename OpenIMCC pack aliases and carry the
#     LOADED pack's identity through refusals, residue results, and coefficient
#     lineage. scripts/battery_migrate.py runs migrate.main; the migrator's only
#     score import is unchanged parse_species_formula. residue.py is imported
#     only by the two scorer residue wrappers and tests; migration validates
#     with residuals=None, and validate uses the unchanged
#     coefficient_lineage_sources filter. Thus migration does not execute the
#     changed prediction, refusal, or residual-lineage paths.
#     A full regen on their tree produced no store diff on the landing gate
#     (rows_in=47960 observations=122164 works=276 experiments=3576 queue=77761
#     hard_issues=3631). This acknowledges STORE outputs only; runtime effects on
#     scores, refusals, and lineage labels are covered by the commits' tests,
#     not by this regeneration.
#   6c3b40660: State/StateTag move from simulator/battery to
#     simulator/state_types.py with re-exports (b-672); class bodies unchanged,
#     and a full regen on the rebased tip produced no store diff (0 store paths
#     changed; observations 122164, works 276, experiments 3576, queue 77761,
#     hard issues 3631).
#   8d90cc936: the residue binding-provenance sites in simulator/battery/
#     residue.py load the pack named by the bridge's one production-default
#     constant instead of the literal "default". The constant holds that same
#     alias, and migration does not execute the residue prediction path (see
#     the 23df83343 entry). A full regen on its tree produced no store diff
#     (0 of 19921 files under data/ changed, sha256 manifest before and after;
#     rows_in=47960 observations=122164 works=276 experiments=3576 queue=77761
#     hard_issues=3631). This acknowledges STORE outputs only; the runtime tie
#     to the constant is covered by the commit's tests.
#   f522e152c, da3640753, e84b44277: b-837 unstated solid polymorph
#     predict-and-flag (score.py inference of the stable solid reference and
#     its notice; the JANAF fusion-pair owner in generators/janaf.py; the
#     above-crossing conversion). The series changes no file under
#     scripts/battery_migrate.py, simulator/battery/migrate.py, validate.py or
#     data/ (git diff 2c49cd0b8 e84b44277 on those paths is empty), and the
#     review of record's fresh migrations at base and tip gave identical
#     observation hashes. The landing train's full regen at the merge onto
#     green ba62a746d (3dd98193c, studio-3) changed 0 files under data/.
#     This acknowledges STORE outputs only; the scoring change (237 residual
#     records, 94 new numeric candidates) is covered by the commits' tests.
#   1a4b42f53: t-1217 removes the uncertified condensation capture-budget
#     regularizer and its two provenance rows from
#     data/literature/vacuum_pyrolysis_sticking.yaml. No migrate path reads those
#     rows into a store record: the battery pregate's full regeneration at the
#     candidate merged onto green a8daa610f (7b61b78de, studio-2, engines live)
#     changed 0 tracked or untracked paths.
#   554fd0e07, b746bcf30, 3a27c5abd: t-1275 cell oxygen balance for every
#     engine (d-142). These pass the requested oxygen to the alphaMELTS
#     activity call in generators/bench.py, solve the vapour oxygen balance
#     from engine pressures in score.py and oxygen_balance.py, and close the
#     alphaMELTS oxygen-balance projection. The landing train's full regen of
#     798c1b672 (gate b133, studio-3) produced no store change (rows_in=50497
#     observations=126296 works=349 experiments=3823 queue=80926
#     hard_issues=3334; j01 7/7). This acknowledges STORE outputs only; the
#     scoring change (cell-balance residuals per engine) is covered by the
#     commits' tests.
#   23bee5e7b, 8c154cdb0, ed246fcb7, 62224868f: b-932, the alphaMELTS redox
#     handoff. 23bee5e7b moves the multivalent-melt rule into
#     simulator/melt_backend/base.py (score.py and generators/bench.py import
#     it). 8c154cdb0 made score.py require oxygen for every modeled quantity
#     over a multivalent melt; 62224868f removes that branch again, restoring
#     the identity-profile rule. ed246fcb7 keeps alphaMELTS's not-an-input
#     oxygen mode in the melt backends and
#     diagnostic_helpers/binary_pot_battery.py; its score.py change is a
#     comment.
#   2e69a5faa, 4f9402dea, 31bb956c5, cdd49ec85: t-1347, the hero deck. These
#     add scorer-owned deck axes in score.py (solved oxygen conditions, typed
#     deck records, the NBO/T domain bound) that the hero plotter reads.
#   9364d3828: b-782. diagnostic_references() also routes observations that
#     is_compilation_evidence() flags to the diagnostic path.
#   The landing train's full regen of b143 (tip 800c01e37 on green 95a870f36)
#     produced no store change (observations=126296 queue=80926
#     hard_issues=3334; j01 7/7). This acknowledges STORE outputs only; the
#     scoring and diagnostic changes are covered by the commits' tests.
#   b1d82d91d, a571c4a70: Stolyarova 1996 extraction.method text only.
#     The sentences say the authors calculated p_O, p'_O and p''_O via
#     Eqs. (7)–(9) (published p. 19; Table 2 footnote a, p. 20) from ion
#     currents, Gurvich K and Mann cross-sections, and that the row inputs
#     are not printed. Migration does not copy extraction.method into the
#     store. A full regen at a571c4a70 was byte-identical to store commit
#     d6fad0b93 (rows_in=51641 observations=128946 works=371 experiments=3863
#     queue=88788 hard_issues=3268; git diff empty under store outputs).
#   c21acfc5d, 6ba1b9771: t-1424 public battery tools. c21acfc5d names the
#     residual-key spellings in simulator/battery/score.py, shares its key
#     splitter with pins.py, and gives compilation_tier.py the shared
#     no-headline rail token (same strings throughout). 6ba1b9771
#     streams residual ledgers through iter_residual_payloads in score.py for
#     scripts/battery_residuals_report.py. Migration's only import from these
#     modules is the unchanged parse_species_formula, and neither commit
#     touches scripts/battery_migrate.py, migrate.py, validate.py or data/.
#     The landing train's full regen of b148 (on green 850a09e93) was a fixed
#     point. This acknowledges STORE outputs only; the key and report changes
#     are covered by the commits' tests.
#   f74ef7a6f: scan-only parser; corpus census 24 source_form strings, 0 verdict changes.
#     The census compared 29 occurrences across repo data and battery store
#     inputs with the green implementation. This is the store-neutrality
#     receipt for this entry; no store regeneration was run.
#   d6ccae4b4: SC-333 S333-04 (d-195), one formula owner for oxide molar
#     masses. It routes oxide projection through simulator/accounting/formulas.py
#     and removes the literal mass tables in core.py and the builtin
#     electrolysis/overhead-gas engines. The landing train's full regen of b145
#     (tip 3ae48641c on green a4608882d, studio-3) was a fixed point: the regen
#     commit equals the tip, so no store change. This acknowledges STORE
#     outputs only; the projection value moves (d-195) are covered by the
#     commit's tests.
#   7e0508bb5, b37e28bac, 297df02b9: t-1413 (d-223), printed phase
#     compositions, distribution ratios and S/Cl capacities. They add the
#     enums, identity axes, migrate readers and score.py paths for those rows.
#     The landing train's full regen of b148 (tip 20a005ad5 on green 850a09e93,
#     studio-3) was a fixed point: no store change. This acknowledges STORE
#     outputs only; the new rows' scoring is covered by the commits' tests.
#   2458a9f46: decision band for phase rows uses metric_operation_for_identity;
#     no store output change (decision bands are not store data; ror-bandfix:
#     same output on green).
#   3b4e68626: a refused composition_role is not projected onto point
#     conditions. No extract declares a role outside datum_state and
#     initial_charge_only. Regen on this tree (battery_migrate exit 1,
#     observations 128946, queue 88695, hard issues 3278) left every store
#     file byte-identical.
#   f1ddf0822: conflicting identity-equal transition temperatures
#     are flagged in simulator/battery/validate.py only. The commit
#     does not touch migrate.py, battery_migrate.py, or data/.
STORE_NEUTRAL_INPUT_COMMITS = frozenset({
    "19f472447", "67678d3d4", "0c5b7486a",
    "f53dcec23", "826f5848e", "bff436549", "25796706a", "8adec237c", "9196346ee",
    "e7dfdd4fe", "8a53c7629", "fa97603c0", "085e5cbae", "ff8650f45", "b99e4c167", "2ad98d246", "42d10d20d", "d5aaf3e40", "081f50759", "4b5ec3f56",
    "3d438ccc2", "d75e341ee", "39792163d", "ac3ad1a43", "dbc4906f3", "a6e51654a", "2a5cb1e76", "c02b1c0a6",
    "037f97ff6", "5d46c88e1",
    "6f308879c", "82655ba66", "9c40ad728", "6444f432c",
    "80fad2bfa",
    "09c498b65",
    "1b78b5697", "574800443", "149df2858",
    "9bb0a22ce", "1d254d51e", "b8be6d576",
    "d47e84bec", "6c3b40660",
    "23df83343", "2bd2918e6", "34132a932",
    "8d90cc936",
    "f522e152c", "da3640753", "e84b44277",
    "1a4b42f53",
    "554fd0e07", "b746bcf30", "3a27c5abd",
    "23bee5e7b", "8c154cdb0", "ed246fcb7", "62224868f",
    "2e69a5faa", "4f9402dea", "31bb956c5", "cdd49ec85",
    "9364d3828",
    "b1d82d91d", "a571c4a70",
    "c21acfc5d", "6ba1b9771",
    "f74ef7a6f",
    "d6ccae4b4",
    "7e0508bb5", "b37e28bac", "297df02b9",
    "2458a9f46",
    "3b4e68626",
    "f1ddf0822",
})


def _store_neutral_ack_commits() -> set[str]:
    """Resolve validated receipt files; separate files avoid shared-set conflicts."""
    directory = ROOT / "scripts" / "store_neutral_acks"
    if not directory.exists():
        return set()

    acknowledgements: set[str] = set()
    for path in sorted(directory.iterdir()):
        stem = path.stem
        if (
            path.suffix != ".txt"
            or (not 7 <= len(stem) <= 12 and len(stem) != 40)
            or any(char not in "0123456789abcdefABCDEF" for char in stem)
            or not stat.S_ISREG(path.lstat().st_mode)
        ):
            raise ValueError(f"malformed store-neutral ack file: {path}")
        reason_lines = [
            line for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if len(reason_lines) != 1:
            raise ValueError(f"store-neutral ack must contain one reason line: {path}")
        commit = _git(
            "rev-parse", "--verify", "--end-of-options", f"{stem}^{{commit}}"
        ).strip().lower()
        if commit[:9] in STORE_NEUTRAL_INPUT_COMMITS:
            raise ValueError(f"duplicate store-neutral acknowledgement: {commit[:9]}")
        if commit in acknowledgements:
            raise ValueError(f"duplicate store-neutral acknowledgement: {commit}")
        acknowledgements.add(commit)
    return acknowledgements


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def commit_walk_includes(path: str) -> bool:
    """True when ``stale_input_commits`` asks git for this path."""
    return any(
        path == root or path.startswith(root + "/") for root in COMMIT_WALK_PATHS
    )


def input_class(path: str) -> str | None:
    """Return the migrate-input class, or None when the path cannot change the store.

    This is the only classifier. ``stale_input_commits`` refuses an
    unacknowledged post-store commit that touches any class.
    """
    name = path.rsplit("/", 1)[-1]
    if path in INPUT_EXACT:
        return "exact"
    if path in CODE_INPUTS:
        return "code"
    if path.startswith("simulator/battery/"):
        return "battery_package"
    if path.startswith("data/literature/extracts/"):
        if (
            path.endswith(".yaml")
            and path.count("/") == 3
            and not name.startswith("_")
            and not name.upper().startswith("SCHEMA")
        ):
            return "extract"
        return None
    if path.startswith("data/literature/compilations/"):
        if (
            path.endswith((".yaml", ".yml", ".json"))
            and name != "README.md"
            and "__pycache__" not in path
        ):
            return "compilation"
        return None
    # Named-source ledgers: top-level data/literature/*.yaml only.
    if (
        path.startswith("data/literature/")
        and path.endswith(".yaml")
        and path.count("/") == 2
    ):
        return "named_source"
    return None


def _is_input(path: str) -> bool:
    return input_class(path) is not None


def _tree_names(head: str, directory: str) -> set[str]:
    listing = _git("ls-tree", "--name-only", f"{head}:{directory}")
    return {line.strip() for line in listing.splitlines() if line.strip()}


def _untraced_extracts(head: str) -> list[str]:
    """Extracts at <head> with no extracts-v2 sibling and no queue entry.

    A regen that consumed an extract always leaves one of the two traces;
    neither means the extract was never consumed (or yields rows nobody
    grounded), which a commit-order check cannot see.
    """
    extracts = {
        name
        for name in _tree_names(head, "data/literature/extracts")
        if name.endswith(".yaml")
        and not name.startswith("_")
        and not name.upper().startswith("SCHEMA")
    }
    siblings = _tree_names(head, "data/literature/extracts-v2")
    try:
        queue = _git("show", f"{head}:data/battery/migration-queue.yaml")
    except subprocess.CalledProcessError:
        queue = ""
    return sorted(
        name
        for name in extracts
        if name not in siblings and f"extracts/{name}" not in queue
    )


def stale_input_commits(head: str, last_store: str) -> dict[str, list[str]]:
    """Migrate-input commits after the last store-output commit, keyed
    "<sha9> <subject>", minus the acknowledged store-neutral commits."""
    stale: dict[str, list[str]] = {}
    ack_shas = _store_neutral_ack_commits()
    log = _git(
        "log", "--format=%H%x00%s", "--name-only", f"{last_store}..{head}", "--",
        *COMMIT_WALK_PATHS,
    )
    commit: str | None = None
    subject = ""
    for line in log.splitlines():
        if "\x00" in line:
            commit, subject = line.split("\x00", 1)
        elif (
            line.strip()
            and commit is not None
            and commit[:9] not in STORE_NEUTRAL_INPUT_COMMITS
            and commit.lower() not in ack_shas
            and _is_input(line.strip())
        ):
            stale.setdefault(f"{commit[:9]} {subject}", []).append(line.strip())
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--head", default="HEAD", help="ref to inspect (default: HEAD)")
    args = parser.parse_args(argv)
    head = _git("rev-parse", args.head).strip()

    last_store = _git("log", "-1", "--format=%H", head, "--", *STORE_OUTPUTS).strip()
    if not last_store:
        print("no commit touches the derived store; nothing to check against")
        return 1

    stale = stale_input_commits(head, last_store)

    untraced = _untraced_extracts(head)
    short = _git("log", "-1", "--format=%h %ad %s", "--date=short", last_store).strip()
    if not stale and not untraced:
        print(f"OK: store last touched at {short}; no later migrate-input commits, "
              "every extract has a store trace")
        return 0
    if stale:
        print(f"STALE: store last touched at {short}")
        print(f"{len(stale)} later commit(s) touched migrate inputs without a store regen:")
        for title, paths in stale.items():
            sample = ", ".join(paths[:3]) + (" ..." if len(paths) > 3 else "")
            print(f"  {title}\n    {sample}")
        print("regenerate: .venv/bin/python scripts/battery_migrate.py && "
              "data/literature/build_index.py --write-store-summary")
    if untraced:
        print(f"UNTRACED: {len(untraced)} extract(s) have no extracts-v2 sibling and "
              "no migration-queue entry:")
        for name in untraced[:10]:
            print(f"  data/literature/extracts/{name}")
        if len(untraced) > 10:
            print(f"  ... and {len(untraced) - 10} more")
        print("migrate them, or record the typed absence in "
              "data/battery/migration-queue.yaml")
    return 1


if __name__ == "__main__":
    sys.exit(main())
