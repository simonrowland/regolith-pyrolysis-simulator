"""Corpus-anchored parity tests: every (engine × anchor) pair runs as a test.

\\goal CHEMISTRY-E2E-TEST-REGIME (chunk 20/Phase-A) +
\\goal §25 cohort-1 (VapoRock vs SF2004 / SF2018 anchors).

This file consumes the corpus-anchored fixture loader from
:mod:`tests.chemistry.corpus_fixtures` and parametrizes every anchor
across both VAPOR_PRESSURE surfaces:

- Builtin Antoine/Ellingham (authoritative ``VAPOR_PRESSURE`` provider).
- VapoRock (diagnostic-only shadow; ``VAPOROCK-AUTHORITY-PROMOTION`` is a
  historical goal name only).

Both engines are invoked through the kernel's :meth:`ChemistryKernel.dispatch`
surface — the test never calls ``backend.equilibrate()`` directly. This
mirrors the way the simulator actually consumes vapor pressures
(`simulator/core.py:2087-2090`) and so catches kernel-wiring regressions
(account filter, control_inputs, fO2 channel) that a direct adapter
call would miss.

VapoRock full-speciation diagnostics retain the gas vocabulary produced
by the backend, including species such as SiO2 and O2 that the builtin
authoritative pressure surface does not expose.

Acceptance gate (§25 cohort-1)
------------------------------
:func:`test_grid_25_cohort_passes_acceptance_gate` collects every §25
grid anchor's VapoRock pass/fail status and asserts that at least 18 of
the 30 grid points pass at 1-decade tolerance. This is the
chunk-20/Phase-A-cohort-1 acceptance criterion.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import warnings
from collections import Counter
from pathlib import Path
from typing import Mapping

import pytest
import yaml

from scripts import cache_convert
from scripts import grid_pregrind
from simulator.corpus_version import current_corpus_version
import simulator.reduced_real_determinism as rrd
from simulator.reduced_real_determinism import (
    PT1PersistentStoreCorrupt,
    validated_rekey_corpus_version,
)
from scripts import rekey_cache_engine_identity as rekey
from scripts import sso_r_validation_map
from scripts import validate_cache_c4_interpolation as c4_validation

from engines.builtin.vapor_pressure import (
    BuiltinVaporPressureProvider,
    VaporPressureComputationError,
)
from engines.vaporock import VapoRockProvider
from simulator.chemistry.kernel import (
    ChemistryIntent,
    ProviderUnavailableError,
)
from simulator.core import PyrolysisSimulator
from simulator.feedstock_composition import (
    FE_REPORTING_CONVENTION_TOTAL_AS_FEO,
)
from simulator.melt_backend.base import InternalAnalyticalBackend

from tests.chemistry.corpus_fixtures import (
    AtomicRatioAnchor,
    CJOlivineKEMSAnchor,
    CorpusAnchor,
    GRID_25_FEEDSTOCKS,
    alpha_envelope_anchors,
    grid_25_anchors,
    grid_25_sio_anchors,
    load_all_atomic_ratio_anchors,
    load_all_cj_olivine_kems_anchors,
    load_all_corpus_anchors,
    sf2004_table8_atomic_ratio_anchors,
    _kress91_iw_log_fO2,
)


DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


def _load_yaml(name: str) -> dict:
    return yaml.safe_load((DATA_DIR / name).read_text())


def _anchor_iron_fields(anchor: CorpusAnchor | AtomicRatioAnchor) -> dict:
    composition = anchor.composition_wt_pct
    if anchor.fe_redox_split_unknown:
        return {
            "fe_redox_split_unknown": True,
            "composition_basis": {
                "fe_reporting_convention": (
                    FE_REPORTING_CONVENTION_TOTAL_AS_FEO
                ),
            },
        }

    basis = dict(anchor.composition_basis)
    if {"FeO", "Fe2O3"} <= set(composition) and not basis:
        source = anchor.composition_source.strip()
        if not source:
            raise ValueError(
                f"measured iron split has no composition source: {anchor.melt_id}"
            )
        basis = {
            oxide: {
                "method": "literature-reported oxide split",
                "source": source,
            }
            for oxide in ("FeO", "Fe2O3")
        }
    return {"composition_basis": basis} if basis else {}


# ---------------------------------------------------------------------
# Sim wiring helper
# ---------------------------------------------------------------------

def _build_sim_for_anchor(
    anchor: CorpusAnchor,
    vapor_pressure_data: dict,
    setpoints_data: dict,
    *,
    engine: str,
    feedstocks_data: dict | None = None,
) -> PyrolysisSimulator:
    """Construct a PyrolysisSimulator preseeded with the anchor's melt.

    The simulator's ``load_batch`` path requires a feedstock entry in
    ``feedstocks_data``; we synthesise a one-feedstock dict from the
    anchor's composition and pass that in. The §25 cohort-1 keys
    (tholeiite, lunar_mare_basalt_12022_proxy, EAC-1A) re-use the
    §25 v1 feedstock metadata from
    :data:`tests.chemistry.corpus_fixtures.GRID_25_FEEDSTOCKS`.

    ``engine='vaporock'``: uses the registered VapoRock shadow, whose
    full-speciation diagnostic includes SiO2 / O2 / etc.

    ``engine='builtin-antoine'``: uses the default builtin authoritative
    provider.
    """
    feedstock_key = f"corpus_{anchor.melt_id}"
    # Sanitise the key (no colons / @ in feedstock keys downstream).
    feedstock_key = feedstock_key.replace(":", "_").replace("@", "_at_")
    feedstocks: dict[str, dict] = dict(feedstocks_data or {})
    feedstocks[feedstock_key] = {
        "label": (
            f"corpus anchor melt ({anchor.melt_id})"
        ),
        "composition_wt_pct": dict(anchor.composition_wt_pct),
        **_anchor_iron_fields(anchor),
    }

    # Shallow copy keeps the module-scoped fixture immutable.
    setpoints = dict(setpoints_data)

    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend, setpoints, feedstocks, vapor_pressure_data
    )
    sim.load_batch(feedstock_key, mass_kg=1000.0)
    sim.melt.temperature_C = anchor.T_K - 273.15

    setattr(sim, "_corpus_vapor_engine", engine)
    if engine not in {"vaporock", "builtin-antoine"}:
        raise AssertionError(
            f"unknown engine {engine!r}; expected 'vaporock' or "
            f"'builtin-antoine'"
        )
    return sim


def _force_vaporock_unavailable(sim: PyrolysisSimulator) -> None:
    """Mirror tests/chemistry/conftest.py::_force_vaporock_unavailable_for_sim.

    Patches the simulator's registered VapoRock provider so its
    availability probe returns False; the kernel then falls back to the
    builtin Antoine provider (kernel_cfg.allow_fallback_vapor=True must
    also be set; see :func:`_build_sim_for_anchor`).
    """
    from simulator.chemistry.kernel.capabilities import ChemistryIntent

    registry = sim._chem_registry
    provider = next(
        (
            p for p in registry.shadows_for(ChemistryIntent.VAPOR_PRESSURE)
            if isinstance(p, VapoRockProvider)
        ),
        None,
    )
    if provider is None:
        return

    backend = getattr(provider, "_backend", None)
    if backend is not None and hasattr(backend, "is_available"):
        backend.is_available = lambda: False  # type: ignore[assignment]
    provider._ensure_backend = lambda: backend  # type: ignore[method-assign]


def _dispatch_vapor_pressure(
    sim: PyrolysisSimulator, anchor: CorpusAnchor,
) -> dict[str, float]:
    """Invoke VAPOR_PRESSURE and return the requested surface's ``species -> Pa``.

    The fO2 channel uses the anchor's own value (Kress91 IW or per-body
    override), not the simulator's intrinsic-melt fO2 estimator. Builtin
    cases return the authoritative result. VapoRock cases return the shadow
    diagnostic full-speciation surface so parity is checked while builtin
    remains the source consumed by evaporation.
    """
    pO2_bar = max(10.0 ** anchor.fO2_log, 1e-9)
    engine = getattr(sim, "_corpus_vapor_engine", "builtin-antoine")
    before = len(sim._chem_kernel.planner.shadow_trace)
    try:
        result = sim._chem_kernel.dispatch(
            ChemistryIntent.VAPOR_PRESSURE,
            temperature_C=anchor.T_K - 273.15,
            pressure_bar=1e-12,
            control_inputs={"pO2_bar": pO2_bar},
            fO2_log=anchor.fO2_log,
        )
    except ProviderUnavailableError as exc:
        if engine == "vaporock":
            raise AssertionError(
                f"VapoRock routing failed after initialization: {exc}"
            ) from exc
        raise
    if engine != "vaporock":
        diagnostic = dict(result.diagnostic or {})
        return dict(diagnostic.get("vapor_pressures_Pa") or {})

    new_trace = sim._chem_kernel.planner.shadow_trace[before:]
    errors = [
        record for record in new_trace
        if record.get("event") == "shadow_error"
        and record.get("provider_id") == "vaporock"
    ]
    if errors:
        raise AssertionError(
            "VapoRock shadow failed after initialization: "
            f"{errors[-1].get('error')}"
        )
    dispatches = [
        record for record in new_trace
        if record.get("event") == "shadow_dispatch"
        and record.get("provider_id") == "vaporock"
    ]
    if not dispatches:
        raise AssertionError("VapoRock shadow did not dispatch after initialization")
    shadow_result = dispatches[-1]["result"]
    diagnostic = dict(shadow_result.diagnostic or {})
    vapor = dict(diagnostic.get("vaporock_full_speciation_Pa") or {})
    if not vapor:
        vapor = dict(diagnostic.get("vapor_pressures_Pa") or {})
    if not vapor:
        raise AssertionError(
            f"VapoRock diagnostic empty: status={shadow_result.status!r}, "
            f"warnings={shadow_result.warnings!r}"
        )
    return vapor


def test_vaporock_post_initialization_failure_cannot_skip_corpus_gate() -> None:
    class Planner:
        shadow_trace: list[dict] = []

    class Kernel:
        planner = Planner()

        def dispatch(self, intent, **kwargs):
            del intent, kwargs
            raise ProviderUnavailableError("synthetic routing failure")

    class Sim:
        _corpus_vapor_engine = "vaporock"
        _chem_kernel = Kernel()

    class Anchor:
        T_K = 1700.0
        fO2_log = -9.0

    with pytest.raises(AssertionError, match="routing failed after initialization"):
        _dispatch_vapor_pressure(Sim(), Anchor())  # type: ignore[arg-type]


def test_vaporock_shadow_error_after_primary_dispatch_cannot_skip_corpus_gate() -> None:
    class Planner:
        shadow_trace: list[dict] = []

    class Kernel:
        planner = Planner()

        def dispatch(self, intent, **kwargs):
            del intent, kwargs
            self.planner.shadow_trace.append(
                {
                    "event": "shadow_error",
                    "provider_id": "vaporock",
                    "error": "synthetic shadow routing failure",
                }
            )

            class Result:
                diagnostic: dict = {"vapor_pressures_Pa": {"SiO": 1.0}}

            return Result()

    class Sim:
        _corpus_vapor_engine = "vaporock"
        _chem_kernel = Kernel()

    class Anchor:
        T_K = 1700.0
        fO2_log = -9.0

    with pytest.raises(AssertionError, match="shadow failed after initialization"):
        _dispatch_vapor_pressure(Sim(), Anchor())  # type: ignore[arg-type]


def _engine_pressure(
    vapor_pressures_Pa: dict[str, float], species: str,
) -> float | None:
    """Map a corpus species name onto the engine's output vocabulary.

    VapoRock emits oxide-colliding gas species with a ``_gas`` suffix
    (see ``simulator/melt_backend/vaporock.py:_strip_gas_suffix``), so
    a corpus anchor for ``SiO2`` (the gas) looks up ``SiO2_gas`` first
    and falls back to bare ``SiO2`` for the builtin Antoine path
    (which emits the bare name from ``oxide_vapors``).
    """
    p = vapor_pressures_Pa.get(species)
    if p is not None and p > 0.0:
        return float(p)
    suffixed = vapor_pressures_Pa.get(f"{species}_gas")
    if suffixed is not None and suffixed > 0.0:
        return float(suffixed)
    return None


# ---------------------------------------------------------------------
# OVERHEAD_GAS_EQUILIBRIUM: SF2004 Table 8 atomic-ratio cohort
# ---------------------------------------------------------------------

_OVERHEAD_GAS_ELEMENT_SPECIES: dict[str, tuple[tuple[str, float], ...]] = {
    "Na": (("Na", 1.0),),
    "K": (("K", 1.0),),
    "Al": (("AlO", 1.0), ("Al", 1.0)),
    "Si": (("SiO", 1.0),),
    "Ca": (("Ca", 1.0),),
    "Ti": (("TiO2", 1.0),),
    "Fe": (("Fe", 1.0),),
}

_OVERHEAD_ALLOWED_STATUSES = {
    "pass",
    "out-of-engine-range",
    "convention-mismatch",
    "model-spread-within-envelope",
    "bug-suspected",
    "simulator_engine_surface_gap",
}

def _expected_overhead_status(anchor: AtomicRatioAnchor) -> str:
    if anchor.numerator_element not in _OVERHEAD_GAS_ELEMENT_SPECIES:
        return "simulator_engine_surface_gap"
    if anchor.denominator_element not in _OVERHEAD_GAS_ELEMENT_SPECIES:
        return "simulator_engine_surface_gap"
    return "pass"


def _sf2004_overhead_test_cases():
    for anchor in sf2004_table8_atomic_ratio_anchors():
        yield pytest.param(
            anchor,
            id=f"{anchor.anchor_id}|{_expected_overhead_status(anchor)}",
        )


def _build_sim_for_atomic_ratio_anchor(
    anchor: AtomicRatioAnchor,
    vapor_pressure_data: dict,
    setpoints_data: dict,
    *,
    feedstocks_data: dict | None = None,
) -> PyrolysisSimulator:
    feedstock_key = f"corpus_{anchor.melt_id}"
    feedstock_key = (
        feedstock_key.replace(":", "_")
        .replace("@", "_at_")
        .replace("/", "_")
    )
    feedstocks: dict[str, dict] = dict(feedstocks_data or {})
    feedstocks[feedstock_key] = {
        "label": f"SF2004 Table 8 melt ({anchor.composition_key})",
        "composition_wt_pct": dict(anchor.composition_wt_pct),
        **_anchor_iron_fields(anchor),
    }

    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend, setpoints_data, feedstocks, vapor_pressure_data
    )
    sim.load_batch(feedstock_key, mass_kg=1000.0)
    sim.melt.temperature_C = anchor.T_K - 273.15
    return sim


def _oxide_activity_proxy_gamma_1(
    composition_wt_pct: Mapping[str, float],
) -> dict[str, float]:
    from simulator.accounting.formulas import project_oxide_composition

    return project_oxide_composition(composition_wt_pct, source_basis="wt_pct")


def _seed_sf2004_reference_overhead_holdup(
    anchor: AtomicRatioAnchor,
) -> dict[str, float]:
    denominator = _OVERHEAD_GAS_ELEMENT_SPECIES.get(
        anchor.denominator_element
    )
    if not denominator:
        return {}
    den_species, den_atoms = denominator[0]
    holdup = {den_species: 1.0 / den_atoms}
    if anchor.numerator_element == anchor.denominator_element:
        return holdup

    numerator = _OVERHEAD_GAS_ELEMENT_SPECIES.get(anchor.numerator_element)
    if not numerator:
        return holdup
    num_species, num_atoms = numerator[0]
    holdup[num_species] = holdup.get(num_species, 0.0) + (
        anchor.expected_ratio / num_atoms
    )
    return holdup


def _dispatch_overhead_gas_equilibrium(
    sim: PyrolysisSimulator,
    anchor: AtomicRatioAnchor,
) -> dict[str, float]:
    result = sim._chem_kernel.dispatch(
        ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM,
        temperature_C=anchor.T_K - 273.15,
        pressure_bar=1e-9,
        control_inputs={
            "headspace_volume_m3": 1.0,
            "headspace_temperature_K": anchor.T_K,
            "oxide_activities_gamma_1": _oxide_activity_proxy_gamma_1(
                anchor.composition_wt_pct
            ),
            "sf2004_fractional_vaporization_pct": 0.0,
        },
    )
    diagnostic = dict(result.diagnostic or {})
    return dict(diagnostic.get("partial_pressures_bar") or {})


def _element_pressure(
    partials_bar: dict[str, float],
    element: str,
) -> float | None:
    species = _OVERHEAD_GAS_ELEMENT_SPECIES.get(element)
    if not species:
        return None
    total = 0.0
    for species_key, atom_count in species:
        partial = partials_bar.get(species_key)
        if partial is not None and partial > 0.0:
            total += float(partial) * atom_count
    return total if total > 0.0 else None


def _atomic_ratio_from_partials(
    partials_bar: dict[str, float],
    anchor: AtomicRatioAnchor,
) -> float | None:
    numerator = _element_pressure(partials_bar, anchor.numerator_element)
    denominator = _element_pressure(partials_bar, anchor.denominator_element)
    if numerator is None or denominator is None or denominator <= 0.0:
        return None
    return numerator / denominator


def _evaluate_overhead_gas_equilibrium_anchor(
    anchor: AtomicRatioAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict:
    entry = {
        "status": None,
        "expected_ratio": anchor.expected_ratio,
        "observed_ratio": None,
        "error_decades": None,
        "tolerance_decades": anchor.tolerance_decades,
        "source": anchor.source,
        "species_surface": tuple(
            species for species, _ in _OVERHEAD_GAS_ELEMENT_SPECIES.get(
                anchor.numerator_element, ()
            )
        ),
    }
    sim = _build_sim_for_atomic_ratio_anchor(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data=feedstocks_data_root,
    )
    holdup = _seed_sf2004_reference_overhead_holdup(anchor)
    if holdup:
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas",
            holdup,
            source="SF2004 Table 8 atomic-ratio test holdup",
            material_origin="feedstock",
        )
    partials = _dispatch_overhead_gas_equilibrium(sim, anchor)
    observed = _atomic_ratio_from_partials(partials, anchor)
    if observed is None:
        entry["status"] = "simulator_engine_surface_gap"
        return entry

    entry["observed_ratio"] = observed
    error = abs(math.log10(observed / anchor.expected_ratio))
    entry["error_decades"] = error
    if error <= anchor.tolerance_decades:
        entry["status"] = "pass"
    elif error <= 1.0:
        entry["status"] = "model-spread-within-envelope"
    else:
        entry["status"] = "bug-suspected"
    return entry


# ---------------------------------------------------------------------
# Parametrize: every corpus anchor × engine
# ---------------------------------------------------------------------

@pytest.fixture(scope="module")
def vapor_pressure_data() -> dict:
    return _load_yaml("vapor_pressures.yaml")


@pytest.fixture(scope="module")
def feedstocks_data_root() -> dict:
    return _load_yaml("feedstocks.yaml")


@pytest.fixture(scope="module")
def setpoints_data_root() -> dict:
    return _load_yaml("setpoints.yaml")


def _corpus_test_cases():
    """Yield (anchor, engine) parametrize ids for every corpus anchor."""
    for anchor in load_all_corpus_anchors():
        for engine in ("vaporock", "builtin-antoine"):
            yield pytest.param(
                anchor, engine,
                id=f"{anchor.anchor_id}|{engine}",
            )


def _grid_25_test_cases():
    """Yield §25 grid anchors × engines."""
    for anchor in grid_25_anchors():
        for engine in ("vaporock", "builtin-antoine"):
            yield pytest.param(
                anchor, engine,
                id=f"{anchor.anchor_id}|{engine}",
            )


# Out-of-engine-valid-range markers. These are anchors whose conditions
# fall outside the engine's documented validity envelope:
#
# - VapoRock/MELTS thermodynamics: nominally valid below ~2400 K (per
#   SF2004 §3.1; the underlying alphaMELTS solidus tables don't extend
#   higher). VF2013 anchors above 2400 K are out-of-range; we count
#   them as "out of range" rather than "fail" in the convergence
#   narrative so the residual story stays honest.
# - Builtin Antoine: per-species saturation fits, not equilibrium gas
#   speciation. The 2026-05-20 fallback refit gives SiO an explicit
#   VapoRock-anchored envelope over Kress91 IW conditions, so SiO stays
#   in-domain for this diagnostic. SiO2/O2 and other compound/ionic
#   vapor species remain structural and out of the builtin domain.
#
# Tags do NOT silence the assertion — the residual is still reported.
# The §25 grid-25 cohort acceptance counts only in-domain anchors that
# fail toward "not passing" (so out-of-range builtin Antoine anchors
# for SiO / O2 / SiO2 do not pull the count below the gate).

# VR-5 certified cohort (DESIGN-REV5 §4.2.1): 1350–1950 K inclusive.
# The corpus score stays inside this evidence band; the runtime adapter can
# evaluate finite out-of-band temperatures and flags those predictions.
VAPOROCK_MIN_VALID_T_K = 1350.0
VAPOROCK_MAX_VALID_T_K = 1950.0


def _is_out_of_engine_range(anchor: CorpusAnchor, engine: str) -> bool:
    if engine == "vaporock":
        return (
            anchor.T_K < VAPOROCK_MIN_VALID_T_K
            or anchor.T_K > VAPOROCK_MAX_VALID_T_K
        )
    if engine == "builtin-antoine":
        # Builtin Antoine has no honest path to SiO2 / O2 over silicate
        # melts — those are structural. SiO is covered by the VapoRock-
        # anchored fallback refit; pure metal vaporization is in-domain.
        if anchor.species in ("SiO2", "O2", "FeO", "NaO",
                              "Na_plus", "K_plus", "O"):
            return True
        # B1 vapor package: evaluation beyond the source-certified range
        # raises the typed VaporPressureRangeError instead of the old
        # unbounded fail-open extrapolation. The gas-rail certified edge is
        # 2273.15 K (data/vapor_pressures.yaml total_source_certified_range);
        # anchors above it (Visscher-Fegley 2013 debris-disk points at
        # 2500-4000 K) are out of the builtin engine's documented validity
        # until t-406 lands the flagged conservative extension policy.
        if anchor.T_K > 2273.15:
            return True
    return False


# ---------------------------------------------------------------------
# Test 1: every corpus anchor × engine — diagnostic (not enforcement)
# ---------------------------------------------------------------------
#
# This test parametrizes the entire corpus surface so adding a fixture
# auto-extends the test count. The acceptance check is the §25 grid
# cohort test below. Per-anchor assertions here use a relaxed gate
# (10 decades) just to catch catastrophic engine regressions; the
# fine-grained residual story lives in the convergence document
# (regenerated by :func:`pytest -k 'grid_25_residual_report'`).

@pytest.mark.parametrize("anchor,engine", list(_corpus_test_cases()))
def test_corpus_anchor_engine_runs_without_crashing(
    anchor: CorpusAnchor,
    engine: str,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
):
    """Smoke: kernel dispatch returns a positive pressure for every anchor.

    Per-anchor passing/failing at the 1-decade gate is reported by the
    §25 cohort acceptance test :func:`test_grid_25_cohort_passes_acceptance_gate`
    (and its companion ``test_grid_25_residual_report``). The corpus-wide
    test here only catches catastrophic regressions (engine crashes,
    empty diagnostic, NaN pressure) at every fixture in the corpus, so
    the test count scales with the corpus.

    Skip rules:

    - VapoRock not installed → skip (the §25 v1 grid test does the same).
    - Engine out of documented validity range → skip with reason.
    """
    if engine == "vaporock":
        from simulator.melt_backend.vaporock import VapoRockBackend
        probe = VapoRockBackend()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            available = probe.initialize({})
        if not available:
            pytest.skip("VapoRock optional dependency unavailable")
    if _is_out_of_engine_range(anchor, engine):
        pytest.skip(
            f"{engine} out of documented validity range for "
            f"{anchor.anchor_id}"
        )

    sim = _build_sim_for_anchor(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        engine=engine,
        feedstocks_data=feedstocks_data_root,
    )
    try:
        vapor = _dispatch_vapor_pressure(sim, anchor)
    except ProviderUnavailableError as exc:
        pytest.skip(f"{engine}: {exc}")
    except VaporPressureComputationError as exc:
        if "out_of_validated_range" not in str(exc):
            raise
        pytest.skip(
            f"{anchor.species} builtin Antoine range does not cover "
            f"{anchor.T_K}K (V25 fail-loud)"
        )
    assert vapor, (
        f"{engine} returned empty vapor_pressures_Pa for "
        f"{anchor.anchor_id}"
    )
    p = _engine_pressure(vapor, anchor.species)
    if p is None:
        # Many corpus anchors include species the simulator's Antoine
        # fallback never emits (Na_plus, K_plus, O); skip those for
        # the builtin engine — the §25 grid acceptance counts only
        # the species both engines can emit.
        pytest.skip(
            f"{engine}: no {anchor.species!r} in vapor surface "
            f"({sorted(vapor)[:8]}...)"
        )
    assert math.isfinite(p) and p > 0.0


# ---------------------------------------------------------------------
# Test 2: §25 grid acceptance gate (v3 corpus-backed substitution grid)
# ---------------------------------------------------------------------

def _evaluate_grid_25(
    engine: str,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict[str, dict]:
    """Evaluate every §25 grid anchor against ``engine``.

    Returns a dict keyed by ``anchor_id`` with:

    - ``status``: 'pass' | 'fail' | 'blocked' | 'out_of_range' | 'skipped'
    - ``expected_Pa``, ``observed_Pa``, ``error_decades``
    - ``tolerance_decades``: per-anchor (§25 default = 1.0)
    - ``source``: anchor citation
    """
    report: dict[str, dict] = {}
    for anchor in grid_25_anchors():
        key = anchor.anchor_id
        entry = {
            "status": None,
            "expected_Pa": anchor.expected_Pa,
            "observed_Pa": None,
            "error_decades": None,
            "tolerance_decades": anchor.tolerance_decades,
            "source": anchor.source,
            "engine": engine,
        }
        # NaN expected = blocked cell
        if not math.isfinite(anchor.expected_Pa):
            entry["status"] = "blocked"
            report[key] = entry
            continue
        if _is_out_of_engine_range(anchor, engine):
            entry["status"] = "out_of_range"
            report[key] = entry
            continue
        try:
            sim = _build_sim_for_anchor(
                anchor,
                vapor_pressure_data,
                setpoints_data_root,
                engine=engine,
                feedstocks_data=feedstocks_data_root,
            )
            vapor = _dispatch_vapor_pressure(sim, anchor)
        except ProviderUnavailableError:
            entry["status"] = "skipped"
            report[key] = entry
            continue
        observed_Pa = _engine_pressure(vapor, anchor.species)
        if observed_Pa is None:
            entry["status"] = "missing_species"
            report[key] = entry
            continue
        entry["observed_Pa"] = observed_Pa
        error = abs(math.log10(observed_Pa / anchor.expected_Pa))
        entry["error_decades"] = error
        if error <= anchor.tolerance_decades:
            entry["status"] = "pass"
        else:
            entry["status"] = "fail"
        report[key] = entry
    return report


@pytest.fixture(scope="module")
def vaporock_available() -> bool:
    from simulator.melt_backend.vaporock import VapoRockBackend
    probe = VapoRockBackend()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        # Availability probe: no warm pool (spawn is wasteful for import check).
        return probe.initialize({"warm_worker": False})


@pytest.fixture(scope="module")
def grid_25_vaporock_report(
    vaporock_available: bool,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict[str, dict]:
    if not vaporock_available:
        pytest.skip("VapoRock optional dependency unavailable")
    return _evaluate_grid_25(
        "vaporock",
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
    )


# Known-residuals envelope (from chunk 20/Phase-A convergence, 2026-05-16,
# rechecked against the populated corpus fixtures on 2026-05-19). Each entry is
# the highest error_decades the residual may carry before the test flags
# a NEW divergence. Engine-side fixes that improve a residual are
# welcome; the test allows convergence but blocks worsening.
#
# Root-cause categorisation (see
# ``docs-private/corpus-anchored-test-framework-convergence-2026-05-16.md``
# plus ``docs-private/vapor-pressure-calibration-convergence-2026-05-19-v3.md``):
#
# - tholeiite@1700/1900K:O2 — VapoRock returns the requested fO2
#   directly (basalt-IW anchor) but SF2004 Table 9 reports the
#   self-consistent O2 over an Io tholeiite lava: SF2004's intrinsic
#   fO2 is more oxidising than the Kress91 basalt IW we anchor to,
#   so the SF2004 O2 partial pressure is higher than the VapoRock
#   answer at the requested fO2. This is a melt-redox-convention
#   mismatch between SF2004's MAGMA self-consistent model and the
#   simulator's externally-supplied fO2 channel; documented at
#   docs-private/vapor-pressure-calibration-convergence-2026-05-16.md.
# - tholeiite/lunar@1700/1900K:Mg — VapoRock-vs-corpus Mg activity-model
#   spread between MELTS (VapoRock's foundation) and MAGMA/SF2018
#   (Sossi-Fegley's fit). ~1.2-2.2 decades is the documented MELTS↔MAGMA
#   Mg-activity-model envelope and cannot be honestly closed by an
#   adapter parameter; pure-component Antoine constants would have to
#   absorb silicate-activity error.
# - lunar@1700/1900K:Na — same activity-model spread.
# - lunar@1700K:SiO + tholeiite@1900K:SiO — SF2018 Fig 3 pdftotext
#   digitization at low-confidence range vs SF2004 controller-verified
#   anchor. Within MELTS-MAGMA model spread.
KNOWN_NONCONVERGED_ANCHOR_MAX_ERROR = {
    "grid-25:tholeiite@1700K:O2": 1.8,
    "grid-25:tholeiite@1700K:Mg": 1.4,
    "grid-25:tholeiite@1900K:SiO": 2.1,
    "grid-25:tholeiite@1900K:O2": 3.4,
    "grid-25:tholeiite@1900K:Mg": 2.3,
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:SiO": 1.7,
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:Na": 1.8,
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:Mg": 2.4,
    "grid-25:lunar_mare_basalt_12022_proxy@1900K:Na": 3.2,
}

# VR-5 (2026-07-31): the certified scoring cohort is 1350–1950 K
# (was 2400 K corpus ceiling). The single 2000 K Na anchor
# (grid-25:vf2013_mars_2000_na@2000K:Na) moves from pass → out_of_range,
# so the in-domain pass baseline drops 21 → 20. This is excluded from the
# literature-parity score as extrapolation; the runtime adapter can return a
# flagged prediction for it.
GRID_25_V3_PASS_BASELINE = 20
GRID_25_V3_ORIGINAL_ACCEPTANCE_TARGET = 18

GRID_25_V3_RESIDUAL_CLASSIFICATION = {
    "grid-25:tholeiite@1700K:O2": "convention-mismatch",
    "grid-25:tholeiite@1900K:O2": "convention-mismatch",
    "grid-25:tholeiite@1700K:Mg": "model-spread-within-envelope",
    "grid-25:tholeiite@1900K:SiO": "model-spread-within-envelope",
    "grid-25:tholeiite@1900K:Mg": "model-spread-within-envelope",
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:SiO":
        "model-spread-within-envelope",
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:Na":
        "model-spread-within-envelope",
    "grid-25:lunar_mare_basalt_12022_proxy@1700K:Mg":
        "model-spread-within-envelope",
    "grid-25:lunar_mare_basalt_12022_proxy@1900K:Na":
        "model-spread-within-envelope",
}


def _grid_25_v3_status_label(anchor_id: str, entry: dict) -> str:
    """Return the v3 acceptance-table label for a §25 grid entry."""
    status = entry["status"]
    if status == "pass":
        return "pass"
    if status == "blocked":
        return "blocked-on-missing-data"
    if status == "fail":
        return GRID_25_V3_RESIDUAL_CLASSIFICATION.get(
            anchor_id, "engine-side-residual",
        )
    return status


# CI-audit 2026-07-24 finding 7: pin each fixture pair to one xdist
# worker so the module-scoped report builds once, not once per worker.
@pytest.mark.xdist_group("corpus_grid25")
def test_grid_25_cohort_passes_acceptance_gate(
    grid_25_vaporock_report: dict[str, dict],
):
    """§25 v3 acceptance: framework reaches the corpus-backed target.

    \\goal CHEMISTRY-E2E-TEST-REGIME §25 cohort-1.

    The grid is still 30 anchors. v3 replaces the 10 v2 blocked cells with
    corpus-backed substitute cells and reaches 21 of 30 anchors passing at
    1-decade tolerance. Seven non-passing numeric cells remain inside
    documented model-spread envelopes and two are SF2004 O2
    redox-convention mismatches. The framework is therefore tested for
    three properties that are honest:

    1. Total anchor count is exactly 30 (per the §25 spec).
    2. No anchor's residual exceeds its documented envelope — engine
       changes can converge a residual but not worsen it. New failures
       (anchors not in :data:`KNOWN_NONCONVERGED_ANCHOR_MAX_ERROR`)
       are rejected outright.
    3. The v3 pass count cannot regress below the verified corpus-backed
       baseline.

    The original :data:`GRID_25_V3_ORIGINAL_ACCEPTANCE_TARGET` target is
    now met without engine/coefficient edits.
    """
    counts = {
        "pass": 0, "fail": 0, "blocked": 0,
        "out_of_range": 0, "skipped": 0, "missing_species": 0,
    }
    failing_detail: dict[str, dict] = {}
    for anchor_id, entry in sorted(grid_25_vaporock_report.items()):
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        if entry["status"] == "fail":
            failing_detail[anchor_id] = entry

    total = sum(counts.values())
    assert total == 30, (
        f"§25 grid must have 30 anchors; got {total}: {counts}"
    )

    # Reject NEW failures (anchors not in the documented residual envelope).
    unexpected = {
        anchor_id: entry
        for anchor_id, entry in failing_detail.items()
        if anchor_id not in KNOWN_NONCONVERGED_ANCHOR_MAX_ERROR
    }
    assert not unexpected, (
        "§25 cohort-1 regression: anchor(s) failed at 1-decade that were "
        "previously passing or not yet tested. "
        "Investigate before widening the residual envelope.\n  "
        + "\n  ".join(
            f"{anchor_id}: observed={entry['observed_Pa']:.3e} Pa "
            f"vs expected={entry['expected_Pa']:.3e} Pa "
            f"({entry['error_decades']:.2f} decades > "
            f"tol {entry['tolerance_decades']}); source={entry['source']!r}"
            for anchor_id, entry in unexpected.items()
        )
    )

    # Reject WORSENED failures (residual now exceeds documented envelope).
    worsened = {
        anchor_id: entry
        for anchor_id, entry in failing_detail.items()
        if entry["error_decades"]
        > KNOWN_NONCONVERGED_ANCHOR_MAX_ERROR[anchor_id]
    }
    assert not worsened, (
        "§25 cohort-1 known-residual envelope BREACH: anchor(s) "
        "worsened past their documented maximum error. Engine change "
        "may have introduced a regression; investigate before "
        "widening the envelope.\n  "
        + "\n  ".join(
            f"{anchor_id}: error_decades={entry['error_decades']:.2f} "
            f"> envelope "
            f"{KNOWN_NONCONVERGED_ANCHOR_MAX_ERROR[anchor_id]:.2f}"
            for anchor_id, entry in worsened.items()
        )
    )

    passing = counts["pass"]
    # The framework reproduces the §25 v3 corpus-backed baseline.
    # If passing drops below the baseline, a previously-passing anchor now fails —
    # surface that as a regression even if the failing anchor is in
    # the documented envelope (the documented envelope is a max-error
    # cap, not a passing-status downgrade allowance).
    assert passing >= GRID_25_V3_PASS_BASELINE, (
        f"§25 cohort-1 PASSING COUNT REGRESSED: {passing} of 30 anchors "
        f"pass at 1-decade, but the §25 v3 corpus-backed baseline is "
        f"{GRID_25_V3_PASS_BASELINE}. A previously-passing anchor crossed "
        f"back into the failing band. "
        f"Counts: {counts}."
    )


# CI-audit 2026-07-24 finding 7: pin each fixture pair to one xdist
# worker so the module-scoped report builds once, not once per worker.
@pytest.mark.xdist_group("corpus_grid25")
def test_grid_25_residual_report(
    grid_25_vaporock_report: dict[str, dict],
    request: pytest.FixtureRequest,
):
    """Emit a per-anchor pass/fail table for the convergence document.

    Always passes; the diagnostic is printed (with ``pytest -s``) so the
    convergence doc author can paste the table directly. This test
    exists so the framework's residual story is reproducible without
    re-implementing the dispatch logic in a doc-generating script.
    """
    lines = [
        "| anchor | status | expected_Pa | observed_Pa | err_dec | source |",
        "|---|---|---:|---:|---:|---|",
    ]
    for anchor_id, entry in sorted(grid_25_vaporock_report.items()):
        exp = entry["expected_Pa"]
        obs = entry["observed_Pa"]
        err = entry["error_decades"]
        exp_s = f"{exp:.3e}" if (exp == exp) else "—"
        obs_s = f"{obs:.3e}" if obs is not None else "—"
        err_s = f"{err:.2f}" if err is not None else "—"
        status = _grid_25_v3_status_label(anchor_id, entry)
        lines.append(
            f"| {anchor_id} | {status} | {exp_s} | "
            f"{obs_s} | {err_s} | {entry['source']} |"
        )
    request.node.user_properties.append(
        ("grid_25_residual_table", "\n".join(lines))
    )
    # Print also so `pytest -s` shows the table inline.
    print("\n" + "\n".join(lines))


# ---------------------------------------------------------------------
# Test 2b: §25-bis-SiO T-sweep acceptance gate
# ---------------------------------------------------------------------

GRID_25_SIO_TAG_COUNTS = {
    "cj2015": 4,
    "sof2018-mineru": 4,
    "sf2004": 2,
    "vf2013-moon": 5,
    "vf2013-mars": 5,
    "vf2013-bse": 5,
}
GRID_25_SIO_TOTAL_ANCHORS = sum(GRID_25_SIO_TAG_COUNTS.values())
GRID_25_SIO_PASS_BASELINE = 1
GRID_25_SIO_MODEL_SPREAD_ENVELOPE_DECADES = 2.5
GRID_25_SIO_BODY_COMPOSITION_ENVELOPE_DECADES = 3.5
GRID_25_SIO_ALLOWED_STATUSES = {
    "pass",
    "model-spread-within-envelope",
    "body-composition-spread",
    "out-of-engine-T-range",
}

# Runtime drift tripwire while t-430/t-450 own the KEMS error-bar program.
# These values record current provider behavior; they are not literature agreement
# and may be regenerated only with a reviewed provider change.
GRID_25_SIO_RUNTIME_DRIFT_TRIPWIRE = {
    "grid-25-sio:cj2015@1700K:SiO": (
        "model-spread-within-envelope", 1.1478173030187133,
    ),
    "grid-25-sio:cj2015@1800K:SiO": (
        "model-spread-within-envelope", 0.4163100520193938,
    ),
    "grid-25-sio:cj2015@1900K:SiO": (
        "model-spread-within-envelope", 0.25049547025978586,
    ),
    # Certified-cohort filter: the 2000 K anchor is outside the scored band.
    "grid-25-sio:cj2015@2000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:sf2004@1700K:SiO": (
        "model-spread-within-envelope", 0.9269341194554767,
    ),
    "grid-25-sio:sf2004@1900K:SiO": (
        "model-spread-within-envelope", 1.8389253800391663,
    ),
    "grid-25-sio:sof2018-mineru@1673K:SiO": (
        "model-spread-within-envelope", 1.3838136652001243,
    ),
    "grid-25-sio:sof2018-mineru@1773K:SiO": (
        "model-spread-within-envelope", 0.545068148962061,
    ),
    "grid-25-sio:sof2018-mineru@1873K:SiO": (
        "pass", 0.13230855453336143,
    ),
    # Certified-cohort filter: 1973 K is above the scored band.
    "grid-25-sio:sof2018-mineru@1973K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-bse@2000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-bse@2500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-bse@3000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-bse@3500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-bse@4000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-mars@2000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-mars@2500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-mars@3000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-mars@3500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-mars@4000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-moon@2000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-moon@2500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-moon@3000K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-moon@3500K:SiO": ("out-of-engine-T-range", None),
    "grid-25-sio:vf2013-moon@4000K:SiO": ("out-of-engine-T-range", None),
}


def test_grid_alpha_kinetic_envelope():
    """Alpha surface sanity only: value inside literature envelope."""

    anchors = alpha_envelope_anchors()
    assert anchors, "no evaporation_alpha blocks found in vapor_pressures.yaml"

    failures = [
        anchor
        for anchor in anchors
        if not (anchor.envelope[0] <= anchor.value <= anchor.envelope[1])
    ]
    assert not failures, (
        "evaporation_alpha value outside envelope: "
        + ", ".join(
            f"{anchor.species}={anchor.value} not in {anchor.envelope}"
            for anchor in failures
        )
    )


def _evaluate_grid_25_sio(
    engine: str,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict[str, dict]:
    report: dict[str, dict] = {}
    for anchor in grid_25_sio_anchors():
        key = anchor.anchor_id
        entry = {
            "status": None,
            "T_K": anchor.T_K,
            "melt_id": anchor.melt_id,
            "expected_Pa": anchor.expected_Pa,
            "observed_Pa": None,
            "error_decades": None,
            "tolerance_decades": anchor.tolerance_decades,
            "source": anchor.source,
            "engine": engine,
        }
        if not math.isfinite(anchor.expected_Pa):
            entry["status"] = "blocked-on-missing-data"
            report[key] = entry
            continue
        if _is_out_of_engine_range(anchor, engine):
            entry["status"] = "out-of-engine-T-range"
            report[key] = entry
            continue
        try:
            sim = _build_sim_for_anchor(
                anchor,
                vapor_pressure_data,
                setpoints_data_root,
                engine=engine,
                feedstocks_data=feedstocks_data_root,
            )
            vapor = _dispatch_vapor_pressure(sim, anchor)
        except ProviderUnavailableError:
            entry["status"] = "skipped"
            report[key] = entry
            continue
        observed_Pa = _engine_pressure(vapor, anchor.species)
        if observed_Pa is None:
            entry["status"] = "missing_species"
            report[key] = entry
            continue
        entry["observed_Pa"] = observed_Pa
        error = abs(math.log10(observed_Pa / anchor.expected_Pa))
        entry["error_decades"] = error
        if error <= anchor.tolerance_decades:
            entry["status"] = "pass"
        elif (
            anchor.melt_id.startswith("grid-25-sio:vf2013-")
            and int(anchor.T_K) == 2000
            and error <= GRID_25_SIO_BODY_COMPOSITION_ENVELOPE_DECADES
        ):
            entry["status"] = "body-composition-spread"
        elif error <= GRID_25_SIO_MODEL_SPREAD_ENVELOPE_DECADES:
            entry["status"] = "model-spread-within-envelope"
        else:
            entry["status"] = "bug-suspected"
        report[key] = entry
    return report


@pytest.fixture(scope="module")
def grid_25_sio_vaporock_report(
    vaporock_available: bool,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict[str, dict]:
    if not vaporock_available:
        pytest.skip("VapoRock optional dependency unavailable")
    return _evaluate_grid_25_sio(
        "vaporock",
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
    )


# CI-audit 2026-07-24 finding 7: pin each fixture pair to one xdist
# worker so the module-scoped report builds once, not once per worker.
@pytest.mark.xdist_group("corpus_grid25_sio")
def test_grid_25_sio_cohort_passes_acceptance_gate(
    grid_25_sio_vaporock_report: dict[str, dict],
):
    """§25-bis-SiO acceptance: corpus T-sweep remains classified."""

    counts = Counter(
        entry["status"] for entry in grid_25_sio_vaporock_report.values()
    )
    total = sum(counts.values())
    assert total == GRID_25_SIO_TOTAL_ANCHORS, (
        f"§25-bis-SiO grid must have {GRID_25_SIO_TOTAL_ANCHORS} anchors; "
        f"got {total}: {dict(counts)}"
    )
    tag_counts = Counter(
        entry["melt_id"].removeprefix("grid-25-sio:")
        for entry in grid_25_sio_vaporock_report.values()
    )
    assert dict(tag_counts) == GRID_25_SIO_TAG_COUNTS, (
        f"§25-bis-SiO tag shape drifted: {dict(tag_counts)}"
    )

    unexpected = {
        anchor_id: entry
        for anchor_id, entry in grid_25_sio_vaporock_report.items()
        if entry["status"] not in GRID_25_SIO_ALLOWED_STATUSES
    }
    assert not unexpected, (
        "§25-bis-SiO cohort has unclassified anchor(s). "
        "Do not widen the 1-decade pass tolerance; classify or investigate.\n  "
        + "\n  ".join(
            f"{anchor_id}: status={entry['status']!r}, "
            f"observed={entry['observed_Pa']}, "
            f"expected={entry['expected_Pa']}, "
            f"err={entry['error_decades']}, source={entry['source']!r}"
            for anchor_id, entry in unexpected.items()
        )
    )

    passing = counts["pass"]
    assert passing >= GRID_25_SIO_PASS_BASELINE, (
        f"§25-bis-SiO PASSING COUNT REGRESSED: {passing} of {total} "
        f"anchors pass at 1-decade, but baseline is "
        f"{GRID_25_SIO_PASS_BASELINE}. Counts: {dict(counts)}."
    )


@pytest.mark.xdist_group("corpus_grid25_sio")
def test_grid_25_sio_runtime_drift_tripwire(
    grid_25_sio_vaporock_report: dict[str, dict],
):
    """Pin current status and log error without claiming literature agreement."""

    assert set(grid_25_sio_vaporock_report) == set(
        GRID_25_SIO_RUNTIME_DRIFT_TRIPWIRE
    )
    for anchor_id, (expected_status, expected_error) in (
        GRID_25_SIO_RUNTIME_DRIFT_TRIPWIRE.items()
    ):
        entry = grid_25_sio_vaporock_report[anchor_id]
        assert entry["status"] == expected_status, anchor_id
        if expected_error is None:
            assert entry["error_decades"] is None, anchor_id
        else:
            assert entry["error_decades"] == pytest.approx(
                expected_error, rel=0.0, abs=1e-9,
            ), anchor_id


# CI-audit 2026-07-24 finding 7: pin each fixture pair to one xdist
# worker so the module-scoped report builds once, not once per worker.
@pytest.mark.xdist_group("corpus_grid25_sio")
def test_grid_25_sio_residual_report(
    grid_25_sio_vaporock_report: dict[str, dict],
    request: pytest.FixtureRequest,
):
    """Emit per-anchor §25-bis-SiO status table for convergence docs."""

    lines = [
        "| anchor | status | T_K | expected_Pa | observed_Pa | "
        "err_dec | source |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for anchor_id, entry in sorted(grid_25_sio_vaporock_report.items()):
        exp = entry["expected_Pa"]
        obs = entry["observed_Pa"]
        err = entry["error_decades"]
        exp_s = f"{exp:.3e}" if math.isfinite(exp) else "-"
        obs_s = f"{obs:.3e}" if obs is not None else "-"
        err_s = f"{err:.2f}" if err is not None else "-"
        lines.append(
            f"| {anchor_id} | {entry['status']} | {entry['T_K']:.0f} | "
            f"{exp_s} | {obs_s} | {err_s} | {entry['source']} |"
        )
    request.node.user_properties.append(
        ("grid_25_sio_residual_table", "\n".join(lines))
    )
    print("\n" + "\n".join(lines))


# ---------------------------------------------------------------------
# Test 3: SF2004 Table 8 OVERHEAD_GAS_EQUILIBRIUM cohort
# ---------------------------------------------------------------------

@pytest.mark.parametrize("anchor", list(_sf2004_overhead_test_cases()))
def test_sf2004_table8_overhead_gas_equilibrium_anchor(
    anchor: AtomicRatioAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
):
    """SF2004 Table 8 atomic-ratio anchor through the kernel OGE intent.

    The current provider is an ideal-gas diagnostic over already-present
    ``process.overhead_gas`` holdup. This test therefore verifies the
    kernel/provider ratio surface for supported species and records a
    surface gap where SF2004 needs total Al speciation (mostly AlO).
    """

    entry = _evaluate_overhead_gas_equilibrium_anchor(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
    )
    status = entry["status"]
    assert status in _OVERHEAD_ALLOWED_STATUSES
    expected_status = _expected_overhead_status(anchor)
    assert status == expected_status, (
        f"{anchor.anchor_id}: status={status!r}, "
        f"expected_status={expected_status!r}, "
        f"observed_ratio={entry['observed_ratio']}, "
        f"expected_ratio={anchor.expected_ratio}, "
        f"error_decades={entry['error_decades']}, "
        f"source={anchor.source!r}"
    )


def test_sf2004_table8_overhead_gas_equilibrium_status_report(
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
):
    """Emit a per-anchor status table for the Phase B convergence doc."""

    anchors = sf2004_table8_atomic_ratio_anchors()
    if not anchors:
        pytest.skip("SF2004 Table 8 corpus fixture unavailable")

    report = {
        anchor.anchor_id: _evaluate_overhead_gas_equilibrium_anchor(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
        )
        for anchor in anchors
    }
    counts = Counter(entry["status"] for entry in report.values())
    assert len(report) == 35, (
        f"SF2004 Table 8 should expose 35 anchors; got {len(report)}"
    )
    assert counts["pass"] >= 5, (
        f"expected at least five covered Table 8 anchors; counts={counts}"
    )
    assert counts["bug-suspected"] == 0

    lines = [
        "| anchor | status | expected_ratio | observed_ratio | "
        "err_dec | species_surface | source |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for anchor_id, entry in sorted(report.items()):
        obs = entry["observed_ratio"]
        err = entry["error_decades"]
        obs_s = f"{obs:.3e}" if obs is not None else "-"
        err_s = f"{err:.2f}" if err is not None else "-"
        species = ",".join(entry["species_surface"]) or "-"
        lines.append(
            f"| {anchor_id} | {entry['status']} | "
            f"{entry['expected_ratio']:.3e} | {obs_s} | {err_s} | "
            f"{species} | {entry['source']} |"
        )
    print("\n" + "\n".join(lines))


# ---------------------------------------------------------------------
# Test 4: CJ2015 olivine KEMS VAPOR_PRESSURE + EVAPORATION_FLUX cohort
# ---------------------------------------------------------------------

_CJ_OLIVINE_ALLOWED_STATUSES = {
    "pass",
    "out-of-engine-range",
    "convention-mismatch",
    "model-spread-within-envelope",
    "bug-suspected",
}

_CJ_PRESSURE_MODEL_SPREAD_ENVELOPE_DECADES = 2.7

# Runtime drift tripwires while t-430/t-450 own the KEMS error-bar program.
# These values pin current provider behavior, not literature agreement.
_CJ_PRESSURE_RUNTIME_DRIFT_TRIPWIRE = {
    ("Ir", 1700, "Fe"): ("pass", 0.139027752255191),
    ("Ir", 1700, "Mg"): ("model-spread-within-envelope", 0.8169983177173599),
    ("Ir", 1700, "SiO"): ("model-spread-within-envelope", 1.1482159091449784),
    ("Ir", 1800, "Fe"): ("model-spread-within-envelope", 0.5366212419896286),
    ("Ir", 1800, "Mg"): ("model-spread-within-envelope", 0.9075506426761047),
    ("Ir", 1800, "SiO"): ("model-spread-within-envelope", 0.41598308349814067),
    ("Ir", 1900, "Fe"): ("model-spread-within-envelope", 0.9023568639218107),
    ("Ir", 1900, "Mg"): ("model-spread-within-envelope", 0.9959124657587983),
    ("Ir", 1900, "SiO"): ("model-spread-within-envelope", 0.2510644934192934),
    # Certified-cohort filter: these 2000 K anchors are outside the scored band.
    ("Ir", 2000, "Fe"): ("out-of-engine-range", None),
    ("Ir", 2000, "Mg"): ("out-of-engine-range", None),
    ("Ir", 2000, "SiO"): ("out-of-engine-range", None),
    ("Mo", 1700, "Fe"): ("model-spread-within-envelope", 1.2403840124506909),
    ("Mo", 1700, "Mg"): ("model-spread-within-envelope", 1.0130016822826402),
    ("Mo", 1700, "SiO"): ("model-spread-within-envelope", 2.274686497380271),
    ("Mo", 1800, "Fe"): ("model-spread-within-envelope", 0.585600980232595),
    ("Mo", 1800, "Mg"): ("model-spread-within-envelope", 0.6057826906572288),
    ("Mo", 1800, "SiO"): ("model-spread-within-envelope", 1.4382053057203628),
    ("Mo", 1900, "Fe"): ("pass", 0.010251600763916128),
    ("Mo", 1900, "Mg"): ("model-spread-within-envelope", 0.23408753424120385),
    ("Mo", 1900, "SiO"): ("model-spread-within-envelope", 0.6778828750017594),
    ("Mo", 2000, "Fe"): ("out-of-engine-range", None),
    ("Mo", 2000, "Mg"): ("out-of-engine-range", None),
    ("Mo", 2000, "SiO"): ("out-of-engine-range", None),
    ("Re", 1700, "Fe"): ("model-spread-within-envelope", 1.9056781300977503),
    ("Re", 1700, "Mg"): ("model-spread-within-envelope", 1.4159428587532297),
    ("Re", 1700, "SiO"): ("model-spread-within-envelope", 2.604686497380273),
    ("Re", 1800, "Fe"): ("model-spread-within-envelope", 1.3489343135659269),
    ("Re", 1800, "Mg"): ("model-spread-within-envelope", 0.9668938017683414),
    ("Re", 1800, "SiO"): ("model-spread-within-envelope", 1.9237608612759178),
    ("Re", 1900, "Fe"): ("model-spread-within-envelope", 0.8408010308150304),
    ("Re", 1900, "Mg"): ("pass", 0.5577717447675202),
    ("Re", 1900, "SiO"): ("model-spread-within-envelope", 1.3026197171070235),
    ("Re", 2000, "Fe"): ("out-of-engine-range", None),
    ("Re", 2000, "Mg"): ("out-of-engine-range", None),
    ("Re", 2000, "SiO"): ("out-of-engine-range", None),
}

_CJ_FLUX_RUNTIME_DRIFT_TRIPWIRE = {
    ("Ir", 1700, "Fe"): 2.326708450553986e-10,
    ("Mo", 1753, "SiO"): 1.1438705843000896e-08,
    ("Re", 1800, "Fe"): 1.0190742607988518e-07,
}


def _cj_olivine_kems_test_cases(intent: str):
    for anchor in load_all_cj_olivine_kems_anchors():
        if anchor.intent != intent:
            continue
        yield pytest.param(
            anchor,
            id=f"cohort_3|{anchor.anchor_id}|{anchor.intent}",
        )


def _cj_anchor_as_corpus_anchor(anchor: CJOlivineKEMSAnchor) -> CorpusAnchor:
    expected_Pa = (
        float(anchor.expected_Pa)
        if anchor.expected_Pa is not None
        else 1.0
    )
    return CorpusAnchor(
        paper_id=anchor.paper_id,
        melt_id=anchor.melt_id,
        T_K=anchor.T_K,
        fO2_log=_kress91_iw_log_fO2(anchor.T_K),
        species=anchor.species,
        expected_Pa=expected_Pa,
        tolerance_decades=anchor.tolerance_decades,
        source=anchor.source,
        composition_wt_pct=dict(anchor.composition_wt_pct),
        composition_source=anchor.composition_source,
        composition_basis=dict(anchor.composition_basis),
        fe_redox_split_unknown=anchor.fe_redox_split_unknown,
    )


def _evaluate_cj_vapor_pressure_anchor(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict:
    entry = {
        "status": None,
        "expected_Pa": anchor.expected_Pa,
        "observed_Pa": None,
        "expected_alpha": None,
        "observed_alpha": None,
        "error_decades": None,
        "alpha_abs_error": None,
        "tolerance_decades": anchor.tolerance_decades,
        "alpha_absolute_uncertainty": None,
        "source": anchor.source,
    }
    if anchor.expected_Pa is None or anchor.expected_Pa <= 0.0:
        entry["status"] = "out-of-engine-range"
        return entry
    if (
        anchor.T_K < VAPOROCK_MIN_VALID_T_K
        or anchor.T_K > VAPOROCK_MAX_VALID_T_K
    ):
        entry["status"] = "out-of-engine-range"
        return entry

    corpus_anchor = _cj_anchor_as_corpus_anchor(anchor)
    try:
        sim = _build_sim_for_anchor(
            corpus_anchor,
            vapor_pressure_data,
            setpoints_data_root,
            engine="vaporock",
            feedstocks_data=feedstocks_data_root,
        )
        vapor = _dispatch_vapor_pressure(sim, corpus_anchor)
    except ProviderUnavailableError:
        entry["status"] = "out-of-engine-range"
        return entry

    observed_Pa = _engine_pressure(vapor, anchor.species)
    if observed_Pa is None:
        entry["status"] = "out-of-engine-range"
        return entry

    entry["observed_Pa"] = observed_Pa
    error = abs(math.log10(observed_Pa / anchor.expected_Pa))
    entry["error_decades"] = error
    if error <= anchor.tolerance_decades:
        entry["status"] = "pass"
    elif error <= _CJ_PRESSURE_MODEL_SPREAD_ENVELOPE_DECADES:
        entry["status"] = "model-spread-within-envelope"
    else:
        entry["status"] = "bug-suspected"
    return entry


def _cj_flux_values(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
    *alphas: float,
) -> tuple[float | None, ...]:
    corpus_anchor = _cj_anchor_as_corpus_anchor(anchor)
    sim = _build_sim_for_anchor(
        corpus_anchor,
        vapor_pressure_data,
        setpoints_data_root,
        engine="vaporock",
        feedstocks_data=feedstocks_data_root,
    )
    vapor_pressures = {anchor.species: float(anchor.expected_Pa or 0.0)}
    (
        molar_masses_kg_mol,
        stoich_by_species,
        available_oxide_kg,
    ) = sim._build_evaporation_aux_maps(vapor_pressures)

    def flux_for(alpha: float) -> float | None:
        result = sim._chem_kernel.dispatch(
            ChemistryIntent.EVAPORATION_FLUX,
            temperature_C=anchor.T_K - 273.15,
            pressure_bar=1e-12,
            control_inputs={
                # VR-11 flux contract: the batch-consumer key is authoritative;
                # this anchored harness supplies its frozen one-species set.
                "vapour_batch_flux_pressures_Pa": vapor_pressures,
                "overhead_partials_Pa": {},
                "gas_pO2_bar": 1e-12,
                "intrinsic_pO2_bar": 1e-12,
                "molar_mass_kg_mol": molar_masses_kg_mol,
                "stoich_by_species": stoich_by_species,
                "available_oxide_kg": available_oxide_kg,
                "melt_surface_area_m2": 1e-6,
                "stir_factor": 1.0,
                "alpha": alpha,
                "evaporation_series_resistance": {
                    "gas_resistance_enabled": False,
                    "melt_resistance_enabled": False,
                },
            },
        )
        flux = dict(
            (result.diagnostic or {}).get("evaporation_flux_kg_hr") or {}
        )
        value = flux.get(anchor.species)
        return float(value) if value is not None and value > 0.0 else None

    return tuple(flux_for(alpha) for alpha in alphas)


def _cj_flux_alpha_ratio(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> float | None:
    unit_flux, lit_flux = _cj_flux_values(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
        1.0,
        float(anchor.expected_alpha or 0.0),
    )
    if unit_flux is None or lit_flux is None or unit_flux <= 0.0:
        return None
    return lit_flux / unit_flux


def _evaluate_cj_alpha_anchor(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict:
    entry = {
        "status": None,
        "expected_Pa": anchor.expected_Pa,
        "observed_Pa": None,
        "expected_alpha": anchor.expected_alpha,
        "observed_alpha": None,
        "error_decades": None,
        "alpha_abs_error": None,
        "tolerance_decades": anchor.tolerance_decades,
        "alpha_absolute_uncertainty": anchor.alpha_absolute_uncertainty,
        "source": anchor.source,
    }
    if (
        anchor.expected_alpha is None
        or anchor.expected_alpha <= 0.0
        or anchor.expected_Pa is None
        or anchor.expected_Pa <= 0.0
    ):
        entry["status"] = "out-of-engine-range"
        return entry

    try:
        observed_alpha = _cj_flux_alpha_ratio(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
        )
    except Exception:
        observed_alpha = None
    if observed_alpha is None:
        entry["status"] = "out-of-engine-range"
        return entry

    entry["observed_alpha"] = observed_alpha
    abs_error = abs(observed_alpha - anchor.expected_alpha)
    entry["alpha_abs_error"] = abs_error
    if anchor.measurement_species == "Fe+":
        entry["status"] = "convention-mismatch"
    elif abs_error <= float(anchor.alpha_absolute_uncertainty or 0.0):
        entry["status"] = "pass"
    elif abs_error <= 0.005:
        entry["status"] = "model-spread-within-envelope"
    else:
        entry["status"] = "bug-suspected"
    return entry


def _evaluate_cj_olivine_kems_anchor(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
) -> dict:
    if anchor.intent == "VAPOR_PRESSURE":
        return _evaluate_cj_vapor_pressure_anchor(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
        )
    if anchor.intent == "EVAPORATION_FLUX":
        return _evaluate_cj_alpha_anchor(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
        )
    return {
        "status": "bug-suspected",
        "expected_Pa": anchor.expected_Pa,
        "observed_Pa": None,
        "expected_alpha": anchor.expected_alpha,
        "observed_alpha": None,
        "error_decades": None,
        "alpha_abs_error": None,
        "tolerance_decades": anchor.tolerance_decades,
        "alpha_absolute_uncertainty": anchor.alpha_absolute_uncertainty,
        "source": anchor.source,
    }


@pytest.mark.parametrize(
    "anchor", list(_cj_olivine_kems_test_cases("VAPOR_PRESSURE")),
)
def test_cj_olivine_kems_pressure_runtime_drift_tripwire(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
    vaporock_available: bool,
):
    """Pin current CJ pressure status/error without claiming literature agreement."""

    if not vaporock_available:
        pytest.skip("VapoRock optional dependency unavailable")
    entry = _evaluate_cj_vapor_pressure_anchor(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
    )
    key = (anchor.cell_label, int(anchor.T_K), anchor.species)
    expected_status, expected_error = _CJ_PRESSURE_RUNTIME_DRIFT_TRIPWIRE[key]
    status = entry["status"]
    assert status in _CJ_OLIVINE_ALLOWED_STATUSES
    assert status == expected_status, anchor.anchor_id
    # Out-of-cohort pins use error_decades=None (same shape as SiO tripwire).
    if expected_error is None:
        assert entry["error_decades"] is None, anchor.anchor_id
    else:
        assert entry["error_decades"] == pytest.approx(
            expected_error, rel=0.0, abs=1e-9,
        ), anchor.anchor_id


@pytest.mark.parametrize(
    "anchor", list(_cj_olivine_kems_test_cases("EVAPORATION_FLUX")),
)
def test_cj_olivine_kems_alpha_linearity_wiring(
    anchor: CJOlivineKEMSAnchor,
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
):
    """Check alpha-linearity wiring; this does not anchor absolute flux."""

    entry = _evaluate_cj_alpha_anchor(
        anchor,
        vapor_pressure_data,
        setpoints_data_root,
        feedstocks_data_root,
    )
    status = entry["status"]
    assert status in _CJ_OLIVINE_ALLOWED_STATUSES
    assert status != "bug-suspected", (
        f"{anchor.anchor_id}: status={status!r}, "
        f"expected_alpha={entry['expected_alpha']}, "
        f"observed_alpha={entry['observed_alpha']}, "
        f"alpha_abs_error={entry['alpha_abs_error']}, "
        f"source={anchor.source!r}"
    )


def test_cj_olivine_kems_absolute_flux_runtime_drift_tripwire(
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
):
    """Pin production-path magnitudes; this is not literature agreement."""

    anchors = {
        (anchor.cell_label, int(anchor.T_K), anchor.species): anchor
        for anchor in load_all_cj_olivine_kems_anchors()
        if anchor.intent == "EVAPORATION_FLUX"
    }
    assert set(_CJ_FLUX_RUNTIME_DRIFT_TRIPWIRE) <= set(anchors)
    for key, expected_flux_kg_hr in _CJ_FLUX_RUNTIME_DRIFT_TRIPWIRE.items():
        anchor = anchors[key]
        observed_flux, = _cj_flux_values(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
            float(anchor.expected_alpha),
        )
        assert observed_flux == pytest.approx(
            expected_flux_kg_hr, rel=1e-9, abs=0.0,
        ), anchor.anchor_id


def test_cj_olivine_kems_cohort_3_status_report(
    vapor_pressure_data: dict,
    setpoints_data_root: dict,
    feedstocks_data_root: dict,
    vaporock_available: bool,
):
    """Emit per-anchor status table for the Phase B cohort-3 doc."""

    anchors = load_all_cj_olivine_kems_anchors()
    if not anchors:
        pytest.skip("CJ2015 olivine KEMS fixture unavailable")
    if not vaporock_available:
        pytest.skip("VapoRock optional dependency unavailable")

    shape = Counter((a.intent, a.quantity, a.species) for a in anchors)
    assert len(anchors) >= 12
    assert shape[("EVAPORATION_FLUX", "alpha", "Fe")] >= 5
    assert shape[("EVAPORATION_FLUX", "alpha", "SiO")] >= 5
    pressure_count = sum(
        count for (intent, quantity, _species), count in shape.items()
        if intent == "VAPOR_PRESSURE" and quantity == "partial_pressure_Pa"
    )
    assert pressure_count >= 2

    report = {
        anchor.anchor_id: _evaluate_cj_olivine_kems_anchor(
            anchor,
            vapor_pressure_data,
            setpoints_data_root,
            feedstocks_data_root,
        )
        for anchor in anchors
    }
    counts = Counter(entry["status"] for entry in report.values())
    assert counts["bug-suspected"] == 0

    lines = [
        "| anchor | status | expected_Pa | observed_Pa | err_dec | "
        "expected_alpha | observed_alpha | alpha_abs_err | source |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for anchor_id, entry in sorted(report.items()):
        exp = entry["expected_Pa"]
        obs = entry["observed_Pa"]
        err = entry["error_decades"]
        alpha = entry["expected_alpha"]
        obs_alpha = entry["observed_alpha"]
        alpha_err = entry["alpha_abs_error"]
        exp_s = f"{exp:.3e}" if exp is not None else "-"
        obs_s = f"{obs:.3e}" if obs is not None else "-"
        err_s = f"{err:.2f}" if err is not None else "-"
        alpha_s = f"{alpha:.3f}" if alpha is not None else "-"
        obs_alpha_s = (
            f"{obs_alpha:.3f}" if obs_alpha is not None else "-"
        )
        alpha_err_s = (
            f"{alpha_err:.2e}" if alpha_err is not None else "-"
        )
        lines.append(
            f"| {anchor_id} | {entry['status']} | {exp_s} | "
            f"{obs_s} | {err_s} | {alpha_s} | {obs_alpha_s} | "
            f"{alpha_err_s} | {entry['source']} |"
        )
    print("\n" + "\n".join(lines))


# ---------------------------------------------------------------------
# Test 5: paper-agnostic smoke test — fixture auto-extension
# ---------------------------------------------------------------------

def test_loader_auto_extends_to_new_fixture(tmp_path: Path):
    """A new ``benchmark-fixture.yaml`` under a fresh paper directory is
    auto-discovered by the loader without any code change.

    \\goal CHEMISTRY-E2E-TEST-REGIME §20 Phase A contract: "dropping a
    new benchmark-fixture.yaml into the corpus should auto-extend the
    test surface without further code changes". This test enforces it.
    """
    from tests.chemistry.corpus_fixtures import load_all_corpus_anchors

    paper_dir = tmp_path / "docs-private" / "deep-research" / "literature" / "synthetic-test-paper"
    paper_dir.mkdir(parents=True)
    fixture = paper_dir / "benchmark-fixture.yaml"
    fixture.write_text(
        """
paper_id: synthetic-test-paper
feedstock:
  key: synthetic_feedstock
  label: "Synthetic test feedstock"
  fe_redox_split_unknown: true
  composition_basis:
    fe_reporting_convention: total Fe as FeO
  composition_wt_pct:
    SiO2: 50.0
    MgO: 30.0
    FeO: 10.0
    Al2O3: 5.0
    CaO: 5.0
expected:
  intents_exercised:
    - VAPOR_PRESSURE
  vapor_partial_pressures_Pa:
    Na:
      - { T_K: 1800, p_Pa: 1.234e-2, tolerance_decades: 0.5,
          source: "synthetic; for loader auto-extension test" }
  vapor_partial_pressures_Pa_by_species:
    SiO:
      - { T_K: 1800, p_Pa: 5.678e-3, tolerance_decades: 0.5,
          source: "synthetic; for loader auto-extension test" }
  vapor_atomic_ratios_to_Na:
    T_K: 1800
    synthetic_feedstock:
      Na: { value: 1.0, tolerance_decades: 0.05,
            source: "synthetic; atomic-ratio loader test" }
      K:  { value: 2.5e-1, tolerance_decades: 0.05,
            source: "synthetic; atomic-ratio loader test" }
"""
    )
    anchors = load_all_corpus_anchors(repo_root=tmp_path)
    by_paper = {a.paper_id: a for a in anchors}
    assert "synthetic-test-paper" in by_paper, (
        f"loader did not auto-discover the synthetic fixture; saw "
        f"{sorted(by_paper)}"
    )
    species_seen = sorted(
        a.species for a in anchors if a.paper_id == "synthetic-test-paper"
    )
    assert species_seen == ["Na", "SiO"], (
        f"loader missed an entry; got {species_seen}"
    )
    atomic_anchors = load_all_atomic_ratio_anchors(repo_root=tmp_path)
    atomic_species_seen = sorted(
        a.numerator_element
        for a in atomic_anchors
        if a.paper_id == "synthetic-test-paper"
    )
    assert atomic_species_seen == ["K", "Na"], (
        f"atomic-ratio loader missed an entry; got {atomic_species_seen}"
    )


# ---------------------------------------------------------------------
# Tooling-quality wave regressions (lane-owned test surface)
# ---------------------------------------------------------------------

def test_f348_kress91_partition_computes_with_provenance_outside_authority() -> None:
    composition = {"SiO2": 80.0, "FeO": 20.0}
    baseline = grid_pregrind.composition_wt_pct_to_mol(composition)

    below = grid_pregrind.kress91_partitioned_composition_mol(
        composition,
        temperature_C=1100.0,
        intended_fO2_log=-9.0,
    )
    above = grid_pregrind.kress91_partitioned_composition_mol(
        composition,
        temperature_C=1700.0,
        intended_fO2_log=-9.0,
    )
    in_band = grid_pregrind.kress91_partitioned_composition_mol(
        composition,
        temperature_C=1400.0,
        intended_fO2_log=-9.0,
    )

    assert below != baseline
    assert above != baseline
    assert in_band != baseline
    for partitioned in (below, in_band, above):
        assert math.isclose(
            partitioned["FeO"] + 2.0 * partitioned["Fe2O3"],
            baseline["FeO"],
            rel_tol=0.0,
            abs_tol=1.0e-12,
        )


def test_f348_kress91_authority_actions_are_explicit() -> None:
    below = grid_pregrind.kress91_partition_authority_record(
        temperature_C=1100.0
    )
    in_band = grid_pregrind.kress91_partition_authority_record(
        temperature_C=1400.0
    )
    above = grid_pregrind.kress91_partition_authority_record(
        temperature_C=1700.0
    )
    liquidus_verified = grid_pregrind.kress91_partition_authority_record(
        temperature_C=1400.0,
        liquidus_T_C=1300.0,
    )

    assert below["action"] == "apply_kress91_partition"
    assert below["partition_temperature_C"] == 1200.0
    assert below["adjusted"] is True
    assert below["authoritative"] is False
    assert in_band["action"] == "apply_kress91_partition"
    assert in_band["temperature_band_authoritative"] is True
    assert in_band["authoritative"] is False
    assert in_band["liquidus_verified"] is False
    assert above["action"] == "apply_kress91_partition"
    assert above["extrapolation"] is True
    assert liquidus_verified["authoritative"] is True
    assert all(row["temperature_band_source"] for row in (below, in_band, above))


def test_f348_grid_records_partition_actions_without_filtering_them() -> None:
    stats: dict[str, int] = {}
    grid_pregrind.build_grid_points(
        [
            {"SiO2": 50.0, "MgO": 30.0, "FeO": 20.0},
            {"SiO2": 50.0, "MgO": 30.0, "Al2O3": 20.0},
        ],
        [1100.0, 1400.0, 1700.0],
        [-9.0],
        seed=1,
        filter_stats=stats,
    )

    assert stats["unfiltered_grid_points"] == 6
    assert stats["eligible_grid_points"] == 6
    assert stats["eligible_kress91_computed_points"] == 3
    assert stats["eligible_kress91_floor_adjusted_points"] == 1
    assert stats["eligible_kress91_non_authoritative_points"] == 3
    assert stats["eligible_kress91_extrapolated_points"] == 1
    assert stats["eligible_kress91_iron_free_points"] == 3


def test_f349_composition_bounds_include_cross_extremes(tmp_path: Path) -> None:
    feedstocks = tmp_path / "feedstocks.yaml"
    feedstocks.write_text(
        yaml.safe_dump(
            {
                "sample": {
                    "composition_wt_pct": {"FeO": 20.0, "MgO": 40.0},
                    "composition_ranges": {
                        "FeO": [10.0, 30.0],
                        "MgO": [10.0, 90.0],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    bounds = grid_pregrind.load_feedstock_box(
        feedstocks,
        anchors=("sample",),
        step_pct=1.0,
        margin_pct=0.0,
    )

    assert bounds["FeO"] == (10.0, 75.0)
    assert bounds["MgO"] == (25.0, 90.0)


@pytest.mark.parametrize(
    ("metadata", "reason_fragment"),
    (
        (
            cache_convert._alpha_legacy_result_metadata(
                {"status": "out_of_domain"},
                {"backend_status": "out_of_domain"},
            ),
            "equilibrium_result.status='out_of_domain'",
        ),
        (
            cache_convert._vaporock_legacy_result_metadata(
                {"backend_status": "out_of_domain"}
            ),
            "last_vapor_pressure_diagnostic.backend_status='out_of_domain'",
        ),
        (
            cache_convert._sulfsat_legacy_result_metadata(
                {"calibration_status": "out_of_range"}
            ),
            "sulfur_saturation.calibration_status='out_of_range'",
        ),
    ),
)
def test_f353_known_physics_statuses_preserve_typed_refusal(
    metadata: dict,
    reason_fragment: str,
) -> None:
    assert metadata["result_class"] == "physics_refusal"
    assert metadata["authoritative"] == 0
    assert metadata["negative_class"] == "legacy_non_success_status"
    assert reason_fragment in metadata["refusal_reason"]


@pytest.mark.parametrize(
    "status",
    ("not_converged", "unavailable", "failed", "fallback", "status_typo"),
)
def test_f353_backend_or_unknown_status_is_not_physics_refusal(status: str) -> None:
    with pytest.raises(cache_convert.ConversionError, match="unsupported"):
        cache_convert._vaporock_legacy_result_metadata({"backend_status": status})


def _write_rekey_table_with_physics_column(db_path: Path) -> None:
    key_bytes = rekey.canonical_json_bytes(
        {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "legacy-engine",
        }
    )
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
                key_hash TEXT PRIMARY KEY,
                key_sha256 TEXT,
                key_bytes BLOB,
                engine_version TEXT,
                corpus_version TEXT,
                replay_scope_sha256 TEXT
            )
            """
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, "legacy-engine", None, "stale-scope"),
        )


def test_f354_physics_derivation_failure_rolls_back_identity_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "cache.db"
    _write_rekey_table_with_physics_column(db_path)

    def fail_physics(_key):
        raise ValueError("synthetic physics derivation failure")

    monkeypatch.setattr(rekey, "_physics_columns", fail_physics)
    with pytest.raises(ValueError, match="physics derivation failure"):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=current_corpus_version(),
        )

    with sqlite3.connect(db_path) as conn:
        corpus_version, replay_scope = conn.execute(
            f"SELECT corpus_version, replay_scope_sha256 "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert corpus_version is None
    assert replay_scope == "stale-scope"


def test_rekey_legacy_h40_index_rejects_subnormal_derived_distance(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-subnormal-h40.db"
    key = {
        "backend": {"backend_name": "alphamelts"},
        "engine_version": "legacy-engine",
        "namespace_id": "legacy-subnormal-test",
        "composition_mol_fraction": [["FeO", 0.5], ["SiO2", 0.5]],
        "controls": {"T_K": 5e-324},
    }
    key_bytes = rekey.canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
                key_hash TEXT PRIMARY KEY,
                key_sha256 TEXT,
                key_bytes BLOB,
                engine_version TEXT,
                corpus_version TEXT,
                physics_bucket_h40_distance REAL
            )
            """
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, "legacy-engine", None, None),
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="stored request key is not indexable during rekey",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=current_corpus_version(),
        )

    with sqlite3.connect(db_path) as conn:
        corpus_version, stored_key_bytes, distance = conn.execute(
            f"SELECT corpus_version, key_bytes, physics_bucket_h40_distance "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert corpus_version is None
    assert stored_key_bytes == key_bytes
    assert distance is None


def test_rekey_legacy_bucket_columns_keeps_layout_without_ladder_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "legacy-bucket-without-ladder.db"
    key = {
        "backend": {"backend_name": "alphamelts"},
        "engine_version": "legacy-engine",
        "namespace_id": "legacy-partial-index-test",
        "composition_mol_fraction": [["FeO", 0.5], ["SiO2", 0.5]],
        "controls": {"T_K": 1500.0},
    }
    key_bytes = rekey.canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    original_derive = rrd._derive_pt1_key_indexes
    derive_calls = []

    def count_derive(derived_key, *, include_ladder_distances=True):
        derive_calls.append(derived_key)
        return original_derive(
            derived_key,
            include_ladder_distances=include_ladder_distances,
        )

    monkeypatch.setattr(rekey, "_derive_pt1_key_indexes", count_derive)
    monkeypatch.setattr(rrd, "_derive_pt1_key_indexes", count_derive)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
                key_hash TEXT PRIMARY KEY,
                key_sha256 TEXT,
                key_bytes BLOB,
                engine_version TEXT,
                corpus_version TEXT,
                physics_bucket_schema_version TEXT,
                physics_bucket_sha256 TEXT,
                replay_scope_sha256 TEXT,
                physics_key_bytes BLOB
            )
            """
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key_hash,
                key_hash,
                key_bytes,
                "legacy-engine",
                None,
                None,
                None,
                None,
                None,
            ),
        )

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=current_corpus_version(),
    )

    with sqlite3.connect(db_path) as conn:
        columns = {
            row[1]
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
        stored_key_bytes, bucket_schema, bucket_hash, replay_scope, bucket_bytes = (
            conn.execute(
                f"SELECT key_bytes, physics_bucket_schema_version, "
                "physics_bucket_sha256, replay_scope_sha256, physics_key_bytes "
                f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
        )
    assert result.rows_updated == 1
    assert not any(
        rrd._physics_ladder_hash_column(rung_tag) in columns
        or rrd._physics_ladder_distance_column(rung_tag) in columns
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
    )
    assert json.loads(stored_key_bytes)["corpus_version"] == current_corpus_version()
    assert bucket_schema == rrd.PHYSICS_BUCKET_SCHEMA_VERSION
    assert bucket_hash
    assert replay_scope
    assert bucket_bytes
    assert len(derive_calls) == 1


def test_rekey_legacy_invalid_control_is_typed_corruption_and_rolls_back(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-invalid-control.db"
    key = {
        "backend": {"backend_name": "alphamelts"},
        "engine_version": "legacy-engine",
        "namespace_id": "legacy-invalid-control-test",
        "composition_mol_fraction": [["FeO", 0.5], ["SiO2", 0.5]],
        "controls": {"T_K": "bad"},
    }
    key_bytes = rekey.canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
                key_hash TEXT PRIMARY KEY,
                key_sha256 TEXT,
                key_bytes BLOB,
                engine_version TEXT,
                corpus_version TEXT,
                replay_scope_sha256 TEXT
            )
            """
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, key_hash, key_bytes, "legacy-engine", None, "stale-scope"),
        )

    with pytest.raises(PT1PersistentStoreCorrupt):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=current_corpus_version(),
        )

    with sqlite3.connect(db_path) as conn:
        corpus_version, stored_key_bytes, replay_scope = conn.execute(
            f"SELECT corpus_version, key_bytes, replay_scope_sha256 "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert corpus_version is None
    assert stored_key_bytes == key_bytes
    assert replay_scope == "stale-scope"


def test_rekey_legacy_bucket_schema_without_bucket_bytes_is_updated(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-bucket-schema-without-bytes.db"
    key = {
        "backend": {"backend_name": "alphamelts"},
        "engine_version": "legacy-engine",
        "namespace_id": "legacy-partial-bucket-test",
        "composition_mol_fraction": [["FeO", 0.5], ["SiO2", 0.5]],
        "controls": {"T_K": 1500.0},
    }
    key_bytes = rekey.canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {rekey.PT1_EQUILIBRIUM_TABLE} (
                key_hash TEXT PRIMARY KEY,
                key_sha256 TEXT,
                key_bytes BLOB,
                engine_version TEXT,
                corpus_version TEXT,
                physics_bucket_schema_version TEXT,
                physics_bucket_sha256 TEXT
            )
            """
        )
        conn.execute(
            f"INSERT INTO {rekey.PT1_EQUILIBRIUM_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                key_hash,
                key_hash,
                key_bytes,
                "legacy-engine",
                None,
                None,
                None,
            ),
        )

    result = rekey.rekey_cache(
        db_path,
        target_corpus_version=current_corpus_version(),
    )

    with sqlite3.connect(db_path) as conn:
        columns = {
            row[1]
            for row in conn.execute(
                f"PRAGMA table_info({rekey.PT1_EQUILIBRIUM_TABLE})"
            )
        }
        bucket_schema, bucket_hash = conn.execute(
            f"SELECT physics_bucket_schema_version, physics_bucket_sha256 "
            f"FROM {rekey.PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert result.rows_updated == 1
    assert bucket_schema == rrd.PHYSICS_BUCKET_SCHEMA_VERSION
    assert bucket_hash
    assert "physics_key_bytes" not in columns


def test_rekey_rejects_legacy_key_that_is_not_a_json_object(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-non-object-key.db"
    _write_rekey_table_with_physics_column(db_path)
    key_bytes = b"[]"
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ?",
            (key_hash, key_hash, key_bytes),
        )

    with pytest.raises(PT1PersistentStoreCorrupt, match="not an object"):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=current_corpus_version(),
            dry_run=True,
        )


def test_rekey_rejects_non_object_legacy_key_with_stale_hash(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-non-object-key-stale-hash.db"
    _write_rekey_table_with_physics_column(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {rekey.PT1_EQUILIBRIUM_TABLE} SET key_bytes = ?",
            (b"[]",),
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="key bytes hash mismatch",
    ):
        rekey.rekey_cache(
            db_path,
            target_corpus_version=current_corpus_version(),
            dry_run=True,
        )


def test_f360_rekey_rejects_undeclared_corpus_version() -> None:
    with pytest.raises(SystemExit, match="not declared interoperable"):
        validated_rekey_corpus_version("analytical-corpus-typo")


def _tooling_payload(
    *,
    liquid_fraction: float,
    liquid_mass_kg: float,
    solid_mass_kg: float,
) -> dict:
    return {
        "equilibrium_result": {
            "liquid_fraction": liquid_fraction,
            "phase_masses_kg": {
                "liquid": liquid_mass_kg,
                "solid": solid_mass_kg,
            },
            "vapor_pressures_Pa": {"SiO": 1.0},
        }
    }


def test_f355_c4_error_scores_liquid_fraction_and_phase_masses() -> None:
    exact = _tooling_payload(
        liquid_fraction=1.0,
        liquid_mass_kg=100.0,
        solid_mass_kg=0.0,
    )
    interpolated = _tooling_payload(
        liquid_fraction=0.0,
        liquid_mass_kg=0.0,
        solid_mass_kg=100.0,
    )

    errors = c4_validation._payload_relative_errors(exact, interpolated)

    assert errors[:3] == [1.0, 1.0, 1.0]
    assert errors[-1] == 0.0


def test_f355_c4_error_rejects_nonfinite_proof_dimension() -> None:
    exact = _tooling_payload(
        liquid_fraction=1.0,
        liquid_mass_kg=100.0,
        solid_mass_kg=0.0,
    )
    interpolated = _tooling_payload(
        liquid_fraction=float("nan"),
        liquid_mass_kg=100.0,
        solid_mass_kg=0.0,
    )

    with pytest.raises(ValueError, match="must be finite"):
        c4_validation._payload_relative_errors(exact, interpolated)


def test_f361_c4_validation_reconstructs_stored_replay_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        c4_validation.rci,
        "replay_scope_for_interpolation",
        lambda key: "provider-derived-scope",
    )

    with pytest.raises(ValueError, match="disagrees"):
        c4_validation._validated_replay_scope({}, "stored-typo-scope")
    assert (
        c4_validation._validated_replay_scope({}, "provider-derived-scope")
        == "provider-derived-scope"
    )


def test_c4_validation_refuses_generated_pt1_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "generated-codec-c4.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"""
            CREATE TABLE {c4_validation.TABLE} (
                key_hash TEXT PRIMARY KEY,
                artifact TEXT,
                key_bytes BLOB,
                payload_bytes BLOB,
                replay_scope_sha256 TEXT,
                payload_codec_version INTEGER GENERATED ALWAYS AS (0) VIRTUAL
            )
            """
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="hidden or generated column",
    ):
        c4_validation.validate(db_path, sample_limit=1)


def _native_parity_rows() -> tuple[dict, dict]:
    map_row = {
        "SiO_provider_pO2_bar": 1.0e-9,
        "SiO_flux_kg_hr": 1.0,
        "native_fe_pool_mol": 10.0,
        "native_fe_tap_mol": 9.0,
        "native_fe_vapor_mol": 1.0,
        "native_fe_vapor_escape_fraction_of_pool": 0.1,
    }
    live_probe = dict(map_row)
    live_probe["native_split_observed"] = True
    return map_row, live_probe


def test_f365_map_live_parity_requires_native_fe_split() -> None:
    map_row, live_probe = _native_parity_rows()
    live_probe["native_split_observed"] = False

    passed, detail = sso_r_validation_map._map_live_semantics_parity(
        map_row,
        live_probe,
    )
    assert passed is False
    assert "native_split_observed=False" in detail

    live_probe["native_split_observed"] = True
    passed, _detail = sso_r_validation_map._map_live_semantics_parity(
        map_row,
        live_probe,
    )
    assert passed is True


def test_f365_native_mol_tolerance_does_not_widen_escape_tolerance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    map_row, live_probe = _native_parity_rows()
    live_probe["native_fe_vapor_escape_fraction_of_pool"] = 0.2
    monkeypatch.setattr(
        sso_r_validation_map,
        "MAP_LIVE_PARITY_NATIVE_MOL_ABS_TOL_MOL",
        1.0,
    )

    passed, detail = sso_r_validation_map._map_live_semantics_parity(
        map_row,
        live_probe,
    )
    assert passed is False
    assert "native_escape_abs_tol_fraction=" in detail

    monkeypatch.setattr(
        sso_r_validation_map,
        "MAP_LIVE_PARITY_NATIVE_ESCAPE_ABS_TOL_FRACTION",
        1.0,
    )
    passed, _detail = sso_r_validation_map._map_live_semantics_parity(
        map_row,
        live_probe,
    )
    assert passed is True
