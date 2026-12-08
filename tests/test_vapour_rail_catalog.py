from __future__ import annotations

from copy import deepcopy
import csv
import hashlib
import importlib.util
import math
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import zlib

import pytest
import yaml

from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import (
    CondensationModel,
    _species_has_antoine_data,
    _try_antoine_psat_pa,
)
from simulator.config import load_config_bundle
from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.physical_constants import PA_PER_BAR
from simulator.state import CondensationTrain, EvaporationFlux, MeltState
from simulator.volatile_properties import _catalog as _volatile_runtime_catalog
from simulator.vapour_rail.catalog import (
    CatalogCompileError,
    OUT_OF_RANGE_STATUS,
    compile_vapour_rail_catalog,
    validate_species_catalog,
    vapor_pressure_legacy_view,
)
from simulator.vapour_rail.channels import CHANNEL_O2, is_dioxygen_formula
from simulator.vapour_rail.activity import ActivityVerdictKind, SourceReactionActivity
from tests.git_history import require_git_history


DATA_DIR = Path(__file__).resolve().parents[1] / "data"
CATALOG_PIN_DIR = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "catalog-pins"
)
T609_BASE_CATALOG_FIXTURE = CATALOG_PIN_DIR / "vapor_pressures.cf4a499d.yaml"
T609_LANDING_CATALOG_FIXTURE = CATALOG_PIN_DIR / "vapor_pressures.c4a22134.yaml"
T622_LANDING_CATALOG_FIXTURE = CATALOG_PIN_DIR / "vapor_pressures.3a36e9bb.yaml"
PINNED_CATALOG_FIXTURES = (
    ("cf4a499dff2beee6741f1b4da6fa43b61b6ecaa2", T609_BASE_CATALOG_FIXTURE),
    ("c4a2213422eb30b6f2f38b68281d9662fc35926d", T609_LANDING_CATALOG_FIXTURE),
    ("3a36e9bb6ff79a6a3f51ca969d3a2d41c4e800a9", T622_LANDING_CATALOG_FIXTURE),
)
CATALOG_PIN_SHA256SUMS = CATALOG_PIN_DIR / "SHA256SUMS"
# The pin identities live HERE, in test code, not only in SHA256SUMS. A
# manifest file next to the fixtures is a self-checksum: an edit that touches a
# fixture and rewrites its manifest line together would pass a manifest-only
# gate (review-proved). Baking the digests here makes that coupled edit a
# test-file change, which is what a reviewer sees.
PINNED_CATALOG_FIXTURE_SHA256 = {
    "vapor_pressures.cf4a499d.yaml": (
        "9d066f72eb7194be9dd226907ba24715f2d1bf270c591b7954243a3edd7e7c9d"
    ),
    "vapor_pressures.c4a22134.yaml": (
        "020eb16f67d9850692dd0f1d753123ca24ce9658c0c448603a861479b4221ca3"
    ),
    "vapor_pressures.3a36e9bb.yaml": (
        "fefcd5fa2f3f1ba60c3255504dc33c7e710dbb1f0a60fedff433ef14c7826f5d"
    ),
}
_NOT_OWNER_PA_PER_BAR = 1.0e5


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        pytest.param("O2", True, id="bare-dioxygen"),
        pytest.param("O2(g)", True, id="gas-phase"),
        pytest.param("O2(g,ideal)", True, id="standard-state"),
        pytest.param("O2(foo)(bar)", True, id="multiple-suffixes"),
        pytest.param(" O2 (g)", True, id="trim-base-whitespace"),
        pytest.param("O3", False, id="trioxygen"),
        pytest.param("O", False, id="atomic-oxygen"),
        pytest.param("O2-", False, id="charged-oxygen"),
        pytest.param("O2 junk", False, id="junk-after-base"),
    ],
)
def test_dioxygen_formula_uses_base_before_first_suffix(
    formula: str, expected: bool
) -> None:
    assert is_dioxygen_formula(formula) is expected


COLLISION_GASES = {
    "Al2O3_gas",
    "CaO_gas",
    "CoO_gas",
    "Cr2O3_gas",
    "Fe2O3_gas",
    "FeO_gas",
    "FeO_association_gas",
    "K2O_gas",
    "MgO_gas",
    "MnO_gas",
    "Na2O_gas",
    "NiO_gas",
    "P2O5_gas",
    "SiO2_gas",
    "TiO2_gas",
}
ACTIVE_COLLISION_GASES = {
    "Al2O3_gas",
    "CaO_gas",
    "CoO_gas",
    "FeO_association_gas",
    "K2O_gas",
    "MgO_gas",
    "MnO_gas",
    "Na2O_gas",
    "NiO_gas",
    "SiO2_gas",
    "TiO2_gas",
}
CARRIER_ONLY = {
    "CH4_NH3_HCN",
    "CO_CH4_propellant",
    "CO_CO2",
    "Fe_Ni_alloy",
    "NH3_HCN",
    "NaCl_KCl_salts",
    "REE_oxides",
    "carbonate_salts",
    "generic_carbonaceous_hydrocarbon",
    "generic_carbonaceous_organic",
    "metallic_FeNi",
    "organic_tar",
}


def _yaml(name: str) -> dict:
    return yaml.safe_load((DATA_DIR / name).read_text())


def _load_t609_proof():
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "prove_t609_cross_revision_additivity.py"
    )
    spec = importlib.util.spec_from_file_location(
        "prove_t609_cross_revision_additivity", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_temp_module(tmp_path: Path, name: str, source: str):
    path = tmp_path / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_additivity_proof_canonicalizes_owned_numeric_constants_from_module(
    tmp_path: Path,
) -> None:
    proof = _load_t609_proof()
    module = _load_temp_module(
        tmp_path,
        "proof_owned_constant_positive",
        "from simulator.physical_constants import PA_PER_BAR\n"
        "_NOT_OWNER_PA_PER_BAR = 1.0e5\n"
        "def owner(value):\n"
        "    return value * PA_PER_BAR\n"
        "def literal(value):\n"
        "    return value * 1.0e5\n"
        "def changed(value):\n"
        "    return value * 1.0e4\n"
        "def unrelated(value):\n"
        "    return value * _NOT_OWNER_PA_PER_BAR\n",
    )
    for function in (module.literal, module.changed, module.unrelated):
        function.__qualname__ = module.owner.__qualname__

    canonical = proof._canonical(module.owner)
    assert canonical == proof._canonical(module.literal)
    assert canonical != proof._canonical(module.changed)
    assert canonical != proof._canonical(module.unrelated)


@pytest.mark.parametrize(
    ("case", "source"),
    [
        pytest.param(
            "sibling_mutator",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def mutate():\n"
            "    global PA_PER_BAR\n"
            "    PA_PER_BAR = 7.0\n"
            "def owner(value):\n"
            "    mutate()\n"
            "    return value * PA_PER_BAR\n"
            "def literal(value):\n"
            "    mutate()\n"
            "    return value * 1.0e5\n",
            id="sibling-mutator",
        ),
        pytest.param(
            "globals_delete",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def mutate():\n"
            "    del globals()['PA_PER_BAR']\n"
            "def owner(value):\n"
            "    mutate()\n"
            "    return value * PA_PER_BAR\n"
            "def literal(value):\n"
            "    mutate()\n"
            "    return value * 1.0e5\n",
            id="globals-delete",
        ),
        pytest.param(
            "globals_assignment",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def mutate():\n"
            "    globals()['PA_PER_BAR'] = 7.0\n"
            "def owner(value):\n"
            "    mutate()\n"
            "    return value * PA_PER_BAR\n"
            "def literal(value):\n"
            "    mutate()\n"
            "    return value * 1.0e5\n",
            id="globals-assignment",
        ),
        pytest.param(
            "exec_mutation",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def mutate():\n"
            "    exec('global PA_PER_BAR; PA_PER_BAR = 7.0')\n"
            "def owner(value):\n"
            "    mutate()\n"
            "    return value * PA_PER_BAR\n"
            "def literal(value):\n"
            "    mutate()\n"
            "    return value * 1.0e5\n",
            id="exec-mutation",
        ),
        pytest.param(
            "eval_mutation",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def mutate():\n"
            "    eval(\"globals().__setitem__('PA_PER_BAR', 7.0)\")\n"
            "def owner(value):\n"
            "    mutate()\n"
            "    return value * PA_PER_BAR\n"
            "def literal(value):\n"
            "    mutate()\n"
            "    return value * 1.0e5\n",
            id="eval-mutation",
        ),
        pytest.param(
            "dynamic_helper",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "dynamic = {'__name__': 'dynamic_constant_helper', 'PA_PER_BAR': PA_PER_BAR}\n"
            "exec('def owner(value):\\n return value * PA_PER_BAR\\n'\n"
            "     'def literal(value):\\n return value * 1.0e5', dynamic)\n",
            id="dynamic-helper",
        ),
        pytest.param(
            "inlined_comprehension",
            "from simulator.physical_constants import PA_PER_BAR\n"
            "def owner(items):\n"
            "    return [(globals().__setitem__('PA_PER_BAR', 7.0), value * PA_PER_BAR)[1] for value in items]\n"
            "def literal(items):\n"
            "    return [(globals().__setitem__('PA_PER_BAR', 7.0), value * 1.0e5)[1] for value in items]\n",
            id="inlined-comprehension",
        ),
    ],
)
def test_additivity_proof_keeps_unstable_module_constant_loads_exact(
    tmp_path: Path, case: str, source: str
) -> None:
    proof = _load_t609_proof()
    module = _load_temp_module(tmp_path, f"proof_unstable_{case}", source)
    owner = module.owner if case != "dynamic_helper" else module.dynamic["owner"]
    literal = module.literal if case != "dynamic_helper" else module.dynamic["literal"]
    literal.__qualname__ = owner.__qualname__

    assert proof._canonical(owner) != proof._canonical(literal)


def test_additivity_proof_does_not_normalize_class_local_load_name() -> None:
    proof = _load_t609_proof()
    shadowed_namespace = {
        "__name__": __name__,
        "PA_PER_BAR": PA_PER_BAR,
        "_CLASS_SHADOW_VALUE": 7.0,
    }
    literal_namespace = dict(shadowed_namespace)
    exec(
        "def evaluate():\n"
        "    class C:\n"
        "        PA_PER_BAR = _CLASS_SHADOW_VALUE\n"
        "        result = PA_PER_BAR\n"
        "    return C.result\n",
        shadowed_namespace,
    )
    exec(
        "def evaluate():\n"
        "    class C:\n"
        "        PA_PER_BAR = _CLASS_SHADOW_VALUE\n"
        "        result = 1.0e5\n"
        "    return C.result\n",
        literal_namespace,
    )
    assert proof._canonical(shadowed_namespace["evaluate"]) != proof._canonical(
        literal_namespace["evaluate"]
    )


def test_additivity_proof_does_not_normalize_rebound_global() -> None:
    proof = _load_t609_proof()

    def rebound_global(value: float) -> float:
        global PA_PER_BAR
        PA_PER_BAR = 7.0
        return value * PA_PER_BAR

    def rebound_literal(value: float) -> float:
        global PA_PER_BAR
        PA_PER_BAR = 7.0
        return value * 1.0e5

    rebound_literal.__qualname__ = rebound_global.__qualname__
    assert proof._canonical(rebound_global) != proof._canonical(rebound_literal)


def _family_species_ids(text: str) -> set[str]:
    payload = yaml.safe_load(text)
    ids: set[str] = set()
    for family in payload.get("families", {}).values():
        species = (family.get("physical_properties") or {}).get("species") or {}
        ids.update(str(species_id) for species_id in species)
    return ids


def _load_catalog_pin_sha256sums(
    path: Path = CATALOG_PIN_SHA256SUMS,
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw_line in path.read_text(encoding="ascii").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        digest, name = line.split(None, 1)
        if name.startswith("*"):
            name = name[1:]
        mapping[name] = digest.lower()
    return mapping


def _git_show_catalog_at_revision(root: Path, revision: str) -> bytes | None:
    """Return ``git show <rev>:data/vapor_pressures.yaml``, or None if unresolvable.

    Missing git executable (FileNotFoundError) and a checkout that cannot
    resolve the pin are the same typed skip: this per-pin provenance check
    does not run. Fixture existence/digest is a separate always-on test.
    """

    try:
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None
    if probe.returncode != 0:
        return None
    try:
        shown = subprocess.run(
            ["git", "show", f"{revision}:data/vapor_pressures.yaml"],
            cwd=root,
            capture_output=True,
        )
    except FileNotFoundError:
        return None
    if shown.returncode != 0:
        # The commit resolved but its catalog blob cannot be shown: that is a
        # broken checkout or a wrong path, not an unresolvable pin. Fail loud
        # rather than fold it into the typed skip (review).
        raise AssertionError(
            f"git resolved {revision} but could not show its catalog: "
            f"{shown.stderr.decode('utf-8', 'replace').strip()}"
        )
    return shown.stdout


def test_t609_cross_revision_additivity_evidence_is_reproducible() -> None:
    root = Path(__file__).resolve().parents[1]
    require_git_history(
        root,
        "cf4a499dff2beee6741f1b4da6fa43b61b6ecaa2",
        "c4a2213422eb30b6f2f38b68281d9662fc35926d",
    )
    evidence_path = (
        root
        / "validation-data"
        / "pin-evidence"
        / "t609_additivity_2026-08-11.yaml"
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "prove_t609_cross_revision_additivity.py"),
            "--check",
            "--output",
            str(evidence_path),
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert (
        "PASS: 227 pre-existing species, 2556 exact grid cases" in completed.stdout
    )

    evidence = yaml.safe_load(evidence_path.read_text(encoding="utf-8"))
    assert evidence["result"] == "pass"
    assert evidence["method"]["baseline_revision"] == (
        "cf4a499dff2beee6741f1b4da6fa43b61b6ecaa2"
    )
    assert evidence["method"]["candidate_revision"] == (
        "c4a2213422eb30b6f2f38b68281d9662fc35926d"
    )
    assert evidence["method"]["compiler_common_mode"] is False
    assert evidence["species_delta"] == {
        "baseline_compiled_species": 227,
        "candidate_compiled_species": 229,
        "additions": ["FeO_association_gas", "NiO_gas"],
        "removals": [],
    }
    equivalence = evidence["preexisting_equivalence"]
    assert equivalence["compiled_species_compared"] == 227
    assert equivalence["evaluator_species_compared"] == 213
    assert equivalence["evaluation_cases_compared"] == 2556
    assert equivalence["baseline_compiled_dataclasses_sha256"] == equivalence[
        "candidate_compiled_dataclasses_sha256"
    ]
    assert equivalence["baseline_evaluation_grid_sha256"] == equivalence[
        "candidate_evaluation_grid_sha256"
    ]
    assert evidence["t583_coverage"]["total_t583_compositions_covered"] == 251


def test_t609_additivity_pin_is_the_t609_landing_not_the_live_catalog() -> None:
    """t-622 already added MnO/CoO. Widening EXPECTED_ADDITIONS would hide that.

    Choice: commit the historic ``data/vapor_pressures.yaml`` snapshots as
    fixtures under ``tests/fixtures/catalog-pins/`` and read those files
    here. Studio CI rsync copies have no ``.git``, and ``git show`` of
    cf4a499d / c4a22134 is also fragile on shallow clones. The pin is then
    self-contained. A missing fixture is a failure of the always-on SHA-256
    digest test (git-independent). ``git show`` is developer-only provenance
    and is skipped per pin when that revision does not resolve.
    """

    root = Path(__file__).resolve().parents[1]
    proof = _load_t609_proof()
    assert proof.EXPECTED_ADDITIONS == ("FeO_association_gas", "NiO_gas")
    assert proof.BASE_REVISION == PINNED_CATALOG_FIXTURES[0][0]
    assert proof.CANDIDATE_REVISION == PINNED_CATALOG_FIXTURES[1][0]
    assert T609_BASE_CATALOG_FIXTURE.is_file()
    assert T609_LANDING_CATALOG_FIXTURE.is_file()

    base_ids = _family_species_ids(
        T609_BASE_CATALOG_FIXTURE.read_text(encoding="utf-8")
    )
    t609_ids = _family_species_ids(
        T609_LANDING_CATALOG_FIXTURE.read_text(encoding="utf-8")
    )
    live_ids = _family_species_ids(
        (root / "data" / "vapor_pressures.yaml").read_text(encoding="utf-8")
    )
    assert sorted(t609_ids - base_ids) == list(proof.EXPECTED_ADDITIONS)
    later = live_ids - t609_ids
    assert {"CoO_gas", "MnO_gas"} <= later


def test_pinned_catalog_fixtures_match_sha256_manifest() -> None:
    """Always-on pin identity: fixtures exist and match SHA256SUMS.

    Studio CI rsync copies have no ``.git`` and may lack a git executable.
    This test does not call git. A missing fixture or a digest mismatch is
    a failure. ``git show`` comparison is a separate, developer-only
    per-pin provenance check.
    """

    assert CATALOG_PIN_SHA256SUMS.is_file(), (
        f"missing catalog pin digest manifest {CATALOG_PIN_SHA256SUMS}"
    )
    manifest = _load_catalog_pin_sha256sums()
    names = {fixture.name for _, fixture in PINNED_CATALOG_FIXTURES}
    assert set(PINNED_CATALOG_FIXTURE_SHA256) == names, (
        "PINNED_CATALOG_FIXTURE_SHA256 must name exactly the three pins"
    )
    # The manifest is convenience for `shasum -c`; the test constants are the
    # authority. A manifest rewritten alongside a fixture edit fails here.
    assert manifest == PINNED_CATALOG_FIXTURE_SHA256, (
        "SHA256SUMS disagrees with the digests pinned in this test: "
        f"{manifest} vs {PINNED_CATALOG_FIXTURE_SHA256}"
    )
    for _, fixture in PINNED_CATALOG_FIXTURES:
        assert fixture.is_file(), f"missing catalog pin fixture {fixture}"
        digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
        assert digest == PINNED_CATALOG_FIXTURE_SHA256[fixture.name], (
            f"catalog pin fixture digest mismatch: {fixture.name} "
            f"got {digest} expected {PINNED_CATALOG_FIXTURE_SHA256[fixture.name]}"
        )


@pytest.mark.parametrize(
    ("revision", "fixture"),
    PINNED_CATALOG_FIXTURES,
    ids=("cf4a499d", "c4a22134", "3a36e9bb"),
)
def test_pinned_catalog_fixtures_match_git_when_revision_resolves(
    revision: str,
    fixture: Path,
) -> None:
    """Developer-only provenance: fixture bytes == ``git show`` when resolvable.

    An unresolved pin (missing git executable, no ``.git``, or a shallow
    clone that does not contain the revision) is a typed skip of *this*
    per-pin check. It is never folded into a pass because another pin
    resolved. A missing fixture is a failure of the always-on digest test,
    not a skip of identity.
    """

    root = Path(__file__).resolve().parents[1]
    shown = _git_show_catalog_at_revision(root, revision)
    if shown is None:
        pytest.skip(
            "pinned catalog revision not resolvable in this checkout "
            f"(no git executable, no .git, or shallow clone): {revision}"
        )
    assert fixture.is_file(), f"missing catalog pin fixture {fixture}"
    assert fixture.read_bytes() == shown, (
        f"catalog pin fixture drifted from git {revision}: {fixture}"
    )


def test_t609_additivity_proof_ignores_a_further_catalog_addition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later lawful Extra_gas in the live tree must not change t-609's delta."""

    root = Path(__file__).resolve().parents[1]
    proof = _load_t609_proof()
    baseline_ids = ("Preexisting_A", "Preexisting_B")
    t609_ids = (*baseline_ids, *proof.EXPECTED_ADDITIONS)
    live_ids = (*t609_ids, "MnO_gas", "CoO_gas", "Extra_gas")
    worker_roots: list[str] = []

    def _snapshot(ids: tuple[str, ...]) -> dict:
        compiled = {species_id: {"id": species_id} for species_id in ids}
        evaluations = {species_id: [] for species_id in ids}
        return {
            "catalog_sha256": "0" * 64,
            "compiler_sha256": "1" * 64,
            "compiled_species": compiled,
            "evaluations": evaluations,
            "counts": {
                "compiled_species": len(ids),
                "evaluator_species": 0,
                "evaluation_cases": 0,
                "exceptions": 0,
            },
            "t583": {
                "status_only_species": [f"status_{index}" for index in range(151)],
                "status_only_ledger_pair_compositions": 250,
                "existing_executable_species": ["H2S"],
                "existing_executable_ledger_pair_compositions": 1,
                "total_compositions": 251,
            },
        }

    def fake_run(command: list[str], *, cwd: Path) -> SimpleNamespace:
        if command[:2] == ["git", "rev-parse"]:
            spec = command[2].replace("^{commit}", "")
            resolved = {
                proof.BASE_REVISION: proof.BASE_REVISION,
                proof.CANDIDATE_REVISION: proof.CANDIDATE_REVISION,
                "HEAD": "0" * 40,
            }[spec]
            return SimpleNamespace(stdout=resolved + "\n")
        raise AssertionError(f"unexpected command {command} in {cwd}")

    def fake_archive(_repo_root: Path, revision: str, dest_root: Path) -> None:
        dest_root.mkdir(parents=True, exist_ok=True)
        (dest_root / "revision").write_text(revision, encoding="utf-8")

    def fake_worker(
        import_root: Path,
        _snapshot_path: Path,
        *,
        catalog_path: Path | None = None,
    ) -> dict:
        worker_roots.append(import_root.name)
        if catalog_path is not None:
            raise AssertionError("t-609 archive path must not use a catalog blob")
        if import_root.resolve() == root.resolve():
            return _snapshot(live_ids)
        if import_root.name == "baseline":
            return _snapshot(baseline_ids)
        if import_root.name == "candidate":
            return _snapshot(t609_ids)
        raise AssertionError(f"unexpected worker root {import_root}")

    monkeypatch.setattr(proof, "_run", fake_run)
    monkeypatch.setattr(proof, "_archive_revision", fake_archive)
    monkeypatch.setattr(proof, "_run_worker", fake_worker)

    with pytest.raises(proof.ProofFailure, match="refusing unpinned live-catalog"):
        proof._generate_evidence(root)

    evidence = proof._generate_evidence(
        root,
        candidate_revision=proof.CANDIDATE_REVISION,
        candidate_materialization="revision_archive",
    )
    assert evidence["species_delta"]["additions"] == list(proof.EXPECTED_ADDITIONS)
    assert evidence["species_delta"]["removals"] == []
    assert worker_roots == ["baseline", "candidate"]
    assert "Extra_gas" not in evidence["added_species_digests"]


def test_t622_cross_revision_additivity_evidence_is_reproducible() -> None:
    root = Path(__file__).resolve().parents[1]
    require_git_history(
        root,
        "97969c434cb679d149756cbfd119e40220763d7a",
        "3a36e9bb6ff79a6a3f51ca969d3a2d41c4e800a9",
    )
    evidence_path = (
        root
        / "validation-data"
        / "pin-evidence"
        / "t622_additivity_2026-08-12.yaml"
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "prove_t622_cross_revision_additivity.py"),
            "--check",
            "--output",
            str(evidence_path),
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    evidence = yaml.safe_load(evidence_path.read_text(encoding="utf-8"))
    equivalence = evidence["preexisting_equivalence"]
    assert (
        f"PASS: {equivalence['compiled_species_compared']} pre-existing species, "
        f"{equivalence['evaluation_cases_compared']} exact grid cases"
        in completed.stdout
    )
    assert evidence["result"] == "pass"
    assert evidence["method"]["baseline_revision"] == (
        "97969c434cb679d149756cbfd119e40220763d7a"
    )
    assert evidence["method"]["compiler_common_mode"] is False
    assert evidence["species_delta"] == {
        "baseline_compiled_species": 229,
        "candidate_compiled_species": 231,
        "additions": ["CoO_gas", "MnO_gas"],
        "removals": [],
    }
    assert equivalence["compiled_dataclasses_exact"] is True
    assert equivalence["evaluation_results_and_exceptions_exact"] is True
    assert equivalence["baseline_compiled_dataclasses_sha256"] == equivalence[
        "candidate_compiled_dataclasses_sha256"
    ]
    assert equivalence["baseline_evaluation_grid_sha256"] == equivalence[
        "candidate_evaluation_grid_sha256"
    ]


def test_require_git_history_skips_only_missing_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests import git_history

    def completed(
        returncode: int = 0,
        stderr: str = "",
        stdout: str = "true\n",
    ) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def run_results(results):
        remaining = iter(results)

        def fake_run(command, **kwargs):
            result = next(remaining)
            if kwargs.get("check") and result.returncode:
                raise subprocess.CalledProcessError(
                    result.returncode, command, stderr=result.stderr
                )
            return result

        return fake_run

    monkeypatch.setattr(
        git_history.subprocess,
        "run",
        run_results((completed(), completed(stdout="commit\n"))),
    )
    try:
        require_git_history(tmp_path, "reachable")
    except pytest.skip.Exception as exc:
        pytest.fail(f"reachable history was unexpectedly skipped: {exc}")

    monkeypatch.setattr(
        git_history.subprocess,
        "run",
        run_results((completed(128, "fatal: not a git repository"),)),
    )
    with pytest.raises(pytest.skip.Exception, match="missing_git_history"):
        require_git_history(tmp_path)

    monkeypatch.setattr(
        git_history.subprocess,
        "run",
        run_results(
            (
                completed(),
                completed(128, "fatal: unknown revision"),
                completed(stdout=""),
            )
        ),
    )
    with pytest.raises(pytest.skip.Exception, match="missing_git_history"):
        require_git_history(tmp_path, "unreachable")

    monkeypatch.setattr(
        git_history.subprocess,
        "run",
        run_results(
            (
                completed(),
                completed(
                    128,
                    "error: short object ID deadbee is ambiguous\n"
                    "fatal: Needed a single revision\n",
                ),
                completed(stdout="deadbeef00000000000000000000000000000000\n"),
            )
        ),
    )
    with pytest.raises(subprocess.CalledProcessError) as error:
        require_git_history(tmp_path, "deadbee")
    assert "ambiguous" in (error.value.stderr or "")

    def other_error(*_args, **_kwargs):
        raise subprocess.CalledProcessError(
            2, ["git"], stderr="fatal: permission denied"
        )

    monkeypatch.setattr(git_history.subprocess, "run", other_error)
    try:
        require_git_history(tmp_path)
    except pytest.skip.Exception as exc:
        pytest.fail(f"unrelated Git error was unexpectedly skipped: {exc}")
    except subprocess.CalledProcessError as raised:
        assert raised.stderr == "fatal: permission denied"
    else:
        pytest.fail("unrelated Git error should propagate")


def _init_history_repo(root: Path) -> Path:
    root.mkdir()
    subprocess.run(
        ["git", "-C", str(root), "init", "-q"],
        capture_output=True,
        check=True,
    )
    return root


def _history_git(root: Path, *args: str, input: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        input=input,
        capture_output=True,
        check=True,
    ).stdout


def _write_ambiguous_history_objects(root: Path) -> str:
    tree = _history_git(root, "mktree", input=b"").decode().strip()
    seen: dict[str, tuple[str, bytes]] = {}
    for counter in range(100_000):
        body = (
            f"tree {tree}\n"
            "author History test <history@example.invalid> 0 +0000\n"
            f"committer History test <history@example.invalid> {counter} +0000\n"
            f"\nambiguous history object {counter}\n"
        ).encode("utf-8")
        raw = f"commit {len(body)}\0".encode("ascii") + body
        object_id = hashlib.sha1(raw).hexdigest()
        prefix = object_id[:7]
        previous = seen.get(prefix)
        if previous is not None:
            for candidate_id, candidate_raw in (previous, (object_id, raw)):
                object_path = (
                    root / ".git" / "objects" / candidate_id[:2] / candidate_id[2:]
                )
                object_path.parent.mkdir(parents=True, exist_ok=True)
                object_path.write_bytes(zlib.compress(candidate_raw))
            return prefix
        seen[prefix] = object_id, raw
    pytest.fail("could not generate an ambiguous seven-character Git prefix")


def test_require_git_history_skips_absent_object_in_tmp_repo(tmp_path: Path) -> None:
    repo = _init_history_repo(tmp_path / "missing-history")

    with pytest.raises(pytest.skip.Exception, match="missing_git_history"):
        require_git_history(repo, "f" * 40)


def test_require_git_history_rejects_blob_object_in_tmp_repo(tmp_path: Path) -> None:
    repo = _init_history_repo(tmp_path / "blob-history")
    blob = _history_git(repo, "hash-object", "-w", "--stdin", input=b"not a commit\n")
    blob_id = blob.decode().strip()

    with pytest.raises(ValueError, match="not a commit"):
        require_git_history(repo, blob_id)


def test_require_git_history_rejects_ambiguous_ack_prefix_in_tmp_repo(
    tmp_path: Path,
) -> None:
    repo = _init_history_repo(tmp_path / "ambiguous-history")
    ack_dir = repo / "scripts" / "store_neutral_acks"
    ack_dir.mkdir(parents=True)
    prefix = _write_ambiguous_history_objects(repo)
    ack = ack_dir / f"{prefix}.txt"
    ack.write_text("ambiguous prefix test receipt\n", encoding="utf-8")

    with pytest.raises(subprocess.CalledProcessError):
        require_git_history(repo, ack.stem)


def test_t622_oxidative_window_envelope_evidence_is_reproducible(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "oxidative-window-envelope.csv"
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "prove_t622_oxidative_window.py"),
            "--output",
            str(output),
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "38520 element-grid evaluations summarized in 120 rows" in completed.stdout
    with output.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 120
    assert {row["fO2_grid_points"] for row in rows} == {"321"}
    candidates = [row for row in rows if row["element"] in {"Mn", "Co"}]
    assert all(row["candidate_carrier"] in {"MnO_gas", "CoO_gas"} for row in candidates)
    assert all(
        "WINDOWS-UNKNOWABLE-UNTIL-MODELED" not in row["window_state_counts"]
        for row in candidates
    )
    co_rows = [row for row in candidates if row["element"] == "Co"]
    assert all(
        row["element_coverage_status"] == "incomplete_atomic_Co_not_compiled"
        for row in co_rows
    )
    assert all(not row["candidate_nominal_fraction_min"] for row in co_rows)
    assert all(
        not row["nominal_modeled_element_pressure_min_Pa"]
        and not row["nominal_modeled_element_pressure_max_Pa"]
        and not row["lower_modeled_element_pressure_min_Pa"]
        and not row["upper_modeled_element_pressure_max_Pa"]
        for row in co_rows
    )


def test_t622_mno_coo_are_congruent_diagnostic_composites() -> None:
    payload = _yaml("vapor_pressures.yaml")
    catalog = compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    expected = {
        "MnO_gas": ("oxide_vapors_mno_family", (1519.0, 2273.15), 0.0010798340273847744),
        "CoO_gas": ("oxide_vapors_coo_family", (1400.0, 2000.0), 0.03810104876926756),
    }
    for species_id, (family_id, domain, expected_pressure) in expected.items():
        compiled = catalog.species[species_id]
        row = payload["families"][family_id]["physical_properties"]["species"][
            species_id
        ]
        evaluator = compiled.evaluator
        assert evaluator is not None
        assert evaluator.evaluator_family == "shomate"
        assert compiled.valid_temperature_K == domain
        assert evaluator.activity_exponent == pytest.approx(1.0)
        assert evaluator.pO2_exponent == pytest.approx(0.0)
        assert evaluator.o2_channel_term is None
        assert row["runtime_disposition"] == "status_bearing_non_authoritative"
        assert row["retain_analytical_pressure_channel"] is True
        assert row["flux_dormant"] is True
        assert row["validation"]["certification_ceiling"] == "never"
        assert row["gas_thermo_fit_domain_K"] == [1000.0, 3000.0]

        p_unit = evaluator.evaluate(1800.0, source_activity=1.0).pressure_pa
        p_half = evaluator.evaluate(1800.0, source_activity=0.5).pressure_pa
        p_other_o2 = evaluator.evaluate(
            1800.0, source_activity=1.0, pO2_bar=1.0e-12
        ).pressure_pa
        assert p_unit == pytest.approx(expected_pressure, rel=2.0e-12)
        assert p_half == pytest.approx(0.5 * p_unit, rel=1.0e-12)
        assert p_other_o2 == pytest.approx(p_unit, rel=0.0, abs=0.0)


def test_t609_feo_nio_exponents_are_stoichiometry_derived() -> None:
    payload = _yaml("vapor_pressures.yaml")
    rows = {
        species_id: payload["families"][family_id]["physical_properties"][
            "species"
        ][species_id]
        for species_id, family_id in {
            "FeO_association_gas": "oxide_vapors_feo_association_family",
            "NiO_gas": "oxide_vapors_nio_family",
        }.items()
    }
    for row in rows.values():
        assert "pO2_exponent" not in row
        assert "pO2_exponent" not in row["pressure_models"][0]

    catalog = compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    feo = catalog.species["FeO_association_gas"].evaluator
    nio = catalog.species["NiO_gas"].evaluator
    assert feo is not None and nio is not None
    assert feo.pO2_exponent == pytest.approx(0.5)
    assert nio.pO2_exponent == pytest.approx(0.0)

    term = feo.o2_channel_term
    assert term is not None
    assert term.input_id == CHANNEL_O2
    assert term.signed_nu == pytest.approx(-0.5)
    assert term.target_nu == pytest.approx(1.0)
    assert term.derived_exponent == pytest.approx(0.5)
    assert nio.o2_channel_term is None
    assert catalog.species["FeO_gas"].family_id == "t583_status_feo_gas_family"


def test_t609_feo_association_tracks_pure_fe_and_janaf_k() -> None:
    """FeO(g) at fixed pO2 falls as T falls, on the pure-Fe saturation base.

    The association constant is JANAF Fe-021 minus Fe-008. The pressure
    base is metals.Fe.pure_component_antoine (a_Fe = 1, C = 0), not the
    catalog Fe evaluator, which is still the C = 1000 effective fit.
    """
    from engines.antoine import _antoine_log10_pressure
    from engines.builtin.vapor_pressure import (
        COEFF_BLOCK_PURE_COMPONENT,
        vapor_pressure_antoine_coefficients,
    )

    payload = _yaml("vapor_pressures.yaml")
    catalog = compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    feo = catalog.species["FeO_association_gas"].evaluator
    assert feo is not None
    fe_row = payload["families"]["metals_fe_family"]["physical_properties"][
        "species"
    ]["Fe"]
    base = payload["families"]["oxide_vapors_feo_association_family"][
        "physical_properties"
    ]["species"]["FeO_association_gas"]["pressure_models"][0][
        "base_reference_pressure_model"
    ]["coefficients"]
    pure = fe_row["pure_component_antoine"]
    assert base["A"] == pytest.approx(pure["A"])
    assert base["B"] == pytest.approx(pure["B"])
    assert base["C"] == pytest.approx(pure["C"])
    assert float(base["C"]) == pytest.approx(0.0, abs=1.0e-12)
    assert float(base["A"]) != pytest.approx(9.408547)

    antoine, block = vapor_pressure_antoine_coefficients(fe_row, 1800.0)
    assert block == COEFF_BLOCK_PURE_COMPONENT
    p_pure = 10.0 ** _antoine_log10_pressure(
        float(antoine["A"]),
        float(antoine["B"]),
        float(antoine["C"]),
        1800.0,
    )
    p_feo_1bar = feo.evaluate(1800.0, pO2_bar=1.0).pressure_pa
    p_feo_001bar = feo.evaluate(1800.0, pO2_bar=0.01).pressure_pa
    # NIST-JANAF 4th, 1800 K, delta-f G as published: Fe-021 75.293 kJ/mol,
    # Fe-008 155.837 kJ/mol. O2 is the element reference, so
    # K = exp(-(ΔfG(FeO,g) - ΔfG(Fe,g))/RT).
    gas_constant = 8.314462618
    k_janaf = math.exp(
        -((75.293 - 155.837) * 1000.0) / (gas_constant * 1800.0)
    )
    assert p_feo_1bar / p_pure == pytest.approx(k_janaf, rel=1.0e-3)
    assert p_feo_1bar / p_feo_001bar == pytest.approx(10.0, rel=1.0e-12)

    # 1500 K, pO2 = 1.5e-3 bar. Fe-021 log10 Kf = -3.492 and Fe-007
    # log10 Kf = 0, so p_FeO = P° * Kf * (pO2/P°)^0.5 = 1.248 Pa.
    # The liquid Antoine construction support starts at 1809 K, so this
    # point lies above that solid-Fe value and below the activity-folded
    # effective-curve answer (~99 Pa).
    p_janaf = 1.0e5 * (10.0 ** -3.492) * math.sqrt(1.5e-3)
    p_model = feo.evaluate(1500.0, pO2_bar=1.5e-3).pressure_pa
    assert p_janaf < p_model < 10.0 * p_janaf

    temperatures = (
        348.15,
        498.15,
        748.15,
        998.15,
        1248.15,
        1400.0,
        1498.15,
        1700.0,
        1900.0,
    )
    evaluations = [
        feo.evaluate(temperature, pO2_bar=1.5e-3) for temperature in temperatures
    ]
    pressures = [evaluation.pressure_pa for evaluation in evaluations]
    assert pressures == sorted(pressures)
    assert [evaluation.out_of_range for evaluation in evaluations] == [
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        False,
    ]


def test_physical_composite_ood_does_not_rise_as_temperature_falls() -> None:
    """Every composite continuation falls as T falls at fixed activity and pO2.

    FeO_association_gas was the row whose C = 1000 base inverted this sign.
    The other composite bases are C ≤ 0 and already fell.
    """
    catalog = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml"), emit_u0_request_rules=False
    )
    rising: list[str] = []
    for species_id, compiled in catalog.species.items():
        evaluator = compiled.evaluator
        if evaluator is None or not evaluator.reference_model.physical_composite_ood:
            continue
        low, _high = evaluator.valid_temperature_K
        kwargs: dict[str, float] = {}
        if evaluator.activity_exponent:
            kwargs["source_activity"] = 1.0
        if evaluator.pO2_exponent or evaluator.o2_channel_term is not None:
            kwargs["pO2_bar"] = 1.5e-3
        cool = evaluator.evaluate(low - 80.0, **kwargs)
        edge = evaluator.evaluate(low, **kwargs)
        assert cool.out_of_range is True
        assert edge.out_of_range is False
        if cool.pressure_pa > edge.pressure_pa * 1.01:
            rising.append(
                f"{species_id}: P({low - 80.0:.1f} K)={cool.pressure_pa:.3e} "
                f"> P({low:.1f} K)={edge.pressure_pa:.3e}"
            )
    assert not rising, "composite pressure rose as T fell:\n" + "\n".join(rising)


def test_t609_positive_reaction_scaling_leaves_feo_exponent_unchanged() -> None:
    payload = _yaml("vapor_pressures.yaml")
    row = payload["families"]["oxide_vapors_feo_association_family"][
        "physical_properties"
    ]["species"]["FeO_association_gas"]
    model = row["pressure_models"][0]
    for reaction in (row["source_reactions"][0], model["gas_exchange_reaction"]):
        for side in ("reactants", "products"):
            for participant in reaction[side]:
                participant["stoichiometry"] *= 7.0

    evaluator = compile_vapour_rail_catalog(
        payload, emit_u0_request_rules=False
    ).species["FeO_association_gas"].evaluator
    assert evaluator is not None
    assert evaluator.pO2_exponent == pytest.approx(0.5)
    assert evaluator.o2_channel_term is not None
    assert evaluator.o2_channel_term.signed_nu == pytest.approx(-0.5)


def test_antoine_reference_rejects_unrepresentable_coefficient() -> None:
    payload = _yaml("vapor_pressures.yaml")
    iron = payload["families"]["metals_fe_family"][
        "physical_properties"
    ]["species"]["Fe"]
    iron["pressure_models"][0]["coefficients"]["A"] = 10**400

    with pytest.raises(
        CatalogCompileError,
        match="invalid_antoine_coefficient: coefficient=A",
    ):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


def test_t609_nio_congruent_limit_is_activity_linear_and_po2_neutral() -> None:
    evaluator = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml"), emit_u0_request_rules=False
    ).species["NiO_gas"].evaluator
    assert evaluator is not None
    p_unit = evaluator.evaluate(1800.0, source_activity=1.0).pressure_pa
    p_half = evaluator.evaluate(1800.0, source_activity=0.5).pressure_pa
    p_other_o2 = evaluator.evaluate(
        1800.0, source_activity=1.0, pO2_bar=1.0e-8
    ).pressure_pa
    assert p_unit == pytest.approx(0.04120438, rel=2.0e-6)
    assert p_half == pytest.approx(0.5 * p_unit, rel=1.0e-12)
    assert p_other_o2 == pytest.approx(p_unit, rel=0.0, abs=0.0)


@pytest.mark.parametrize(
    "family_id",
    (
        "oxide_vapors_feo_association_family",
        "oxide_vapors_nio_family",
        "oxide_vapors_mno_family",
        "oxide_vapors_coo_family",
    ),
)
def test_monoxide_unknown_declared_alpha_authority_fails_closed(family_id: str) -> None:
    payload = _yaml("vapor_pressures.yaml")
    alpha = payload["families"][family_id]["vaporisation_coefficients"][
        "evaporation_alpha"
    ]
    alpha["status"] = "invented_authoritative_measurement"

    with pytest.raises(CatalogCompileError, match="unsupported authority class"):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


def _reaction_fixture() -> dict:
    return {
        "schema_version": 2,
        "families": {
            "potassium_test_family": {
                "physical_properties": {
                    "species": {
                        "K": {
                            "formula": "K",
                            "source_reactions": [
                                {
                                    "id": "ko0_5_to_k",
                                    "reactants": [
                                        {"formula": "KO0.5", "stoichiometry": 1.0}
                                    ],
                                    "products": [
                                        {"formula": "K", "stoichiometry": 1.0},
                                        {"formula": "O2", "stoichiometry": 0.25},
                                    ],
                                    "activity_input": {
                                        "component_id": "KO0.5",
                                        "standard_state": {
                                            "convention": "raoultian_pure_endmember",
                                            "phase": "liquid",
                                            "reference_pressure_bar": 1.0,
                                            "component_basis": "raoultian_pure_endmember",
                                        },
                                        "activity_model": "provider_reported_thermodynamic_activity",
                                        "allow_henrian_upper_bound": False,
                                        "compound_bearing": False,
                                        "require_assemblage_match": False,
                                    },
                                }
                            ],
                            "pressure_models": [
                                {
                                    "evaluator_family": "standard_reaction_term",
                                    "fit_target": "standard_reaction_term",
                                    "pressure_kind": "equilibrium_partial_pressure",
                                    "species_basis": "monomer",
                                    "valid_domain": {"temperature_K": [1000.0, 1200.0]},
                                    "source_reaction_id": "ko0_5_to_k",
                                    "activity_semantics": "source_reaction_activity",
                                    "reference_pressure_model": {
                                        "evaluator_family": "tabulated_equilibrium",
                                        "points": [
                                            {"temperature_K": 1000.0, "pressure_Pa": 1.0},
                                            {"temperature_K": 1200.0, "pressure_Pa": 100.0},
                                        ],
                                    },
                                    "activity_exponent": 1.0,
                                    "pO2_exponent": -0.25,
                                    "pO2_reference_bar": 1.0,
                                    "oxygen_fugacity_channel": "intrinsic_melt",
                                }
                            ],
                            "validation": {
                                "status": "pending_validation",
                                "anchor_refs": [],
                            },
                            "parent_oxide": "K2O",
                            "oxide_activity_exponent": 1.0,
                            "pO2_exponent": -0.25,
                            "pO2_reference_bar": 1.0,
                            "molar_mass_g_mol": 39.0983,
                        }
                    }
                },
                "fiat_routing": {
                    "plant_bin": None,
                    "engineering_capture_policy": "temperature_threshold",
                    "products_and_coproducts": [],
                    "process_or_terminal_destination": "process.condensation_train",
                    "condensation_reference_at_1mbar_C": 420.0,
                },
                "vaporisation_coefficients": {
                    "evaporation_alpha": {"value": 0.13},
                    "alpha_domain_and_uncertainty": {},
                    "extrapolation_policy": "conservative_slope_continuation",
                    "out_of_range_status": OUT_OF_RANGE_STATUS,
                    "acquisition_flag": "acquire:test:K",
                },
                "code_metadata": {
                    "formula_id": "K",
                    "source_account": "process.cleaned_melt",
                    "request_rule": "source_inventory_present",
                    "solve_group_id": "potassium_test_family",
                    "compatibility_projection": "metals",
                    "canonical_aliases": [],
                    "hot_train_applicability": "applicable",
                },
            }
        },
    }


@pytest.mark.parametrize(
    "availability",
    [
        {"status": "unavailable_pending_acquisition"},
        "unknown_pending_state",
    ],
)
def test_pressure_model_availability_is_a_fail_closed_scalar_enum(
    availability,
) -> None:
    payload = _reaction_fixture()
    model = payload["families"]["potassium_test_family"]["physical_properties"][
        "species"
    ]["K"]["pressure_models"][0]
    model["availability"] = availability

    with pytest.raises(CatalogCompileError, match="availability must be"):
        compile_vapour_rail_catalog(payload)


def test_pressure_model_availability_omitted_or_explicitly_unavailable() -> None:
    available = compile_vapour_rail_catalog(_reaction_fixture())
    assert available.species["K"].evaluator is not None

    payload = _reaction_fixture()
    model = payload["families"]["potassium_test_family"]["physical_properties"][
        "species"
    ]["K"]["pressure_models"][0]
    model["availability"] = "unavailable_pending_acquisition"
    unavailable = compile_vapour_rail_catalog(payload)
    assert unavailable.species["K"].evaluator is None


def test_policy_identity_cannot_compile_as_executable_alpha() -> None:
    payload = _reaction_fixture()
    alpha = payload["families"]["potassium_test_family"][
        "vaporisation_coefficients"
    ]["evaporation_alpha"]
    alpha["value"] = {"type": "policy", "status": "no_data"}

    with pytest.raises(CatalogCompileError, match="correlation form"):
        compile_vapour_rail_catalog(payload)


@pytest.mark.parametrize(
    ("field", "hostile_value"),
    [
        ("A", True),
        ("B", False),
        ("valid_range_K", [True, 2000.0]),
        ("valid_range_K", [300.0, False]),
        ("uncertainty_envelope", [True, 1.0]),
        ("uncertainty_envelope", [0.0, False]),
    ],
)
def test_arrhenius_alpha_rejects_nested_boolean_values(
    field,
    hostile_value,
) -> None:
    payload = _reaction_fixture()
    alpha = payload["families"]["potassium_test_family"][
        "vaporisation_coefficients"
    ]["evaporation_alpha"]
    alpha["value"] = {
        "form": "arrhenius",
        "A": 0.5,
        "B": 1000.0,
        "valid_range_K": [300.0, 2000.0],
        "uncertainty_envelope": [0.1, 0.9],
        "cite": "hostile type regression",
        "status": "CITED",
    }
    alpha["value"][field] = hostile_value

    with pytest.raises(CatalogCompileError, match="not boolean"):
        compile_vapour_rail_catalog(payload)


def test_production_schema_compiles_exact_four_strata_and_legacy_projection() -> None:
    payload = _yaml("vapor_pressures.yaml")
    assert payload["schema_version"] == 2
    assert payload["families"]
    for family in payload["families"].values():
        assert set(family) == {
            "physical_properties",
            "fiat_routing",
            "vaporisation_coefficients",
            "code_metadata",
        }

    catalog = compile_vapour_rail_catalog(payload)
    # VR-7 adds dormant acquisition families; VR-8 adds monatomic O (dormant).
    # Combined catalog is larger than either chunk alone.
    assert len(catalog.species) >= 16
    assert "O" in catalog.species
    assert catalog.species["O"].evaluator is None
    assert catalog.species["O"].code_metadata.hot_train_applicability == (
        "not_applicable"
    )
    legacy = catalog.legacy_view()
    assert len(legacy["metals"]) == 10
    # The oxide, phosphorus, and MC-4 systematic-carrier chunks intentionally
    # activate twenty carriers through the pre-RG compatibility seam.
    # 2026-08-05 MC-4 wave-1 integration: the union of wave A (Al/C/Ca/Cl/
    # Cr/Fe/H) and wave B (K/Mg/N/Na/P/S/Si) carriers projects 30 oxide-vapor
    # rows through the pre-RG compatibility seam. t-609 adds the status-bearing
    # FeO association and NiO channels without activating t-583's FeO audit row;
    # t-622 adds the diagnostic MnO/CoO channels.
    assert len(legacy["oxide_vapors"]) == 33
    # 2026-08-05 MC-4 integration: the A+B union projects 24 foulant rows
    # (wave A adds the CaCl2/Cl-family foulant carriers; wave B the chloride
    # dimers) — one more than either wave alone pinned.
    assert len(legacy["foulant_vapor"]) == 24
    # MC-4b adds ten exact CEA-composed K/Mg/Na/P/Si carriers through the
    # same oxide-vapor compatibility seam. Each is independently listed;
    # the parent ledger still performs one grouped reservoir debit.
    # MC-4b activates five previously catalog-only Stage-0 overhead carriers:
    # N2, NH3, SO2, and the K/Na salt dimers. MgCl2 remains NEEDS-BASE because
    # no runtime Stage-0 MgCl2 reservoir exists. (The B-side ==8 foulant pin
    # was superseded by the A+B union count asserted above.)
    assert set(legacy["metals"]) == {
        "Na",
        "K",
        "Mg",
        "Fe",
        "Ca",
        "Al",
        "Si",
        "Ti",
        "Cr",
        "Mn",
    }
    assert set(legacy["oxide_vapors"]) == {
        "SiO",
        "CrO2",
        "TiO",
        "TiO2_gas",
        "CaO_gas",
        "CoO_gas",
        "AlO",
        "Al2O",
        "Al2",
        "Al2O2",
        "Al2O3_gas",
        "AlO2",
        "Ca2",
        "CrO",
        "CrO3",
        "FeO_association_gas",
        "PO",
        "PO2",
        "P2",
        "P4",
        "P4O6",
        "P4O10",
        "K2",
        "K2O_gas",
        "Mg2",
        "MgO_gas",
        "MnO_gas",
        "Na2",
        "Na2O_gas",
        "NiO_gas",
        "Si2",
        "Si3",
        "SiO2_gas",
    }
    # 2026-08-05 MC-4 integration: wave A deliberately projects all Stage-0
    # overhead species (volatiles/organics included) through the foulant_vapor
    # compatibility group; the curated salt-only membership B pinned is
    # superseded by the A+B union view.
    assert set(legacy["foulant_vapor"]) == {
        "C2H5OH",
        "C2H6",
        "CH3COOH",
        "CH4",
        "CO",
        "CO2",
        "COS",
        "CS2",
        "CaCl2",
        "Cl2",
        "H2O",
        "H2S",
        "HCHO",
        "HCN",
        "HCl",
        "HNCO",
        "K2Cl2",
        "KCl",
        "N2",
        "NH3",
        "Na2Cl2",
        "NaCl",
        "NaF",
        "SO2",
    }
    # (duplicate B-side membership pin superseded by the union set above)
    assert legacy["metals"]["K"]["antoine"]["A"] == pytest.approx(10.641294)
    # Activity-corrected schema-v2 models must not leak into the legacy
    # projection that still feeds the pre-RG equilibrium-backend seam.
    assert {
        species_id: legacy["metals"][species_id]["antoine"]
        for species_id in ("Ca", "Al", "Ti", "Cr", "Mn")
    } == {
        "Ca": {"A": 11.238, "B": 9520, "C": 0},
        "Al": {"A": 11.553, "B": 17340, "C": 0},
        "Ti": {"A": 11.65, "B": 23200, "C": 0},
        "Cr": {"A": 11.42, "B": 20730, "C": 0},
        "Mn": {"A": 11.183, "B": 14740, "C": 0},
    }
    sodium = catalog.species["Na"]
    assert sodium.fiat_routing.process_or_terminal_destination == (
        "process.condensation_train"
    )
    assert sodium.vaporisation_coefficients.extrapolation_policy == (
        "conservative_slope_continuation"
    )
    assert sodium.code_metadata.formula_id == "Na"
    assert sodium.code_metadata.source_account == "process.cleaned_melt"

    bundle = load_config_bundle(DATA_DIR)
    assert bundle.vapor_pressures == legacy
    assert bundle.vapor_pressures.catalog_payload == payload


def test_production_p_carriers_share_parent_activity_and_never_sparsify() -> None:
    payload = _yaml("vapor_pressures.yaml")
    provider = BuiltinVaporPressureProvider(payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"P2O5": 1.0, "SiO2": 99.0}
            },
            species_formula_registry={},
        ),
        temperature_C=1200.0,
        pressure_bar=0.009,
        fO2_log=-9.0,
        control_inputs={
            "pO2_bar": 0.009,
            "intrinsic_fO2_log": -9.0,
            "process_phase": "stage0",
        },
    )

    result = provider.dispatch(request)
    diagnostic = result.diagnostic or {}
    carriers = {"PO", "PO2", "P2", "P4", "P4O6", "P4O10"}
    pressures = diagnostic["vapor_pressures_Pa"]
    activities = diagnostic["activities"]
    assert carriers <= set(pressures)
    assert carriers <= set(activities)

    catalog = compile_vapour_rail_catalog(
        payload, emit_u0_request_rules=False
    )
    intrinsic_fO2_bar = diagnostic["source_reaction_fO2_bar"]
    for species in carriers:
        evaluator = catalog.evaluator_for(species)
        expected = evaluator.evaluate(
            1473.15,
            source_activity=activities[species],
            pO2_bar=intrinsic_fO2_bar,
        ).pressure_pa
        assert pressures[species] == pytest.approx(expected, rel=1.0e-12)
        provenance = diagnostic["vapor_pressure_numerator_provenance"][species]
        assert provenance["equivalent_parent_oxide_activity"] == pytest.approx(
            activities[species]
        )
        assert provenance["melt_oxide_activity_authority_status"] == (
            "out_of_gamma_domain_status_bearing_non_authoritative"
        )


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("malformed_antoine", "compatibility_antoine.A"),
        ("missing_antoine_key", "must contain exactly A, B, C"),
        ("extra_antoine_key", "must contain exactly A, B, C"),
        ("nonfinite_antoine", "compatibility_antoine.B must be a finite number"),
        ("boolean_antoine", "compatibility_antoine.A must be a finite number"),
        ("reversed_range", "compatibility_valid_range_K must be increasing"),
        ("malformed_range_shape", r"must be \[low, high\]"),
        ("nonfinite_range", r"compatibility_valid_range_K\[1\] must be finite"),
        ("boolean_range", "compatibility_valid_range_K.*must be numeric, not boolean"),
    ],
)
def test_legacy_compatibility_projection_rejects_malformed_flux_inputs(
    mutation: str,
    match: str,
) -> None:
    payload = _yaml("vapor_pressures.yaml")
    ca_model = payload["families"]["metals_ca_family"]["physical_properties"][
        "species"
    ]["Ca"]["pressure_models"][0]
    if mutation == "malformed_antoine":
        ca_model["compatibility_antoine"]["A"] = "bogus"
    elif mutation == "missing_antoine_key":
        ca_model["compatibility_antoine"].pop("B")
    elif mutation == "extra_antoine_key":
        ca_model["compatibility_antoine"]["D"] = 0.0
    elif mutation == "nonfinite_antoine":
        ca_model["compatibility_antoine"]["B"] = math.nan
    elif mutation == "boolean_antoine":
        ca_model["compatibility_antoine"]["A"] = True
    elif mutation == "reversed_range":
        ca_model["compatibility_valid_range_K"] = [2000.0, 1000.0]
    elif mutation == "malformed_range_shape":
        ca_model["compatibility_valid_range_K"] = [1000.0]
    elif mutation == "nonfinite_range":
        ca_model["compatibility_valid_range_K"] = [1000.0, math.inf]
    else:
        ca_model["compatibility_valid_range_K"] = [True, 1000.0]

    with pytest.raises(CatalogCompileError, match=match):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


def test_nonfinite_named_field_yields_field_specific_not_digest_message() -> None:
    """Ordering regression: schema field message must beat digest non-finite guard.

    t-517's compile-input digest refuses NaN/Inf with a generic message. That
    guard must not fire *before* field validation, or operators lose which
    named coefficient/range entry is bad. Both paths stay fail-closed; this
    asserts the diagnostic that wins is the field-specific one.
    """

    payload = _yaml("vapor_pressures.yaml")
    ca_model = payload["families"]["metals_ca_family"]["physical_properties"][
        "species"
    ]["Ca"]["pressure_models"][0]
    ca_model["compatibility_antoine"]["B"] = math.nan

    with pytest.raises(
        CatalogCompileError,
        match=r"compatibility_antoine\.B must be a finite number",
    ) as caught:
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    assert "compile-input digest requires finite floats" not in str(caught.value)


def test_pure_component_phase_requires_explicit_non_melt_identity() -> None:
    payload = _yaml("vapor_pressures.yaml")
    nacl_model = payload["families"]["foulant_vapor_nacl_family"][
        "physical_properties"
    ]["species"]["NaCl"]["pressure_models"][0]
    nacl_model.pop("activity_semantics")
    with pytest.raises(CatalogCompileError, match="pure-component saturation requires"):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)

    payload = _yaml("vapor_pressures.yaml")
    nacl_family = payload["families"]["foulant_vapor_nacl_family"]
    nacl_family["code_metadata"]["source_account"] = "process.cleaned_melt"
    identity = nacl_family["physical_properties"]["species"]["NaCl"][
        "pressure_models"
    ][0]["pure_condensed_phase_identity"]
    identity["source_account"] = "process.cleaned_melt"
    with pytest.raises(CatalogCompileError, match="dedicated non-melt"):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("missing_identity", "pure_condensed_phase_identity must be a mapping"),
        ("wrong_component", "does not match species formula"),
        ("gas_phase", "phase must be 'condensed_solid' or 'condensed_liquid'"),
        ("wrong_account", "does not match code_metadata"),
    ],
)
def test_pure_component_phase_identity_is_independently_enforced(
    mutation: str,
    match: str,
) -> None:
    payload = _yaml("vapor_pressures.yaml")
    nacl_model = payload["families"]["foulant_vapor_nacl_family"][
        "physical_properties"
    ]["species"]["NaCl"]["pressure_models"][0]
    identity = nacl_model["pure_condensed_phase_identity"]
    if mutation == "missing_identity":
        nacl_model.pop("pure_condensed_phase_identity")
    elif mutation == "wrong_component":
        identity["component_id"] = "KCl"
    elif mutation == "gas_phase":
        identity["phase"] = "gas"
    else:
        identity["source_account"] = "process.other_foulant"

    with pytest.raises(CatalogCompileError, match=match):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


def test_species_catalog_closes_collision_gases_and_carrier_only_rows() -> None:
    payload = _yaml("species_catalog.yaml")
    validate_species_catalog(payload)
    by_id = {row["id"]: row for row in payload["species"]}

    collision_rows = {
        species_id for species_id, row in by_id.items() if row.get("catalog_role") == "gas"
    }
    assert collision_rows == COLLISION_GASES
    for species_id in COLLISION_GASES:
        row = by_id[species_id]
        expected_formula = (
            "FeO"
            if species_id == "FeO_association_gas"
            else species_id.removesuffix("_gas")
        )
        assert row["formula"] == expected_formula
        assert row["atoms"]
        assert row["phase"] == "gas"
        assert row["validation"]["status"] == "pending_validation"
        assert row["pressure_observable"] == "equilibrium_partial_pressure"
        assert row["valid_domain"]
        assert row["extrapolation_policy"] == "conservative_slope_continuation"
        assert row["out_of_range_status"] == OUT_OF_RANGE_STATUS
        assert row["acquisition_flag"].endswith(species_id)
        assert row["code_metadata"]["formula_id"] == row["formula"]
        assert row["code_metadata"]["collision_only_suffix"] is (
            species_id not in ACTIVE_COLLISION_GASES
        )

    carrier_rows = {
        species_id
        for species_id, row in by_id.items()
        if row.get("catalog_role") == "carrier_only"
    }
    assert carrier_rows == CARRIER_ONLY
    for species_id in CARRIER_ONLY:
        row = by_id[species_id]
        assert row["formula"] is None
        assert row["pressure_models"] == []
        assert row["direct_vapour_flux"] is False
        assert row["requires_balanced_decomposition"] is True


def test_collision_gases_do_not_enter_legacy_volatile_runtime_registry() -> None:
    formulas, aliases, catalog_specs, formula_texts = _volatile_runtime_catalog()

    inactive_collision_gases = COLLISION_GASES - ACTIVE_COLLISION_GASES
    assert inactive_collision_gases.isdisjoint(formulas)
    assert inactive_collision_gases.isdisjoint(aliases)
    assert inactive_collision_gases.isdisjoint(catalog_specs)
    assert inactive_collision_gases.isdisjoint(formula_texts)
    # Once a collision-safe gas row becomes a direct carrier its suffixed id,
    # formula alias, atom spec, and formula text must all enter together; ledger
    # code cannot infer TiO2(g) from condensed TiO2 by string collision.
    for species_id in ACTIVE_COLLISION_GASES:
        assert species_id in formulas
        assert species_id in aliases
        assert species_id in catalog_specs
        assert species_id in formula_texts


def test_b1_standard_reaction_without_antoine_uses_shared_evaluator() -> None:
    payload = _reaction_fixture()
    serialized = yaml.safe_dump(payload)
    assert "antoine" not in serialized

    catalog = compile_vapour_rail_catalog(payload)
    evaporation_evaluator = catalog.evaluator_for_hot_train("K")
    condensation_evaluator = catalog.evaluator_for_hot_train("K")
    assert evaporation_evaluator is condensation_evaluator

    evaporation = evaporation_evaluator.evaluate(
        1100.0,
        source_activity=0.25,
        pO2_bar=1.0e-4,
    )
    condensation = condensation_evaluator.evaluate(
        1100.0,
        source_activity=0.25,
        pO2_bar=1.0e-4,
    )
    assert evaporation.pressure_pa == pytest.approx(condensation.pressure_pa)
    assert evaporation.pressure_pa > 0.0

    # Direct evaluator callers cannot bypass the typed activity/fO2 path by
    # inheriting unity activity or the oxygen reference pressure.
    with pytest.raises(CatalogCompileError, match="explicit source_activity"):
        condensation_evaluator.evaluate(1100.0)
    with pytest.raises(CatalogCompileError, match="explicit source_activity"):
        condensation_evaluator.evaluate(1100.0, pO2_bar=1.0e-4)
    with pytest.raises(CatalogCompileError, match="explicit intrinsic_melt"):
        condensation_evaluator.evaluate(1100.0, source_activity=0.25)


def test_activity_dependent_model_requires_explicit_activity_declaration() -> None:
    payload = _reaction_fixture()
    reaction = payload["families"]["potassium_test_family"][
        "physical_properties"
    ]["species"]["K"]["source_reactions"][0]
    reaction.pop("activity_input")

    with pytest.raises(CatalogCompileError, match="silent a=1 is forbidden"):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("missing_exponent", "implicit a=1 is forbidden"),
        ("null_exponent", "implicit a=1 is forbidden"),
        ("blank_exponent", "implicit a=1 is forbidden"),
        ("missing_semantics", "activity_semantics"),
        ("unknown_model", "unsupported by catalog channel evaluation"),
        ("wrong_component", "is not a selected-reaction reactant"),
    ],
)
def test_activity_contract_identity_mutations_fail_compile(
    mutation: str, match: str
) -> None:
    payload = _reaction_fixture()
    species = payload["families"]["potassium_test_family"][
        "physical_properties"
    ]["species"]["K"]
    model = species["pressure_models"][0]
    activity_input = species["source_reactions"][0]["activity_input"]
    if mutation == "missing_exponent":
        model.pop("activity_exponent")
    elif mutation == "null_exponent":
        model["activity_exponent"] = None
    elif mutation == "blank_exponent":
        model["activity_exponent"] = ""
    elif mutation == "missing_semantics":
        model.pop("activity_semantics")
    elif mutation == "unknown_model":
        activity_input["activity_model"] = "nonsense_unvalidated"
    else:
        activity_input["component_id"] = "DefinitelyNotAReactant"

    with pytest.raises(CatalogCompileError, match=match):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


def test_b1_oxide_row_requires_activity_for_condensation_without_antoine() -> None:
    payload = _reaction_fixture()
    family = payload["families"]["potassium_test_family"]
    family["code_metadata"]["compatibility_projection"] = "oxide_vapors"
    provider = BuiltinVaporPressureProvider(payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"K2O": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=826.85,
        pressure_bar=1.0e-6,
        fO2_log=-4.0,
        control_inputs={"pO2_bar": 1.0e-4, "intrinsic_fO2_log": -4.0},
    )

    result = provider.dispatch(request)
    diagnostic = result.diagnostic or {}
    assert diagnostic["vapor_pressures_Pa"]["K"] > 0.0
    assert diagnostic["vapor_pressure_numerator_provenance"]["K"][
        "P_reference_model_Pa"
    ] > 0.0
    assert _species_has_antoine_data("K", vapor_pressure_data=payload)
    pressure_pa, refused = _try_antoine_psat_pa(
        "K", 1100.0, vapor_pressure_data=payload
    )
    assert refused is True
    assert pressure_pa is None

    model = CondensationModel(
        CondensationTrain.create_default(),
        vapor_pressure_data=payload,
        wall_temperature_C=400.0,
    )
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        pipe_diameter_m=0.12,
        carrier_gas="O2",
        species_partial_pressures_mbar={"K": 1.0},
        stage_area_m2_by_stage={
            str(stage.stage_number): 1.0 for stage in model.train.stages
        },
    )
    melt = MeltState()
    melt.temperature_C = 826.85
    route = model.route(
        EvaporationFlux(species_kg_hr={"K": 1.0}, total_kg_hr=1.0),
        melt,
    )
    # A source-reaction pressure is not a wall saturation curve. Refuse that
    # capture quantity while preserving the independently evaluated source.
    k_refusal = route.condensation_refusals_by_species.get("K")
    assert k_refusal is not None
    assert k_refusal.get("status") == "refused"
    authority = route.condensation_authority_by_species["K"]
    assert authority["status"] == "missing"
    assert authority["authoritative_for_condensation"] is False
    assert k_refusal["upstream_authority_status"] == "missing"
    assert authority["stage_condensed_mass_kg_hr"] == 0.0
    assert any(item["eta"] is None and item["refusal_type"] == "WallSaturationPressureRefusal"
               for item in k_refusal["stage_outcomes"] if item["status"] == "refused")
    assert "K" not in route.wall_deposit_by_species
    assert route.remaining_by_species["K"] == 1.0
    assert not route.retained_in_source_by_species
    assert route.remaining_by_species["K"] + authority[
        "stage_condensed_mass_kg_hr"
    ] == pytest.approx(1.0)


def test_metals_projection_reference_evaluation_declares_neutral_inputs() -> None:
    payload = _reaction_fixture()
    provider = BuiltinVaporPressureProvider(payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"K2O": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=826.85,
        pressure_bar=1.0e-6,
        fO2_log=-4.0,
        control_inputs={"pO2_bar": 1.0e-4, "intrinsic_fO2_log": -4.0},
    )

    result = provider.dispatch(request)
    diagnostic = result.diagnostic or {}
    assert diagnostic["vapor_pressures_Pa"]["K"] > 0.0


def test_config_bundle_retains_compiler_capability_for_b1(
    tmp_path: Path,
) -> None:
    path = tmp_path / "vapor_pressures.yaml"
    path.write_text(yaml.safe_dump(_reaction_fixture()))
    bundle = load_config_bundle(DATA_DIR, vapor_pressures_path=path)

    catalog_payload = bundle.vapor_pressures.catalog_payload
    assert catalog_payload["schema_version"] == 2
    assert _species_has_antoine_data(
        "K", vapor_pressure_data=catalog_payload
    )
    pressure_pa, refused = _try_antoine_psat_pa(
        "K", 1100.0, vapor_pressure_data=catalog_payload
    )
    assert refused is True
    assert pressure_pa is None

    sim = PyrolysisSimulator(
        InternalAnalyticalBackend(),
        bundle.setpoints,
        bundle.feedstocks,
        bundle.vapor_pressures,
        materials=bundle.materials,
    )
    assert sim.vapour_rail_catalog is not None
    assert sim.vapour_rail_catalog.evaluator_for_hot_train(
        "K"
    ) is sim.vapour_rail_catalog.evaluator_for_hot_train("K")


def test_anti_cliff_continuation_is_status_bearing_physical_reciprocal_T() -> None:
    """Out-of-domain continues with a physical 1/T (van 't Hoff) estimate.

    Rationale (t-538 / b-145 class): the prior attenuated linear-T slope
    invented multi-dex low-T pressure. Anti-cliff intent is preserved
    (nonzero, continuous from the domain edge, status-bearing OOR mark);
    the *value* is the family-keyed physical continuation — for this
    tabulated_equilibrium reference, the linear-in-1/T chord through the
    two edge cells.
    """
    evaluator = compile_vapour_rail_catalog(_reaction_fixture()).evaluator_for("K")
    endpoint = evaluator.evaluate(
        1200.0, source_activity=1.0, pO2_bar=1.0
    ).pressure_pa
    beyond = evaluator.evaluate(1300.0, source_activity=1.0, pO2_bar=1.0)
    below = evaluator.evaluate(900.0, source_activity=1.0, pO2_bar=1.0)

    assert beyond.out_of_range is True
    assert beyond.status == OUT_OF_RANGE_STATUS
    assert beyond.acquisition_flag == "acquire:test:K"
    # Anti-cliff: never silent zero; continuous at the edge.
    assert beyond.pressure_pa > 0.0
    assert endpoint > 0.0
    assert below.pressure_pa > 0.0
    assert below.out_of_range is True

    # Premise: tabulated edge cells (1000 K, 1 Pa) and (1200 K, 100 Pa)
    # define a unique linear-in-1/T line. Algebra:
    #   log10 P(T) = log10 P0 + (log10 P1 − log10 P0)
    #                · (1/T − 1/T0) / (1/T1 − 1/T0)
    # Unit Pa. Sanity: at T=T0/T1 the line recovers the cell pressures;
    # at T=1300 K (above) and T=900 K (below) the OOR path matches.
    t0, p0 = 1000.0, 1.0
    t1, p1 = 1200.0, 100.0
    log0, log1 = math.log10(p0), math.log10(p1)
    inv0, inv1 = 1.0 / t0, 1.0 / t1

    def expected_log10(T: float) -> float:
        return log0 + (log1 - log0) * ((1.0 / T) - inv0) / (inv1 - inv0)

    # Outer activity/pO2 factors are unity at a=1, pO2=1 bar with the
    # fixture's exponents, so pressure_pa is the reference continuation.
    assert math.log10(beyond.pressure_pa) == pytest.approx(
        expected_log10(1300.0), rel=0.0, abs=1.0e-12
    )
    assert math.log10(below.pressure_pa) == pytest.approx(
        expected_log10(900.0), rel=0.0, abs=1.0e-12
    )
    # Edge identity: 1/T continuation at T=Tb recovers the boundary value
    # (anti-cliff; no jump). Finite-diff approach the high edge from above.
    just_above = evaluator.evaluate(
        1200.0 + 1.0e-6, source_activity=1.0, pO2_bar=1.0
    )
    assert just_above.out_of_range is True
    assert math.log10(just_above.pressure_pa) == pytest.approx(
        math.log10(endpoint), abs=1.0e-6
    )


def test_sio_typed_evaluator_applies_oxygen_mass_action_once() -> None:
    evaluator = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml")
    ).evaluator_for("SiO")
    at_reference = evaluator.evaluate(
        1800.0, source_activity=1.0, pO2_bar=1.0e-9
    ).pressure_pa
    oxygen_rich = evaluator.evaluate(
        1800.0, source_activity=1.0, pO2_bar=1.0e-6
    ).pressure_pa

    assert evaluator.pO2_exponent == pytest.approx(-0.5)
    assert oxygen_rich / at_reference == pytest.approx(
        math.sqrt(1.0e-9 / 1.0e-6)
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "extra_stratum",
        "unbalanced",
        "no_reference",
        "missing_routing_field",
        "missing_code_field",
    ],
)
def test_compiler_rejects_ambiguous_or_invalid_schema(mutation: str) -> None:
    payload = deepcopy(_reaction_fixture())
    family = payload["families"]["potassium_test_family"]
    row = family["physical_properties"]["species"]["K"]
    model = row["pressure_models"][0]
    if mutation == "extra_stratum":
        family["runtime"] = {}
    elif mutation == "unbalanced":
        row["source_reactions"][0]["products"][1]["stoichiometry"] = 0.5
    elif mutation == "no_reference":
        model.pop("reference_pressure_model")
    elif mutation == "missing_routing_field":
        family["fiat_routing"].pop("process_or_terminal_destination")
    else:
        family["code_metadata"].pop("source_account")

    with pytest.raises(CatalogCompileError):
        compile_vapour_rail_catalog(payload)


def test_catalog_operating_envelope_no_nonphysical_pressure() -> None:
    """b-148 regression: no hot-train in-domain row yields P > 1e9 Pa.

    Sweep every *hot-train* compiled evaluator over a physical process
    envelope (T band × melt pO2 band × activity). Stage-0-only carriers
    (P-ladder, …) are excluded: they are gated off the hot train and
    their large negative pO2 powers at unit activity are a separate
    Stage-0 envelope question. A failure here means a stoichiometry /
    sign / units defect or an unbounded oxygen mass-action path — the
    class that produced AlO2 ~1e63 Pa in CI full-run dumps.
    """
    from simulator.physical_constants import (
        CATALOG_PHYSICAL_PRESSURE_CEILING_PA,
        MELT_DISSOCIATION_PO2_MAX_BAR,
    )

    catalog = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml"), emit_u0_request_rules=False
    )
    temperatures_K = (1400.0, 1600.0, 1800.0, 2000.0, 2200.0)
    # Process-representative melt pO2 band (inside the physical envelope).
    pO2_bars = (1.0e-12, 1.0e-9, 1.0e-6, 1.0e-3, 1.0, 10.0)
    activities = (1.0e-4, 0.01, 0.1, 1.0)
    ceiling = CATALOG_PHYSICAL_PRESSURE_CEILING_PA
    offenders: list[str] = []
    assert MELT_DISSOCIATION_PO2_MAX_BAR >= 10.0

    for species_id, species in catalog.species.items():
        evaluator = species.evaluator
        if evaluator is None:
            continue
        hot = str(
            getattr(species.code_metadata, "hot_train_applicability", "") or ""
        )
        if hot in {"stage0_only", "not_applicable"}:
            continue
        for temperature_K in temperatures_K:
            for pO2_bar in pO2_bars:
                for activity in activities:
                    kwargs: dict[str, float] = {}
                    if evaluator.activity_exponent:
                        kwargs["source_activity"] = activity
                    if evaluator.pO2_exponent:
                        kwargs["pO2_bar"] = pO2_bar
                    try:
                        evaluation = evaluator.evaluate(temperature_K, **kwargs)
                    except CatalogCompileError:
                        continue
                    # In-domain only: OOR continuation may be multi-dex and is
                    # already status-bearing (t-538 / b-145). The b-148 class
                    # is non-physical pressure *claiming* a usable value.
                    if evaluation.out_of_range:
                        continue
                    if evaluation.pressure_pa > ceiling:
                        offenders.append(
                            f"{species_id}: T={temperature_K:g} K "
                            f"pO2={pO2_bar:g} bar a={activity:g} "
                            f"P={evaluation.pressure_pa:.3e} Pa "
                            f"pO2_exp={evaluator.pO2_exponent}"
                        )

    assert not offenders, (
        "catalog operating-envelope physical ceiling exceeded "
        f"(>{ceiling:g} Pa in-domain):\n" + "\n".join(offenders[:40])
    )


def test_alo2_extreme_oxygen_is_predicted_and_flagged() -> None:
    """Finite oxygen remains the input even far outside the evaluator band."""

    catalog = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml"), emit_u0_request_rules=False
    )
    evaluator = catalog.evaluator_for("AlO2")
    assert evaluator.pO2_exponent == pytest.approx(0.25)
    assert evaluator.reference_model.physical_composite_ood is True

    # Unit-reference sanity: physical composite at a=1, pO2_ref=1 bar.
    unit = evaluator.evaluate(2000.0, source_activity=1.0, pO2_bar=1.0)
    assert unit.pressure_pa < 1.0e-3
    assert unit.pressure_pa > 0.0

    # Al2O3(l) + 1/2 O2(g) -> 2 AlO2(g) gives P_AlO2 proportional to
    # pO2**(1/4) at fixed T/activity. From 100 to 1e300 bar, the dimensionless
    # oxygen ratio is 1e298, hence 298/4 = 74.5 pressure decades. The same
    # expression continues through the band edge; the notice limits evidence.
    exploded = evaluator.evaluate(
        1800.0 + 273.15, source_activity=0.1, pO2_bar=1.0e300
    )
    capped = evaluator.evaluate(
        1800.0 + 273.15, source_activity=0.1, pO2_bar=100.0
    )
    assert math.isfinite(exploded.pressure_pa)
    assert math.log10(exploded.pressure_pa / capped.pressure_pa) == pytest.approx(74.5)
    notice = exploded.extrapolation_notice
    assert notice["reason"] == "pO2_outside_evaluator_band"
    assert notice["pO2_bar_used"] == 1e300
    assert notice["certified_band"]["pO2_bar"] == (1e-30, 100.0)
    assert notice["authority_level"] == "extrapolated"
    assert notice["was_clamped"] is False
    assert capped.extrapolation_notice is None


def test_physical_melt_dissociation_pO2_bar_clamps_sentinel() -> None:
    from engines.builtin.vapor_pressure import physical_melt_dissociation_pO2_bar
    from simulator.physical_constants import (
        MELT_DISSOCIATION_PO2_MAX_BAR,
        MELT_DISSOCIATION_PO2_MIN_BAR,
    )

    p, clamped = physical_melt_dissociation_pO2_bar(300.0)
    assert clamped is True
    assert p == MELT_DISSOCIATION_PO2_MAX_BAR

    p, clamped = physical_melt_dissociation_pO2_bar(-9.0)
    assert clamped is False
    assert p == pytest.approx(1.0e-9)

    p, clamped = physical_melt_dissociation_pO2_bar(-400.0)
    assert clamped is True
    assert p == MELT_DISSOCIATION_PO2_MIN_BAR


def test_physical_melt_dissociation_pO2_bar_inf_uses_sign_aware_envelope() -> None:
    """SC-170 C1(a): ±inf are envelope outliers; the log's sign chooses the edge.

    The sign-blind `return MAX_BAR` at the isfinite gate preempted the
    sign-aware form ten lines below, mapping -inf (infinitely reducing)
    onto the most oxidizing edge. The file already wrote the correct
    expression; this test pins that it is reachable.
    """
    from engines.builtin.vapor_pressure import physical_melt_dissociation_pO2_bar
    from simulator.physical_constants import (
        MELT_DISSOCIATION_PO2_MAX_BAR,
        MELT_DISSOCIATION_PO2_MIN_BAR,
    )

    p, clamped = physical_melt_dissociation_pO2_bar(float("-inf"))
    assert clamped is True
    assert p == MELT_DISSOCIATION_PO2_MIN_BAR

    p, clamped = physical_melt_dissociation_pO2_bar(float("inf"))
    assert clamped is True
    assert p == MELT_DISSOCIATION_PO2_MAX_BAR


def test_physical_melt_dissociation_pO2_bar_refuses_nan_before_envelope() -> None:
    """SC-170 C1(b): nan is missing input and must refuse, not pick an edge.

    nan < 0 is False, so the sign-aware inf mapping would still send nan
    to MAX_BAR. That is a doctrine call: missing input is not an envelope
    outlier. Fe-free melts never reach the Kress91 raw-controls guard.
    """
    from engines.builtin.vapor_pressure import (
        VaporPressureComputationError,
        physical_melt_dissociation_pO2_bar,
    )

    with pytest.raises(VaporPressureComputationError, match="finite"):
        physical_melt_dissociation_pO2_bar(float("nan"))

    provider = BuiltinVaporPressureProvider(_yaml("vapor_pressures.yaml"))
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {
                    "SiO2": 1.0,
                    "Na2O": 0.05,
                    "MgO": 0.1,
                }
            },
            species_formula_registry={},
        ),
        temperature_C=1700.0,
        pressure_bar=1e-9,
        control_inputs={
            "pO2_bar": 1e-9,
            "intrinsic_fO2_log": float("nan"),
        },
    )
    with pytest.raises(VaporPressureComputationError, match="finite"):
        provider.dispatch(request)


def test_na_composites_base_matches_lh_monatomic_and_pins() -> None:
    """b-151: Na2/Na2O_gas must track monatomic L&H Pref (not retired pseudo).

    Premise: composite base_reference_pressure_model is the monatomic
    unit-activity Pref; activity is applied once at runtime. The retired
    VapoRock pseudo_psat (A=5.18586 / B=11127.434869 / C=1000) was an
    activity-folded effective pressure — restoring it reopens dual-attribution.
    Algebra: r_v ∝ r_base^ν_Na; unit-activity probes pin the post-fix surface.
    Unit Pa. Sanity: base coeffs byte-match monatomic Na; pin file points exist.
    """
    catalog = compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"))
    pins = _yaml("vapour_rail_validation_pins.yaml")
    na_ref = catalog.species["Na"].evaluator.reference_model.coefficients
    retired = {"A": 5.18586, "B": 11127.434869, "C": 1000.0}
    lh = {"A": 11.342243, "B": 12140.316409, "C": -163.701}

    assert na_ref["A"] == pytest.approx(lh["A"])
    assert na_ref["B"] == pytest.approx(lh["B"])
    assert na_ref["C"] == pytest.approx(lh["C"])

    for species_id in ("Na2", "Na2O_gas"):
        # Source YAML: composite base_reference must equal monatomic L&H Pref.
        row = None
        for family in _yaml("vapor_pressures.yaml")["families"].values():
            spp = (family.get("physical_properties") or {}).get("species") or {}
            if species_id in spp:
                row = spp[species_id]
                break
        assert row is not None
        model = row["pressure_models"][0]
        base = model["base_reference_pressure_model"]["coefficients"]
        assert base["A"] == pytest.approx(lh["A"])
        assert base["B"] == pytest.approx(lh["B"])
        assert base["C"] == pytest.approx(lh["C"])
        assert base["A"] != pytest.approx(retired["A"])

        probe = pins["species"][species_id]["validations"]["structural"][
            "unit_activity_probe"
        ]
        assert probe["activity"] == pytest.approx(1.0)
        assert probe["pO2_bar"] == pytest.approx(1.0)
        for point in probe["points"]:
            live = catalog.species[species_id].evaluator.evaluate(
                float(point["T_K"]),
                source_activity=1.0,
                pO2_bar=1.0,
            ).pressure_pa
            # Relative tolerance absorbs float/path noise; pins are honest
            # current-state values from the b-151 catalog probe, not tuned.
            assert live == pytest.approx(
                float(point["pinned_pressure_Pa"]), rel=1.0e-6, abs=0.0
            )


def test_nested_scalar_alpha_citation_cannot_bypass_vaporock_denial() -> None:
    payload = _yaml("vapor_pressures.yaml")
    alpha = payload["families"]["metals_na_family"]["vaporisation_coefficients"][
        "evaporation_alpha"
    ]
    alpha["value"] = {
        "form": "scalar",
        "value": 0.5,
        "citation": "VapoRock fitted alpha",
    }

    with pytest.raises(
        CatalogCompileError,
        match=r"evaporation_alpha\.value\.citation:.*VapoRock",
    ):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


@pytest.mark.parametrize(
    "pO2_bar",
    [math.nan, math.inf, 0.0, -1.0, "bad"],
)
def test_degenerate_pO2_evaluate_raises_catalog_compile_error(pO2_bar) -> None:
    evaluator = compile_vapour_rail_catalog(
        _yaml("vapor_pressures.yaml"), emit_u0_request_rules=False
    ).evaluator_for("AlO2")

    with pytest.raises(CatalogCompileError):
        evaluator.evaluate(1800.0, source_activity=1.0, pO2_bar=pO2_bar)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("activity_exponent", "bad"),
        ("pO2_exponent", []),
        ("reference_pressure_Pa", "bad"),
    ],
)
def test_malformed_catalog_numerics_raise_catalog_compile_error(
    field, value
) -> None:
    payload = _yaml("vapor_pressures.yaml")
    payload["families"]["oxide_vapors_alo2_family"]["physical_properties"][
        "species"
    ]["AlO2"]["pressure_models"][0][field] = value

    with pytest.raises(CatalogCompileError, match=field):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


@pytest.mark.parametrize(
    "anchor_refs",
    [[None], [""], ["   "], [1], [None, "kems-001"]],
)
def test_validated_row_rejects_junk_anchor_refs(anchor_refs) -> None:
    payload = _yaml("vapor_pressures.yaml")
    payload["families"]["metals_na_family"]["physical_properties"]["species"][
        "Na"
    ]["validation"] = {
        "status": "validated",
        "anchor_refs": list(anchor_refs),
    }

    with pytest.raises(
        CatalogCompileError,
        match=r"validation\.anchor_refs",
    ):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)


@pytest.mark.parametrize(('species_id', 'temperature_K'), [
    ('CrO', 199.), ('SiO2_gas', 199.), ('MnO_gas', 900.),
])
def test_composite_constituent_domain_uses_flagged_continuation(species_id, temperature_K):
    catalog = compile_vapour_rail_catalog(yaml.safe_load((DATA_DIR / 'vapor_pressures.yaml').read_text()))
    evaluator = catalog.species[species_id].evaluator
    result = evaluator.evaluate(temperature_K, source_activity=1., pO2_bar=1.)
    assert result.pressure_pa > 0.
    assert result.out_of_range
    notice = result.extrapolation_notice
    assert 'outside domain' in notice['reason']
    assert notice['authority_level'] == 'extrapolated'
    assert notice['certified_band']['temperature_K'] == evaluator.valid_temperature_K


@pytest.mark.parametrize("species_id,expected_hex", [
    ("CrO", "0x1.779fd6a9b87c6p-15"),
    ("SiO2_gas", "0x1.df74e85d7b664p-10"),
    ("MnO_gas", "0x1.1b126f54b6035p-10"),
])
def test_composite_direct_pressure_refactor_pin(species_id, expected_hex):
    # Executable 3d11c8fc6 output; refactor identity, not a physical anchor.
    catalog = compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"))
    result = catalog.species[species_id].evaluator.evaluate(
        1800.0, source_activity=1.0, pO2_bar=1.0,
    )
    assert result.pressure_pa.hex() == expected_hex


@pytest.mark.parametrize("species_id,boundary_K", [
    ("CrO", 300.0), ("CrO", 20000.0),
    ("SiO2_gas", 300.0), ("SiO2_gas", 6000.0),
    ("MnO_gas", 1000.0), ("MnO_gas", 3000.0),
])
def test_composite_constituent_boundary_is_continuous(species_id, boundary_K):
    catalog = compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"))
    evaluator = catalog.species[species_id].evaluator
    below, above = (
        evaluator.evaluate(t, source_activity=1.0, pO2_bar=1.0).pressure_pa
        for t in (boundary_K - 1e-5, boundary_K + 1e-5)
    )
    # A coverage boundary is not a phase change: compare the two public
    # values independently of the continuation helper or its chosen slope.
    assert below > 0.0 and above > 0.0
    assert math.log10(below) == pytest.approx(math.log10(above), abs=1e-4, rel=0)


@pytest.mark.parametrize("species_id,temperature_K", [
    ("CrO", 500.0), ("CrO", 5000.0),
    ("SiO2_gas", 500.0), ("SiO2_gas", 5000.0),
    ("MnO_gas", 1100.0), ("MnO_gas", 2900.0),
])
def test_composite_keeps_direct_values_within_constituent_support(
    species_id, temperature_K,
):
    catalog = compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"))
    evaluator = catalog.species[species_id].evaluator
    result = evaluator.evaluate(temperature_K, source_activity=1.0, pO2_bar=1.0)
    assert math.log10(result.pressure_pa) == pytest.approx(
        evaluator.reference_model.log10_pressure(temperature_K)
    )


@pytest.mark.parametrize("species_id,temperature_K", [
    ("CrO", 199.0), ("CrO", 20001.0),
    ("SiO2_gas", 199.0), ("SiO2_gas", 6001.0),
    ("MnO_gas", 900.0), ("MnO_gas", 3001.0),
])
def test_composite_constituent_continuation_reaches_typed_shadow(
    species_id, temperature_K,
):
    catalog = compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"))
    species = catalog.species[species_id]
    declaration = species.source_reaction_activity
    activity = SourceReactionActivity(
        component_id=declaration.component_id,
        value=1.0,
        ln_value=0.0,
        ln_band=(-0.2, 0.2),
        verdict=ActivityVerdictKind.STATUS_BEARING_VALUE,
        bound_direction=None,
        reason="explicit_test_activity",
        standard_state=declaration.standard_state,
        phase_assemblage_ref="test:liquid_melt",
        chemical_potential_ref="test:mu",
        state_fingerprint="state:test",
        solve_group_id=None,
        provider="test",
    )
    evaluator = species.evaluator
    scalar = evaluator.evaluate(temperature_K, source_activity=1.0, pO2_bar=1.0)
    shadow = evaluator.evaluate_typed_shadow(
        temperature_K,
        activity=activity,
        pO2_bar=1.0,
        expected_component_id=declaration.component_id,
        expected_standard_state=declaration.standard_state,
        expected_state_fingerprint="state:test",
    )
    assert shadow["status"] == "shadow_only_no_behavior_authority"
    assert shadow["out_of_range"]
    assert shadow["extrapolation_notice"] == [scalar.extrapolation_notice]
    minimum_positive_pa = math.nextafter(0.0, math.inf)
    if scalar.pressure_pa == minimum_positive_pa:
        # The scalar projection floors at IEEE-754's minimum; ln space
        # retains the finite estimate below that numerical endpoint.
        assert math.isfinite(shadow["ln_pressure_Pa"])
        assert shadow["ln_pressure_Pa"] < math.log(minimum_positive_pa)
    else:
        assert shadow["ln_pressure_Pa"] == pytest.approx(math.log(scalar.pressure_pa))
    assert shadow["ln_pressure_band_offsets"] == pytest.approx(
        (-0.2 * evaluator.activity_exponent, 0.2 * evaluator.activity_exponent)
    )


def test_composite_continuation_still_refuses_missing_activity():
    catalog = compile_vapour_rail_catalog(yaml.safe_load((DATA_DIR / 'vapor_pressures.yaml').read_text()))
    with pytest.raises(CatalogCompileError, match='explicit source_activity'):
        catalog.species['CrO'].evaluator.evaluate(199., pO2_bar=1.)


def test_legacy_view_refuses_non_mapping_payload_but_allows_empty_family():
    with pytest.raises(CatalogCompileError, match="vapour catalog root must be a mapping"):
        vapor_pressure_legacy_view(None)

    payload = _reaction_fixture()
    payload["families"]["potassium_test_family"]["physical_properties"][
        "species"
    ] = {}
    catalog = compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    assert catalog.species == {}
    assert isinstance(vapor_pressure_legacy_view(payload), dict)


@pytest.mark.parametrize("evaluator_family", ["antoine", "tabulated_equilibrium"])
@pytest.mark.parametrize(
    "exponent_state",
    ["missing", "null", "blank"],
)
def test_source_reaction_activity_family_requires_explicit_exponent(
    evaluator_family: str, exponent_state: str
) -> None:
    payload = _reaction_fixture()
    family = payload["families"]["potassium_test_family"]
    model = family["physical_properties"]["species"]["K"]["pressure_models"][0]
    model["evaluator_family"] = evaluator_family
    model["fit_target"] = evaluator_family
    model.pop("reference_pressure_model")
    if exponent_state == "missing":
        model.pop("activity_exponent")
    else:
        model["activity_exponent"] = None if exponent_state == "null" else ""
    if evaluator_family == "antoine":
        model["coefficients"] = {"A": 10.0, "B": 10000.0, "C": 0.0}
    else:
        model["points"] = [
            {"temperature_K": 1000.0, "pressure_Pa": 1.0},
            {"temperature_K": 1200.0, "pressure_Pa": 100.0},
        ]
    # Source-reaction semantics activates the generic exponent-bearing
    # pressure path; omission must not route it through the exponent-zero path.
    family["code_metadata"]["source_account"] = "process.stage0_volatile_feed"

    with pytest.raises(CatalogCompileError, match="implicit a=1 is forbidden"):
        compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
