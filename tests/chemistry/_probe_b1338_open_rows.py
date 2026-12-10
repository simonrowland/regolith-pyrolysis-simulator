"""Untracked studio diagnostics for unresolved b-1338 A-row attribution."""

from __future__ import annotations

import json


def _emit(label: str, payload: dict) -> None:
    print("PROBE-JSON-BEGIN")
    print(json.dumps({"probe": label, **payload}, sort_keys=True, default=str))
    print("PROBE-JSON-END")


def test_probe_restored_sio_capture_components() -> None:
    from simulator.runner import build_sio_yield_report

    for feedstock in ("lunar_mare_low_ti", "mars_basalt"):
        report, diagnostics = build_sio_yield_report(
            feedstock_id=feedstock,
            hours=24,
            include_diagnostics=True,
            allow_unmeasured_alpha_fallback=True,
        )
        _emit(
            f"sio_capture_{feedstock}",
            {
                "sio_evolved_kg": report["sio_evolved_kg"],
                "sio_to_silica_fume_kg": report["sio_to_silica_fume_kg"],
                "sio_evaporated_mol": diagnostics["sio_evaporated_mol"],
                "terminal_components_mol": {
                    key: diagnostics[key]
                    for key in (
                        "si_terminal_mol",
                        "sio2_terminal_mol",
                        "sio_wall_mol",
                        "sio_escape_mol",
                        "sio_retained_holdup_mol",
                        "sio2_gas_escape_mol",
                    )
                },
                "closure_error_pct": diagnostics["closure_error_pct"],
                "mass_balance_error_pct": diagnostics["mass_balance_error_pct"],
            },
        )


def test_probe_capacity_coupling_rows() -> None:
    from simulator.state import CampaignPhase
    from tests.test_capacity_coupling import _real_capacity_sim

    for cover_mbar in (1.0, 0.0):
        sim = _real_capacity_sim()
        if cover_mbar == 0.0:
            sim.campaign_mgr.campaigns["C0"]["p_total_mbar_default"] = 0.0
        sim.start_campaign(CampaignPhase.C0)
        sim.melt.temperature_C = 1600.0
        snapshot = sim.step()
        surface = dict(
            getattr(sim, "_surface_backpressure_diagnostic", {}) or {}
        )
        _emit(
            f"capacity_c0_{cover_mbar:g}_mbar",
            {
                "campaign": sim.melt.campaign.name,
                "hour": snapshot.hour,
                "temperature_C": sim.melt.temperature_C,
                "flux_kg_hr": dict(snapshot.evap_flux.species_kg_hr),
                "surface_partials_Pa": dict(
                    getattr(sim, "_surface_backpressure_partials_Pa", {}) or {}
                ),
                "surface_diagnostic": surface,
                "fe_redox_diagnostics": list(
                    getattr(
                        sim,
                        "_fe_redox_respeciation_diagnostics_this_hr",
                        (),
                    )
                    or ()
                ),
                "transitions": [
                    transition.reason for transition in sim.atom_ledger.transitions
                ],
                "mass_balance_error_pct": snapshot.mass_balance_error_pct,
            },
        )


def test_probe_ci_c4_endpoint_and_c6_refusal(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    monkeypatch,
) -> None:
    from simulator.chemistry.kernel import ProviderUnavailableError
    from simulator.core import PyrolysisSimulator
    from simulator.state import CampaignPhase, DecisionType, MOLAR_MASS
    from tests.chemistry.test_builtin_metallothermic_step_provider import (
        _build_sim,
        _hkl_only_setpoints,
    )

    def unavailable_liquidus_curve(self):
        raise ProviderUnavailableError("probe: liquidus unavailable")

    monkeypatch.setattr(
        PyrolysisSimulator,
        "_freeze_gate_curve_record",
        unavailable_liquidus_curve,
    )
    sim = _build_sim(
        "ci_carbonaceous_chondrite",
        vapor_pressure_data,
        feedstocks_data,
        _hkl_only_setpoints(setpoints_data),
        additives_kg={"K": 30.0, "Na": 25.0, "Mg": 60.0},
    )
    sim.start_campaign(CampaignPhase.C0)
    choices = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A_staged",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    c4_hours = []
    al2o3_before_c6 = None
    steps = 0
    while not sim.is_complete() and steps < 5000:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            if decision.decision_type == DecisionType.C6_PROCEED:
                al2o3_before_c6 = sim.atom_ledger.mol_by_account(
                    "process.cleaned_melt"
                ).get("Al2O3", 0.0)
            choice = choices.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        phase = sim.melt.campaign
        transition_start = len(sim.atom_ledger.transitions)
        snapshot = sim.step()
        if phase in {CampaignPhase.C3_K, CampaignPhase.C3_NA, CampaignPhase.C4}:
            diagnostic = dict(
                getattr(sim, "_surface_backpressure_diagnostic", {}) or {}
            )
            terms = diagnostic.get("closed_form_terms") or {}
            term = terms.get("Na")
            mg_term = terms.get("Mg")
            c4_hours.append(
                {
                    "phase": phase.name,
                    "hour": sim.melt.hour,
                    "temperature_C": sim.melt.temperature_C,
                    "evap_flux_kg_hr": dict(snapshot.evap_flux.species_kg_hr),
                    "Na_term": term,
                    "Mg_term": mg_term,
                    "flags": diagnostic.get("flags", []),
                    "remaining_Na_atoms_mol": (
                        float(sim.atom_ledger.kg_by_account("process.cleaned_melt").get("Na", 0.0))
                        * 1000.0
                        / MOLAR_MASS["Na"]
                        + 2.0
                        * float(sim.atom_ledger.kg_by_account("process.cleaned_melt").get("Na2O", 0.0))
                        * 1000.0
                        / MOLAR_MASS["Na2O"]
                    ),
                    "transition_reasons": [
                        transition.reason
                        for transition in sim.atom_ledger.transitions[transition_start:]
                    ],
                }
            )
        steps += 1
    _emit(
        "ci_c4_endpoint_c6_refusal",
        {
            "steps": steps,
            "complete": sim.is_complete(),
            "c4_termination": sim.campaign_mgr.last_c4_termination,
            "c4_hours": c4_hours,
            "al2o3_before_c6_mol": al2o3_before_c6,
            "c6_refusal": getattr(sim, "_last_c6_refusal_diagnostic", None),
            "c6_mg_transition_count": sum(
                transition.name == "c6_mg_thermite_primary"
                for transition in sim.atom_ledger.transitions
            ),
            "final_mass_balance_error_pct": sim._make_snapshot().mass_balance_error_pct,
        },
    )


def test_probe_lunar_c6_thermite_dispatch(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
) -> None:
    from simulator.melt_backend.magemin import MAGEMinBackend
    from simulator.state import CampaignPhase, DecisionType
    from tests.chemistry.test_builtin_metallothermic_step_provider import (
        _build_sim,
        _hkl_only_setpoints,
    )

    magemin = MAGEMinBackend()
    try:
        if not magemin.initialize({}):
            _emit("lunar_c6_thermite", {"status": "magemin_unavailable"})
            return
        readiness = magemin.equilibrate(
            1400.0,
            composition_kg={
                "SiO2": 49.0,
                "Al2O3": 14.0,
                "FeO": 10.0,
                "MgO": 9.0,
                "CaO": 11.0,
            },
            pressure_bar=1000.0,
            call_timeout_s=10.0,
        )
        if readiness.status != "ok":
            _emit(
                "lunar_c6_thermite",
                {"status": "magemin_readiness_refused", "warnings": readiness.warnings},
            )
            return
        setpoints = _hkl_only_setpoints(setpoints_data)
        setpoints["campaigns"]["C6"].update(
            default_hold_T_C=1400.0,
            hold_temp_C=1400.0,
            kinetic_driven_above_crossover=False,
        )
        sim = _build_sim(
            "lunar_mare_low_ti",
            vapor_pressure_data,
            feedstocks_data,
            setpoints,
            additives_kg={"K": 30.0, "Na": 25.0, "Mg": 60.0},
        )
        sim.start_campaign(CampaignPhase.C0)
        choices = {
            DecisionType.ROOT_BRANCH: "pyrolysis",
            DecisionType.PATH_AB: "A_staged",
            DecisionType.BRANCH_ONE_TWO: "two",
            DecisionType.C6_PROCEED: "yes",
        }
        c6_hours = []
        al2o3_before_c6 = None
        steps = 0
        while not sim.is_complete() and steps < 5000:
            if sim.paused_for_decision:
                decision = sim.pending_decision
                if decision.decision_type == DecisionType.C6_PROCEED:
                    al2o3_before_c6 = sim.atom_ledger.mol_by_account(
                        "process.cleaned_melt"
                    ).get("Al2O3", 0.0)
                choice = choices.get(decision.decision_type)
                if choice not in (decision.options or []):
                    choice = (decision.options or [None])[0]
                sim.apply_decision(decision.decision_type, choice)
                continue
            phase = sim.melt.campaign
            transition_start = len(sim.atom_ledger.transitions)
            sim.step()
            if phase == CampaignPhase.C6:
                c6_hours.append(
                    {
                        "hour": sim.melt.hour,
                        "temperature_C": sim.melt.temperature_C,
                        "Mg_inventory_kg": sim.thermite_Mg_inventory_kg,
                        "Al2O3_mol": sim.atom_ledger.mol_by_account(
                            "process.cleaned_melt"
                        ).get("Al2O3", 0.0),
                        "diagnostic": getattr(
                            sim, "_last_c6_refusal_diagnostic", None
                        ),
                        "transitions": [
                            transition.name
                            for transition in sim.atom_ledger.transitions[
                                transition_start:
                            ]
                        ],
                    }
                )
            steps += 1
        _emit(
            "lunar_c6_thermite",
            {
                "status": "complete" if sim.is_complete() else "step_limit",
                "steps": steps,
                "c6_hours": c6_hours,
                "al2o3_before_c6_mol": al2o3_before_c6,
                "final_mass_balance_error_pct": sim._make_snapshot().mass_balance_error_pct,
            },
        )
    finally:
        magemin.close()


def test_probe_lunar_redox_runaway_c6_refusal() -> None:
    from simulator.runner import PyrolysisRun
    from simulator.session import DecisionPolicy, drive_session
    from simulator.state import CampaignPhase

    session = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=400,
        mass_kg=1000.0,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )._start_session()
    sim = session.simulator
    c6_rows = []
    c6_redox_events = []
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        if result.snapshot.campaign != CampaignPhase.C6:
            continue
        diagnostics = list(
            getattr(
                sim,
                "_fe_redox_respeciation_diagnostics_this_hr",
                (),
            )
            or ()
        )
        c6_rows.append(sim.melt.hour)
        if diagnostics or any(
            transition.name == "fe_redox_respeciation"
            for transition in sim.atom_ledger.transitions[-8:]
        ):
            c6_redox_events.append(
                {
                    "hour": sim.melt.hour,
                    "temperature_C": sim.melt.temperature_C,
                    "fO2_log": sim._current_melt_redox_fO2_log(),
                    "redox_diagnostics": diagnostics,
                    "recent_transitions": [
                        transition.name
                        for transition in sim.atom_ledger.transitions[-8:]
                    ],
                }
            )
    _emit(
        "lunar_redox_runaway_c6",
        {
            "c6_hours": c6_rows,
            "c6_redox_events": c6_redox_events,
            "complete": sim.is_complete(),
            "mass_balance_error_pct": sim._make_snapshot().mass_balance_error_pct,
            "final_campaign": sim.melt.campaign.name,
        },
    )
