"""Physics-grounded regression tests for yield-recipe-investigation R1–R3."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from engines.builtin.electrolysis_step import BuiltinElectrolysisStepProvider
from engines.builtin.metallothermic_step import BuiltinMetallothermicStepProvider
from simulator import mre_ladder
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.core import PyrolysisSimulator
from simulator.electrolysis import ELECTRONS_PER_OXIDE, FARADAY, MOLAR_MASS
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.run_executor import RunExecutor
from simulator.session import SimSessionConfig
from simulator.state import CampaignPhase, STOICH_RATIOS

FEEDSTOCK = "lunar_mare_low_ti"
MASS_BALANCE_MAX_PCT = 5e-12


def _load(name: str) -> dict:
    return yaml.safe_load((Path(__file__).parent.parent / "data" / name).read_text())


def _session_config(
    *,
    hours: int = 2000,
    c5_enabled: bool = True,
    mre_target_species: str = "",
) -> SimSessionConfig:
    setpoints = _load("setpoints.yaml")
    kernel_config = dict(setpoints.get("chemistry_kernel", {}) or {})
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    # These tests isolate downstream C5 yield mechanisms. Select the explicit
    # HKL-only path so unsupported transitional gas transport cannot terminate
    # the fixture before the electrolysis behavior under test executes.
    series_config["gas_resistance_enabled"] = False
    kernel_config["evaporation_series_resistance"] = series_config
    kernel_config["allow_unmeasured_alpha_fallback"] = True
    setpoints["chemistry_kernel"] = kernel_config
    return SimSessionConfig(
        feedstock_id=FEEDSTOCK,
        feedstocks=_load("feedstocks.yaml"),
        setpoints=setpoints,
        vapor_pressures=_load("vapor_pressures.yaml"),
        campaign="C0",
        hours=hours,
        backend_name="internal-analytical",
        c5_enabled=c5_enabled,
        mre_target_species=mre_target_species if c5_enabled else "",
        mre_max_voltage_V=1.6 if c5_enabled else 0.0,
    )


def _run_pyrolysis_track(
    *,
    hours: int = 2000,
    c5_enabled: bool = True,
    mre_target_species: str = "",
):
    return RunExecutor().execute(
        _session_config(
            hours=hours,
            c5_enabled=c5_enabled,
            mre_target_species=mre_target_species,
        )
    )


def _simulator_ledger_fingerprint(sim) -> tuple:
    sim.atom_ledger.assert_balanced()
    return (
        tuple(sorted(sim.atom_ledger.total_mol_by_account().items())),
        tuple(sorted(sim.atom_ledger.mol_by_species().items())),
        tuple(sorted(sim.melt.composition_kg.items())),
        tuple(sorted(sim.product_ledger().items())),
    )


@pytest.fixture(scope="module")
def full_pyrolysis_track_result():
    return _run_pyrolysis_track()


@pytest.fixture(scope="module")
def _full_pyrolysis_track_fingerprint(full_pyrolysis_track_result):
    return _simulator_ledger_fingerprint(full_pyrolysis_track_result.simulator)


@pytest.fixture(autouse=True)
def _guard_full_pyrolysis_track_result(request):
    if "full_pyrolysis_track_result" not in request.fixturenames:
        yield
        return
    result = request.getfixturevalue("full_pyrolysis_track_result")
    expected = request.getfixturevalue("_full_pyrolysis_track_fingerprint")
    yield
    assert _simulator_ledger_fingerprint(result.simulator) == expected


def _initial_feo_kg(sim) -> float:
    if sim.record.snapshots:
        for snapshot in sim.record.snapshots:
            feo_pct = snapshot.composition_wt_pct.get("FeO", 0.0)
            if feo_pct > 0.0 and snapshot.melt_mass_kg > 0.0:
                return snapshot.melt_mass_kg * feo_pct / 100.0
    feed = sim.feedstocks[FEEDSTOCK]
    comp = feed.get("composition_wt_pct", {})
    feo_wt = float(comp.get("FeO", 0.0))
    return sim.record.batch_mass_kg * feo_wt / 100.0


def test_c5_limited_mre_current_matches_faraday_scale():
    assert mre_ladder.C5_LIMITED_MRE_CURRENT_A == pytest.approx(1000.0)
    n_e = ELECTRONS_PER_OXIDE["FeO"]
    moles_per_hr = 1000.0 * 3600.0 / (n_e * FARADAY)
    feo_kg_per_hr = moles_per_hr * MOLAR_MASS["FeO"] / 1000.0
    assert feo_kg_per_hr == pytest.approx(1.34, rel=0.02)


def test_c5_provider_faraday_throughput_at_limited_current():
    from tests.chemistry.conftest import _build_sim, _load_yaml

    sim = _build_sim(
        FEEDSTOCK,
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
    )
    provider = BuiltinElectrolysisStepProvider()
    feo_kg = sim.melt.composition_kg["FeO"]
    view = ProviderAccountView(
        accounts={
            "process.cleaned_melt": {
                "FeO": feo_kg / MOLAR_MASS["FeO"] * 1000.0,
            }
        },
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.ELECTROLYSIS_STEP,
        account_view=view,
        temperature_C=1575.0,
        pressure_bar=0.05,
        control_inputs={
            "voltage_V": 1.0,
            "current_A": mre_ladder.C5_LIMITED_MRE_CURRENT_A,
            "dt_hr": 1.0,
            "allowed_oxides": ["FeO"],
        },
    )
    result = provider.dispatch(request)
    reduced = float(result.diagnostic.get("oxides_reduced_kg", {}).get("FeO", 0.0))
    n_e = ELECTRONS_PER_OXIDE["FeO"]
    faraday_cap = (
        mre_ladder.C5_LIMITED_MRE_CURRENT_A
        * 3600.0
        / (n_e * FARADAY)
        * MOLAR_MASS["FeO"]
        / 1000.0
    )
    assert reduced > 0.0
    assert reduced <= feo_kg
    assert reduced <= faraday_cap
    assert reduced >= faraday_cap * 0.30


def test_na_shuttle_janaf_feo_crossover_is_below_practical_c3_temperature():
    provider = BuiltinMetallothermicStepProvider
    crossover_C = provider._crossover_temperature_C("Na", "Fe")
    assert crossover_C == pytest.approx(1183.6715578613794, abs=0.1)
    assert crossover_C < 1200.0


# Studio train gate (2026-07-27): the shared full track measured 2051 s on a
# quiet box, while co-tenancy inflates it 1.3-2x; 7200 s is the >=3x-clean
# contention-robust hang backstop.
# Nightly (2026-08-02 CI tiering): campaign-length retained full track (~1455 s
# junit); assertion-only siblings share the module fixture — mark them too so
# the PR tier does not re-run the fixture for a 0 s consumer.
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_b")
@pytest.mark.cpu_budget(7200)
def test_pyrolysis_track_c5_reduces_feo_without_additives(
    full_pyrolysis_track_result,
):
    result = full_pyrolysis_track_result
    sim = result.simulator
    feo_initial = _initial_feo_kg(sim)
    feo_left = sim.melt.composition_kg.get("FeO", 0.0)
    na2o_left = sim.melt.composition_kg.get("Na2O", 0.0)
    reduced_pct = (feo_initial - feo_left) / feo_initial * 100.0

    assert sim.melt.campaign == CampaignPhase.COMPLETE
    assert result.failure_exception is None
    assert result.error_message == ""
    assert result.reason == ""
    assert result.status in {"ok", "partial"}
    assert feo_initial > 100.0
    assert reduced_pct > 80.0
    # Na2O's effective Nernst requirement uses the parent-oxide quotient, the
    # square of single-cation activity, and exceeds C5's 1.6 V cap; its hold is
    # skipped without reducing Na. The residual reflects Na(g) evaporation in
    # C0-C4, split among Stage-4 capture, reagent inventory, and terminal offgas.
    # This fixture selects internal-analytical with HKL-only transport, not MAGEMin.
    # C5 exits at its 800 h max hold without the final-rung current-decay endpoint.
    # That incomplete-extraction failure mode is an endpoint miss once b-846 lands.
    # This test asserts Fe reduction and Na2O pins, not extraction success.
    # The value is what C0-C4 leave behind, so it moves with their trajectory:
    #   4.5216e-05 kg  freeze-gate liquidus fix (285420627)
    #   1.29e-03 kg    81686919c0, d-388: C4 ends once residual melt Na is at
    #                  most 0.05 % of feed Na, instead of holding longer
    #   1.9680e-03 kg  2b4fd5b650, b-776: C3 alkali reduces Fe2O3 before FeO
    #   1.4491e-03 kg  OpenIMCC 6baec5da (e02ada499f -> 06f028baf5): C4 runs
    #                  one hour longer. At hour 61 the old run was below the
    #                  limit of 0.03315 mol Na2O (0.03175), the new one above
    #                  it (0.04180); it crossed at hour 62 (0.02338). The
    #                  limit is 0.05 % of 132.583 mol Na atoms, as mol Na2O.
    #                  Reason: log fO2 of the melt is 0.09 higher after the
    #                  1750 C hold (Fe2O3 82.56 -> 85.73 mol) and 0.056
    #                  higher on average over hours 45-61. The Na vapour
    #                  pressure goes with pO2^(-1/4), so Na leaves
    #                  1 - 10^(-0.056/4) = 3.2 % more slowly. Over the 6.52
    #                  e-folds of that ramp this gives 1.028 (hour 45) *
    #                  exp(6.52 * 0.032) = 1.27 times the old Na2O; the log
    #                  shows 1.317, the rest fits the run being up to 1 C
    #                  cooler. Both runs conserve 132.5827 mol Na atoms.
    #   0.58647 kg     b-1338, surface oxygen balance: Na leaves against the O2
    #                  at the surface, here C4's 0.2 mbar = 20 Pa cover, and no
    #                  longer against the melt's own fO2. The crown is too warm
    #                  to keep Na, so it re-emits what it catches: with view
    #                  factor F = 0.9 only (1 - F)(1 + F) = 0.19 escapes. Rate
    #                  ratio new/old = 0.19 (20 Pa / pO2_old)^(-1/4); at 1200 C
    #                  pO2_old = 0.257 Pa gives 0.0640, the hourly logs 0.0634.
    #                  Over 1160 to 1400 C both agree within 2.5 %.
    # The steps before the last two were measured before and after their
    # commits (2026-12-30), the last two from hourly logs of both versions.
    assert na2o_left == pytest.approx(0.5864724172000754, abs=1e-6)
    # C4 now ends after its 20 h in the window with Na above d-388's limit.
    # At 1670 C the melt's Na falls by 0.0934 e-folds per hour, so the limit
    # would take ln(18.93 / 0.0663) / 0.0934 = 61 h more. It must say so, not
    # claim that the endpoint was met.
    feed_na_mol = sum(
        load.origin_atom_moles.get(origin, {}).get("Na", 0.0)
        for load in sim.atom_ledger.external_loads
        for origin in ("feedstock", "reagent")
    )
    residual_na_mol = sim.atom_ledger.atom_moles_by_account(
        "process.cleaned_melt"
    ).get("Na", 0.0)
    na_limit = _load("setpoints.yaml")["outdoor_alkali_loss_limit_fraction_of_feed"]
    assert feed_na_mol > 100.0
    assert residual_na_mol > na_limit * feed_na_mol
    termination = sim.campaign_mgr.last_c4_termination
    assert termination["stop_reason"] == "time_cap"
    assert termination["residual_melt"]["flag"] == "time_cap"
    assert termination["na_endpoint_threshold_atom_mol"] == pytest.approx(
        na_limit * feed_na_mol)
    # C5 and C6 leave the Na alone.
    assert termination["residual_melt"]["Na_kg"] == pytest.approx(
        residual_na_mol * 0.02298976928, rel=1e-3)
    assert sim.melt.composition_kg.get("Al2O3", 0.0) > 100.0
    assert sim.melt.composition_kg.get("MgO", 0.0) > 50.0
    assert max(abs(s.mass_balance_error_pct) for s in result.snapshots) < MASS_BALANCE_MAX_PCT


def test_c5_targeted_feo_rung_survives_pre_reducible_low_current_hours():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    sim._mre_voltage_sequence = [
        {"voltage": 0.75, "species": ["FeO"], "min_hold_hours": 3},
    ]
    sim.melt.campaign = CampaignPhase.C5
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = "FeO"
    sim.melt.mre_max_voltage_V = 0.75
    sim._mre_hold_hours = 2
    sim._mre_effective_current_A = 0.0
    sim._mre_rung_ever_effective = False

    captured: list[dict] = []

    def fake_dispatch(_intent, *, control_inputs, **_kwargs):
        captured.append(dict(control_inputs))
        return SimpleNamespace(
            diagnostic={
                "energy_kWh": 0.0,
                "metals_produced_kg": {},
                "metals_produced_mol": {},
                "oxides_reduced_kg": {},
            },
            transition=None,
        )

    sim._dispatch_only = fake_dispatch
    sim._ledger_account_species_kg = lambda _account, _species: 0.0
    sim._project_extraction_melt = lambda: None
    sim._sync_oxygen_kg_counters = lambda: None

    sim._step_mre()

    electrolysis_controls = [
        control for control in captured if "voltage_V" in control
    ]
    assert electrolysis_controls
    assert electrolysis_controls[0]["allowed_oxides"] == ["FeO"]
    assert sim._mre_voltage_step_idx == 0
    assert sim._mre_hold_hours == 3
    assert not hasattr(sim, "_mre_c5_sequence_complete_key")
    # extraction->endpoint stamp: single-rung seq means this hold IS final
    assert sim.melt.mre_c5_on_final_rung is True


def test_sc109_mre_baseline_ladder_refuses_unarmed_low_current_advance():
    """SC-109: MRE_BASELINE must not advance rungs on continuous zero current."""
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    sim._mre_voltage_sequence = [
        {"voltage": 0.75, "species": ["FeO"], "min_hold_hours": 2},
        {"voltage": 1.5, "species": ["SiO2"], "min_hold_hours": 2},
    ]
    sim.melt.campaign = CampaignPhase.MRE_BASELINE
    sim._mre_voltage_step_idx = 0
    sim._mre_hold_hours = 1  # next tick reaches min_hold
    sim._mre_effective_current_A = 0.0
    sim._mre_rung_ever_effective = False
    # Keep FeO present so species-absent is not affirmative evidence.
    sim.melt.composition_kg["FeO"] = 50.0

    def fake_dispatch(_intent, *, control_inputs, **_kwargs):
        return SimpleNamespace(
            status="ok",
            diagnostic={
                "energy_kWh": 0.0,
                "metals_produced_kg": {},
                "metals_produced_mol": {},
                "oxides_reduced_kg": {},
            },
            transition=None,
        )

    sim._dispatch_only = fake_dispatch
    sim._ledger_account_species_kg = lambda _account, _species: 0.0
    sim._project_extraction_melt = lambda: None
    sim._sync_oxygen_kg_counters = lambda: None

    sim._step_mre()

    # OLD fail-open: target_current_low alone advanced the step.
    assert sim._mre_voltage_step_idx == 0
    assert sim._mre_hold_hours >= 2
    assert sim._mre_rung_ever_effective is False


def test_c5_present_rung_unreachable_at_cap_advances_after_minimum_hold():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    sim._mre_voltage_sequence = [
        {"voltage": 0.5, "species": ["K2O"], "min_hold_hours": 2},
        {"voltage": 0.9, "species": ["FeO"], "min_hold_hours": 3},
    ]
    sim.melt.campaign = CampaignPhase.C5
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = ""
    sim.melt.mre_max_voltage_V = 1.6
    sim._mre_hold_hours = 1
    sim._mre_effective_current_A = 0.0
    sim._mre_rung_ever_effective = False
    sim._mre_effective_voltage_margin_V_by_oxide = {"K2O": -0.25}
    sim._mre_effective_voltage_margin_temperature_C = 1500.0
    sim.melt.temperature_C = 1500.0

    captured: list[dict] = []

    def fake_dispatch(_intent, *, control_inputs, **_kwargs):
        captured.append(dict(control_inputs))
        return SimpleNamespace(
            status="ok",
            diagnostic={
                "energy_kWh": 0.0,
                "metals_produced_kg": {},
                "metals_produced_mol": {},
                "oxides_reduced_kg": {},
                "mre_effective_voltage_margin_V_by_oxide": {"K2O": -0.25},
            },
            transition=None,
        )

    sim._dispatch_only = fake_dispatch
    sim._ledger_account_species_kg = lambda _account, _species: 0.0
    sim._project_extraction_melt = lambda: None
    sim._sync_oxygen_kg_counters = lambda: None

    sim._step_mre()

    electrolysis_controls = [
        control for control in captured if "voltage_V" in control
    ]
    assert electrolysis_controls
    assert electrolysis_controls[0]["allowed_oxides"] == ["K2O"]
    assert sim._mre_voltage_step_idx == 0
    assert sim._mre_hold_hours == 2

    sim.melt.temperature_C = 1575.0
    sim._step_mre()

    assert sim._mre_voltage_step_idx == 0
    assert sim._mre_hold_hours == 3

    sim._step_mre()

    assert sim._mre_voltage_step_idx == 1
    assert sim._mre_hold_hours == 0


def test_c5_declared_ladder_hold_scopes_shared_voltage_species_with_raw_margin_veto():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    sim._mre_voltage_sequence = [
        {"voltage": 0.5, "species": ["Na2O"], "min_hold_hours": 3},
        {"voltage": 0.5, "species": ["K2O"], "min_hold_hours": 3},
        {"voltage": 0.75, "species": ["FeO"], "min_hold_hours": 3},
    ]
    sim.melt.campaign = CampaignPhase.C5
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = ""
    sim.melt.mre_max_voltage_V = 0.75
    na2o_before = sim.melt.composition_kg.get("Na2O", 0.0)

    real_dispatch = sim._dispatch_only
    captured: list[dict] = []

    def spy_dispatch(intent, **kwargs):
        captured.append(dict(kwargs.get("control_inputs") or {}))
        return real_dispatch(intent, **kwargs)

    sim._dispatch_only = spy_dispatch

    sim._step_mre()

    # 25 °C load_batch (298.15 K): crystalline NIST-JANAF Na2O ΔfG° = −379.090 kJ/mol
    # gives E° = −ΔfG°/(2F) = 379090 J/mol ÷ (2 × 96485 C/mol) = 1.964 J/C = 1.964 V.
    # Runtime raw graph uses liquid Na2O (−338.890 kJ/mol → 1.756 V); a = 7.605e−6
    # and pO₂ = 1e−9 bar add ~0.170 V, giving the recorded 1.926 V. At standard
    # state those Nernst terms vanish; ellingham_extrapolation_refused:extrapolation_limited
    # means this asserts a refusal, not an authoritative threshold.
    assert sim.melt.composition_kg.get("Na2O", 0.0) == pytest.approx(na2o_before)
    snapshot = sim._make_snapshot()
    notices = snapshot.mre_ellingham_ladder_diagnostic["notices"]
    assert notices
    veto = notices[0]
    assert veto["kind"] == "mre_raw_margin_veto"
    assert veto["oxide"] == "Na2O"
    assert veto["applied_voltage_V"] == pytest.approx(0.75)
    assert veto["raw_requirement_V"] > veto["applied_voltage_V"]
    assert veto["raw_margin_V"] == pytest.approx(
        veto["applied_voltage_V"] - veto["raw_requirement_V"]
    )
    assert veto["raw_margin_V"] < 0.0
    assert veto["reference_status"]
    electrolysis_controls = [c for c in captured if "voltage_V" in c]
    assert electrolysis_controls
    # Rung-scoped selectivity: the first hold is the declared Na2O rung only,
    # dispatched at the stage cap (solved == reported voltage).
    assert electrolysis_controls[0]["allowed_oxides"] == ["Na2O"]
    assert electrolysis_controls[0]["voltage_V"] == pytest.approx(0.75)
    assert sim.melt.mre_declared_rung_V == pytest.approx(0.5)
    # extraction->endpoint stamp: first of three rungs is NOT final, so the
    # C5 low-current endpoint stays gated during this hold
    assert sim.melt.mre_c5_on_final_rung is False


# Historical duration is about 340 s; 1020 s is the 3x fullrun hang backstop.
# fullrun_d is the lightest chain (1659 s hinted), so adding ~340 s here keeps
# the chains balanced rather than stacking onto the fullrun_b critical path.
# Nightly (2026-08-02 CI tiering): distinct-input full track (~36 s junit).
@pytest.mark.nightly
@pytest.mark.cpu_budget(1020)
@pytest.mark.xdist_group("magemin_fullrun_d")
def test_c5_targeted_feo_full_track_reduces_target_after_low_temperature_hours():
    result = _run_pyrolysis_track(mre_target_species="FeO")
    sim = result.simulator
    feo_initial = _initial_feo_kg(sim)
    feo_left = sim.melt.composition_kg.get("FeO", 0.0)
    reduced_pct = (feo_initial - feo_left) / feo_initial * 100.0

    assert reduced_pct > 80.0
    assert sim.product_ledger().get("Fe", 0.0) > 80.0


def test_c3_k_entry_transfers_condensed_na_without_native_melt_banking():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    melt_na2o_before = sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    )
    o2_before = sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored"
    ).get("O2", 0.0)
    condensed_na_kg = 1.9
    sim.atom_ledger.load_external(
        "process.condensation_train",
        {"Na": condensed_na_kg},
        source="test recovered Na",
        material_origin="feedstock",
    )
    sim._init_shuttle_inventory(CampaignPhase.C3_K)

    reagent_na = sim.atom_ledger.kg_by_account("process.reagent_inventory").get(
        "Na", 0.0
    )
    assert reagent_na >= condensed_na_kg
    assert sim.shuttle_Na_inventory_kg == pytest.approx(reagent_na)
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    ) == pytest.approx(melt_na2o_before)
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored"
    ).get("O2", 0.0) == pytest.approx(o2_before)


def test_c3_entry_without_dose_does_not_bank_native_na2o_as_reagent():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    melt_na2o_before = sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    )

    sim._init_shuttle_inventory(CampaignPhase.C3_NA)

    assert melt_na2o_before > 0.0
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    ) == pytest.approx(melt_na2o_before)
    assert sim.atom_ledger.kg_by_account("process.reagent_inventory").get(
        "Na", 0.0
    ) == pytest.approx(0.0)
    assert getattr(sim, "_c3_alkali_credit_drawn_kg_by_species", {}) == {}


def test_c3_credit_draw_does_not_debit_native_cleaned_melt_na2o():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    setpoints = _load("setpoints.yaml")
    setpoints["campaigns"]["C3"]["alkali_dosing"]["Na_kg"] = 12.0
    sim = PyrolysisSimulator(
        backend,
        setpoints,
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(FEEDSTOCK, mass_kg=1000.0)
    melt_na2o_before = sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    )

    sim._init_shuttle_inventory(CampaignPhase.C3_NA)

    assert sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Na2O", 0.0
    ) == pytest.approx(melt_na2o_before)
    assert sim.atom_ledger.kg_by_account("process.reagent_inventory").get(
        "Na", 0.0
    ) == pytest.approx(12.0)
    assert sim.atom_ledger.kg_by_account("reservoir.reagent.Na").get(
        "Na", 0.0
    ) == pytest.approx(-12.0)


def test_c3_shuttle_injects_na_from_condensed_alkali_alone():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        _load("setpoints.yaml"),
        _load("feedstocks.yaml"),
        _load("vapor_pressures.yaml"),
    )
    sim.load_batch(
        FEEDSTOCK,
        mass_kg=1000.0,
        additives_kg={"K": 0.0, "Na": 0.0},
    )
    condensed_na_kg = 1.9
    sim.atom_ledger.load_external(
        "process.condensation_train",
        {"Na": condensed_na_kg},
        source="test recovered Na",
        material_origin="feedstock",
    )
    sim._init_shuttle_inventory(CampaignPhase.C3_K)
    assert sim.shuttle_Na_inventory_kg == pytest.approx(condensed_na_kg)

    sim.melt.campaign = CampaignPhase.C3_K
    sim.melt.temperature_C = 1150.0
    process_before = sim.shuttle_Na_inventory_kg
    sim._shuttle_inject_Na(target_stage="feo_cleanup", liquid_fraction=1.0)

    assert sim.shuttle_Na_inventory_kg < process_before
    assert sim._shuttle_injected_this_hr > 0.0
    assert sim.atom_ledger.kg_by_account("process.metal_phase").get("Fe", 0.0) > 0.0
    sim.atom_ledger.assert_balanced()


# This can be the first consumer to construct the shared full-track fixture
# under selection, so it uses the same 7200 s calibrated hang backstop.
# Nightly: assertion-only sibling of the retained full track (fixture co-tenant).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_b")
@pytest.mark.cpu_budget(7200)
def test_pc_extract_fe_target_has_fe_product_after_full_pyrolysis_track(
    full_pyrolysis_track_result,
):
    result = full_pyrolysis_track_result
    products = result.simulator.product_ledger()
    feo_initial = _initial_feo_kg(result.simulator)
    feo_left = result.simulator.melt.composition_kg.get("FeO", 0.0)
    fe_product = products.get("Fe", 0.0)

    assert (feo_initial - feo_left) / feo_initial > 0.80
    assert fe_product > 80.0


# This can also construct the shared fixture when selected alone; keep the
# studio-contention backstop aligned with its sibling consumers.
# Nightly: assertion-only sibling of the retained full track (fixture co-tenant).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_b")
@pytest.mark.cpu_budget(7200)
def test_pc_extract_al_remains_infeasible_at_1p6v_c5_cap(
    full_pyrolysis_track_result,
):
    result = full_pyrolysis_track_result
    al_left = result.simulator.melt.composition_kg.get("Al2O3", 0.0)
    al_product = result.simulator.product_ledger().get("Al", 0.0)
    assert al_left > 100.0
    assert al_product < 5.0
