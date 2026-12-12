"""Shared fixtures for the builtin chemistry provider tests.

Scoped to ``tests/chemistry/``. The YAML fixtures are module-scoped so they
are constructed once per test module. The canonical provider full-run fixture
is package-scoped so byte-identical consumers in separate provider modules can
share it. Pytest only injects these fixtures where a test explicitly requests
them, so the kernel test files (which do not request them) are unaffected.
"""

from __future__ import annotations

from collections import defaultdict

import pytest

from simulator.core import PyrolysisSimulator
from simulator.state import CampaignPhase, DecisionType
from tests.chemistry.support import (
    _build_sim,
    _force_vaporock_unavailable_for_sim,
    _load_yaml,
)

# Re-exported for tests that import it from this conftest
# (tests/chemistry/test_l5_thermoengine_path.py); __all__ makes the re-export explicit.
__all__ = ("_force_vaporock_unavailable_for_sim",)


@pytest.fixture(scope="module")
def vapor_pressure_data() -> dict:
    return _load_yaml("vapor_pressures.yaml")


@pytest.fixture(scope="module")
def feedstocks_data() -> dict:
    return _load_yaml("feedstocks.yaml")


@pytest.fixture(scope="module")
def setpoints_data() -> dict:
    return _load_yaml("setpoints.yaml")


def _simulator_ledger_fingerprint(sim: PyrolysisSimulator) -> tuple:
    sim.atom_ledger.assert_balanced()
    return (
        tuple(sorted(sim.atom_ledger.total_mol_by_account().items())),
        tuple(sorted(sim.atom_ledger.mol_by_species().items())),
        tuple(sorted(sim.melt.composition_kg.items())),
        tuple(sorted(sim.product_ledger().items())),
    )


@pytest.fixture(
    scope="package",
    params=[
        pytest.param(
            ("lunar_mare_low_ti", None),
            id="lunar_mare_low_ti-None",
        ),
        pytest.param(
            ("mars_basalt", {"C": 60.0}),
            id="mars_basalt-additives_kg1",
        ),
        pytest.param(
            ("s_type_asteroid_silicate", None),
            id="s_type_asteroid_silicate-None",
        ),
    ],
)
def full_builtin_provider_run(request):
    """Run one canonical C0 -> C6 input for all provider-family consumers."""

    feedstock_key, additives_kg = request.param
    sim = _build_sim(
        feedstock_key,
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
        additives_kg=additives_kg,
    )
    sim.start_campaign(CampaignPhase.C0)
    decision_choice = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    steps = 0
    while not sim.is_complete() and steps < 5000:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()
        steps += 1
    return feedstock_key, additives_kg, sim


@pytest.fixture(scope="package")
def _full_builtin_provider_run_fingerprint(full_builtin_provider_run):
    return _simulator_ledger_fingerprint(full_builtin_provider_run[2])


@pytest.fixture(autouse=True)
def _guard_full_builtin_provider_run(request):
    if "full_builtin_provider_run" not in request.fixturenames:
        yield
        return
    _, _, sim = request.getfixturevalue("full_builtin_provider_run")
    expected = request.getfixturevalue("_full_builtin_provider_run_fingerprint")
    yield
    assert _simulator_ledger_fingerprint(sim) == expected


def _atom_check(proposal, registry, *, tol: float) -> dict:
    """Independent atom-balance re-derivation for a LedgerTransitionProposal.

    Sums (credits - debits) per element across every (account, species,
    mol) entry on both sides of the proposal, asserts the worst absolute
    net is below ``tol``, and returns the per-element net dict.

    ``tol`` is REQUIRED (no default) — provider call sites have
    historically diverged on the appropriate tolerance band (1e-12 for
    pure-IEEE-754 sibling-stoich proposals; 1e-9 for proposals built
    from kg-side legacy spec payloads where mol→kg→mol round-trips
    accumulate ULP). Force every call site to declare its own band so
    the choice is auditable.

    Helper -- intentionally not a pytest fixture; lives at module scope
    so any test file can import it directly via
    ``from tests.chemistry.conftest import _atom_check``.
    """
    from simulator.accounting.formulas import resolve_species_formula

    net: dict = defaultdict(float)
    for side, sign in ((proposal.debits, -1.0), (proposal.credits, +1.0)):
        for _account, species_mol in side.items():
            for sp, mol in species_mol.items():
                formula = resolve_species_formula(sp, registry)
                for element, atoms in formula.atom_moles(float(mol)).items():
                    net[element] += sign * float(atoms)
    worst = max((abs(v) for v in net.values()), default=0.0)
    assert worst < tol, f"atom-balance net: {dict(net)}; worst {worst}"
    return dict(net)
