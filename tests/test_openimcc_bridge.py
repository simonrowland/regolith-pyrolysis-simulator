"""C1 openimcc bridge and package-kernel parity checks."""

from __future__ import annotations

import os
import json
import math
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from simulator.melt_backend.openimcc_bridge import (
    OpenImccBindingDigestUnavailableError,
    OpenImccCompositionPolicyRefusal,
    OpenImccBridgeResult,
    OpenImccUnavailableError,
    OPENIMCC_PARENT_OXIDES,
    _temperature_domain_K,
    _load_pack,
    _pack_digest,
    _cleaned_melt_projection,
    evaluate as bridge_evaluate,
    evaluate_cleaned_melt,
    imported_openimcc_commit,
)
from simulator.state import MOLAR_MASS
from tests.helpers.regression import assert_regression_raises_assertion_without_skip


REPO_ROOT = Path(__file__).resolve().parents[1]
GREEN_ACTIVITY_FIXTURE = REPO_ROOT / "tests/fixtures/imcc_green_d9bd25f0b_activities.json"
GREEN_ACTIVITY_BOUNDS_FIXTURE = (
    REPO_ROOT / "tests/fixtures/imcc_green_d9bd25f0b_activity_bounds.json"
)
PACKS = ("published-core", "published-ext")
TEMPERATURES_K = (1700.0, 1950.0, 2200.0, 2500.0, 3000.0)

COMPOSITIONS = {
    "lunar_mare_low_ti": (
        {
            "SiO2": 44.5,
            "TiO2": 1.5,
            "Al2O3": 13.5,
            "FeO": 16.5,
            "MgO": 9.0,
            "CaO": 11.0,
            "Na2O": 0.4,
            "K2O": 0.1,
        },
        "wt",
    ),
    "lunar_highland": (
        {
            "SiO2": 45.0,
            "TiO2": 0.45,
            "Al2O3": 26.5,
            "FeO": 5.0,
            "MgO": 6.0,
            "CaO": 15.5,
            "Na2O": 0.5,
            "K2O": 0.1,
        },
        "wt",
    ),
    "mars_basalt": (
        {
            "SiO2": 45.5,
            "TiO2": 1.0,
            "Al2O3": 10.5,
            "FeO": 18.0,
            "MgO": 8.5,
            "CaO": 7.0,
            "Na2O": 3.0,
            "K2O": 0.5,
        },
        "wt",
    ),
    "kreep_like_bulk": (
        {
            "SiO2": 50.5,
            "TiO2": 2.25,
            "Al2O3": 16.0,
            "FeO": 10.0,
            "MgO": 8.5,
            "CaO": 10.0,
            "Na2O": 0.7,
            "K2O": 1.0,
        },
        "wt",
    ),
    "Na2O-SiO2": ({"SiO2": 0.95, "Na2O": 0.05}, "mol"),
    "K2O-SiO2": ({"SiO2": 0.95, "K2O": 0.05}, "mol"),
}


def _openimcc_or_skip():
    return pytest.importorskip(
        "openimcc",
        reason=(
            "openimcc is not importable; install it or put an openimcc "
            "checkout's src/ directory on PYTHONPATH before running the parity check"
        ),
    )


def test_default_pack_temperature_domain_matches_bridge_owner() -> None:
    _openimcc_or_skip()
    domains = _load_pack("default").kernel_datapack.domains
    assert set(domains) == {_temperature_domain_K()}


def _load_activity_bounds() -> dict[tuple[str, str, float], dict]:
    fixture = json.loads("\n".join(
        line for line in GREEN_ACTIVITY_BOUNDS_FIXTURE.read_text().splitlines()
        if not line.startswith("#")
    ))
    assert fixture["schema"] == "imcc-green-activity-bounds.v1"
    assert fixture["openimcc_commit"] == "e1423d82237486f58dc8ffbb1f8c295f54f169c0"
    assert fixture["generator"] == "tests/helpers/generate_openimcc_activity_bounds.py"
    return {
        (row["pack"], row["composition"], float(row["temperature_K"])): row
        for row in fixture["rows"]
    }


def _activity_bounds_for_row(row, bounds_by_key) -> dict:
    key = (row["pack"], row["composition"], float(row["temperature_K"]))
    return bounds_by_key[key]


def _assert_activity_parity(actual, row, log_bounds) -> None:
    for name, value in actual.items():
        expected = float.fromhex(row["activities_hex"][name])
        if expected == 0.0:
            assert float(value) == expected, f"{row['composition']} {name}"
            continue
        observed = abs(math.log(float(value) / expected))
        bound = log_bounds["parent_bounds"][name]["total_log_activity_bound"]
        assert observed <= bound, (
            f"{row['composition']} {row['temperature_K']} K {name}: "
            f"observed |delta ln(activity)|={observed:.6g}, "
            f"frozen-oracle bound={bound:.6g}"
        )


@pytest.mark.parametrize(
    "invalid_inventory",
    (-1.0, float("nan"), float("inf"), True, "1.0"),
)
def test_cleaned_melt_rejects_invalid_inventory(invalid_inventory) -> None:
    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        _cleaned_melt_projection({"SiO2": 1.0, "MgO": invalid_inventory})

    refusal = exc_info.value
    assert refusal.code == "openimcc_composition_invalid_input"
    assert "MgO" in str(refusal)
    assert repr(invalid_inventory) in str(refusal)


def test_evaluate_cleaned_melt_refuses_feo_alias_collision() -> None:
    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        evaluate_cleaned_melt(
            {"SiO2": 1.0, "FeO": 0.1, "FeO_total": 0.1}, 2200.0
        )

    assert exc_info.value.code == "openimcc_composition_canonicalization"


@pytest.mark.parametrize("iron_oxide", ("FeO", "Fe2O3"))
@pytest.mark.parametrize(
    "invalid_inventory",
    (-1.0, float("nan"), float("inf"), True, "1.0", [1.0, 3.0]),
)
def test_cleaned_melt_rejects_invalid_iron_inventory(
    iron_oxide: str, invalid_inventory
) -> None:
    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        _cleaned_melt_projection({"SiO2": 2.0, iron_oxide: invalid_inventory})

    refusal = exc_info.value
    assert refusal.code == "openimcc_composition_invalid_input"
    assert iron_oxide in str(refusal)
    assert repr(invalid_inventory) in str(refusal)


# engine_cache_off: replace the registry while testing its first successful enumeration.
@pytest.mark.engine_cache_off
def test_parent_melt_validates_registry_until_first_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    calls = 0

    def trace_oxides():
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise ValueError("invalid activity fragment")
        return (SimpleNamespace(oxide="MnO"),)

    monkeypatch.setattr(
        bridge, "_openimcc", SimpleNamespace(supported_trace_oxides=trace_oxides)
    )
    melt = {"SiO2": 2.0, "MgO": 1.0, "FeO": 0.5}
    bridge._melt_components.cache_clear()
    try:
        for _ in range(2):
            with pytest.raises(ValueError, match="invalid activity fragment"):
                _cleaned_melt_projection(melt)
        assert _cleaned_melt_projection(melt)[1] == melt
        melt["MnO"] = 0.01
        assert _cleaned_melt_projection(melt)[1] == melt
        assert calls == 3
    finally:
        bridge._melt_components.cache_clear()


def test_copied_context_cannot_reuse_a_finished_oxygen_root() -> None:
    from contextvars import copy_context
    from simulator.melt_backend.openimcc_bridge import _residue_oxygen_trials

    melt = {"Na2O": 1.0, "SiO2": 1.0}
    with _residue_oxygen_trials():
        first = evaluate_cleaned_melt(melt, 1800.0)
        copied = copy_context()
    second = copied.run(evaluate_cleaned_melt, melt, 1800.0)
    assert second is not first
    # The finished root must not start collecting again either.
    assert copied.run(evaluate_cleaned_melt, melt, 1800.0) is not second


def test_oxygen_trials_freeze_nested_policy() -> None:
    from simulator.melt_backend.openimcc_bridge import _residue_oxygen_trials

    melt = {"Na2O": 1.0, "SiO2": 1.0}
    with _residue_oxygen_trials():
        first = evaluate_cleaned_melt(melt, 1800.0)
        classification = first.policy["composition_projection_classification"]
        with pytest.raises(TypeError):
            classification["projection_verdict"] = "changed"
        assert isinstance(classification["components"], tuple)
        assert evaluate_cleaned_melt(melt, 1800.0) is first


def test_oxygen_trials_reuse_only_identical_melts_within_one_root() -> None:
    from simulator.melt_backend.openimcc_bridge import _residue_oxygen_trials

    melt = {"Na2O": 1.0, "SiO2": 1.0}
    with _residue_oxygen_trials():
        first = evaluate_cleaned_melt(melt, 1800.0)
        assert evaluate_cleaned_melt(dict(melt), 1800.0) is first
        assert evaluate_cleaned_melt({**melt, "SiO2": 1.1}, 1800.0) is not first
        assert evaluate_cleaned_melt(melt, 1810.0) is not first
        assert evaluate_cleaned_melt(melt, 1800.0, allow_extrapolation=True) is not first
    assert evaluate_cleaned_melt(melt, 1800.0) is not first


@pytest.mark.parametrize("invalid", (True, [1.0]))
def test_oxygen_trials_validate_before_reuse_and_reset_on_refusal(invalid) -> None:
    from simulator.melt_backend.openimcc_bridge import _residue_oxygen_trials

    melt = {"Na2O": 1.0, "SiO2": 1.0}
    with pytest.raises(OpenImccCompositionPolicyRefusal) as refusal:
        with _residue_oxygen_trials():
            first = evaluate_cleaned_melt(melt, 1800.0)
            evaluate_cleaned_melt({**melt, "SiO2": invalid}, 1800.0)
    assert refusal.value.code == "openimcc_composition_invalid_input"
    assert evaluate_cleaned_melt(melt, 1800.0) is not first


def test_cleaned_melt_treats_zero_inventory_as_absent() -> None:
    source_wt_pct, cleaned_mol = _cleaned_melt_projection(
        {"SiO2": 1.0, "MgO": 0.0}
    )

    assert "MgO" not in source_wt_pct
    assert "MgO" not in cleaned_mol


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_cleaned_melt_passes_exact_parent_moles_to_openimcc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    original_evaluate = bridge.evaluate
    observed = []

    def capture(**kwargs):
        observed.append(kwargs)
        return original_evaluate(**kwargs)

    monkeypatch.setattr(bridge, "evaluate", capture)
    result = evaluate_cleaned_melt({"Na2O": 0.5, "SiO2": 0.5}, 1800.0)

    assert observed[-1]["composition_mol"] == {"Na2O": 0.5, "SiO2": 0.5}
    assert "composition_kg" not in observed[-1]
    assert result.bridge.envelope_status == "inside"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    "composition_mol",
    (
        {"SiO2": 1.0},
        {"SiO2": 0.8, "FeO": 0.1, "Fe2O3": 0.05},
        {
            "SiO2": 0.78,
            "Na2O": 0.1,
            "K2O": 0.1,
            "Fe2O3": 0.019,
            "Cr2O3": 0.0005,
            "MnO": 0.0005,
        },
    ),
)
def test_cleaned_melt_wt_pct_describes_the_openimcc_mole_input(
    monkeypatch: pytest.MonkeyPatch,
    composition_mol: dict[str, float],
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    original_evaluate = bridge.evaluate
    observed = []

    def capture(**kwargs):
        observed.append(kwargs["composition_mol"])
        return original_evaluate(**kwargs)

    monkeypatch.setattr(bridge, "evaluate", capture)
    result = evaluate_cleaned_melt(composition_mol, 2200.0)

    package_moles = observed[-1]
    masses = {
        oxide: amount * float(MOLAR_MASS[oxide])
        for oxide, amount in package_moles.items()
    }
    total_mass = sum(masses.values())
    recovered_wt_pct = {
        oxide: mass / total_mass * 100.0
        for oxide, mass in masses.items()
    }
    assert result.composition_wt_pct == pytest.approx(
        recovered_wt_pct, rel=0.0, abs=1e-14
    )
    if "Fe2O3" in composition_mol:
        assert package_moles["FeO"] == pytest.approx(
            composition_mol.get("FeO", 0.0) + 2.0 * composition_mol["Fe2O3"]
        )


def test_cleaned_melt_omits_absent_parent_activity() -> None:
    result = evaluate_cleaned_melt({"SiO2": 1.0}, 2200.0)

    assert "SiO2" in result.single_cation_activities
    assert "Na2O" not in result.single_cation_activities


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ("composition_mol", "expected"),
    (
        ({"SiO2": 0.8, "FeO_total": 0.2}, {"SiO2": 0.8, "FeO": 0.2}),
        (
            {"SiO2": 0.8, "FeO": 0.1, "Fe2O3": 0.05},
            {"SiO2": 0.8, "FeO": 0.2},
        ),
    ),
)
def test_cleaned_melt_preserves_feo_equivalent_moles(
    monkeypatch: pytest.MonkeyPatch,
    composition_mol: dict[str, float],
    expected: dict[str, float],
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    original_evaluate = bridge.evaluate
    observed = []

    def capture(**kwargs):
        observed.append(kwargs)
        return original_evaluate(**kwargs)

    monkeypatch.setattr(bridge, "evaluate", capture)
    evaluate_cleaned_melt(composition_mol, 2200.0)

    assert observed[-1]["composition_mol"] == expected


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_cleaned_melt_refuses_missing_present_parent_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    monkeypatch.setattr(
        bridge,
        "evaluate",
        lambda **kwargs: OpenImccBridgeResult(
            parent_oxide_activities={"SiO2": 1.0},
            parent_oxides=("SiO2",),
            flags=(),
            notices=(),
            acid_sink_ratio=None,
            pack_model_id="fake",
            pack_version="fake",
            pack_digest="fake",
            openimcc_version="fake",
            envelope_status="in_domain",
            extrapolated=False,
            labels=SimpleNamespace(),
            coverage={},
        ),
    )

    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        evaluate_cleaned_melt({"SiO2": 1.0, "Na2O": 0.1}, 2200.0)

    refusal = exc_info.value
    assert refusal.code == "openimcc_result_shape"
    assert "Na2O" in str(refusal)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("invalid_activity", (0.0, -1.0, float("nan")))
def test_cleaned_melt_refuses_invalid_present_parent_activity(
    monkeypatch: pytest.MonkeyPatch,
    invalid_activity: float,
) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    activities = {oxide: 1.0 for oxide in OPENIMCC_PARENT_OXIDES}
    activities["Na2O"] = invalid_activity
    monkeypatch.setattr(
        bridge,
        "evaluate",
        lambda **kwargs: OpenImccBridgeResult(
            parent_oxide_activities=activities,
            parent_oxides=OPENIMCC_PARENT_OXIDES,
            flags=(),
            notices=(),
            acid_sink_ratio=None,
            pack_model_id="fake",
            pack_version="fake",
            pack_digest="fake",
            openimcc_version="fake",
            envelope_status="in_domain",
            extrapolated=False,
            labels=SimpleNamespace(),
            coverage={},
        ),
    )

    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        evaluate_cleaned_melt({"SiO2": 1.0, "Na2O": 0.1}, 2200.0)

    refusal = exc_info.value
    assert refusal.code == "openimcc_result_shape"
    assert "Na2O" in str(refusal)
    assert repr(invalid_activity) in str(refusal)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_missing_openimcc_is_a_typed_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    import simulator.melt_backend.openimcc_bridge as bridge

    monkeypatch.setattr(bridge, "_openimcc", None)
    monkeypatch.setattr(bridge, "_OPENIMCC_IMPORT_ERROR", ModuleNotFoundError("openimcc"))

    assert bridge._temperature_domain_K() == bridge._UNAVAILABLE_TEMPERATURE_DOMAIN_K

    with pytest.raises(OpenImccUnavailableError) as exc_info:
        bridge_evaluate(composition_mol={"SiO2": 1.0}, temperature_K=2200.0)

    refusal = exc_info.value
    assert refusal.reason_code == "openimcc_unavailable"
    assert refusal.code == "openimcc_not_importable"
    assert "reason=openimcc_not_importable" in str(refusal)
    assert "remedy:" in str(refusal)


def test_missing_openimcc_blocked_subprocess_is_a_typed_refusal() -> None:
    script = """
import importlib.abc
import sys


class _BlockOpenImcc(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'openimcc' or fullname.startswith('openimcc.'):
            raise RuntimeError('test-only openimcc initialization failure')
        return None


sys.meta_path.insert(0, _BlockOpenImcc())
from simulator.melt_backend.openimcc_bridge import evaluate

try:
    evaluate(composition_mol={'SiO2': 1.0}, temperature_K=2200.0)
except Exception as exc:
    print(type(exc).__name__)
    print(getattr(exc, 'code', ''))
    print(str(exc))
else:
    raise SystemExit('openimcc unexpectedly importable in clean environment')
"""
    env = os.environ.copy()
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "OpenImccUnavailableError" in completed.stdout
    assert "openimcc_not_importable" in completed.stdout
    assert "remedy:" in completed.stdout
    assert "openimcc @ git+https://github.com/simonrowland/openimcc" in completed.stdout
    assert "PYTHONPATH" in completed.stdout


def test_bridge_maps_mol_kg_and_returns_labels() -> None:
    _openimcc_or_skip()
    composition_mol = {"SiO2": 0.7, "FeO": 0.2, "Na2O": 0.1}
    mol_result = bridge_evaluate(
        composition_mol=composition_mol,
        temperature_K=2200.0,
    )
    kg_result = bridge_evaluate(
        composition_kg={
            "SiO2": 0.7 * 60.0843,
            "FeO_total": 0.2 * 71.844,
            "Na2O": 0.1 * 61.9789,
        },
        temperature_K=2200.0,
    )

    assert mol_result.parent_oxide_activities == kg_result.parent_oxide_activities
    assert mol_result.pack_model_id == _load_pack("default").model_id
    assert mol_result.pack_version == _load_pack("default").version
    assert len(mol_result.pack_digest) == 64
    assert mol_result.openimcc_version
    assert mol_result.flags
    assert mol_result.notices
    assert mol_result.acid_sink_ratio is not None


@pytest.mark.parametrize("pack_name", PACKS)
def test_openimcc_parent_activity_parity(pack_name: str) -> None:
    _openimcc_or_skip()
    fixture = json.loads("\n".join(
        line for line in GREEN_ACTIVITY_FIXTURE.read_text().splitlines()
        if not line.startswith("#")
    ))
    fixture_pack_name = {
        "published-core": "v1.0.2",
        "published-ext": "ext-v4",
    }[pack_name]
    rows = [row for row in fixture["rows"] if row["pack"] == fixture_pack_name]
    bounds_by_key = _load_activity_bounds()
    assert len(rows) >= 20
    assert len({row["composition"] for row in rows}) >= 5
    assert len({row["temperature_K"] for row in rows}) >= 4
    for row in rows:
        composition, basis_type = COMPOSITIONS[row["composition"]]
        bridge_kwargs = {"temperature_K": row["temperature_K"], "pack": pack_name}
        bridge_kwargs["composition_kg" if basis_type == "wt" else "composition_mol"] = composition
        bridge_result = bridge_evaluate(**bridge_kwargs)
        actual = bridge_result.parent_oxide_activities
        expected_parent_oxides = (
            "SiO2", "MgO", "FeO", "CaO", "Al2O3", "TiO2", "Na2O", "K2O"
        ) + (("S", "P2O5") if pack_name == "published-ext" else ())
        assert tuple(bridge_result.parent_oxides) == expected_parent_oxides
        _assert_activity_parity(
            actual, row, _activity_bounds_for_row(row, bounds_by_key)
        )
        expected_labels = row["labels_legacy"]
        labels = bridge_result.labels
        assert dict(labels.coverage) == expected_labels["coverage"]
        assert labels.trust == expected_labels["trust"]
        assert labels.envelope_status == expected_labels["envelope_status"]
        identity = dict(labels.identity)
        expected_identity = dict(expected_labels["identity"])
        if pack_name == "published-ext":
            # The package's ext-v4 is sp-2; green carried sp-1. Version remains
            # package-owned and honest while all other green identity fields match.
            expected_identity.pop("datapack_version")
        assert {key: identity[key] for key in expected_identity} == expected_identity


def test_openimcc_activity_parity_fails_when_ln_k_is_scaled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _openimcc_or_skip()
    import openimcc.kernel as kernel_module
    original = kernel_module.active_residual_jacobian

    def scale_ln_k(
        y, x_target, nu, ln_k, stoichiometric_totals, xp=kernel_module.np
    ):
        return original(
            y,
            x_target,
            nu,
            ln_k * (1.0 + 1.0e-9),
            stoichiometric_totals,
            xp,
        )

    monkeypatch.setattr(kernel_module, "active_residual_jacobian", scale_ln_k)
    assert_regression_raises_assertion_without_skip(
        lambda: test_openimcc_parent_activity_parity("published-core"),
        match="frozen-oracle bound",
    )


def test_green_fixture_detects_an_in_memory_coefficient_mutation() -> None:
    _openimcc_or_skip()
    import openimcc
    from openimcc import label_research_datapack

    fixture = json.loads("\n".join(
        line for line in GREEN_ACTIVITY_FIXTURE.read_text().splitlines()
        if not line.startswith("#")
    ))
    row = fixture["rows"][0]
    composition, basis_type = COMPOSITIONS[row["composition"]]
    # This fixture is a frozen published-SF04 oracle, not a default-model pin.
    pack = _load_pack("published-core")
    baseline = openimcc.evaluate(
        composition, row["temperature_K"], pack, basis_type=basis_type
    )
    log_bounds = _activity_bounds_for_row(row, _load_activity_bounds())
    baseline_activities = dict(
        zip(baseline.parent_oxides, baseline.parent_activity, strict=True)
    )
    _assert_activity_parity(baseline_activities, row, log_bounds)
    kernel = replace(pack.kernel_datapack, A=pack.kernel_datapack.A.copy())
    kernel.A[0] += 0.01
    mutated_pack = label_research_datapack(
        kernel, model_id="IMCC-SF04-mutation", coverage="mutation-probe"
    )
    mutated = openimcc.evaluate(
        composition, row["temperature_K"], mutated_pack, basis_type=basis_type
    )
    mutated_activities = dict(
        zip(mutated.parent_oxides, mutated.parent_activity, strict=True)
    )
    mutation_ratios = {
        name: abs(
            math.log(
                float(mutated_activities[name])
                / float.fromhex(row["activities_hex"][name])
            )
        ) / terms["total_log_activity_bound"]
        for name, terms in log_bounds["parent_bounds"].items()
    }
    assert max(mutation_ratios.values()) > 1.0e6, (
        "in-memory coefficient mutation stayed inside the frozen-oracle "
        f"parity bounds: {mutation_ratios}"
    )


def test_pack_digest_preserves_the_published_binding_value() -> None:
    _openimcc_or_skip()
    expected = "ae979b68295f6e653fb1c37d6b381f06cb0be8d4c5b421e673420a6e4596357c"
    assert _pack_digest(_load_pack("published-core")) == expected


def test_pack_digest_uses_ext_binding_digest() -> None:
    _openimcc_or_skip()
    expected = "de51a9bcf52724fd4b06e9cb639779f31189d86ecf304073fd72fc3019f29770"
    assert _pack_digest(_load_pack("published-ext")) == expected


def test_pack_digest_uses_research_binding_digest() -> None:
    _openimcc_or_skip()
    from openimcc import label_research_datapack

    loaded_pack = _load_pack("default")
    kernel = replace(
        loaded_pack.kernel_datapack,
        A=loaded_pack.kernel_datapack.A.copy(),
    )
    kernel.A[0] += 0.01
    research_pack = label_research_datapack(
        kernel,
        model_id="IMCC-SF04-mutation",
        coverage="mutation-probe",
    )
    research_digest = _pack_digest(research_pack)
    assert research_digest != _pack_digest(_load_pack("default"))
    assert research_digest != _pack_digest(_load_pack("published-ext"))


@pytest.mark.parametrize(
    "pack",
    (SimpleNamespace(binding_digest=None), SimpleNamespace()),
    ids=("none", "unsupported-attribute"),
)
def test_pack_digest_refuses_missing_binding_digest(pack) -> None:
    with pytest.raises(OpenImccBindingDigestUnavailableError) as exc_info:
        _pack_digest(pack)

    assert exc_info.value.reason_code == "openimcc_binding_digest_unavailable"
    assert "install the recorded pin" in str(exc_info.value)


def test_composition_helpers_do_not_launder_local_errors(monkeypatch) -> None:
    from simulator.melt_backend import openimcc_bridge

    canonicalize = openimcc_bridge._canonical_composition
    monkeypatch.setattr(
        openimcc_bridge,
        '_canonical_composition',
        lambda _value: (_ for _ in ()).throw(KeyError('canonicalizer bug')),
    )
    with pytest.raises(KeyError, match='canonicalizer bug'):
        _cleaned_melt_projection({'SiO2': 1.0})

    monkeypatch.setattr(openimcc_bridge, '_canonical_composition', canonicalize)
    monkeypatch.setattr(
        openimcc_bridge,
        'resolve_species_formula',
        lambda _name: (_ for _ in ()).throw(KeyError('formula registry bug')),
    )
    with pytest.raises(KeyError, match='formula registry bug'):
        _cleaned_melt_projection({'SiO2': 1.0})


def test_unknown_composition_formula_refusal_keeps_exception_diagnostic(monkeypatch) -> None:
    from simulator.accounting.exceptions import UnknownSpeciesError
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(
        openimcc_bridge,
        'resolve_species_formula',
        lambda _name: (_ for _ in ()).throw(UnknownSpeciesError('unknown test oxide')),
    )
    with pytest.raises(OpenImccCompositionPolicyRefusal) as exc_info:
        _cleaned_melt_projection({'BadOxide': 1.0})
    assert 'UnknownSpeciesError' in str(exc_info.value)
    assert 'unknown test oxide' in str(exc_info.value)


def test_gas_solver_missing_binding_carries_attribute_error_detail(monkeypatch) -> None:
    from simulator.melt_backend import openimcc_bridge

    class BrokenPackage:
        def __getattr__(self, name):
            if name == 'evaluate_gas_oxygen_balance':
                raise KeyError('local package proxy bug')
            raise AttributeError(name)

    monkeypatch.setattr(openimcc_bridge, '_openimcc', BrokenPackage())
    with pytest.raises(KeyError, match='local package proxy bug'):
        openimcc_bridge.evaluate_gas_oxygen_balance({}, 1500.0, object())

    monkeypatch.setattr(openimcc_bridge, '_openimcc', SimpleNamespace())
    with pytest.raises(openimcc_bridge.OpenImccOxygenBalanceUnavailableError) as exc_info:
        openimcc_bridge.evaluate_gas_oxygen_balance({}, 1500.0, object())
    assert 'AttributeError' in str(exc_info.value)
    assert 'evaluate_gas_oxygen_balance' in str(exc_info.value)


def test_binding_identity_only_converts_external_call_failures(monkeypatch) -> None:
    from simulator.melt_backend import openimcc_bridge

    package = SimpleNamespace(
        engine_binding_identity=lambda *_args: (_ for _ in ()).throw(
            ValueError('binding computation failed')
        )
    )
    monkeypatch.setattr(openimcc_bridge, '_openimcc', package)
    with pytest.raises(OpenImccBindingDigestUnavailableError) as exc_info:
        openimcc_bridge.engine_binding_identity(object(), object())
    assert 'ValueError' in str(exc_info.value)
    assert 'binding computation failed' in str(exc_info.value)

    class BrokenIdentity:
        @property
        def digest(self):
            raise KeyError('local identity mapping bug')

        melt_binding_digest = 'melt'
        condensate_table_digest = 'condensate'
        gas_table_digest = 'gas'

    package.engine_binding_identity = lambda *_args: BrokenIdentity()
    with pytest.raises(KeyError, match='local identity mapping bug'):
        openimcc_bridge.engine_binding_identity(object(), object())


def test_engine_binding_identity_changes_with_condensate_coefficient(
    tmp_path: Path,
) -> None:
    _openimcc_or_skip()
    import csv
    import shutil

    import openimcc
    from simulator.melt_backend import openimcc_bridge

    melt_pack = _load_pack("default")
    packaged_gas = openimcc.load_gas_datapack()
    baseline = openimcc_bridge.engine_binding_identity(melt_pack, packaged_gas)

    condensate_copy = tmp_path / "condensate.csv"
    shutil.copyfile(packaged_gas.oxide_path, condensate_copy)
    with condensate_copy.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        columns = reader.fieldnames
        rows = list(reader)
    assert columns is not None and rows
    rows[0]["dG_A"] = str(float(rows[0]["dG_A"]) + 0.125)
    with condensate_copy.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)

    changed_gas = openimcc.load_gas_datapack(
        gas_path=packaged_gas.gas_path,
        oxide_path=condensate_copy,
    )
    changed = openimcc_bridge.engine_binding_identity(melt_pack, changed_gas)

    assert changed["condensate_table_digest"] != baseline["condensate_table_digest"]
    assert changed["engine_binding_digest"] != baseline["engine_binding_digest"]
    assert changed["melt_binding_digest"] == baseline["melt_binding_digest"]
    assert changed["gas_table_digest"] == baseline["gas_table_digest"]


def test_engine_binding_identity_ignores_table_paths(tmp_path: Path) -> None:
    _openimcc_or_skip()
    import shutil

    import openimcc
    from simulator.melt_backend import openimcc_bridge

    melt_pack = _load_pack("default")
    packaged_gas = openimcc.load_gas_datapack()
    relocated_gas_path = tmp_path / "gas-shomate.csv"
    relocated_condensate_path = tmp_path / "condensate.csv"
    shutil.copyfile(packaged_gas.gas_path, relocated_gas_path)
    shutil.copyfile(packaged_gas.oxide_path, relocated_condensate_path)
    relocated_gas = openimcc.load_gas_datapack(
        gas_path=relocated_gas_path,
        oxide_path=relocated_condensate_path,
    )

    assert str(relocated_gas.gas_path) != str(packaged_gas.gas_path)
    assert str(relocated_gas.oxide_path) != str(packaged_gas.oxide_path)
    assert openimcc_bridge.engine_binding_identity(
        melt_pack, relocated_gas
    ) == openimcc_bridge.engine_binding_identity(melt_pack, packaged_gas)


@pytest.mark.parametrize("owner_mode", ("missing", "raising"))
def test_engine_binding_identity_refuses_without_path_fallback(
    owner_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend import openimcc_bridge

    package = SimpleNamespace()
    if owner_mode == "raising":
        def raise_identity_error(*_args):
            raise RuntimeError("package identity failed")

        package.engine_binding_identity = raise_identity_error
    monkeypatch.setattr(openimcc_bridge, "_openimcc", package)

    with pytest.raises(OpenImccBindingDigestUnavailableError) as exc_info:
        openimcc_bridge.engine_binding_identity(
            SimpleNamespace(),
            SimpleNamespace(
                gas_path="/host/a/gas-shomate.csv",
                oxide_path="/host/a/condensate.csv",
            ),
        )

    assert exc_info.value.reason_code == "openimcc_binding_digest_unavailable"


def test_bridge_envelope_marks_sparse_edge_and_refuses_full_basis() -> None:
    _openimcc_or_skip()
    from openimcc import ImccCompositionOutsideValidatedEnvelopeError

    fixture = json.loads("\n".join(
        line for line in GREEN_ACTIVITY_FIXTURE.read_text().splitlines()
        if not line.startswith("#")
    ))
    assert fixture["edge_row"]["code"] == "imcc_composition_outside_validated_envelope"
    inside_slack = bridge_evaluate(
        composition_mol={"K2O": 0.500002, "SiO2": 0.499998},
        temperature_K=1800.0,
    )
    assert inside_slack.envelope_status == "inside"
    inside = bridge_evaluate(
        composition_mol={"K2O": 0.5, "SiO2": 0.5}, temperature_K=1800.0
    )
    assert inside.envelope_status == "inside"
    within_package_slack = bridge_evaluate(
        composition_mol={"K2O": 0.500005, "SiO2": 0.499995},
        temperature_K=1800.0,
    )
    assert within_package_slack.envelope_status == "inside"
    sparse = bridge_evaluate(
        composition_mol={"K2O": 0.500006, "SiO2": 0.499994},
        temperature_K=1800.0,
    )
    assert sparse.envelope_status == "outside_validated"
    with pytest.raises(ImccCompositionOutsideValidatedEnvelopeError):
        bridge_evaluate(
            composition_mol={**dict.fromkeys(OPENIMCC_PARENT_OXIDES, 0.001),
                             "K2O": 0.500006, "SiO2": 0.493994},
            temperature_K=1800.0,
        )


def test_species_coverage_edge_flag_contract_and_typed_notice() -> None:
    _openimcc_or_skip()
    from simulator.melt_backend.openimcc_bridge import (
        imcc_complex_saturation_notices,
    )

    for alkali in ("Na2O", "K2O"):
        for fraction in (0.50, 0.55):
            result = bridge_evaluate(
                composition_mol={alkali: fraction, "SiO2": 1.0 - fraction},
                temperature_K=1800.0,
                allow_out_of_envelope=True,
            )
            notices = imcc_complex_saturation_notices(
                result.flags,
                result.acid_sink_ratio,
                result.parent_oxide_x_star_ratios,
            )
            assert len(notices) == 1
            notice = notices[0]
            edge_flag = next(
                flag for flag in result.flags
                if flag.startswith("species-coverage-edge")
            )
            assert notice == {
                "kind": "imcc_complex_saturation",
                "flag": edge_flag,
                "reason": edge_flag,
                "acid_sink_ratio": result.acid_sink_ratio,
            }

    pinned = bridge_evaluate(
        composition_mol={"K2O": 0.55, "SiO2": 0.45},
        temperature_K=1800.0,
        allow_out_of_envelope=True,
    )
    assert any(flag.startswith("species-coverage-edge") for flag in pinned.flags)

    lunar = {
        "SiO2": 44.5,
        "TiO2": 1.5,
        "Al2O3": 13.5,
        "FeO": 16.5,
        "MgO": 9.0,
        "CaO": 11.0,
        "Na2O": 0.4,
        "K2O": 0.1,
    }
    for temperature_K in (1700.0, 2200.0):
        result = bridge_evaluate(
            composition_kg=lunar,
            temperature_K=temperature_K,
            allow_extrapolation=True,
        )
        assert imcc_complex_saturation_notices(
            result.flags,
            result.acid_sink_ratio,
            result.parent_oxide_x_star_ratios,
        ) == ()


def test_non_silica_notice_omits_ratio_when_result_has_no_parent_arrays() -> None:
    from simulator.melt_backend.openimcc_bridge import (
        imcc_complex_saturation_notices,
    )

    flag = (
        "species-coverage-edge: free x*(Al2O3) is below 0.1 of nominal "
        "x(Al2O3); the Ca–Al complex ladder has exhausted its acidic sink"
    )
    assert imcc_complex_saturation_notices((flag,), None, {}) == (
        {
            "kind": "imcc_complex_saturation",
            "flag": flag,
            "reason": flag,
            "sink_name": "Al2O3",
        },
    )


@pytest.mark.parametrize(
    "composition_mol, expected_sinks",
    [
        ({"CaO": 0.9, "Al2O3": 0.1}, ("Al2O3",)),
        (
            {"Na2O": 0.2, "CaO": 0.4, "Al2O3": 0.2, "TiO2": 0.2},
            ("Al2O3", "TiO2"),
        ),
    ],
)
def test_each_exhausted_non_silica_sink_gets_its_own_notice(
    composition_mol, expected_sinks
) -> None:
    _openimcc_or_skip()
    from simulator.melt_backend.openimcc_bridge import (
        imcc_complex_saturation_notices,
    )

    result = bridge_evaluate(
        composition_mol=composition_mol,
        temperature_K=1800.0,
        allow_extrapolation=True,
        allow_out_of_envelope=True,
    )
    edge_flags = tuple(
        flag for flag in result.flags
        if flag.startswith("species-coverage-edge")
    )
    actual_sinks = tuple(
        sink for sink in expected_sinks
        if any(f"x*({sink})" in flag for flag in edge_flags)
    )
    if actual_sinks != expected_sinks:
        pytest.skip(
            "installed openimcc does not emit the requested multi-sink coverage-edge flags"
        )

    notices = imcc_complex_saturation_notices(
        result.flags,
        result.acid_sink_ratio,
        result.parent_oxide_x_star_ratios,
    )
    assert len(notices) == len(expected_sinks)
    assert tuple(
        next(sink for sink in expected_sinks if f"x*({sink})" in row["flag"])
        for row in notices
    ) == expected_sinks
    for sink, notice in zip(expected_sinks, notices, strict=True):
        assert notice["sink_name"] == sink
        assert notice["sink_ratio"] == result.parent_oxide_x_star_ratios[sink]
        assert "acid_sink_ratio" not in notice


def test_bridge_extrapolation_and_envelope_flags_are_explicit() -> None:
    openimcc = _openimcc_or_skip()
    with pytest.raises(openimcc.ImccTOutsideDatapackDomainError) as temperature_refusal:
        bridge_evaluate(
            composition_mol={"SiO2": 0.5, "MgO": 0.5},
            temperature_K=1600.0,
        )
    assert "temperature" in str(temperature_refusal.value).lower()

    extrapolated = bridge_evaluate(
        composition_mol={"SiO2": 0.5, "MgO": 0.5},
        temperature_K=1600.0,
        allow_extrapolation=True,
    )
    assert extrapolated.extrapolated is True

    with pytest.raises(
        openimcc.ImccCompositionOutsideValidatedEnvelopeError
    ) as envelope_refusal:
        bridge_evaluate(
            composition_mol={**dict.fromkeys(OPENIMCC_PARENT_OXIDES, 0.001),
                             "SiO2": 0.484, "Na2O": 0.51},
            temperature_K=2200.0,
        )
    assert "bound 0.5" in str(envelope_refusal.value)

    outside = bridge_evaluate(
        composition_mol={"SiO2": 0.49, "Na2O": 0.51},
        temperature_K=2200.0,
        allow_out_of_envelope=True,
    )
    assert outside.envelope_status == "outside_validated"


def test_bridge_reports_single_cation_gamma_zhang_n_morb_anchor() -> None:
    _openimcc_or_skip()
    composition = {
        "SiO2": 45.94,
        "Al2O3": 16.0,
        "FeO": 10.67,
        "MgO": 7.09,
        "CaO": 11.21,
        "TiO2": 1.79,
        "Na2O": 2.27,
        "K2O": 2.49,
    }
    expected = {
        1473.15: {
            "KO0.5": 2.1891401806319048e-6,
            "NaO0.5": 0.00017560125503048718,
        },
        1673.15: {
            "KO0.5": 1.133192718678085e-5,
            "NaO0.5": 0.0005829856233241274,
        },
    }
    for temperature_K, anchors in expected.items():
        result = bridge_evaluate(
            composition_kg=composition,
            temperature_K=temperature_K,
            allow_extrapolation=True,
        )
        for component, anchor in anchors.items():
            row = result.activity_coefficients[component]
            assert row["value"] == pytest.approx(anchor, rel=1e-2)
            assert row["coefficient_basis"] == "single_cation"
            assert row["standard_state"] == {
                "convention": "raoultian_pure_endmember",
                "phase": "l",
                "component_basis": component,
            }


def test_single_cation_gamma_ideal_pure_oxide_limit() -> None:
    _openimcc_or_skip()
    result = bridge_evaluate(
        composition_mol={"SiO2": 1.0}, temperature_K=1800.0
    )
    assert result.activity_coefficients["SiO2"]["value"] == 1.0


@pytest.mark.parametrize(
    "composition",
    [
        {"SiO2": 2.0, "FeO": 1.0, "Fe2O3": 1.0},
        {"SiO2": 2.0, "Fe2O3": 1.0, "FeO": 1.0},
        {"SiO2": 2.0, "FeO_total": 1.0, "Fe2O3": 1.0},
        {"SiO2": 2.0, "Fe2O3": 1.0, "FeO_total": 1.0},
    ],
)
def test_cleaned_melt_fe_fold_is_order_independent(composition) -> None:
    # Fe-atom conservation: FeO_eq = FeO + 2*Fe2O3 = 1 + 2*1 = 3 mol, whatever the
    # mapping insertion order and whether FeO arrives as FeO or the FeO_total alias.
    from simulator.melt_backend.openimcc_bridge import _cleaned_melt_projection

    _wt, moles = _cleaned_melt_projection(composition)
    assert moles["FeO"] == pytest.approx(3.0, rel=0, abs=1e-12)
    assert moles["SiO2"] == pytest.approx(2.0, rel=0, abs=1e-12)


def test_openimcc_measured_ferric_split_keeps_feo_equivalent_projection_notice():
    from simulator.melt_backend.openimcc_bridge import _cleaned_melt_policy

    composition = {"SiO2": 2.0, "FeO": 1.0, "Fe2O3": 0.5}
    _source_wt, moles = _cleaned_melt_projection(composition)
    _policy_wt, policy = _cleaned_melt_policy(composition)

    assert moles["FeO"] == pytest.approx(2.0)
    assert "Fe2O3" not in moles
    assert policy["fe_redox_notice"] == {
        "code": "openimcc_ferric_component_collapsed",
        "message": "ferric component collapsed until d-072",
    }


def test_recorded_openimcc_pin_matches_pyproject_dependency() -> None:
    # The refusal remedies cite OPENIMCC_RECORDED_PIN; it must name the same openimcc
    # commit that pyproject installs, so a remedy can never point at a revision that
    # lacks the features the code requires. openimcc is a core dependency, and the
    # `imcc` extra is kept empty only so existing ".[imcc]" installs still resolve.
    import tomllib
    from pathlib import Path

    from simulator.melt_backend.openimcc_bridge import OPENIMCC_RECORDED_PIN

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )["project"]
    openimcc_requirements = [
        requirement
        for requirement in pyproject["dependencies"]
        if requirement.split("@", 1)[0].strip() == "openimcc"
    ]
    assert openimcc_requirements == [OPENIMCC_RECORDED_PIN]
    assert pyproject["optional-dependencies"]["imcc"] == []


def test_imported_openimcc_commit_comes_from_its_distribution(monkeypatch, tmp_path) -> None:
    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "site-packages/openimcc/__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    commit = "a" * 40

    class Distribution:
        files = [Path("openimcc/__init__.py")]

        @staticmethod
        def locate_file(entry):
            return tmp_path / "site-packages" / entry

        @staticmethod
        def read_text(name):
            assert name == "direct_url.json"
            return json.dumps({"vcs_info": {"commit_id": commit}})

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(
        openimcc_bridge.metadata, "distribution", lambda _name: Distribution()
    )

    assert imported_openimcc_commit() == commit


def test_imported_openimcc_commit_uses_source_checkout_without_dist_info(
    monkeypatch, tmp_path
) -> None:
    from importlib.metadata import PackageNotFoundError
    import subprocess

    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "checkout/src/openimcc/__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    checkout = tmp_path / "checkout"
    subprocess.run(
        ["git", "-C", str(checkout), "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(checkout), "add", "src/openimcc/__init__.py"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "source checkout",
        ],
        check=True,
        capture_output=True,
    )
    commit = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    def no_distribution(_name):
        raise PackageNotFoundError("openimcc")

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(openimcc_bridge.metadata, "distribution", no_distribution)
    assert imported_openimcc_commit() == commit


def test_imported_openimcc_commit_is_unverified_without_distribution_or_git(
    monkeypatch, tmp_path
) -> None:
    from importlib.metadata import PackageNotFoundError

    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "loose/openimcc.py"
    module_file.parent.mkdir()
    module_file.touch()

    def no_distribution(_name):
        raise PackageNotFoundError("openimcc")

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(openimcc_bridge.metadata, "distribution", no_distribution)
    monkeypatch.setattr(
        openimcc_bridge.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("no git checkout should be queried"),
    )

    assert imported_openimcc_commit() is None


def test_imported_openimcc_commit_requires_tracked_source_in_enclosing_repo(
    monkeypatch, tmp_path
) -> None:
    from importlib.metadata import PackageNotFoundError
    from subprocess import CalledProcessError

    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "project/vendor/openimcc/__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    (tmp_path / "project/.git").mkdir()

    def no_distribution(_name):
        raise PackageNotFoundError("openimcc")

    def git(args, **_kwargs):
        if args[3] == "ls-files":
            raise CalledProcessError(1, args)
        return SimpleNamespace(stdout="f" * 40 + "\n")

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(openimcc_bridge.metadata, "distribution", no_distribution)
    monkeypatch.setattr(openimcc_bridge.subprocess, "run", git)

    assert imported_openimcc_commit() is None


def test_imported_openimcc_commit_rejects_untracked_wheel_in_project_venv(
    monkeypatch, tmp_path
) -> None:
    from importlib.metadata import PackageNotFoundError

    from simulator.melt_backend import openimcc_bridge

    module_file = (
        tmp_path / "project/.venv/lib/python/site-packages/openimcc/__init__.py"
    )
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    (tmp_path / "project/.git").mkdir()

    def no_distribution(_name):
        raise PackageNotFoundError("openimcc")

    def git(args, **_kwargs):
        return SimpleNamespace(stdout="f" * 40 + "\n")

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(openimcc_bridge.metadata, "distribution", no_distribution)
    monkeypatch.setattr(openimcc_bridge.subprocess, "run", git)

    assert imported_openimcc_commit() is None


def test_imported_openimcc_commit_ignores_shadowed_distribution(monkeypatch, tmp_path) -> None:
    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "checkout/src/openimcc/__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    (tmp_path / "checkout/.git").mkdir()
    stale_file = tmp_path / "site-packages/openimcc/__init__.py"
    stale_file.parent.mkdir(parents=True)
    stale_file.touch()
    stale_commit = "c" * 40
    checkout_commit = "d" * 40

    class StaleDistribution:
        files = [Path("openimcc/__init__.py")]

        @staticmethod
        def locate_file(entry):
            return tmp_path / "site-packages" / entry

        @staticmethod
        def read_text(_name):
            return json.dumps({"vcs_info": {"commit_id": stale_commit}})

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(
        openimcc_bridge.metadata, "distribution", lambda _name: StaleDistribution()
    )
    monkeypatch.setattr(
        openimcc_bridge.subprocess,
        "run",
        lambda args, **_kwargs: SimpleNamespace(stdout=f"{checkout_commit}\n"),
    )

    assert imported_openimcc_commit() == checkout_commit


def test_imported_openimcc_commit_mismatch_fails_the_pin_guard(monkeypatch, tmp_path) -> None:
    from simulator.melt_backend import openimcc_bridge

    module_file = tmp_path / "site-packages/openimcc/__init__.py"
    module_file.parent.mkdir(parents=True)
    module_file.touch()
    installed = "e" * 40

    class Distribution:
        files = [Path("openimcc/__init__.py")]

        @staticmethod
        def locate_file(entry):
            return tmp_path / "site-packages" / entry

        @staticmethod
        def read_text(_name):
            return json.dumps({"vcs_info": {"commit_id": installed}})

    monkeypatch.setattr(
        openimcc_bridge, "_openimcc", SimpleNamespace(__file__=str(module_file))
    )
    monkeypatch.setattr(
        openimcc_bridge.metadata, "distribution", lambda _name: Distribution()
    )
    pinned = openimcc_bridge.OPENIMCC_RECORDED_PIN.rsplit("@", 1)[-1]
    remedy = f"install --no-deps {openimcc_bridge.OPENIMCC_RECORDED_PIN!r}"
    with pytest.raises(AssertionError, match="installed vs pinned"):
        assert imported_openimcc_commit() == pinned, (
            f"installed vs pinned: {installed} != {pinned}; remedy: {remedy}"
        )


def test_imported_openimcc_commit_matches_recorded_pin_when_importable() -> None:
    from simulator.melt_backend import openimcc_bridge

    if openimcc_bridge._openimcc is None:
        pytest.skip("openimcc is an optional dependency")
    installed = imported_openimcc_commit()
    pinned = openimcc_bridge.OPENIMCC_RECORDED_PIN.rsplit("@", 1)[-1]
    assert installed is not None, (
        "installed openimcc commit is unverified; remedy: install "
        f"--no-deps {openimcc_bridge.OPENIMCC_RECORDED_PIN!r}"
    )
    assert installed == pinned, (
        f"installed openimcc commit {installed} does not match pinned commit "
        f"{pinned}; remedy: install --no-deps "
        f"{openimcc_bridge.OPENIMCC_RECORDED_PIN!r}"
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_evaluate_default_tracks_runtime_backend_pack(monkeypatch) -> None:
    _openimcc_or_skip()
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core")
    expected_pack = openimcc_bridge._load_pack("published-core")
    result = bridge_evaluate(
        composition_mol={"SiO2": 0.95, "K2O": 0.05}, temperature_K=2200.0
    )

    assert result.pack_model_id == expected_pack.model_id
    assert result.pack_digest == openimcc_bridge._pack_digest(expected_pack)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_evaluate_cache_request_names_selected_default_pack(monkeypatch) -> None:
    from simulator import engine_cache
    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(openimcc_bridge, "DEFAULT_BACKEND_PACK_NAME", "published-ext")
    monkeypatch.setattr(engine_cache, "record_engine_open", lambda *_args: None)
    requests = []

    def cache_call(engine, request, solve, *, disclosure_runtime=None):
        requests.append((engine, request))
        return solve()

    monkeypatch.setattr(engine_cache, "cached_engine_call", cache_call)
    monkeypatch.setattr(
        openimcc_bridge,
        "_evaluate_uncached",
        lambda **_kwargs: SimpleNamespace(to_hot=lambda: {"ok": True}),
    )
    monkeypatch.setattr(
        OpenImccBridgeResult,
        "from_hot",
        classmethod(lambda _cls, payload: payload),
    )

    result = openimcc_bridge.evaluate(
        composition_mol={"SiO2": 1.0}, temperature_K=1700.0
    )

    assert result == {"ok": True}
    assert requests[0][0] == "openimcc"
    assert requests[0][1]["pack"] == "published-ext"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_redox_result_keeps_its_type_across_cache_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openimcc = pytest.importorskip("openimcc")
    from simulator import engine_cache
    from simulator.melt_backend.openimcc_bridge import (
        OpenImccRedoxResult,
        evaluate_redox,
    )

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE", str(tmp_path / "redox-cache.sqlite"))
    engine_cache.engine_cache_counters(reset=True)
    original = openimcc.evaluate_redox
    expected = original({"Fe": 1.0, "O": 1.0}, 1700.0, "closed")
    calls = 0

    def counted(inventory, temperature_K, mode, *, lambda_imposed=None):
        nonlocal calls
        calls += 1
        return expected

    monkeypatch.setattr(openimcc, "evaluate_redox", counted)
    request = {"Fe": 1.0, "O": 1.0}
    cold = evaluate_redox(request, 1700.0, "closed")
    warm = evaluate_redox(request, 1700.0, "closed")

    assert isinstance(cold, OpenImccRedoxResult)
    assert isinstance(warm, OpenImccRedoxResult)
    assert warm == cold
    assert warm.temperature_K == expected.temperature_K
    assert warm.mode == expected.mode
    assert warm.lambda_ln_f_o2 == expected.lambda_ln_f_o2
    assert dict(warm.parent_activity) == {"FeO": expected.parent_activity["FeO"]}
    assert warm.ferric_fe_mol == expected.ferric_fe_mol
    assert warm.ferrous_fe_mol == expected.ferrous_fe_mol
    assert warm.metal_buffered is expected.metal_buffered
    assert warm.flags == expected.flags
    assert warm.extrapolated_redox_rows == expected.extrapolated_redox_rows
    assert warm.active_row_band_intersection_K == expected.active_row_band_intersection_K
    assert warm.redox_pack_digest == expected.redox_pack_digest
    assert calls == 1
    assert engine_cache.engine_cache_counters(reset=True)["openimcc"] == {
        "hits": 1,
        "misses": 1,
        "stores": 1,
        "store_error": 0,
        "read_error": 0,
        "conflicts": 0,
    }


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_candidate_redox_pack_keeps_the_raw_valence_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openimcc = pytest.importorskip("openimcc")
    from simulator import engine_cache
    from simulator.melt_backend.openimcc_bridge import evaluate_redox

    expected = object()
    calls = []

    def cached_call(*_args, **_kwargs):
        raise AssertionError("candidate valence amounts must stay in the raw result")

    def counted(
        inventory,
        temperature_K,
        mode,
        *,
        lambda_imposed=None,
        redox_pack_path=None,
    ):
        calls.append((inventory, temperature_K, mode, lambda_imposed, redox_pack_path))
        return expected

    monkeypatch.setattr(engine_cache, "cached_engine_call", cached_call)
    monkeypatch.setattr(engine_cache, "record_engine_open", lambda *_args: None)
    monkeypatch.setattr(openimcc, "evaluate_redox", counted)
    inventory = {"Fe": 1.0, "O": 1.0}

    result = evaluate_redox(
        inventory,
        1700.0,
        "imposed",
        lambda_imposed=-12.0,
        redox_pack_path="candidate-pack.json",
    )

    assert result is expected
    assert calls == [
        (inventory, 1700.0, "imposed", -12.0, "candidate-pack.json")
    ]


@pytest.mark.engine_cache_off
def test_openimcc_canonical_predictions_match_chemistry_version_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    openimcc = pytest.importorskip("openimcc")
    from simulator import engine_cache
    from simulator.canonical import canonical_json_dumps
    from simulator.melt_backend.openimcc_bridge import (
        evaluate_gas,
        evaluate_redox,
    )

    # Live chemistry pin. A cached row could hide an unbumped chemistry change.
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE", raising=False)
    melt = bridge_evaluate(
        composition_mol={"SiO2": 0.7, "FeO": 0.2, "Na2O": 0.1},
        temperature_K=2200.0,
        pack="default",
    )
    redox = evaluate_redox({"Fe": 1.0, "O": 1.0}, 1700.0, "closed")
    gas = evaluate_gas(
        melt.parent_oxide_activities,
        2200.0,
        1.0e-6,
        openimcc.load_gas_datapack(),
        gas_pack_selection="default",
    )
    predictions = {
        "evaluate": {
            "parent_oxide_activities": dict(melt.parent_oxide_activities),
            "parent_oxide_x_star_ratios": dict(melt.parent_oxide_x_star_ratios),
            "acid_sink_ratio": melt.acid_sink_ratio,
        },
        "redox": redox.lean(),
        "gas": dict(gas),
    }
    digest = hashlib.sha256(
        canonical_json_dumps(predictions).encode("ascii")
    ).hexdigest()

    assert digest == engine_cache.OPENIMCC_CANONICAL_OUTPUT_SHA256, (
        "OpenIMCC predictions changed: bump ENGINE_CHEMISTRY_VERSION[openimcc] "
        "and re-pin"
    )


def test_cleaned_melt_passes_every_registered_component(monkeypatch):
    package = _openimcc_or_skip()
    from simulator.melt_backend import openimcc_bridge as bridge

    def check():
        for entry in package.supported_trace_oxides():
            name = entry.oxide
            composition = {"SiO2": 0.5, "CaO": 0.3, "FeO": 0.2, name: 1e-4}
            direct = package.evaluate(composition, 1800.0)
            cleaned = evaluate_cleaned_melt(composition, 1800.0)
            assert cleaned.policy["status"] == "direct", name
            assert name in cleaned.composition_wt_pct
            assert cleaned.bridge.parent_oxide_activities[name] == pytest.approx(
                direct.activity(name), rel=1e-12, abs=0
            )
            assert name in cleaned.single_cation_activities
            if name == "Ag2O":
                assert cleaned.single_cation_activities[name] ** 2 == pytest.approx(
                    direct.activity(name), rel=1e-12, abs=0
                )
                assert "AgO0.5" in cleaned.bridge.activity_coefficients

    check()
    original = bridge._cleaned_melt_projection

    def parents_only(composition):
        weights, cleaned = original(composition)
        return weights, {k: v for k, v in cleaned.items() if k in OPENIMCC_PARENT_OXIDES}

    monkeypatch.setattr(bridge, "_cleaned_melt_projection", parents_only)
    with pytest.raises(AssertionError):
        check()


def test_gas_preserves_channel_diagnostics_on_cache_hit(monkeypatch, tmp_path):
    package = _openimcc_or_skip()
    from simulator.melt_backend.openimcc_bridge import evaluate_gas

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE", str(tmp_path / "gas-cache.sqlite"))
    gas = package.load_gas_datapack()
    melt = bridge_evaluate(
        composition_mol={"SiO2": 0.7, "FeO": 0.3, "P2O5": 0.001},
        temperature_K=2200.0,
    )
    args = melt.parent_oxide_activities, 2200.0, 1e-6, gas
    expected = package.evaluate_gas(*args, allow_extrapolation=True)
    for _ in range(2):
        actual = evaluate_gas(*args, allow_extrapolation=True)
        assert dict(actual) == dict(expected)
        assert actual.omitted_channels == expected.omitted_channels
        assert actual.domain_flags == expected.domain_flags


def test_vanishing_oxide_melts_converge():
    _openimcc_or_skip()
    first = {
        "Ag": 1.9044727877515412e-07,
        "Al2O3": 1.3599902321633295,
        "As": 1.0967841865285478e-06,
        "Au": 2.085958572632097e-08,
        "B": 0.00019003890061400624,
        "Ba": 0.0008975600642134792,
        "Bi": 2.4575516599133313e-08,
        "Br": 3.2137322844247587e-06,
        "CaO": 2.0135892478312507,
        "Cd": 2.7411895079403915e-07,
        "Ce2O3": 0.0002130026991777999,
        "Cr2O3": 0.006563177352898489,
        "Cs": 1.1592755330998505e-06,
        "Cu": 0.00016164042706365528,
        "Dy2O3": 4.20533256223225e-05,
        "Er2O3": 2.4779772974003633e-05,
        "Eu2O3": 3.7184120720637316e-06,
        "F": 0.004325248807517177,
        "Fe2O3": 2.5956066098660007e-11,
        "FeO": 1.9554781338633877e-10,
        "Ga": 7.366007327701791e-05,
        "Gd2O3": 3.822767923108917e-05,
        "Ge": 7.071184481747926e-06,
        "HfO2": 3.1651027289974316e-05,
        "Ho2O3": 8.951621435958163e-06,
        "I": 4.0469821820252035e-07,
        "In": 4.472993162303401e-08,
        "Ir": 4.275002763829228e-08,
        "K2O": 0.0019463363498886943,
        "La2O3": 8.730964684295656e-05,
        "Li": 0.0014800580083842996,
        "Lu2O3": 3.304006100581209e-06,
        "MgO": 1.9514035409299006,
        "MnO": 0.024793436327014164,
        "Mo": 1.6057742435935962e-06,
        "Na2O": 1.0339757656912846e-25,
        "Nb": 0.00013267037657185878,
        "Nd2O3": 0.0001323325750233767,
        "Os": 3.7796992087109955e-08,
        "P2O5": 0.007236449922754897,
        "Pb": 5.9488045819616044e-06,
        "Pr2O3": 2.6792994567377924e-05,
        "Pt": 6.31826448802795e-08,
        "Rb": 3.0045240950940116e-05,
        "Sb": 2.5307825011958866e-07,
        "Sc2O3": 0.00043412808320737663,
        "Se": 1.951020484390543e-06,
        "SiO2": 0.01890849749760994,
        "Sm2O3": 3.415649466376944e-05,
        "Sn": 2.5958055542550008e-06,
        "Sr": 0.0016412056162362306,
        "Tb2O3": 6.701782013152593e-06,
        "Te": 1.609969056142169e-07,
        "TiO2": 0.192797135880196,
        "Tm2O3": 3.5404133184326533e-06,
        "V": 0.0024196231155000237,
        "W": 1.3968127962068969e-06,
        "Y2O3": 0.00025995526130272444,
        "Yb2O3": 2.1818427195518682e-05,
        "Zn": 0.0003142123762063946,
    }
    second = {
        **first,
        "Al2O3": 1.3599890878147374,
        "CaO": 2.0134994278804794,
        "Cr2O3": 0.006208369818265809,
        "K2O": 0.0018733523832993044,
        "MgO": 1.9308611362011143,
        "MnO": 0.024575268726615283,
        "SiO2": 0.01520521539498164,
        "TiO2": 0.19279379310184377,
    }
    assert evaluate_cleaned_melt(first, 2473.15).single_cation_activities["SiO2"] > 0
    assert evaluate_cleaned_melt(second, 2473.15).single_cation_activities["SiO2"] > 0


# engine_cache_off: use a private disk cache with a controlled gas request.
@pytest.mark.engine_cache_off
def test_unavailable_trace_notices_survive_reopen(monkeypatch, tmp_path):
    package = _openimcc_or_skip()
    from engines.builtin.vapor_pressure import _build_high_t_melt_activity_authority
    from simulator import engine_cache
    from simulator.diagnostic_helpers.binary_pot_battery import _OpenImccBatteryBackend
    from simulator.melt_backend import openimcc_bridge as bridge

    path = tmp_path / "trace.sqlite"
    monkeypatch.setenv("REGOLITH_ENGINE_CACHE", str(path))
    composition = {"SiO2": 0.5, "MgO": 0.2, "CaO": 0.2, "Al2O3": 0.1, "Yb2O3": 1e-6}
    temperature = 1873.0
    backend = _OpenImccBatteryBackend("openimcc")
    melt_backend = bridge.OpenImccMeltBackend()
    assert melt_backend.initialize({})
    # Request the trace explicitly at the package boundary. The default
    # gas channels only see parents with an available activity.
    evaluate_gas = package.evaluate_gas
    weights = bridge._composition_wt_pct_from_moles(composition)

    def trace_gas(activities, temperature_K, pressure_bar, gas_pack, **kwargs):
        from openimcc import trace_components
        from openimcc.kernel import ImccNonconvergenceError

        def refuse(*args, **kwargs):
            raise ImccNonconvergenceError("trace solve failed", {})

        with monkeypatch.context() as patch:
            patch.setattr(trace_components, "_redox_trace_result", refuse)
            return evaluate_gas(
                activities, temperature_K, pressure_bar, gas_pack,
                composition_wt_pct=weights, gas_species=("SiO", "Yb"),
            )

    monkeypatch.setattr(package, "evaluate_gas", trace_gas)

    def observe():
        melt = evaluate_cleaned_melt(composition, temperature).bridge
        assert "Yb2O3" not in melt.parent_oxide_activities
        assert all(type(item) is str for item in (*melt.flags, *melt.notices))
        assert all(type(item) is str for item in (*melt.labels.flags, *melt.labels.notices))
        trace = next(str(n) for n in melt.notices if "trace_activity_unavailable" in n)
        assert "Yb2O3" in trace and "oxygen fugacity" in trace
        authority = _build_high_t_melt_activity_authority(
            composition_mol=composition, temperature_K=temperature, controls={},
            below_cap_fe_activity=1.0, below_cap_fe_activity_basis="test",
        )
        assert trace in authority["openimcc_notices"]
        assert any(trace in n.get("message", "") for n in authority["notices"])
        assert trace in melt_backend.equilibrate(
            temperature_C=temperature - 273.15, composition_mol=composition,
        ).warnings
        gas = bridge.evaluate_gas(
            melt.parent_oxide_activities, temperature, 1e-9, backend._gas,
            parent_oxides=melt.parent_oxides, allow_extrapolation=True,
        )
        assert "Yb" not in gas and gas["SiO"] > 0
        omitted = gas.omitted_channels["Yb"]
        assert type(omitted) is str
        assert all(v is None or type(v) is str for v in gas.domain_flags.values())
        assert omitted.startswith("trace_parent_not_evaluated: Yb:")
        assert "trace solve failed" in omitted
        result = backend.equilibrate(
            temperature_C=temperature - 273.15, composition_mol=composition, fO2_log=-9,
        )
        assert "Yb" not in result.vapor_pressures_Pa
        diagnostics = result.diagnostics["openimcc_gas"]
        assert type(diagnostics["omitted_channels"]["Yb"]) is str
        assert all(v is None or type(v) is str for v in diagnostics["domain_flags"].values())
        reasons = [n["reason"] for n in result.imcc_notices if "reason" in n]
        assert trace in reasons
        assert any(omitted in reason for reason in reasons)
        return trace, omitted

    cold = observe()
    engine_cache._forget_process_cache(path)
    engine_cache.engine_cache_counters(reset=True)
    assert observe() == cold
    counts = engine_cache.engine_cache_counters(reset=True)["openimcc"]
    assert counts["hits"] >= 2 and counts["misses"] == 0

    monkeypatch.setattr(bridge, "unavailable_trace_notices", lambda notices: [])
    with pytest.raises(AssertionError):
        observe()


def test_positive_chromium_and_zinc_reach_gas_channels():
    from openimcc import load_gas_datapack
    from simulator.melt_backend import openimcc_bridge as bridge

    temperature = 1873.0
    # Fe supplies the redox couple needed to evaluate ZnO alongside Cr2O3.
    composition = {
        "SiO2": 0.4, "FeO": 0.1, "MgO": 0.2, "CaO": 0.2, "Al2O3": 0.1,
        "Cr2O3": 1e-5, "ZnO": 1e-5,
    }
    melt = evaluate_cleaned_melt(composition, temperature).bridge
    gas = bridge.evaluate_gas(
        melt.parent_oxide_activities, temperature, 1e-9, load_gas_datapack(),
        parent_oxides=melt.parent_oxides, allow_extrapolation=True,
    )
    assert composition.keys() <= set(melt.parent_oxides)
    for oxide, species in (("Cr2O3", "Cr"), ("ZnO", "Zn")):
        assert melt.parent_oxide_activities[oxide] > 0
        assert species not in gas.omitted_channels
        assert gas[species] > 0
