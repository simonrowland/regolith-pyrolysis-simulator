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


def _yaml_numeric_leaf_tokens(raw: bytes) -> dict[str, tuple[str, str]]:
    """Map every numeric YAML value leaf to its tag and original token text."""
    from yaml.nodes import MappingNode, ScalarNode, SequenceNode

    text = raw.decode("utf-8")
    root = yaml.compose(text)
    assert root is not None
    leaves: dict[str, tuple[str, str]] = {}

    def visit(node, path: str) -> None:
        if isinstance(node, MappingNode):
            for key_node, value_node in node.value:
                key = str(key_node.value)
                visit(value_node, f"{path}.{key}" if path else key)
        elif isinstance(node, SequenceNode):
            for index, child in enumerate(node.value):
                visit(child, f"{path}[{index}]")
        elif isinstance(node, ScalarNode) and node.tag in {
            "tag:yaml.org,2002:int",
            "tag:yaml.org,2002:float",
        }:
            token = text[node.start_mark.index : node.end_mark.index]
            leaves[path] = (node.tag, token)

    visit(root, "")
    return leaves


def _catalog_pressure_grid(catalog) -> dict[tuple[str, str], str]:
    pressures: dict[tuple[str, str], str] = {}
    for species_id, species in catalog.species.items():
        evaluator = species.evaluator
        if evaluator is None:
            continue
        low, high = species.valid_temperature_K
        for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
            temperature_K = float(low + (high - low) * fraction)
            pressure = evaluator.evaluate(
                temperature_K,
                source_activity=1.0,
                pO2_bar=1.0,
            ).pressure_pa
            pressures[(species_id, temperature_K.hex())] = pressure.hex()
    return pressures


def _catalog_source_classifications(payload, catalog) -> dict[tuple[str, str, str], str]:
    from engines.builtin.vapor_pressure import (
        vapor_pressure_antoine_coefficients,
        vapor_pressure_source_label,
    )

    legacy = vapor_pressure_legacy_view(payload)
    classifications: dict[tuple[str, str, str], str] = {}
    for group_id, group in legacy.items():
        if not isinstance(group, dict):
            continue
        for species_id, row in group.items():
            if not isinstance(row, dict) or species_id not in catalog.species:
                continue
            species = catalog.species[species_id]
            if species.evaluator is None:
                continue
            low, high = species.valid_temperature_K
            for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
                temperature_K = float(low + (high - low) * fraction)
                _, coefficient_block = vapor_pressure_antoine_coefficients(
                    row,
                    temperature_K,
                )
                classifications[(group_id, species_id, temperature_K.hex())] = (
                    vapor_pressure_source_label(
                        "builtin_authoritative",
                        row,
                        coefficient_block=coefficient_block,
                        temperature_K=temperature_K,
                    )
                )
    return classifications


def test_chunk4_metadata_preserves_every_numeric_catalog_leaf() -> None:
    root = Path(__file__).resolve().parents[1]
    parent_raw = _git_show_catalog_at_revision(root, "ea3a00eb55")
    assert parent_raw is not None, "chunk-4 parent catalog must be available"
    candidate_raw = (DATA_DIR / "vapor_pressures.yaml").read_bytes()

    before = _yaml_numeric_leaf_tokens(parent_raw)
    after = _yaml_numeric_leaf_tokens(candidate_raw)
    differences = [
        (path, before.get(path), after.get(path))
        for path in sorted(before.keys() | after.keys())
        if before.get(path) != after.get(path)
    ]
    assert not differences, f"numeric YAML leaf tokens changed: {differences[:10]}"


def test_chunk4_parent_candidate_classification_and_pressure_parity() -> None:
    root = Path(__file__).resolve().parents[1]
    parent_raw = _git_show_catalog_at_revision(root, "ea3a00eb55")
    assert parent_raw is not None, "chunk-4 parent catalog must be available"
    candidate_raw = (DATA_DIR / "vapor_pressures.yaml").read_bytes()
    parent_payload = yaml.safe_load(parent_raw)
    candidate_payload = yaml.safe_load(candidate_raw)

    parent_catalog = compile_vapour_rail_catalog(
        parent_payload,
        emit_u0_request_rules=False,
    )
    candidate_catalog = compile_vapour_rail_catalog(
        candidate_payload,
        emit_u0_request_rules=False,
    )

    assert _catalog_source_classifications(parent_payload, parent_catalog) == (
        _catalog_source_classifications(candidate_payload, candidate_catalog)
    )
    assert _catalog_pressure_grid(parent_catalog) == _catalog_pressure_grid(
        candidate_catalog
    )


def _assert_cited_disclosure_loci_match_structured_repository_records(
    only_rows: set[tuple[str, str]] | None = None,
) -> None:
    """A cited file must contain the named locus for a related species."""
    import json
    import math

    root = Path(__file__).resolve().parents[1]
    payload = _yaml("vapor_pressures.yaml")
    failures = []
    repository_source_cache = {}
    repository_source_index_cache = {}
    evidence_kinds = {
        "external_validation_anchor",
        "thermochemical_table",
        "model_scope",
        "sidecar_surface",
        "context",
    }
    value_id_species = {
        ("docs/chemistry-provenance.yaml", "Fe_pure_antoine"): "Fe",
    }

    from simulator.reference_data.janaf import ELEMENT_SYMBOLS
    from tools.vp_cea_ingest import _canonical_gas_id

    class SpeciesIdentityError(ValueError):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    field_phase_tokens = {
        "g": "g",
        "gas": "g",
        "ideal_gas": "g",
        "l": "l",
        "liquid": "l",
        "condensed_liquid": "l",
        "cr": "cr",
        "crystalline": "cr",
        "crystal": "cr",
        "s": "s",
        "solid": "s",
        "condensed_solid": "s",
        "condensed": "condensed",
        "cr,l": "cr,l",
    }
    suffix_phase_tokens = field_phase_tokens

    def charge_field_identity(value):
        if isinstance(value, bool):
            raise SpeciesIdentityError("malformed charge field")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value:
            sign = value[0] if value[0] in "+-" else ""
            digits = value[1:] if sign else value
            if (digits and all("0" <= char <= "9" for char in digits)) or (
                sign and not digits
            ):
                magnitude = int(digits) if digits else 1
                return -magnitude if sign == "-" else magnitude
        raise SpeciesIdentityError("malformed charge field")

    def phase_field_identity(value):
        if not isinstance(value, str) or value not in field_phase_tokens:
            raise SpeciesIdentityError("malformed phase field")
        return field_phase_tokens[value]

    def merge_species_identities(identities):
        identities = [identity for identity in identities if identity is not None]
        if not identities:
            return None
        compositions = {identity[0] for identity in identities}
        charges = {identity[1] for identity in identities}
        phases = {identity[2] for identity in identities if identity[2] is not None}
        if len(compositions) != 1 or len(charges) != 1 or len(phases) > 1:
            return None
        return (
            next(iter(compositions)),
            next(iter(charges)),
            next(iter(phases), None),
        )

    def canonical_species(label, charge_fields=(), phase_fields=()):
        """Strictly parse aliases into one Hill composition, charge, and phase."""
        if not isinstance(label, str) or not label:
            raise SpeciesIdentityError("malformed species label")
        aliases = label.split("/")
        if any(not alias.strip() for alias in aliases):
            raise SpeciesIdentityError("empty formula alias")

        field_charge = charge_fields[0] if charge_fields else None
        field_phase = phase_fields[0] if phase_fields else None
        identities = []

        def scan_formula(formula):
            index = 0

            def consume_count(position, *, required=False):
                start = position
                while position < len(formula) and "0" <= formula[position] <= "9":
                    position += 1
                if required and start == position:
                    raise SpeciesIdentityError("malformed species label")
                return position, int(formula[start:position]) if start != position else 1

            def scan_group(nested):
                nonlocal index
                counts = {}
                while index < len(formula):
                    char = formula[index]
                    if char == ")":
                        if not nested:
                            raise SpeciesIdentityError("malformed species label")
                        return counts
                    if char == "(":
                        index += 1
                        group_counts = scan_group(True)
                        if not group_counts or index >= len(formula) or formula[index] != ")":
                            raise SpeciesIdentityError("malformed species label")
                        index += 1
                        index, multiplier = consume_count(index, required=True)
                        for element, count in group_counts.items():
                            counts[element] = counts.get(element, 0) + count * multiplier
                        continue
                    if "A" <= char <= "Z":
                        element = char
                        index += 1
                        if index < len(formula) and "a" <= formula[index] <= "z":
                            element += formula[index]
                            index += 1
                        if element not in ELEMENT_SYMBOLS:
                            raise SpeciesIdentityError("malformed species label")
                        index, count = consume_count(index)
                        counts[element] = counts.get(element, 0) + count
                        continue
                    raise SpeciesIdentityError("malformed species label")
                if nested:
                    raise SpeciesIdentityError("malformed species label")
                return counts

            counts = scan_group(False)
            if not counts or index != len(formula):
                raise SpeciesIdentityError("malformed species label")
            if "C" in counts:
                order = ["C"] + (["H"] if "H" in counts else [])
                order.extend(sorted(set(counts) - set(order)))
            else:
                order = sorted(counts)
            return tuple((element, counts[element]) for element in order)

        for alias in aliases:
            body = alias.strip()
            if any(char.isspace() for char in body):
                raise SpeciesIdentityError("malformed species label")
            suffix_phase = None
            if body.endswith(")"):
                open_index = body.rfind("(")
                if open_index >= 0:
                    suffix_token = body[open_index + 1 : -1]
                    suffix_phase = suffix_phase_tokens.get(suffix_token)
                    if suffix_phase is not None:
                        body = body[:open_index]

            sign_index = max(body.rfind("+"), body.rfind("-"))
            embedded_charge = None
            if sign_index >= 0:
                sign = body[sign_index]
                magnitude_text = body[sign_index + 1 :]
                if any("0" > char or char > "9" for char in magnitude_text):
                    raise SpeciesIdentityError("malformed species label")
                magnitude = int(magnitude_text) if magnitude_text else 1
                embedded_charge = -magnitude if sign == "-" else magnitude
                body = body[:sign_index]

            if embedded_charge is not None and field_charge is not None:
                if embedded_charge != field_charge:
                    raise SpeciesIdentityError("conflicting charge fields")
            if suffix_phase is not None and field_phase is not None:
                if suffix_phase != field_phase:
                    raise SpeciesIdentityError("conflicting phase fields")

            identity_charge = (
                embedded_charge if embedded_charge is not None else field_charge
            )
            if identity_charge is None:
                identity_charge = 0
            identity_phase = suffix_phase if suffix_phase is not None else field_phase
            identities.append(
                (scan_formula(body), identity_charge, identity_phase)
            )

        merged = merge_species_identities(identities)
        if merged is None:
            raise SpeciesIdentityError("chemically inconsistent formula aliases")
        return merged

    cea_phase_suffix_options = {
        "I": {"condensed"},
        "I'": {"condensed"},
        "I-y": {"condensed"},
        "II": {"condensed"},
        "II-r": {"condensed"},
        "III": {"condensed"},
        "III,II": {"condensed"},
        "IV": {"condensed"},
        "V": {"condensed"},
        "L": {"l"},
        "a": {"s", "condensed"},
        "a'": {"condensed"},
        "a-qz": {"condensed"},
        "an": {"condensed"},
        "b": {"s", "condensed"},
        "b-crt": {"condensed"},
        "b-qz": {"condensed"},
        "c": {"s", "condensed"},
        "cr": {"s"},
        "crI": {"condensed"},
        "crII": {"condensed"},
        "d": {"s"},
        "gr": {"condensed"},
    }
    for phase_token, phase_identity in suffix_phase_tokens.items():
        cea_phase_suffix_options.setdefault(phase_token, {phase_identity})
        if phase_token.isalpha():
            cea_phase_suffix_options.setdefault(
                phase_token.upper(), {phase_identity}
            )

    def cea_formula_candidates(formula):
        """Return strict formula parses for CEA's uppercase element spelling."""
        from functools import lru_cache

        if not isinstance(formula, str) or not formula:
            raise SpeciesIdentityError("malformed CEA species name")

        @lru_cache(maxsize=None)
        def parse_sequence(position):
            if position == len(formula) or formula[position] == ")":
                return (("", position),)

            results = []
            if formula[position] == "(":
                for group, close_position in parse_sequence(position + 1):
                    if close_position >= len(formula) or formula[close_position] != ")":
                        continue
                    count_position = close_position + 1
                    count_start = count_position
                    while (
                        count_position < len(formula)
                        and "0" <= formula[count_position] <= "9"
                    ):
                        count_position += 1
                    if count_start == count_position:
                        continue
                    suffix = formula[count_start:count_position]
                    for tail, end_position in parse_sequence(count_position):
                        results.append((f"({group}){suffix}{tail}", end_position))
            elif "A" <= formula[position] <= "Z":
                for symbol in ELEMENT_SYMBOLS:
                    spelling = formula[position : position + len(symbol)]
                    if spelling != symbol and spelling != symbol.upper():
                        continue
                    count_position = position + len(symbol)
                    count_start = count_position
                    while (
                        count_position < len(formula)
                        and "0" <= formula[count_position] <= "9"
                    ):
                        count_position += 1
                    count = formula[count_start:count_position]
                    for tail, end_position in parse_sequence(count_position):
                        results.append((f"{symbol}{count}{tail}", end_position))
            return tuple(results)

        return {
            normalized
            for normalized, end_position in parse_sequence(0)
            if end_position == len(formula)
        }

    def canonical_cea_species(label, formula_label, charge_fields=(), phase_fields=()):
        """Parse a CEA name and require its chemistry to match its formula field."""
        if not isinstance(label, str) or not label:
            raise SpeciesIdentityError("malformed species label")
        field_charges = [charge_field_identity(value) for value in charge_fields]
        field_phases = [phase_field_identity(value) for value in phase_fields]
        expected = canonical_species(formula_label, field_charges, field_phases)
        body = label
        cea_phase = None
        if body.endswith(")") and "(" in body:
            suffix = body.rsplit("(", 1)[1][:-1]
            if suffix in cea_phase_suffix_options:
                body = body[: body.rfind("(")]
                allowed_phases = cea_phase_suffix_options[suffix]
                if expected[2] is not None:
                    if expected[2] not in allowed_phases:
                        raise SpeciesIdentityError(
                            f"CEA phase suffix {suffix!r} does not match phase "
                            f"{expected[2]!r} in {sorted(allowed_phases)!r}"
                        )
                    cea_phase = expected[2]
                elif len(allowed_phases) == 1:
                    cea_phase = next(iter(allowed_phases))
                else:
                    raise SpeciesIdentityError("ambiguous CEA phase suffix")

        sign_index = max(body.rfind("+"), body.rfind("-"))
        cea_charge = None
        if sign_index >= 0:
            sign = body[sign_index]
            magnitude_text = body[sign_index + 1 :]
            if any(not ("0" <= char <= "9") for char in magnitude_text):
                raise SpeciesIdentityError("malformed species label: CEA charge suffix")
            magnitude = int(magnitude_text) if magnitude_text else 1
            cea_charge = -magnitude if sign == "-" else magnitude
            body = body[:sign_index]

        if len(set(field_charges)) > 1 or (
            cea_charge is not None
            and field_charges
            and cea_charge != field_charges[0]
        ):
            raise SpeciesIdentityError("conflicting charge fields")
        if cea_charge is not None:
            effective_charges = [cea_charge]
        else:
            effective_charges = field_charges
        effective_phases = list(field_phases)
        if cea_phase is not None:
            effective_phases.append(cea_phase)

        candidate_formulas = cea_formula_candidates(body)
        if not candidate_formulas:
            raise SpeciesIdentityError("malformed species label")
        # Prefer the parse with fewer two-letter symbols: CO is C + O, and SIO is S + I + O;
        # equal alternatives stay ambiguous.
        least_case_adjustment = min(
            sum(char.islower() for char in candidate)
            for candidate in candidate_formulas
        )
        candidate_formulas = {
            candidate
            for candidate in candidate_formulas
            if sum(char.islower() for char in candidate) == least_case_adjustment
        }
        if len(candidate_formulas) != 1:
            raise SpeciesIdentityError("ambiguous CEA species name")
        matching = set()
        for candidate_formula in candidate_formulas:
            try:
                candidate = canonical_species(
                    candidate_formula,
                    effective_charges,
                    effective_phases,
                )
            except SpeciesIdentityError:
                continue
            if candidate == expected:
                matching.add(candidate)
        if len(matching) != 1:
            raise SpeciesIdentityError(
                "CEA name does not canonically match values.formula "
                "(inconsistent CEA identity)"
            )
        return next(iter(matching))

    def identity_matches_any(identity, candidates):
        if identity is None or not isinstance(identity, tuple):
            return False
        return any(
            identity[0] == candidate[0]
            and identity[1] == candidate[1]
            and (
                identity[2] is None
                or candidate[2] is None
                or identity[2] == candidate[2]
            )
            for candidate in candidates
        )

    def neutral_gas_identities_matching(identities, candidates):
        return {
            candidate
            for candidate in candidates
            if any(
                identity[1] == 0
                and identity[2] == "g"
                and identity_matches_any(identity, {candidate})
                for identity in identities
            )
        }

    def is_janaf_compilation_source(repository_source):
        return (
            repository_source.startswith("data/literature/compilations/janaf/")
            or repository_source.startswith(
                "data/literature/observations-v2/compilations-janaf/"
            )
        )

    def source_identity_grammar(repository_source):
        if repository_source == "data/literature/extracts/nasa-cea-thermo.yaml":
            return "cea"
        if is_janaf_compilation_source(repository_source) or repository_source in {
            "data/literature/extracts/janaf-4th.yaml",
            "data/literature/extracts-v2/janaf-4th.yaml",
        }:
            return "janaf"
        return "strict"

    def collect_species_identity(
        repository_source,
        *,
        storage_key=None,
        record=None,
        observation=None,
        index_entry=None,
        table_values=None,
    ):
        """Collect and compare every species label using its source's grammar."""
        grammar = source_identity_grammar(repository_source)
        record = record if isinstance(record, dict) else {}
        observation = observation if isinstance(observation, dict) else {}
        values = observation.get("values", {})
        values = values if isinstance(values, dict) else {}
        locator = observation.get("locator", {})
        locator = locator if isinstance(locator, dict) else {}
        index_entry = index_entry if isinstance(index_entry, dict) else {}
        table_values = table_values if isinstance(table_values, dict) else {}

        species_fields = {
            "cea_name",
            "formula",
            "formula_as_published",
            "formula_label",
            "formula_normalised",
            "formula_normalized",
            "gas_species",
            "record_name",
            "species",
            "species_formula",
            "species_name",
        }
        identity_labels = []

        def collect_fields(mapping, *, include_record=False):
            for field, value in mapping.items():
                normalized_field = field.lower() if isinstance(field, str) else ""
                if not (
                    normalized_field in species_fields
                    or normalized_field.endswith("_formula")
                    or normalized_field.endswith("_species")
                    or (include_record and normalized_field == "record")
                ):
                    continue
                if isinstance(value, str):
                    identity_labels.append((field, value))
                elif isinstance(value, list):
                    if not value:
                        raise SpeciesIdentityError(
                            f"empty species identity field {field!r}"
                        )
                    identity_labels.extend((field, item) for item in value)
                else:
                    raise SpeciesIdentityError(
                        f"malformed species identity field {field!r}"
                    )

        if storage_key is not None:
            if not isinstance(storage_key, str) or not storage_key:
                raise SpeciesIdentityError("malformed species storage key")
            identity_labels.append(("storage_key", storage_key))
        collect_fields(record)
        collect_fields(observation)
        collect_fields(values)
        collect_fields(locator, include_record=grammar == "cea")
        collect_fields(index_entry)
        collect_fields(table_values)

        charge_fields = []
        phase_fields = []
        for mapping in (record, observation, values, locator, index_entry, table_values):
            if "charge" in mapping:
                charge_fields.append(charge_field_identity(mapping["charge"]))
            for field in ("phase", "state"):
                if field in mapping:
                    phase_fields.append(phase_field_identity(mapping[field]))
        if len(set(charge_fields)) > 1:
            raise SpeciesIdentityError("conflicting charge fields")
        if len(set(phase_fields)) > 1:
            raise SpeciesIdentityError("conflicting phase fields")

        if grammar == "cea":
            if storage_key is None:
                raise SpeciesIdentityError("missing required CEA storage key")
            formula = values.get("formula")
            cea_name = values.get("cea_name")
            locator_name = locator.get("record")
            if not isinstance(formula, str) or not formula:
                raise SpeciesIdentityError("missing required CEA values.formula")
            if not isinstance(cea_name, str) or not cea_name:
                raise SpeciesIdentityError("missing required CEA values.cea_name")
            if not isinstance(locator_name, str) or not locator_name:
                raise SpeciesIdentityError("missing required CEA locator.record")
            if storage_key == _canonical_gas_id(cea_name):
                # The CEA producer encodes its source name into this storage key.
                identity_labels = [
                    (field, label)
                    for field, label in identity_labels
                    if field != "storage_key"
                ]
                identity_labels.append(("storage_key", cea_name))

        if not identity_labels:
            raise SpeciesIdentityError("missing species identity")
        parse = canonical_species
        if grammar == "cea":
            parse = lambda label, charges, phases: canonical_cea_species(
                label, formula, charges, phases
            )
        identities = [
            parse(label, charge_fields, phase_fields)
            for _field, label in identity_labels
        ]
        identity = merge_species_identities(identities)
        if identity is None:
            raise SpeciesIdentityError("chemically inconsistent species identities")
        return identity

    def row_related_species_names(row):
        names = {row.get("parent_oxide")}
        for model in row.get("pressure_models", []):
            thermo = model.get("species_thermo", {})
            if isinstance(thermo, dict):
                names.update(thermo)
            reaction = model.get("gas_exchange_reaction", {})
            if isinstance(reaction, dict):
                for side in ("reactants", "products"):
                    names.update(
                        item.get("formula")
                        for item in reaction.get(side, [])
                        if isinstance(item, dict)
                    )
        for reaction in row.get("source_reactions", []):
            if not isinstance(reaction, dict):
                continue
            for side in ("reactants", "products"):
                names.update(
                    item.get("formula")
                    for item in reaction.get(side, [])
                    if isinstance(item, dict)
                )
        return {name for name in names if isinstance(name, str) and name}

    def related_species_identities(names):
        identities = set()
        for name in names:
            try:
                identity = canonical_species(name)
            except SpeciesIdentityError:
                continue
            else:
                identities.add(identity)
        return identities

    def canonical_catalog_row_identity(species_id, row):
        """Require the row key and formula to parse to one vapor species."""
        if not isinstance(species_id, str) or not species_id:
            raise SpeciesIdentityError("malformed catalog row species id")
        formula = row.get("formula")
        if not isinstance(formula, str) or not formula:
            raise SpeciesIdentityError("missing catalog row formula")
        charge_fields = (
            [charge_field_identity(row["charge"])] if "charge" in row else []
        )
        phase_fields = [
            phase_field_identity(row[field])
            for field in ("phase", "state")
            if field in row
        ]

        try:
            key_identity = canonical_species(species_id, charge_fields, phase_fields)
        except SpeciesIdentityError as original_error:
            # Current catalog keys use these explicit storage suffixes for gas rows.
            for suffix in ("_association_gas", "_gas"):
                if species_id.endswith(suffix):
                    key_identity = canonical_species(
                        f"{species_id[:-len(suffix)]}(g)",
                        charge_fields,
                        phase_fields,
                    )
                    break
            else:
                raise original_error
        formula_identity = canonical_species(formula, charge_fields, phase_fields)
        identity = merge_species_identities((key_identity, formula_identity))
        if identity is None:
            raise SpeciesIdentityError(
                "catalog row key and formula have inconsistent species identities"
            )
        return identity

    def catalog_row_identity_candidates():
        identities = []
        for family in payload.get("families", {}).values():
            if not isinstance(family, dict):
                continue
            species_rows = family.get("physical_properties", {}).get("species", {})
            if not isinstance(species_rows, dict):
                continue
            for species_id, row in species_rows.items():
                if not isinstance(row, dict):
                    continue
                try:
                    identities.append(
                        canonical_catalog_row_identity(species_id, row)
                    )
                except SpeciesIdentityError:
                    continue
        return identities

    catalog_identity_candidates = catalog_row_identity_candidates()

    def validate_base_vapor_references(row):
        models = row.get("pressure_models", [])
        if not isinstance(models, list):
            raise SpeciesIdentityError("malformed catalog pressure_models")
        base_references = {}
        for model in models:
            if not isinstance(model, dict) or "base_vapor_formula" not in model:
                continue
            formula = model["base_vapor_formula"]
            base_identity = canonical_species(formula)
            reaction = model.get("gas_exchange_reaction", {})
            reaction_labels = []
            if isinstance(reaction, dict):
                for side in ("reactants", "products"):
                    items = reaction.get(side, [])
                    if isinstance(items, list):
                        reaction_labels.extend(
                            item.get("formula")
                            for item in items
                            if isinstance(item, dict)
                        )
            reaction_identities = [
                canonical_species(label) for label in reaction_labels
            ]
            catalog_match = identity_matches_any(
                base_identity, catalog_identity_candidates
            )
            reaction_match = identity_matches_any(base_identity, reaction_identities)
            if not reaction_match:
                if not catalog_match:
                    raise SpeciesIdentityError(
                        f"base vapor formula {formula!r} has no matching catalog row "
                        "or selected gas-exchange reaction species"
                    )
                raise SpeciesIdentityError(
                    f"base vapor formula {formula!r} is absent from the selected "
                    "gas-exchange reaction"
                )
            base_references[base_identity] = formula
        return base_references

    def source_species_records(source, repository_source):
        records = source.get("species", {})
        if not isinstance(records, dict):
            return {}
        indexed = {}
        for record_name, record in records.items():
            if not isinstance(record, dict):
                continue
            observations = record.get("observations", [])
            indexed_observations = {}
            if isinstance(observations, list):
                for observation in observations:
                    if (
                        not isinstance(observation, dict)
                        or not isinstance(observation.get("observation_id"), str)
                    ):
                        continue
                    values = observation.get("values", {})
                    if not isinstance(values, dict):
                        values = {}
                    try:
                        observation_identity = collect_species_identity(
                            repository_source,
                            storage_key=record_name,
                            record=record,
                            observation=observation,
                        )
                        observation_identity_consistent = True
                        observation_identity_error = None
                        identities = {observation_identity}
                    except SpeciesIdentityError as exc:
                        observation_identity_consistent = False
                        observation_identity_error = exc.reason
                        identities = set()
                    indexed_observations[observation["observation_id"]] = {
                        "type": observation.get("type"),
                        "values": values,
                        "identities": identities,
                        "identity_consistent": observation_identity_consistent,
                        "identity_error": observation_identity_error,
                    }
            record_observation_identities = [
                next(iter(observation["identities"]))
                for observation in indexed_observations.values()
                if observation["identity_consistent"] and observation["identities"]
            ]
            record_identity = merge_species_identities(record_observation_identities)
            record_identity_consistent = (
                bool(indexed_observations)
                and all(
                    observation["identity_consistent"]
                    for observation in indexed_observations.values()
                )
                and record_identity is not None
            )
            record_identity_error = (
                next(
                    (
                        observation["identity_error"]
                        for observation in indexed_observations.values()
                        if not observation["identity_consistent"]
                    ),
                    "source record has inconsistent species identities",
                )
                if not record_identity_consistent
                else None
            )
            indexed[record_name] = {
                "identities": {record_identity} if record_identity is not None else set(),
                "identity_consistent": record_identity_consistent,
                "identity_error": record_identity_error,
                "observations": indexed_observations,
            }
        return indexed

    def source_observation_id_counts(source):
        counts = {}
        records = source.get("species", {})
        if not isinstance(records, dict):
            return counts
        for record in records.values():
            if not isinstance(record, dict):
                continue
            observations = record.get("observations", [])
            if not isinstance(observations, list):
                continue
            for observation in observations:
                if not isinstance(observation, dict):
                    continue
                observation_id = observation.get("observation_id")
                if isinstance(observation_id, str) and observation_id:
                    counts[observation_id] = counts.get(observation_id, 0) + 1
        return counts

    def source_table_ids(source, repository_source):
        tables = {}
        table = source.get("table")
        if isinstance(table, dict) and isinstance(table.get("table_id"), str):
            index_entry = table.get("index_entry", {})
            try:
                if is_janaf_compilation_source(repository_source) and (
                    not isinstance(index_entry, dict)
                    or not isinstance(index_entry.get("formula"), str)
                    or not index_entry["formula"]
                    or not isinstance(index_entry.get("state"), str)
                    or not index_entry["state"]
                ):
                    raise SpeciesIdentityError(
                        "missing required JANAF table index identity (formula and state)"
                    )
                identity = collect_species_identity(
                    repository_source,
                    record=table,
                    index_entry=index_entry,
                    table_values=table.get("values"),
                )
                identities = {identity}
                identity_consistent = True
                identity_error = None
            except SpeciesIdentityError as exc:
                identities = set()
                identity_consistent = False
                identity_error = exc.reason
            charge = (
                charge_field_identity(index_entry["charge"])
                if isinstance(index_entry, dict) and "charge" in index_entry
                else None
            )
            tables[table["table_id"]] = {
                "identities": identities,
                "identity_consistent": identity_consistent,
                "identity_error": identity_error,
                "charge": charge,
                "thermochemical": has_thermochemical_content(
                    table.get("values"),
                    repository_source,
                ),
            }
        return tables

    def source_value_ids(source):
        values = source.get("values", [])
        if not isinstance(values, list):
            return {}
        return {
            value["id"]: value
            for value in values
            if isinstance(value, dict) and isinstance(value.get("id"), str)
        }

    def has_thermochemical_content(value, repository_source):
        def finite_number(item):
            return (
                isinstance(item, (int, float))
                and not isinstance(item, bool)
                and math.isfinite(item)
            )

        def finite_cell(item):
            return isinstance(item, dict) and finite_number(item.get("value"))

        def ordered_bounds(segment):
            return (
                isinstance(segment, dict)
                and finite_number(segment.get("T_min_K"))
                and finite_number(segment.get("T_max_K"))
                and segment["T_min_K"] < segment["T_max_K"]
            )

        def has_nasa_cea_segments(segments):
            return isinstance(segments, list) and bool(segments) and all(
                ordered_bounds(segment)
                and isinstance(segment.get("a_coefficients"), list)
                and len(segment["a_coefficients"]) == 7
                and all(finite_number(item) for item in segment["a_coefficients"])
                and finite_number(segment.get("b1"))
                and finite_number(segment.get("b2"))
                for segment in segments
            )

        def has_janaf_compilation_rows(rows):
            return isinstance(rows, list) and any(
                isinstance(row, dict)
                and finite_cell(row.get("temperature"))
                and any(
                    finite_cell(row.get(key))
                    for key in (
                        "formation_gibbs_energy",
                        "log10_formation_equilibrium_constant",
                    )
                )
                for row in rows
            )

        grammar = source_identity_grammar(repository_source)
        if grammar == "cea":
            return isinstance(value, dict) and has_nasa_cea_segments(
                value.get("segments")
            )
        if grammar == "janaf":
            if isinstance(value, list):
                return has_janaf_compilation_rows(value)
            if not isinstance(value, dict):
                return False
            if "tabulated_delta_fG_kJ_mol" in value:
                rows = value["tabulated_delta_fG_kJ_mol"]
                return isinstance(rows, list) and bool(rows) and all(
                    isinstance(row, dict)
                    and set(row) == {"T_K", "delta_fG"}
                    and finite_number(row.get("T_K"))
                    and finite_number(row.get("delta_fG"))
                    for row in rows
                )
            janaf_extract_anchor_schemas = {
                frozenset(
                    {
                        "table_id",
                        "formula_label",
                        "standard_pressure",
                        "T_K",
                        "delta_fH_298_kJ_mol",
                        "delta_fG_298_kJ_mol",
                        "units_as_published",
                        "S_298_J_molK",
                    }
                ),
                frozenset(
                    {
                        "table_id",
                        "formula_label",
                        "standard_pressure",
                        "T_K",
                        "delta_fH_298_kJ_mol",
                        "delta_fG_298_kJ_mol",
                        "units_as_published",
                        "S_298_J_molK",
                        "uncertainty_flag",
                    }
                ),
                frozenset(
                    {
                        "table_id",
                        "standard_pressure",
                        "T_K",
                        "delta_fH_298_kJ_mol",
                        "delta_fG_298_kJ_mol",
                        "units_as_published",
                        "CODATA_delta_fH_298_kJ_mol",
                        "CODATA_delta_fH_uncertainty_kJ_mol",
                    }
                ),
            }
            is_janaf_extract_anchor = (
                repository_source == "data/literature/extracts/janaf-4th.yaml"
                and frozenset(value) in janaf_extract_anchor_schemas
            )
            is_janaf_table_anchor = (
                repository_source.startswith("data/literature/compilations/janaf/")
                and set(value) == {"formula", "T_K", "delta_fG_298_kJ_mol"}
            )
            return (
                (is_janaf_extract_anchor or is_janaf_table_anchor)
                and finite_number(value.get("T_K"))
                and value["T_K"] == 298.15
                and finite_number(value.get("delta_fG_298_kJ_mol"))
            )
        if (
            repository_source
            == "data/literature/extracts/lamoreaux-hildenbrand-1984.yaml"
            and isinstance(value, dict)
            and value.get("quantity") == "gibbs_energy_function_polynomial_segments"
        ):
            segments = value.get("segments")
            coefficients = ("A", "B_1e3", "C_1e6", "D_1e9")
            return isinstance(segments, list) and bool(segments) and all(
                ordered_bounds(segment)
                and all(finite_number(segment.get(key)) for key in coefficients)
                for segment in segments
            )
        return False

    def is_thermochemical_observation(observation, repository_source):
        return (
            observation.get("type") == "gibbs_table"
            and has_thermochemical_content(
                observation.get("values"),
                repository_source,
            )
        )

    for family_id, family in payload.get("families", {}).items():
        if not isinstance(family, dict):
            continue
        physical = family.get("physical_properties", {})
        species_rows = physical.get("species", {}) if isinstance(physical, dict) else {}
        if not isinstance(species_rows, dict):
            continue
        for species_id, row in species_rows.items():
            if not isinstance(row, dict):
                continue
            if only_rows is not None and (family_id, species_id) not in only_rows:
                continue
            citation = row.get("provenance_disclosure", {}).get("source_citation", {})
            if not isinstance(citation, dict):
                continue
            references = citation.get("references", [])
            if isinstance(references, list):
                for reference in references:
                    if (
                        isinstance(reference, dict)
                        and reference.get("evidence_kind") not in evidence_kinds
                    ):
                        failures.append(
                            f"{family_id}/{species_id}: citation reference has missing or "
                            f"unknown evidence_kind {reference.get('evidence_kind')!r}"
                        )
            if citation.get("status") != "cited":
                continue
            if not references:
                failures.append(f"{family_id}/{species_id}: cited disclosure has no references")
                continue
            row_key = f"{family_id}/{species_id}"
            try:
                row_identity = canonical_catalog_row_identity(species_id, row)
            except SpeciesIdentityError as exc:
                failures.append(
                    f"{row_key}: invalid catalog row species identity ({exc.reason})"
                )
                row_identity = None
            try:
                base_reference_evidence_required = validate_base_vapor_references(row)
            except SpeciesIdentityError as exc:
                failures.append(
                    f"{row_key}: invalid base/reference species identity ({exc.reason})"
                )
                base_reference_evidence_required = {}
            base_reference_evidence_found = set()
            identity_species = {row_identity} if row_identity is not None else set()
            vapor_species = identity_species
            related_species = related_species_identities(
                row_related_species_names(row)
            ) | identity_species
            thermochemical_reference_found = False
            row_gas_locus_found = False
            for reference in references:
                if not isinstance(reference, dict):
                    failures.append(f"{family_id}/{species_id}: malformed citation reference")
                    continue
                evidence_kind = reference.get("evidence_kind")
                is_thermochemical_reference = evidence_kind == "thermochemical_table"
                locus_species = (
                    related_species
                    if evidence_kind in {"context", "thermochemical_table"}
                    else identity_species
                )
                thermochemical_reference_found |= is_thermochemical_reference
                reference_thermochemical_record_found = False
                repository_source = reference.get("repository_source")
                locus = reference.get("locus", {})
                if not isinstance(repository_source, str) or not isinstance(locus, dict):
                    failures.append(f"{row_key}: citation is missing repository_source or locus")
                    continue
                if repository_source not in repository_source_cache:
                    source_path = root / repository_source
                    try:
                        if source_path.suffix == ".json":
                            source = json.loads(
                                source_path.read_text(encoding="utf-8")
                            )
                        elif source_path.suffix in {".yaml", ".yml"}:
                            source = yaml.safe_load(
                                source_path.read_text(encoding="utf-8")
                            )
                        else:
                            raise ValueError("source is not structured YAML or JSON")
                        repository_source_cache[repository_source] = (source, None)
                    except (OSError, ValueError, yaml.YAMLError) as exc:
                        repository_source_cache[repository_source] = (None, str(exc))
                source, source_error = repository_source_cache[repository_source]
                if source_error is not None:
                    failures.append(
                        f"{row_key}: {repository_source}: cannot inspect structured source "
                        f"({source_error})"
                    )
                    continue
                if not isinstance(source, dict):
                    failures.append(f"{row_key}: {repository_source}: source root is not a mapping")
                    continue
                if (
                    source.get("source_id") != reference.get("source_id")
                    and not locus.get("value_ids")
                ):
                    failures.append(
                        f"{row_key}: {repository_source}: source_id "
                        f"{source.get('source_id')!r} does not match "
                        f"{reference.get('source_id')!r}"
                    )
                    continue

                locus_keys = (
                    "observation_ids",
                    "table_ids",
                    "species_records",
                    "value_ids",
                )
                unknown_locus_kinds = set(locus) - set(locus_keys) - {"status"}
                if unknown_locus_kinds:
                    failures.append(
                        f"{row_key}: {repository_source}: unknown locator kind(s) "
                        f"{sorted(unknown_locus_kinds)!r}"
                    )
                locator_values = [locus.get(key, []) for key in locus_keys]
                if locus.get("status") != "known" or not any(locator_values):
                    failures.append(
                        f"{row_key}: {repository_source}: no structured observation, table, or species locus"
                    )
                    continue
                if any(
                    not isinstance(values, list)
                    or not all(isinstance(value, str) and value for value in values)
                    for values in locator_values
                    if values
                ):
                    failures.append(
                        f"{row_key}: {repository_source}: structured loci must be lists of identifiers"
                    )
                    continue

                if repository_source not in repository_source_index_cache:
                    repository_source_index_cache[repository_source] = (
                        source_species_records(source, repository_source),
                        source_table_ids(source, repository_source),
                        source_value_ids(source),
                        source_observation_id_counts(source),
                    )
                records, tables, values, observation_id_counts = (
                    repository_source_index_cache[repository_source]
                )
                row_locus_found = False
                for observation_id in locus.get("observation_ids", []):
                    observation_count = observation_id_counts.get(observation_id, 0)
                    if observation_count != 1:
                        failures.append(
                            f"{row_key}: {repository_source}: observation id "
                            f"{observation_id!r} occurs {observation_count} times; "
                            "expected exactly once"
                        )
                        continue
                    matching_observations = [
                        observation
                        for record in records.values()
                        for found_id, observation in record["observations"].items()
                        if found_id == observation_id
                    ]
                    if not matching_observations:
                        failures.append(
                            f"{row_key}: {repository_source}: observation {observation_id!r} "
                            "is absent or belongs to a different species"
                        )
                    for observation in matching_observations:
                        if not observation["identity_consistent"]:
                            failures.append(
                                f"{row_key}: {repository_source}: observation "
                                f"{observation_id!r} has {observation['identity_error']}"
                            )
                            continue
                        if identity_matches_any(
                            next(iter(observation["identities"]), None), locus_species
                        ):
                            row_locus_found = True
                        else:
                            failures.append(
                                f"{row_key}: {repository_source}: observation "
                                f"{observation_id!r} is absent or belongs to a different species"
                            )
                        if is_thermochemical_reference and is_thermochemical_observation(
                            observation,
                            repository_source,
                        ):
                            reference_thermochemical_record_found = True
                            base_reference_evidence_found.update(
                                neutral_gas_identities_matching(
                                    observation["identities"],
                                    base_reference_evidence_required,
                                )
                            )
                            row_gas_locus_found |= any(
                                identity[1] == 0
                                and identity[2] == "g"
                                and identity_matches_any(identity, vapor_species)
                                for identity in observation["identities"]
                            )
                for table_id in locus.get("table_ids", []):
                    table_species = tables.get(table_id)
                    if table_species is None:
                        failures.append(
                            f"{row_key}: {repository_source}: table {table_id!r} is absent "
                            "from the structured source"
                        )
                    else:
                        table_matches_row = identity_matches_any(
                            next(iter(table_species["identities"]), None),
                            locus_species,
                        )
                        if not table_species["identity_consistent"]:
                            failures.append(
                                f"{row_key}: {repository_source}: table {table_id!r} "
                                "has chemically inconsistent species identities "
                                f"({table_species['identity_error']})"
                            )
                        elif not table_matches_row:
                            if table_species["charge"] not in (None, 0, "0"):
                                failures.append(
                                    f"{row_key}: {repository_source}: table {table_id!r} "
                                    f"is charged (charge={table_species['charge']!r}) and "
                                    "cannot match the neutral row species"
                                )
                            else:
                                failures.append(
                                    f"{row_key}: {repository_source}: table {table_id!r} "
                                    "belongs to neither the row species nor its parent oxide"
                                )
                        else:
                            row_locus_found = True
                        if is_thermochemical_reference and table_species["thermochemical"]:
                            reference_thermochemical_record_found = True
                            base_reference_evidence_found.update(
                                neutral_gas_identities_matching(
                                    table_species["identities"],
                                    base_reference_evidence_required,
                                )
                            )
                            row_gas_locus_found |= (
                                table_matches_row
                                and any(
                                    identity[1] == 0
                                    and identity[2] == "g"
                                    and identity_matches_any(identity, vapor_species)
                                    for identity in table_species["identities"]
                                )
                            )
                for species_record in locus.get("species_records", []):
                    record = records.get(species_record)
                    matching_records = (
                        [(species_record, record)]
                        if record is not None
                        and record["identity_consistent"]
                        and identity_matches_any(
                            next(iter(record["identities"]), None), locus_species
                        )
                        else []
                    )
                    if not matching_records:
                        failures.append(
                            f"{row_key}: {repository_source}: species record "
                            f"{species_record!r} is absent or unrelated"
                        )
                    else:
                        row_locus_found = True
                        for _record_name, record in matching_records:
                            for observation in record["observations"].values():
                                if (
                                    observation["identity_consistent"]
                                    and identity_matches_any(
                                        next(iter(observation["identities"]), None),
                                        locus_species,
                                    )
                                    and is_thermochemical_reference
                                    and is_thermochemical_observation(
                                        observation,
                                        repository_source,
                                    )
                                ):
                                    reference_thermochemical_record_found = True
                                    base_reference_evidence_found.update(
                                        neutral_gas_identities_matching(
                                            observation["identities"],
                                            base_reference_evidence_required,
                                        )
                                    )
                                    row_gas_locus_found |= any(
                                        identity[1] == 0
                                        and identity[2] == "g"
                                        and identity_matches_any(identity, vapor_species)
                                        for identity in observation["identities"]
                                    )
                for value_id in locus.get("value_ids", []):
                    mapped_species = value_id_species.get(
                        (repository_source, value_id)
                    )
                    value_record = values.get(value_id)
                    if mapped_species is None:
                        failures.append(
                            f"{row_key}: {repository_source}: value id {value_id!r} "
                            "has no declared neutral species identity"
                        )
                    elif value_record is None or not identity_matches_any(
                        canonical_species(mapped_species), locus_species
                    ):
                        failures.append(
                            f"{row_key}: {repository_source}: value id {value_id!r} "
                            "is absent or belongs to a different species"
                        )
                    elif value_record.get("chosen", {}).get("ref") != reference.get(
                        "source_id"
                    ):
                        failures.append(
                            f"{row_key}: {repository_source}: value id {value_id!r} "
                            "does not select the cited source"
                        )
                    else:
                        row_locus_found = True
                if (
                    is_thermochemical_reference
                    and not reference_thermochemical_record_found
                ):
                    failures.append(
                        f"{row_key}: {repository_source}: evidence_kind "
                        "thermochemical_table has no structured thermochemical record"
                    )
                if not row_locus_found:
                    failures.append(
                        f"{row_key}: {repository_source}: locus has no record for the row species, "
                        "its parent oxide, or a referenced context species"
                    )
            for identity, formula in base_reference_evidence_required.items():
                if identity not in base_reference_evidence_found:
                    failures.append(
                        f"{row_key}: base vapor formula {formula!r} is not backed by a cited "
                        "structured neutral gas-phase thermochemical record"
                    )
            if not row_gas_locus_found:
                if thermochemical_reference_found:
                    failures.append(
                        f"{family_id}/{species_id}: cited thermochemical set has no "
                        f"neutral gas-phase observation for vapor species [{species_id!r}]"
                    )
                else:
                    failures.append(
                        f"{family_id}/{species_id}: cited disclosure has no qualifying "
                        "neutral thermochemical gas evidence"
                    )

    assert not failures, "cited disclosure loci lack structured source support:\n" + "\n".join(
        f"- {failure}" for failure in failures
    )


def test_cited_disclosure_loci_match_structured_repository_records() -> None:
    _assert_cited_disclosure_loci_match_structured_repository_records()


def test_cited_disclosure_binds_exact_vapor_species_across_cited_set(monkeypatch) -> None:
    original_yaml = _yaml
    metal_rows = (
        ("metals_mg_family", "Mg", "Mg-010", "Mg-005"),
        ("metals_ca_family", "Ca", "Ca-029", "Ca-006"),
    )

    def yaml_with_mutated_citations(wrong_species, wrong_gas_table):
        def mutate(name):
            payload = original_yaml(name)
            if name != "vapor_pressures.yaml":
                return payload

            for family_id, species_id, oxide_table, metal_table in metal_rows:
                table_ids = (
                    [wrong_gas_table]
                    if species_id == wrong_species
                    else [oxide_table, metal_table]
                )
                citation = payload["families"][family_id]["physical_properties"][
                    "species"
                ][species_id]["provenance_disclosure"]["source_citation"]
                citation["status"] = "cited"
                citation["references"] = [
                    {
                        "source_id": "nist-janaf-4th",
                        "evidence_kind": "thermochemical_table",
                        "citation": f"Chase (1998), NIST-JANAF table {table_id}.",
                        "repository_source": (
                            "data/literature/compilations/janaf/tables/"
                            f"{table_id}.yaml"
                        ),
                        "locus": {"status": "known", "table_ids": [table_id]},
                    }
                    for table_id in table_ids
                ]

            naf_citation = payload["families"]["foulant_vapor_naf_family"][
                "physical_properties"
            ]["species"]["NaF"]["provenance_disclosure"]["source_citation"]
            naf_citation["references"][0]["locus"]["observation_ids"] = [
                "cea_NaF(L)_gibbs"
            ]
            return payload

        return mutate

    for wrong_species, wrong_table, accepted_species in (
        ("Mg", "Mg-011", "Ca"),
        ("Ca", "Ca-030", "Mg"),
    ):
        monkeypatch.setattr(
            sys.modules[__name__],
            "_yaml",
            yaml_with_mutated_citations(wrong_species, wrong_table),
        )
        with pytest.raises(AssertionError) as exc_info:
            _assert_cited_disclosure_loci_match_structured_repository_records(
                {
                    ("metals_mg_family", "Mg"),
                    ("metals_ca_family", "Ca"),
                    ("foulant_vapor_naf_family", "NaF"),
                }
            )
        message = str(exc_info.value)
        assert f"metals_{wrong_species.lower()}_family/{wrong_species}:" in message
        assert "foulant_vapor_naf_family/NaF:" in message
        assert f"metals_{accepted_species.lower()}_family/{accepted_species}:" not in message
        assert message.count(
            "no neutral gas-phase observation for vapor species"
        ) >= 2
        assert f"table {wrong_table!r} is absent" not in message
        assert "observation 'cea_NaF(L)_gibbs' is absent" not in message
        assert (
            "foulant_vapor_naf_family/NaF: cited thermochemical set has no "
            "neutral gas-phase observation for vapor species ['NaF']"
        ) in message


@pytest.mark.parametrize(
    ("family_id", "species_id", "table_id"),
    (
        ("metals_mg_family", "Mg", "Mg-006"),
        ("metals_na_family", "Na", "Na-006"),
        ("metals_na_family", "Na", "Na-007"),
        ("metals_si_family", "Si", "Si-006"),
    ),
)
def test_cited_disclosure_rejects_charged_gas_tables(
    monkeypatch, family_id: str, species_id: str, table_id: str
) -> None:
    original_yaml = _yaml

    def yaml_with_charged_table(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"][family_id]["physical_properties"][
            "species"
        ][species_id]["provenance_disclosure"]["source_citation"]
        citation["status"] = "cited"
        citation["references"] = [
            {
                "source_id": "nist-janaf-4th",
                "evidence_kind": "thermochemical_table",
                "citation": f"Chase (1998), NIST-JANAF table {table_id}.",
                "repository_source": (
                    "data/literature/compilations/janaf/tables/"
                    f"{table_id}.yaml"
                ),
                "locus": {"status": "known", "table_ids": [table_id]},
            }
        ]
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_charged_table)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {(family_id, species_id)}
        )

    message = str(exc_info.value)
    row_key = f"{family_id}/{species_id}"
    assert f"{row_key}: data/literature/compilations/janaf/tables/{table_id}.yaml" in message
    assert f"table {table_id!r} is charged" in message
    assert "cannot match the neutral row species" in message
    assert (
        f"{row_key}: cited thermochemical set has no neutral gas-phase observation"
    ) in message


def test_cited_disclosure_excludes_precursor_gas_from_composed_vapor_identity(
    monkeypatch,
) -> None:
    original_yaml = _yaml

    def yaml_with_precursor_gas(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"]["oxide_vapors_mg2_cluster_family"][
            "physical_properties"
        ]["species"]["Mg2"]["provenance_disclosure"]["source_citation"]
        citation["status"] = "cited"
        citation["references"] = [
            {
                "source_id": "nasa-cea-thermo",
                "evidence_kind": "thermochemical_table",
                "citation": "NASA CEA Mg(g) thermochemical record.",
                "repository_source": "data/literature/extracts/nasa-cea-thermo.yaml",
                "locus": {"status": "known", "observation_ids": ["cea_Mg_gibbs"]},
            }
        ]
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_precursor_gas)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("oxide_vapors_mg2_cluster_family", "Mg2")}
        )

    message = str(exc_info.value)
    assert (
        "oxide_vapors_mg2_cluster_family/Mg2: cited thermochemical set has no "
        "neutral gas-phase observation for vapor species ['Mg2']"
    ) in message


def test_cited_disclosure_rejects_misnamed_record_with_mgo_observation(
    monkeypatch,
) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (
        DATA_DIR / "literature/extracts/nasa-cea-thermo.yaml"
    ).resolve()

    def yaml_with_mgo_locus_for_mg(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"]["metals_mg_family"]["physical_properties"][
            "species"
        ]["Mg"]["provenance_disclosure"]["source_citation"]
        citation["status"] = "cited"
        citation["references"] = [
            {
                "source_id": "nasa-cea-thermo",
                "evidence_kind": "thermochemical_table",
                "citation": "NASA CEA MgO(g) thermochemical record.",
                "repository_source": "data/literature/extracts/nasa-cea-thermo.yaml",
                "locus": {"status": "known", "observation_ids": ["cea_MgO_gibbs"]},
            }
        ]
        return payload

    def read_text_with_misnamed_record(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            source["species"]["Mg"] = source["species"].pop("MgO")
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_misnamed_record)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_mgo_locus_for_mg)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_mg_family", "Mg")}
        )

    message = str(exc_info.value)
    assert "metals_mg_family/Mg: cited thermochemical set has no neutral gas-phase" in message
    assert "vapor species ['Mg']" in message


def test_cited_disclosure_accepts_hill_equivalent_phosphorus_aliases(
    monkeypatch,
) -> None:
    original_yaml = _yaml
    phosphorus_alias_rows = (
        ("phosphorus_PO_family", "PO", "janaf_PO_298_anchors"),
        ("phosphorus_PO2_family", "PO2", "janaf_PO2_298_anchors"),
        ("phosphorus_P4O6_family", "P4O6", "janaf_P4O6_298_anchors"),
    )

    def yaml_with_janaf_alias_loci(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        for family_id, species_id, observation_id in phosphorus_alias_rows:
            citation = payload["families"][family_id]["physical_properties"][
                "species"
            ][species_id]["provenance_disclosure"]["source_citation"]
            citation["status"] = "cited"
            citation["references"] = [
                {
                    "source_id": "janaf-4th",
                    "evidence_kind": "thermochemical_table",
                    "citation": "JANAF observation with a chemically identical formula label.",
                    "repository_source": "data/literature/extracts/janaf-4th.yaml",
                    "locus": {
                        "status": "known",
                        "observation_ids": [observation_id],
                    },
                }
            ]
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_janaf_alias_loci)
    _assert_cited_disclosure_loci_match_structured_repository_records(
        {
            ("phosphorus_PO_family", "PO"),
            ("phosphorus_PO2_family", "PO2"),
            ("phosphorus_P4O6_family", "P4O6"),
        }
    )


def test_cited_disclosure_rejects_inconsistent_slash_formula_aliases(
    monkeypatch,
) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (DATA_DIR / "literature/extracts/nasa-cea-thermo.yaml").resolve()

    def yaml_with_mg_locus(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"]["metals_mg_family"]["physical_properties"][
            "species"
        ]["Mg"]["provenance_disclosure"]["source_citation"]
        citation["status"] = "cited"
        citation["references"] = [
            {
                "source_id": "nasa-cea-thermo",
                "evidence_kind": "thermochemical_table",
                "citation": "NASA CEA Mg(g) thermochemical record.",
                "repository_source": "data/literature/extracts/nasa-cea-thermo.yaml",
                "locus": {"status": "known", "observation_ids": ["cea_Mg_gibbs"]},
            }
        ]
        return payload

    def read_text_with_inconsistent_aliases(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == "cea_Mg_gibbs"
            )
            observation["values"]["formula"] = "MgO / Mg"
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_inconsistent_aliases)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_mg_locus)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_mg_family", "Mg")}
        )

    assert (
        "metals_mg_family/Mg: data/literature/extracts/nasa-cea-thermo.yaml: "
        "observation 'cea_Mg_gibbs' has chemically inconsistent formula aliases"
    ) in str(exc_info.value)


@pytest.mark.parametrize(
    (
        "case",
        "family_id",
        "species_id",
        "source_id",
        "repository_source",
        "locus_kind",
        "locus_id",
        "label",
        "expected_error",
    ),
    (
        (
            "charged_alias",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg+(g) / Mg",
            "inconsistent",
        ),
        (
            "parenthesized_charge_alias",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg(+) / Mg",
            "malformed species label",
        ),
        (
            "space_before_phase",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg+ (g) / Mg",
            "malformed species label",
        ),
        (
            "braced_charge_alias",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg{+}(g) / Mg",
            "malformed species label",
        ),
        (
            "phase_alias",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg(l) / Mg(g)",
            "conflicting phase fields",
        ),
        (
            "record_alias",
            "phosphorus_PO_family",
            "PO",
            "janaf-4th",
            "data/literature/extracts/janaf-4th.yaml",
            "observation_ids",
            "janaf_PO_298_anchors",
            None,
            "inconsistent",
        ),
        (
            "normalized_formula",
            "metals_mg_family",
            "Mg",
            "nist-janaf-4th",
            "data/literature/compilations/janaf/tables/Mg-011.yaml",
            "table_ids",
            "Mg-011",
            None,
            "inconsistent",
        ),
        (
            "malformed_published_formula",
            "metals_mg_family",
            "Mg",
            "nist-janaf-4th",
            "data/literature/compilations/janaf/tables/Mg-011.yaml",
            "table_ids",
            "Mg-011",
            None,
            "malformed species label",
        ),
        (
            "empty_alias",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            " / ",
            "empty formula alias",
        ),
        (
            "unknown_formula_token",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            "Mg_unknown / Mg",
            "malformed species label",
        ),
        (
            "conflicting_charge_fields",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            None,
            "conflicting charge fields",
        ),
        (
            "conflicting_phase_fields",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            None,
            "conflicting phase fields",
        ),
        (
            "cea_formula_mismatch",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_AL_gibbs",
            "Mg",
            "cea name does not canonically match values.formula",
        ),
        (
            "cea_name_missing_under_mg_key",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_AL_gibbs",
            "Mg",
            "missing required cea values.cea_name",
        ),
        (
            "charged_record_key",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            None,
            "inconsistent",
        ),
        (
            "malformed_record_key",
            "metals_mg_family",
            "Mg",
            "nasa-cea-thermo",
            "data/literature/extracts/nasa-cea-thermo.yaml",
            "observation_ids",
            "cea_Mg_gibbs",
            None,
            "malformed species label",
        ),
    ),
)
def test_cited_disclosure_rejects_noncanonical_species_identities(
    monkeypatch,
    case,
    family_id,
    species_id,
    source_id,
    repository_source,
    locus_kind,
    locus_id,
    label,
    expected_error,
) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (Path(__file__).resolve().parents[1] / repository_source).resolve()

    def yaml_with_mutated_citation(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"][family_id]["physical_properties"][
            "species"
        ][species_id]["provenance_disclosure"]["source_citation"]
        citation["status"] = "cited"
        citation["references"] = [
            {
                "source_id": source_id,
                "evidence_kind": "thermochemical_table",
                "citation": f"Structured thermochemical locus {locus_id}.",
                "repository_source": repository_source,
                "locus": {"status": "known", locus_kind: [locus_id]},
            }
        ]
        return payload

    def read_text_with_mutated_identity(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() != source_path:
            return text

        source = yaml.safe_load(text)
        if case == "record_alias":
            source["species"]["PO / Mg"] = source["species"].pop("PO")
        elif case == "normalized_formula":
            source["table"]["index_entry"]["formula_normalised"] = "Mg"
        elif case == "malformed_published_formula":
            source["table"]["index_entry"]["formula_as_published"] = "Mg{+}(g)"
        elif case in {"charged_record_key", "malformed_record_key"}:
            record_name = "Mg+2" if case == "charged_record_key" else "Mg{+}"
            source["species"][record_name] = source["species"].pop("Mg")
        elif case == "conflicting_charge_fields":
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == locus_id
            )
            source["species"]["Mg"]["charge"] = 1
            observation["charge"] = 2
            observation["values"]["charge"] = 0
        elif case == "conflicting_phase_fields":
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == locus_id
            )
            source["species"]["Mg"]["phase"] = "gas"
            observation["phase"] = "liquid"
            observation["values"]["phase"] = "solid"
        elif case == "cea_formula_mismatch":
            observation = next(
                item
                for item in source["species"]["AL"]["observations"]
                if item["observation_id"] == locus_id
            )
            observation["values"]["formula"] = label
        elif case == "cea_name_missing_under_mg_key":
            source["species"]["Mg"] = source["species"].pop("AL")
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == locus_id
            )
            observation["values"]["formula"] = label
            observation["values"].pop("cea_name")
        else:
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == locus_id
            )
            observation["values"]["formula"] = label
        return yaml.safe_dump(source, sort_keys=False)

    monkeypatch.setattr(Path, "read_text", read_text_with_mutated_identity)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_mutated_citation)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {(family_id, species_id)}
        )

    assert expected_error in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("cea_name", "formula", "accepted", "expected_error"),
    (
        ("CO", "CO", True, None),
        ("NAU", "CO", False, "ambiguous cea species name"),
        (
            "SIO",
            "SiO",
            False,
            "cea name does not canonically match values.formula",
        ),
    ),
)
def test_cea_uppercase_names_use_conventional_case_and_reject_ambiguity(
    monkeypatch, cea_name, formula, accepted, expected_error
) -> None:
    """Prefer parses with fewer two-letter symbols; reject ties and mismatches."""
    original_yaml = _yaml
    original_read_text = Path.read_text
    repository_source = "data/literature/extracts/nasa-cea-thermo.yaml"
    source_path = (DATA_DIR / "literature/extracts/nasa-cea-thermo.yaml").resolve()
    row = "volatile_carbon_oxide_CO_family"

    def yaml_with_co_citation(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            citation = payload["families"][row]["physical_properties"]["species"][
                "CO"
            ]["provenance_disclosure"]["source_citation"]
            citation["status"] = "cited"
            citation["references"] = [
                {
                    "source_id": "nasa-cea-thermo",
                    "evidence_kind": "thermochemical_table",
                    "citation": "NASA CEA CO coefficient record.",
                    "repository_source": repository_source,
                    "locus": {
                        "status": "known",
                        "observation_ids": ["cea_CO_gibbs"],
                    },
                }
            ]
        return payload

    def read_text_with_cea_name(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() != source_path or accepted:
            return text
        source = yaml.safe_load(text)
        record = source["species"].pop("CO")
        observation = record["observations"][0]
        observation["locator"]["record"] = cea_name
        observation["values"]["cea_name"] = cea_name
        observation["values"]["formula"] = formula
        source["species"][cea_name] = record
        return yaml.safe_dump(source, sort_keys=False)

    monkeypatch.setattr(Path, "read_text", read_text_with_cea_name)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_co_citation)
    if accepted:
        _assert_cited_disclosure_loci_match_structured_repository_records({
            (row, "CO")
        })
    else:
        with pytest.raises(AssertionError) as exc_info:
            _assert_cited_disclosure_loci_match_structured_repository_records(
                {(row, "CO")}
            )
        assert expected_error in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("row_key", "formula", "expected_error"),
    (
        ("Na", "Al", "catalog row key and formula have inconsistent species identities"),
        ("Na{+}(g)", "Na", "malformed species label"),
    ),
)
def test_cited_disclosure_rejects_unparseable_or_inconsistent_row_identity(
    monkeypatch, row_key, formula, expected_error
) -> None:
    original_yaml = _yaml
    family_id = "metals_na_family"

    def yaml_with_mutated_row(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            species_rows = payload["families"][family_id]["physical_properties"][
                "species"
            ]
            mutated = species_rows.pop("Na")
            mutated["formula"] = formula
            species_rows[row_key] = mutated
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_mutated_row)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {(family_id, row_key)}
        )
    assert expected_error in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("case", "values"),
    (
        (
            "uncertainty_only",
            {"formula": "Mg", "T_K": 1300.0, "gibbs_uncertainty": 1.0},
        ),
        (
            "page_only_segment",
            {
                "formula": "Mg",
                "evaluator_family": "nasa_cea_9",
                "quantity": "gibbs_energy_function_polynomial_segments",
                "segments": [
                    {"T_min_K": 300.0, "T_max_K": 1000.0, "page": 2}
                ],
            },
        ),
        (
            "single_coefficient",
            {
                "formula": "Mg",
                "evaluator_family": "nasa_cea_9",
                "segments": [
                    {
                        "T_min_K": 300.0,
                        "T_max_K": 1000.0,
                        "a_coefficients": [2.5],
                    }
                ],
            },
        ),
        (
            "nan_quantity",
            {"formula": "Mg", "T_K": 1300.0, "delta_fG": float("nan")},
        ),
        (
            "infinite_quantity",
            {"formula": "Mg", "T_K": 1300.0, "delta_fG": float("inf")},
        ),
        (
            "lowercase_g_only",
            {"formula": "Mg", "T_K": 1300.0, "g": 0.0},
        ),
        (
            "cea_anchor_at_1300_k",
            {"formula": "Mg", "T_K": 1300.0, "delta_fG_298_kJ_mol": 0.0},
        ),
        (
            "unordered_cea_range",
            {
                "formula": "Mg",
                "evaluator_family": "nasa_cea_9",
                "segments": [
                    {
                        "T_min_K": 1300.0,
                        "T_max_K": 1000.0,
                        "a_coefficients": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0],
                        "b1": 8.0,
                        "b2": 9.0,
                    }
                ],
            },
        ),
    ),
)
def test_cited_disclosure_rejects_nonfinite_or_unsupported_thermochemical_data(
    monkeypatch, case, values
) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (DATA_DIR / "literature/extracts/nasa-cea-thermo.yaml").resolve()

    def yaml_with_mg_citation(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            citation = payload["families"]["metals_mg_family"]["physical_properties"][
                "species"
            ]["Mg"]["provenance_disclosure"]["source_citation"]
            citation["status"] = "cited"
            citation["references"] = [
                {
                    "source_id": "nasa-cea-thermo",
                    "evidence_kind": "thermochemical_table",
                    "citation": f"NASA CEA Mg thermochemical mutation: {case}.",
                    "repository_source": (
                        "data/literature/extracts/nasa-cea-thermo.yaml"
                    ),
                    "locus": {
                        "status": "known",
                        "observation_ids": ["cea_Mg_gibbs"],
                    },
                }
            ]
        return payload

    def read_text_with_bad_thermochemical_values(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            observation = next(
                item
                for item in source["species"]["Mg"]["observations"]
                if item["observation_id"] == "cea_Mg_gibbs"
            )
            observation["values"] = values
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_bad_thermochemical_values)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_mg_citation)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_mg_family", "Mg")}
        )

    assert (
        "data/literature/extracts/nasa-cea-thermo.yaml: evidence_kind "
        "thermochemical_table has no structured "
        "thermochemical record"
    ) in str(exc_info.value)


@pytest.mark.parametrize(
    ("temperature", "formula", "has_index_entry", "accepted", "expected_error"),
    (
        (298.15, "Mg", True, True, None),
        (1300.0, "Mg", True, False, "has no structured thermochemical record"),
        (298.15, "Al", True, False, "chemically inconsistent species identities"),
        (
            298.15,
            "Mg(g)",
            False,
            False,
            "missing required JANAF table index identity",
        ),
    ),
)
def test_cited_disclosure_limits_298_k_anchor_to_janaf_298_k(
    monkeypatch, temperature, formula, has_index_entry, accepted, expected_error
) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    repository_source = (
        "data/literature/compilations/janaf/tables/Mg-005.yaml"
    )
    source_path = (DATA_DIR / repository_source.removeprefix("data/")).resolve()

    def yaml_with_janaf_anchor_citation(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            citation = payload["families"]["metals_mg_family"]["physical_properties"][
                "species"
            ]["Mg"]["provenance_disclosure"]["source_citation"]
            citation["status"] = "cited"
            citation["references"] = [
                {
                    "source_id": "nist-janaf-4th",
                    "evidence_kind": "thermochemical_table",
                    "citation": "Chase (1998), NIST-JANAF table Mg-005.",
                    "repository_source": repository_source,
                    "locus": {"status": "known", "table_ids": ["Mg-005"]},
                }
            ]
        return payload

    def read_text_with_janaf_anchor(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            source["table"]["values"] = {
                "formula": formula,
                "T_K": temperature,
                "delta_fG_298_kJ_mol": 0.0,
            }
            if not has_index_entry:
                source["table"].pop("index_entry")
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_janaf_anchor)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_janaf_anchor_citation)
    if accepted:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_mg_family", "Mg")}
        )
    else:
        with pytest.raises(AssertionError) as exc_info:
            _assert_cited_disclosure_loci_match_structured_repository_records(
                {("metals_mg_family", "Mg")}
            )
        assert expected_error in str(exc_info.value)


@pytest.mark.parametrize(
    ("base_vapor_formula", "accepted", "expected_error"),
    (
        ("SiO", True, None),
        ("SiO{+}(g)", False, "malformed species label"),
        (
            "Mg",
            False,
            "is absent from the selected gas-exchange reaction",
        ),
        (
            "Xe",
            False,
            "has no matching catalog row or selected gas-exchange reaction species",
        ),
        (
            "Ne",
            False,
            "has no matching catalog row or selected gas-exchange reaction species",
        ),
    ),
)
def test_cited_disclosure_validates_base_vapor_reference_identity(
    monkeypatch, base_vapor_formula, accepted, expected_error
) -> None:
    original_yaml = _yaml
    family_id = "metals_si_family"
    species_id = "Si"

    def yaml_with_mutated_base_reference(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            row = payload["families"][family_id]["physical_properties"]["species"][
                species_id
            ]
            row["pressure_models"][0]["base_vapor_formula"] = base_vapor_formula
            if base_vapor_formula == "Xe":
                row["pressure_models"][0]["species_thermo"]["Xe"] = {
                    "extract_ref": {
                        "source_id": "nasa-cea-thermo",
                        "observation_id": "cea_Xe_gibbs",
                    }
                }
                for reference in row["provenance_disclosure"]["source_citation"][
                    "references"
                ]:
                    if reference.get("repository_source") == (
                        "data/literature/extracts/nasa-cea-thermo.yaml"
                    ):
                        reference["locus"]["observation_ids"].append(
                            "cea_Xe_gibbs"
                        )
        return payload

    monkeypatch.setattr(
        sys.modules[__name__], "_yaml", yaml_with_mutated_base_reference
    )
    if accepted:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {(family_id, species_id)}
        )
    else:
        with pytest.raises(AssertionError) as exc_info:
            _assert_cited_disclosure_loci_match_structured_repository_records(
                {(family_id, species_id)}
            )
        assert expected_error in str(exc_info.value)


def test_cited_disclosure_accepts_in_row_base_vapor_thermochemistry() -> None:
    _assert_cited_disclosure_loci_match_structured_repository_records(
        {("oxide_vapors_nio_family", "NiO_gas")}
    )


def test_cited_disclosure_requires_thermochemistry_for_in_row_base_vapor(
    monkeypatch,
) -> None:
    original_yaml = _yaml
    family_id = "oxide_vapors_nio_family"
    species_id = "NiO_gas"

    def yaml_without_ni_base_locus(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            references = payload["families"][family_id]["physical_properties"][
                "species"
            ][species_id]["provenance_disclosure"]["source_citation"]["references"]
            for reference in references:
                if reference.get("repository_source") == (
                    "data/literature/extracts/nasa-cea-thermo.yaml"
                ):
                    observation_ids = reference["locus"]["observation_ids"]
                    reference["locus"]["observation_ids"] = [
                        observation_id
                        for observation_id in observation_ids
                        if observation_id != "cea_Ni_gibbs"
                    ]
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_without_ni_base_locus)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {(family_id, species_id)}
        )
    assert "base vapor formula 'Ni' is not backed by a cited structured" in str(
        exc_info.value
    )


def test_cited_disclosure_rejects_duplicate_observation_id(monkeypatch) -> None:
    original_read_text = Path.read_text
    source_path = (DATA_DIR / "literature/extracts/nasa-cea-thermo.yaml").resolve()

    def read_text_with_duplicate_ni_observation(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() != source_path:
            return text
        source = yaml.safe_load(text)
        ni_observations = source["species"]["Ni"]["observations"]
        duplicate = next(
            observation
            for observation in ni_observations
            if observation["observation_id"] == "cea_Ni_gibbs"
        )
        duplicate = yaml.safe_load(yaml.safe_dump(duplicate))
        duplicate["values"]["formula"] = "Al"
        ni_observations.insert(0, duplicate)
        return yaml.safe_dump(source, sort_keys=False)

    monkeypatch.setattr(Path, "read_text", read_text_with_duplicate_ni_observation)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("oxide_vapors_nio_family", "NiO_gas")}
        )
    assert (
        "observation id 'cea_Ni_gibbs' occurs 2 times; expected exactly once"
        in str(exc_info.value)
    )


def test_cited_disclosure_rejects_condensed_only_lamoreaux_na_support(
    monkeypatch,
) -> None:
    original_yaml = _yaml

    def yaml_with_condensed_na_locus(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"]["metals_na_family"]["physical_properties"][
            "species"
        ]["Na"]["provenance_disclosure"]["source_citation"]
        citation["references"][0]["locus"] = {
            "status": "known",
            "observation_ids": ["LH84_Na2O_s_GEF_segments"],
        }
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_condensed_na_locus)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_na_family", "Na")}
        )

    message = str(exc_info.value)
    assert (
        "metals_na_family/Na: cited thermochemical set has no neutral gas-phase "
        "observation for vapor species ['Na']"
    ) in message


def test_cited_disclosure_rejects_fe_context_and_sidecar_as_fit_evidence(
    monkeypatch,
) -> None:
    original_yaml = _yaml

    def yaml_with_fe_marked_cited(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            payload["families"]["metals_fe_family"]["physical_properties"][
                "species"
            ]["Fe"]["provenance_disclosure"]["source_citation"]["status"] = "cited"
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_fe_marked_cited)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_fe_family", "Fe")}
        )

    assert (
        "metals_fe_family/Fe: cited disclosure has no qualifying "
        "neutral thermochemical gas evidence"
    ) in str(exc_info.value)


def test_alO_validation_anchor_without_cea_does_not_support_a_citation(
    monkeypatch,
) -> None:
    original_yaml = _yaml

    def yaml_with_only_alo_measurement(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        citation = payload["families"]["oxide_vapors_alo_family"][
            "physical_properties"
        ]["species"]["AlO"]["provenance_disclosure"]["source_citation"]
        measurement = next(
            reference
            for reference in citation["references"]
            if reference["source_id"] == "kems-022-demaria-1971"
        )
        measurement["evidence_kind"] = "external_validation_anchor"
        citation["status"] = "cited"
        citation["references"] = [measurement]
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_only_alo_measurement)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("oxide_vapors_alo_family", "AlO")}
        )

    message = str(exc_info.value)
    assert (
        "oxide_vapors_alo_family/AlO: cited disclosure has no qualifying "
        "neutral thermochemical gas evidence"
    ) in message


def test_na2cl2_association_citation_is_partial_without_gas_support(
    monkeypatch,
) -> None:
    original_yaml = _yaml
    payload = _yaml("vapor_pressures.yaml")
    citation = payload["families"]["halide_association_Na2Cl2_family"][
        "physical_properties"
    ]["species"]["Na2Cl2"]["provenance_disclosure"]["source_citation"]
    assert citation["status"] == "partial"
    assert [reference["evidence_kind"] for reference in citation["references"]] == [
        "thermochemical_table",
        "context",
    ]
    assert citation["references"][0]["role"] == "association_equilibrium_constant"
    assert citation["references"][1]["role"] == "total_pressure_base"
    assert citation["references"][1]["locus"]["observation_ids"] == [
        "NaCl_normal_boiling_point"
    ]
    assert "not the full total-pressure Antoine fit" in citation["unresolved"]["reason"]

    def yaml_with_na2cl2_cited(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            payload["families"]["halide_association_Na2Cl2_family"][
                "physical_properties"
            ]["species"]["Na2Cl2"]["provenance_disclosure"]["source_citation"][
                "status"
            ] = "cited"
        return payload

    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_na2cl2_cited)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("halide_association_Na2Cl2_family", "Na2Cl2")}
        )

    message = str(exc_info.value)
    assert (
        "halide_association_Na2Cl2_family/Na2Cl2: cited thermochemical set has no "
        "neutral gas-phase observation for vapor species ['Na2Cl2']"
    ) in message
    assert "anchor_Na2Cl2_dimer_partial' is absent" not in message
    assert "NaCl_normal_boiling_point' is absent" not in message


def test_empty_gibbs_stub_does_not_support_cited_gas_pressure(monkeypatch) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (DATA_DIR / "literature/extracts/datz-1961-na2cl2.yaml").resolve()

    def yaml_with_na2cl2_cited(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            payload["families"]["halide_association_Na2Cl2_family"][
                "physical_properties"
            ]["species"]["Na2Cl2"]["provenance_disclosure"]["source_citation"][
                "status"
            ] = "cited"
        return payload

    def read_text_with_empty_gibbs_stub(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            observation = source["species"]["Na2Cl2"]["observations"][0]
            observation["phase"] = "gas"
            observation["values"] = {}
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_empty_gibbs_stub)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_na2cl2_cited)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("halide_association_Na2Cl2_family", "Na2Cl2")}
        )

    message = str(exc_info.value)
    assert (
        "halide_association_Na2Cl2_family/Na2Cl2: "
        "data/literature/extracts/datz-1961-na2cl2.yaml: evidence_kind "
        "thermochemical_table has no structured thermochemical record"
    ) in message
    assert (
        "halide_association_Na2Cl2_family/Na2Cl2: cited thermochemical set has no "
        "neutral gas-phase observation for vapor species ['Na2Cl2']"
    ) in message


def test_cited_disclosure_resolves_value_loci_and_rejects_unknown_locator_kind(
    monkeypatch,
) -> None:
    original_yaml = _yaml

    def yaml_with_value_and_unknown_loci(name):
        payload = original_yaml(name)
        if name != "vapor_pressures.yaml":
            return payload

        fe_citation = payload["families"]["metals_fe_family"]["physical_properties"][
            "species"
        ]["Fe"]["provenance_disclosure"]["source_citation"]
        fe_citation["status"] = "cited"
        ref012 = fe_citation["references"][1]
        ref012["locus"] = {
            "status": "known",
            "value_ids": ["Fe_pure_antoine"],
            "unrecognized_ids": ["Fe_pure_antoine"],
        }
        return payload

    monkeypatch.setattr(
        sys.modules[__name__], "_yaml", yaml_with_value_and_unknown_loci
    )
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_fe_family", "Fe")}
        )

    message = str(exc_info.value)
    assert "unknown locator kind(s) ['unrecognized_ids']" in message
    assert "value id 'Fe_pure_antoine' is absent or belongs to a different species" not in message
    assert "metals_fe_family/Fe: locus has no record" not in message


def test_cited_disclosure_rejects_charged_value_id_for_neutral_fe(monkeypatch) -> None:
    original_yaml = _yaml
    original_read_text = Path.read_text
    source_path = (Path(__file__).resolve().parents[1] / "docs/chemistry-provenance.yaml").resolve()

    def yaml_with_charged_value_id(name):
        payload = original_yaml(name)
        if name == "vapor_pressures.yaml":
            citation = payload["families"]["metals_fe_family"]["physical_properties"][
                "species"
            ]["Fe"]["provenance_disclosure"]["source_citation"]
            citation["status"] = "cited"
            citation["references"][1]["locus"] = {
                "status": "known",
                "value_ids": ["Fe+_pure_antoine"],
            }
        return payload

    def read_text_with_charged_value_id(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path.resolve() == source_path:
            source = yaml.safe_load(text)
            value = next(
                item for item in source["values"] if item["id"] == "Fe_pure_antoine"
            )
            value["id"] = "Fe+_pure_antoine"
            return yaml.safe_dump(source, sort_keys=False)
        return text

    monkeypatch.setattr(Path, "read_text", read_text_with_charged_value_id)
    monkeypatch.setattr(sys.modules[__name__], "_yaml", yaml_with_charged_value_id)
    with pytest.raises(AssertionError) as exc_info:
        _assert_cited_disclosure_loci_match_structured_repository_records(
            {("metals_fe_family", "Fe")}
        )

    assert "value id 'Fe+_pure_antoine' has no declared neutral species identity" in str(
        exc_info.value
    )


def test_shipped_vapor_catalog_has_no_private_review_references() -> None:
    import re

    catalog_text = (DATA_DIR / "vapor_pressures.yaml").read_text(encoding="utf-8")
    assert re.search(r"\bt-\d+\b", catalog_text) is None
    assert re.search(r"\bb-\d+\b", catalog_text) is None
    assert re.search(r"\bd-\d+\b", catalog_text) is None
    assert re.search(
        r"(?i)\b[A-Za-z0-9_.-]*draft[A-Za-z0-9_.-]*\.(?:yaml|yml|json|md)\b",
        catalog_text,
    ) is None
    assert "docs-private" not in catalog_text


def test_chunk4_provenance_metadata_report_rows() -> None:
    """Print the per-live-row audit table and verify repository citations."""
    import re

    root = Path(__file__).resolve().parents[1]
    parent_raw = _git_show_catalog_at_revision(root, "ea3a00eb55")
    assert parent_raw is not None, "chunk-4 parent catalog must be available"
    parent_payload = yaml.safe_load(parent_raw)
    candidate_payload = _yaml("vapor_pressures.yaml")
    candidate_catalog = compile_vapour_rail_catalog(
        candidate_payload,
        emit_u0_request_rules=False,
    )

    def row_map(payload, catalog):
        rows = {}
        for family_id, family in payload["families"].items():
            if not isinstance(family, dict):
                continue
            physical = family.get("physical_properties")
            species_rows = physical.get("species") if isinstance(physical, dict) else None
            if not isinstance(species_rows, dict):
                continue
            for species_id, row in species_rows.items():
                species = catalog.species.get(species_id)
                if (
                    isinstance(row, dict)
                    and species is not None
                    and species.evaluator is not None
                ):
                    rows[(family_id, species_id)] = row
        return rows

    def private_reference_changes(before, after, prefix=""):
        if isinstance(before, dict) and isinstance(after, dict):
            changes = []
            for key in before.keys() & after.keys():
                path = f"{prefix}.{key}" if prefix else str(key)
                changes.extend(private_reference_changes(before[key], after[key], path))
            return changes
        if isinstance(before, list) and isinstance(after, list):
            changes = []
            for index, (old, new) in enumerate(zip(before, after)):
                changes.extend(
                    private_reference_changes(old, new, f"{prefix}[{index}]")
                )
            return changes
        if isinstance(before, str) and isinstance(after, str) and before != after:
            if ("docs-private" in before or re.search(r"\bt-\d+\b", before)) and (
                "docs-private" not in after and re.search(r"\bt-\d+\b", after) is None
            ):
                return [(prefix, before, after)]
        return []

    before_rows = row_map(parent_payload, candidate_catalog)
    after_rows = row_map(candidate_payload, candidate_catalog)
    assert before_rows.keys() == after_rows.keys()
    print("| row | field changed | before → after | source |")
    print("| --- | --- | --- | --- |")
    for row_key in sorted(after_rows):
        family_id, species_id = row_key
        before = before_rows[row_key]
        after = after_rows[row_key]
        disclosure = after.get("provenance_disclosure")
        assert isinstance(disclosure, dict), f"{family_id}/{species_id}: disclosure missing"
        for key in (
            "source_citation",
            "fit_kind",
            "temperature_domain",
            "extrapolation",
            "empirical_or_derived",
        ):
            assert key in disclosure, f"{family_id}/{species_id}: {key} missing"

        citation = disclosure["source_citation"]
        citation_status = citation.get("status")
        references = citation.get("references", [])
        if citation_status in {"cited", "partial"}:
            assert references, f"{family_id}/{species_id}: citation references missing"
            sources = []
            for reference in references:
                repository_source = reference.get("repository_source")
                assert isinstance(repository_source, str)
                sources.append(
                    f"{reference.get('source_id', 'source')} [{repository_source}]"
                )
        else:
            unresolved = citation.get("unresolved", {})
            assert citation_status == "unknown" and unresolved.get("status") == "unknown"
            assert unresolved.get("reason"), (
                f"{family_id}/{species_id}: unknown citation needs a typed reason"
            )
            sources = [f"typed unknown: {unresolved['reason']}"]

        fit = disclosure["fit_kind"]
        domain = disclosure["temperature_domain"]
        extrapolation = disclosure["extrapolation"]
        origin = disclosure["empirical_or_derived"]
        after_text = (
            f"citation={citation_status}; fit={fit.get('status')}:{fit.get('value', fit.get('reason'))}; "
            f"model T={domain.get('model_valid_K')}; source T={domain.get('source_fit_K')}; "
            f"extrapolation={extrapolation.get('compiled_policy')} "
            f"({extrapolation.get('compiled_policy_origin')}); "
            f"status={origin.get('status')}:{origin.get('value', origin.get('reason'))}"
        )
        cleanup = private_reference_changes(before, after)
        fields = "provenance_disclosure"
        before_text = "absent"
        if cleanup:
            fields += "; prior review-reference text"
            before_text += "; " + "; ".join(
                f"{path}={old}" for path, old, _new in cleanup
            )
            after_text += "; " + "; ".join(
                f"{path}={new}" for path, _old, new in cleanup
            )
        print(
            f"| {family_id}/{species_id} | {fields} | {before_text} → {after_text} | "
            f"{'; '.join(sources)} |"
        )
    assert len(after_rows) == sum(
        species.evaluator is not None for species in candidate_catalog.species.values()
    )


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
