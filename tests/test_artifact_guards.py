import ast
import os
import re
from pathlib import Path

import pytest

from simulator.accounting import load_species_formulas, resolve_species_formula


FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS = [
    r"oxygen_cumulative_kg \+=",
    r"O2_vented_cumulative_kg \+=",
    r"train\.stages\[6\].*O2",
    r"stages\[6\]\.collected_kg\['O2'\]",
    r"composition_kg\[[^\]]+\]\s*=",
    r"collected_kg\[[^\]]+\]\s*=",
    r"shuttle_.*inventory_kg\s*-=",
    r"thermite_Mg_inventory_kg\s*-=",
    r"terminal\.oxygen_stored",
    r"terminal\.oxygen_vented_to_vacuum",
]

OXIDE_MASS_TABLE_ALLOWLIST = {
    # Keep the independent REF-001 Kress91 input-conversion reference separate
    # from the runtime formula owner so the anchor can catch mass drift.
    ("tests/test_sulfsat_gate.py", frozenset(
        {"SiO2", "TiO2", "Al2O3", "MnO", "MgO", "CaO", "Na2O", "K2O", "P2O5"}
    )): "published Kress91 input-conversion reference",
    # These precise values construct a package-envelope boundary fixture.
    ("tests/test_openimcc_battery_engine.py", frozenset({"K2O", "Na2O", "SiO2"})): (
        "OpenIMCC packaged-envelope boundary input"
    ),
}


def test_internal_analytical_implementation_has_no_legacy_stub_symbols():
    repo = Path(__file__).parent.parent
    forbidden = {
        "StubBackend",
        "stub_backend_cls",
        "_stub_backend",
        "_stub_equilibrium",
        "_backend_allows_stub_fallback",
    }
    violations = []
    for root in (
        repo / "simulator",
        repo / "engines",
        repo / "openvapour",
        repo / "scripts",
        repo / "web",
    ):
        for path in root.rglob("*.py"):
            relative = path.relative_to(repo).as_posix()
            if relative.startswith("simulator/optimize/"):
                continue
            tree = ast.parse(path.read_text(), filename=relative)
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Name):
                    names.append(node.id)
                elif isinstance(node, ast.Attribute):
                    names.append(node.attr)
                elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    names.append(node.name)
                elif isinstance(node, ast.arg):
                    names.append(node.arg)
                elif isinstance(node, ast.alias):
                    names.extend((node.name, node.asname))
                for name in names:
                    if name in forbidden:
                        violations.append(f"{relative}:{node.lineno}: {name}")

    assert not violations, "\n".join(violations)


def test_production_source_does_not_sniff_the_test_runner():
    repo = Path(__file__).parent.parent
    forbidden = "PYTEST_" + "CURRENT_TEST"
    violations = []
    for root_name in ("simulator", "engines", "openvapour", "tools", "scripts"):
        for path in (repo / root_name).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            try:
                source = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if forbidden in source:
                violations.append(path.relative_to(repo).as_posix())

    assert not violations, "test-runner environment sniffing: " + ", ".join(violations)


def test_simulator_has_no_forbidden_internal_kg_mutations():
    repo = Path(__file__).parent.parent
    violations = _forbidden_internal_kg_mutation_hits(repo / "simulator")
    assert not violations, "\n".join(violations)


def test_composition_projection_has_no_literal_oxide_molar_mass_tables():
    repo = Path(__file__).parent.parent
    projector_callers = (
        "engines/builtin/overhead_gas_equilibrium.py",
        "simulator/core.py",
        "engines/builtin/electrolysis_step.py",
        "benchmarks/melt_activity_benchmark.py",
        "tests/chemistry/test_corpus_anchored_parity.py",
    )
    missing_callers = [
        relative
        for relative in projector_callers
        if "project_oxide_composition" not in (repo / relative).read_text()
    ]
    assert not missing_callers, "composition paths bypass formula projector: " + ", ".join(
        missing_callers
    )

    roots = ("simulator", "engines", "openvapour", "benchmarks", "scripts", "tests")
    violations = []
    for root_name in roots:
        for path in (repo / root_name).rglob("*.py"):
            relative = path.relative_to(repo).as_posix()
            tree = ast.parse(path.read_text(), filename=relative)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Dict) or not _is_oxide_molar_mass_table(node):
                    continue
                if relative == "simulator/accounting/formulas.py":
                    continue
                table_keys = frozenset(
                    key.value for key in node.keys if isinstance(key, ast.Constant)
                )
                if (relative, table_keys) in OXIDE_MASS_TABLE_ALLOWLIST:
                    continue
                violations.append(f"{relative}:{node.lineno}")

    assert not violations, "literal oxide molar-mass tables: " + ", ".join(violations)


def _is_oxide_molar_mass_table(node: ast.Dict) -> bool:
    if not node.keys or any(
        not isinstance(key, ast.Constant) or not isinstance(key.value, str)
        for key in node.keys
    ):
        return False
    entries = list(zip(node.keys, node.values, strict=True))
    for key_node, value_node in entries:
        species = key_node.value
        try:
            formula = resolve_species_formula(species)
            expected_mass = formula.molar_mass_g_per_mol()
        except (TypeError, ValueError):
            return False
        if "O" not in formula.elements or len(formula.elements) < 2:
            return False
        if not isinstance(value_node, ast.Constant) or not isinstance(
            value_node.value, (int, float)
        ):
            return False
        value = float(value_node.value)
        if abs(value - expected_mass) > max(0.01, expected_mass * 0.001):
            return False
    return True


@pytest.mark.parametrize(
    ("literal", "is_mass_table"),
    [
        ('molar_mass = {"SiO2": 60.0843, "MnO": 70.9375}', True),
        ('ordinary = {"SiO2": 50.0, "MnO": 0.2}', False),
    ],
)
def test_oxide_molar_mass_table_guard_uses_contents_not_names(
    literal: str, is_mass_table: bool
) -> None:
    assignment = ast.parse(literal).body[0]
    assert isinstance(assignment, ast.Assign)
    assert isinstance(assignment.value, ast.Dict)
    assert _is_oxide_molar_mass_table(assignment.value) is is_mass_table


def _forbidden_internal_kg_mutation_hits(root: Path) -> list[str]:
    # Scan regular files under the old roots and extensions, skipping only
    # __pycache__ and hidden directories. This intentionally does not emulate
    # ripgrep ignore files: ignored source must not hide from this guard, and
    # selection must not depend on Git metadata. File symlinks are excluded.
    hits = []
    scanned = 0

    def scan_directory(directory: Path) -> None:
        nonlocal scanned
        try:
            entries = os.scandir(directory)
        except OSError as exc:
            raise AssertionError(
                f"could not scan {directory} after {scanned} files: {exc}"
            ) from exc
        with entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name == "__pycache__" or entry.name.startswith("."):
                        continue
                    scan_directory(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                path = Path(entry.path)
                scanned += 1
                try:
                    with path.open(encoding="utf-8", newline="") as source:
                        content = source.read()
                except (OSError, UnicodeError) as exc:
                    raise AssertionError(
                        f"could not read {path} after scanning {scanned} files: {exc}"
                    ) from exc
                for line_number, line in enumerate(content.split("\n"), start=1):
                    if line.endswith("\r"):
                        line = line[:-1]
                    if any(
                        re.search(pattern, line)
                        for pattern in FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS
                    ):
                        hits.append(
                            f"{path.relative_to(root).as_posix()}:{line_number}"
                        )

    try:
        scan_directory(root)
    except OSError as exc:
        raise AssertionError(
            f"could not inspect entries under {root} after {scanned} files: {exc}"
        ) from exc
    assert scanned > 0, f"scanned 0 files under {root}; guard cannot certify an empty scan"
    return sorted(hits)


@pytest.mark.parametrize(
    "source",
    (
        "self.melt.composition_kg['FeO']\f= 0\n",
        "# self.melt.composition_kg['FeO']\u00a0= 0\n",
    ),
    ids=("form-feed", "unicode-space"),
)
def test_forbidden_internal_kg_mutation_scanner_preserves_line_matching(tmp_path, source):
    if "\f" in source:
        compile(source, "planted.py", "exec")
    root = tmp_path / "simulator"
    root.mkdir()
    (root / "planted.py").write_text(source, encoding="utf-8")

    assert _forbidden_internal_kg_mutation_hits(root) == ["planted.py:1"]


def test_forbidden_internal_kg_mutation_scanner_fails_on_missing_root(tmp_path):
    with pytest.raises(AssertionError, match=r"could not scan .* after 0 files"):
        _forbidden_internal_kg_mutation_hits(tmp_path / "missing")


def test_forbidden_internal_kg_mutation_scanner_fails_on_zero_files(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    (root / ".hidden").mkdir()
    (root / "__pycache__").mkdir()

    with pytest.raises(AssertionError, match=r"scanned 0 files"):
        _forbidden_internal_kg_mutation_hits(root)


def test_forbidden_internal_kg_mutation_scanner_reports_unreadable_file(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("chmod 000 is readable when running as root")
    root = tmp_path / "simulator"
    root.mkdir()
    unreadable = root / "unreadable.py"
    unreadable.write_text("safe = True\n", encoding="utf-8")
    unreadable.chmod(0)

    try:
        with pytest.raises(AssertionError, match=r"unreadable\.py.*scanning 1 files"):
            _forbidden_internal_kg_mutation_hits(root)
    finally:
        unreadable.chmod(0o600)


def test_forbidden_internal_kg_mutation_scanner_scans_ignored_regular_files(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    (root / ".ignore").write_text("excluded.py\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (root / "excluded.py").write_text(
        "self.melt.composition_kg['FeO'] = 0\n", encoding="utf-8"
    )
    (root / "ignored.log").write_text(
        "self.melt.composition_kg['FeO'] = 0\n", encoding="utf-8"
    )

    assert _forbidden_internal_kg_mutation_hits(root) == [
        "excluded.py:1",
        "ignored.log:1",
    ]


def test_forbidden_internal_kg_mutation_scanner_skips_file_symlinks(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    target = tmp_path / "outside.py"
    target.write_text("self.melt.composition_kg['FeO'] = 0\n", encoding="utf-8")
    (root / "linked.py").symlink_to(target)
    (root / "safe.py").write_text("safe = True\n", encoding="utf-8")

    assert _forbidden_internal_kg_mutation_hits(root) == []


def test_forbidden_internal_kg_mutation_scanner_fails_on_invalid_utf8(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    (root / "invalid.py").write_bytes(b"\xff")

    with pytest.raises(AssertionError, match=r"invalid\.py.*scanning 1 files"):
        _forbidden_internal_kg_mutation_hits(root)


def test_forbidden_internal_kg_mutation_scanner_matches_crlf_lines(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    (root / "planted.py").write_bytes(
        b"safe = True\r\nself.melt.composition_kg['FeO'] = 0\r\n"
    )

    assert _forbidden_internal_kg_mutation_hits(root) == ["planted.py:2"]


def test_forbidden_internal_kg_mutation_scanner_matches_lone_cr_in_assignment(tmp_path):
    root = tmp_path / "simulator"
    root.mkdir()
    (root / "planted.py").write_bytes(
        b"(train.stages[6].\rcollected_kg['O2']) = 0\n"
    )

    assert _forbidden_internal_kg_mutation_hits(root) == ["planted.py:1"]


def test_forbidden_internal_kg_mutation_patterns_match_samples():
    samples = {
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[0]: "self.oxygen_cumulative_kg += 1.0",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[1]: "self.O2_vented_cumulative_kg += vented",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[2]: "train.stages[6].available_O2",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[3]: "stage.stages[6].collected_kg['O2'] = 1",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[4]: "self.melt.composition_kg['FeO'] = 0",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[5]: "stage.collected_kg['O2'] = 1",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[6]: "self.shuttle_main_inventory_kg -= moved",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[7]: "self.thermite_Mg_inventory_kg -= reacted",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[8]: "terminal.oxygen_stored",
        FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS[9]: "terminal.oxygen_vented_to_vacuum",
    }

    for pattern in FORBIDDEN_INTERNAL_KG_MUTATION_PATTERNS:
        sample = samples[pattern]
        assert re.search(pattern, sample), pattern


def test_species_catalog_loads_case_sensitive_species_ids():
    repo = Path(__file__).parent.parent

    formulas = load_species_formulas(repo / "data" / "species_catalog.yaml")

    assert dict(formulas["Co"].elements) == {"Co": 1.0}
    assert dict(formulas["CO"].elements) == {"C": 1.0, "O": 1.0}


def test_no_direct_melt_regime_membership_comparisons_outside_helper():
    repo = Path(__file__).parent.parent
    violations = []
    for root in _melt_regime_guard_roots(repo):
        for path in root.rglob("*.py"):
            if path.relative_to(repo).as_posix() == "simulator/melt_regime.py":
                continue
            violations.extend(_melt_regime_membership_ast_violations(path, repo))

    assert not violations, "\n".join(violations)


def test_melt_regime_guard_roots_include_engine_and_script_layers():
    repo = Path(__file__).parent.parent

    assert {root.relative_to(repo).as_posix() for root in _melt_regime_guard_roots(repo)} == {
        "simulator",
        "engines",
        "openvapour",
        "scripts",
    }


@pytest.mark.parametrize(
    "source",
    [
        "if liquid_fraction_value < 0.0: pass",
        "if liquid_fraction_value > 1.0: pass",
        "if liquid_fraction_at(temperature_C) > 0.0: pass",
        "if melts_fraction > 0.0: pass",
        "if freeze_fraction == 0.0: pass",
    ],
)
def test_melt_regime_ast_guard_detects_liquid_fraction_aliases(source):
    assert _melt_regime_membership_ast_violations_from_source(
        source,
        "engines/fixture.py",
    )


def test_pressure_channel_consumers_declare_intent():
    """Every raw compiled-evaluator consumer declares its governing intent."""

    repo = Path(__file__).parent.parent
    violations = []
    for root in (
        repo / "simulator",
        repo / "engines",
        repo / "openvapour",
        repo / "web",
        repo / "tools",
        repo / "scripts",
    ):
        for path in root.rglob("*.py"):
            relative = path.relative_to(repo).as_posix()
            if relative.startswith("simulator/vapour_rail/"):
                continue
            violations.extend(
                _pressure_channel_intent_violations(path.read_text(), relative)
            )

    assert not violations, "\n".join(violations)


def _pressure_channel_intent_violations(
    source: str,
    label: str,
) -> list[str]:
    lines = source.splitlines()
    tree = ast.parse(source, filename=label)
    violations = []
    for node in ast.walk(tree):
        is_raw_lookup = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "evaluator_for"
        )
        is_raw_read = (
            isinstance(node, ast.Attribute)
            and node.attr == "evaluator"
            and isinstance(node.ctx, ast.Load)
        )
        if not (is_raw_lookup or is_raw_read):
            continue
        marker_lines = lines[max(0, node.lineno - 2) : node.lineno]
        if any(_has_b189_exemption(line) for line in marker_lines):
            continue
        expression = ast.unparse(node)
        violations.append(f"{label}:{node.lineno}: {expression}")
    return violations


def _has_b189_exemption(line: str) -> bool:
    marker = "# b-189-exempt:"
    return marker in line and bool(line.split(marker, 1)[1].strip())


def _melt_regime_membership_ast_violations(
    path: Path,
    repo: Path,
) -> list[str]:
    return _melt_regime_membership_ast_violations_from_source(
        path.read_text(),
        path.relative_to(repo).as_posix(),
    )


def _melt_regime_guard_roots(repo: Path) -> tuple[Path, ...]:
    return (repo / "simulator", repo / "engines", repo / "openvapour", repo / "scripts")


def _melt_regime_membership_ast_violations_from_source(
    source: str,
    label: str,
) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        left_chain = [node.left, *node.comparators[:-1]]
        for left, op, right in zip(left_chain, node.ops, node.comparators):
            if _forbidden_liquid_fraction_compare(left, op, right):
                violations.append(
                    f"{label}:{node.lineno}: {ast.unparse(node)}"
                )
                break
            if _forbidden_solidus_compare(left, op, right):
                violations.append(
                    f"{label}:{node.lineno}: {ast.unparse(node)}"
                )
                break
    return violations


def _forbidden_liquid_fraction_compare(
    left: ast.expr,
    op: ast.cmpop,
    right: ast.expr,
) -> bool:
    if not isinstance(op, (ast.Eq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
        return False
    return (
        _expr_mentions_liquid_fraction(left)
        and _expr_is_liquid_fraction_boundary(right)
    ) or (
        _expr_is_liquid_fraction_boundary(left)
        and _expr_mentions_liquid_fraction(right)
    )


def _forbidden_solidus_compare(
    left: ast.expr,
    op: ast.cmpop,
    right: ast.expr,
) -> bool:
    if not isinstance(op, (ast.Eq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
        return False
    return (
        _expr_mentions_temperature_boundary(left)
        and _expr_mentions_solidus_boundary(right)
    ) or (
        _expr_mentions_solidus_boundary(left)
        and _expr_mentions_temperature_boundary(right)
    )


def _expr_mentions_liquid_fraction(expr: ast.expr) -> bool:
    expr = _unwrap_float_call(expr)
    if isinstance(expr, ast.Name):
        return expr.id in {
            "liquid_fraction",
            "liquid_fraction_value",
            "liquid_fraction_at",
            "melts_fraction",
            "freeze_fraction",
        }
    if isinstance(expr, ast.Attribute):
        return expr.attr in {"liquid_fraction", "liquid_fraction_value"}
    if isinstance(expr, ast.Subscript):
        return _subscript_key(expr.slice) in {
            "liquid_fraction",
            "liquid_fraction_value",
        }
    if isinstance(expr, ast.Call):
        return (
            isinstance(expr.func, ast.Name)
            and expr.func.id == "liquid_fraction_at"
        ) or _call_reads_liquid_fraction(expr) or any(
            _expr_mentions_liquid_fraction(child)
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )
    return any(
        _expr_mentions_liquid_fraction(child)
        for child in ast.iter_child_nodes(expr)
        if isinstance(child, ast.expr)
    )


def _expr_mentions_temperature_boundary(expr: ast.expr) -> bool:
    expr = _unwrap_float_call(expr)
    if isinstance(expr, ast.Name):
        return expr.id in {"temperature_C", "temperature_K", "T_K"}
    if isinstance(expr, ast.Attribute):
        return expr.attr in {"temperature_C", "temperature_K", "T_K"}
    return any(
        _expr_mentions_temperature_boundary(child)
        for child in ast.iter_child_nodes(expr)
        if isinstance(child, ast.expr)
    )


def _expr_mentions_solidus_boundary(expr: ast.expr) -> bool:
    expr = _unwrap_float_call(expr)
    if isinstance(expr, ast.Name):
        return expr.id in {"solidus_T_C", "solidus_K"}
    if isinstance(expr, ast.Attribute):
        return expr.attr in {"solidus_T_C", "solidus_K"}
    return any(
        _expr_mentions_solidus_boundary(child)
        for child in ast.iter_child_nodes(expr)
        if isinstance(child, ast.expr)
    )


def _expr_is_liquid_fraction_boundary(expr: ast.expr) -> bool:
    expr = _unwrap_float_call(expr)
    if isinstance(expr, ast.Constant):
        return (
            isinstance(expr.value, (int, float))
            and not isinstance(expr.value, bool)
            and float(expr.value) in {0.0, 1.0}
        )
    if isinstance(expr, ast.Name):
        return expr.id in {"_FREEZE_GATE_EPSILON", "MELT_REGIME_EPSILON"}
    return False


def _unwrap_float_call(expr: ast.expr) -> ast.expr:
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "float"
        and len(expr.args) == 1
        and not expr.keywords
    ):
        return expr.args[0]
    return expr


def _call_reads_liquid_fraction(expr: ast.Call) -> bool:
    if (
        isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and len(expr.args) >= 2
    ):
        return _string_constant(expr.args[1]) == "liquid_fraction"
    if (
        isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "get"
        and expr.args
    ):
        return _string_constant(expr.args[0]) == "liquid_fraction"
    return False


def _subscript_key(expr: ast.expr) -> str | None:
    return _string_constant(expr)


def _string_constant(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def test_melt_regime_ast_guard_detects_executable_comparisons_not_strings():
    source = '''
legacy_predicate = "liquid_fraction == 0.0"
comment = """
if liquid_fraction == 0.0:
    pass
"""
if liquid_fraction == 0.0:
    pass
if result.liquid_fraction <= 0:
    pass
if controls["liquid_fraction"] == 0.0:
    pass
if getattr(result, "liquid_fraction") == 0.0:
    pass
if controls.get("liquid_fraction") == 0.0:
    pass
if temperature_C <= solidus_T_C:
    pass
if (float(T_K) - 273.15) > solidus_T_C:
    pass
'''

    violations = _melt_regime_membership_ast_violations_from_source(
        source,
        "sample.py",
    )

    assert len(violations) == 7
    assert all("legacy_predicate" not in violation for violation in violations)


def test_melt_regime_ast_guard_detects_strict_liquid_fraction_comparisons():
    violations = _melt_regime_membership_ast_violations_from_source(
        "if liquid_fraction < 0.0:\n    pass\n"
        "if 0 < result.liquid_fraction:\n    pass\n"
        "if liquid_fraction > MELT_REGIME_EPSILON:\n    pass\n",
        "sample.py",
    )

    assert violations == [
        "sample.py:1: liquid_fraction < 0.0",
        "sample.py:3: 0 < result.liquid_fraction",
        "sample.py:5: liquid_fraction > MELT_REGIME_EPSILON",
    ]


def test_ok_equilibrium_result_constructors_do_not_hardcode_liquid_fraction():
    repo = Path(__file__).parent.parent
    violations = []

    for root in (repo / "simulator", repo / "engines", repo / "openvapour"):
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func_name = (
                    node.func.id if isinstance(node.func, ast.Name)
                    else node.func.attr if isinstance(node.func, ast.Attribute)
                    else None
                )
                if func_name != "EquilibriumResult":
                    continue
                keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                status = keywords.get("status")
                if (
                    not isinstance(status, ast.Constant)
                    or status.value != "ok"
                ):
                    continue
                liquid_fraction = keywords.get("liquid_fraction")
                phase_assemblage_available = keywords.get(
                    "phase_assemblage_available"
                )
                vapor_only = (
                    isinstance(liquid_fraction, ast.Constant)
                    and liquid_fraction.value is None
                    and isinstance(phase_assemblage_available, ast.Constant)
                    and phase_assemblage_available.value is False
                )
                hardcoded_fraction = (
                    liquid_fraction is None
                    or (
                        isinstance(liquid_fraction, ast.Constant)
                        and liquid_fraction.value is not None
                    )
                )
                if hardcoded_fraction and not vapor_only:
                    violations.append(
                        f"{path.relative_to(repo)}:{node.lineno}"
                    )

    assert not violations, "\n".join(violations)


def test_data_yaml_survives_latin1_misdecode():
    """data/*.yaml must contain no UTF-8 bytes in the C1 range (0x80-0x9F).

    docs-private/grind/prepare-profiles.sh runs the profile generator under
    LC_ALL=en_US.ISO8859-1 + PYTHONUTF8=0 (alphamelts subprocess workaround);
    characters like em-dash decode to C1 control chars there and YAML
    check_printable rejects the whole file (2026-06-12: 252/252 cells
    excluded). ASCII-or-Latin-1-printable punctuation only in data yamls.
    """
    repo = Path(__file__).parent.parent
    offenders = []
    for path in sorted((repo / "data").glob("*.yaml")):
        raw = path.read_bytes()
        for i, byte in enumerate(raw):
            if 0x80 <= byte <= 0x9F:
                line = raw[:i].count(b"\n") + 1
                offenders.append(f"{path.name}:{line} byte=0x{byte:02X}")
                break
    assert not offenders, (
        "C1-range UTF-8 bytes in data yamls (break ISO8859-1 profile "
        f"generation): {offenders}"
    )


def test_volatiles_lane_import_boundaries_remain_detached():
    repo = Path(__file__).parent.parent
    test_signed_source_module = "tests.test_volatile_properties"
    runtime_paths = [
        repo / "app.py",
        repo / "regolith-pyrolysis-run.py",
        *(repo / "simulator").rglob("*.py"),
        *(repo / "engines").rglob("*.py"),
        *(repo / "openvapour").rglob("*.py"),
        *(repo / "web").rglob("*.py"),
    ]
    test_source_imports = []
    for path in runtime_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(
                    alias.name == test_signed_source_module
                    or alias.name.startswith(f"{test_signed_source_module}.")
                    for alias in node.names
                ):
                    test_source_imports.append(
                        f"{path.relative_to(repo)}:{node.lineno}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.module == test_signed_source_module or (
                    node.module == "tests"
                    and any(
                        alias.name == "test_volatile_properties"
                        for alias in node.names
                    )
                ):
                    test_source_imports.append(
                        f"{path.relative_to(repo)}:{node.lineno}"
                    )
    assert not test_source_imports, (
        "runtime import graph reaches test-only signed-source injection: "
        f"{test_source_imports}"
    )

    for path in (
        repo / "simulator" / "condensation.py",
        repo / "simulator" / "thermal_train.py",
    ):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert not any(
            module == "simulator.volatile_properties"
            or module.startswith("simulator.volatile_properties.")
            for module in imports
        )

    properties_source = (repo / "simulator" / "volatile_properties.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(properties_source)
    imports = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any(
        token in module
        for module in imports
        for token in ("flammability", "thermal_train", "condensation")
    )
    assert "tests/fixtures/literature" not in properties_source
    assert '"test-fixture"' not in properties_source
    assert "_load_test_fixture" not in properties_source
