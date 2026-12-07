"""Temporary fold3 probe for ferric-first char and downstream Cr evidence."""

import json

import pytest


pytestmark = [pytest.mark.serial, pytest.mark.xdist_group("serial")]


def test_b776_fold3_diagnostic_probe(tmp_path):
    from simulator.core import PyrolysisSimulator
    from simulator.runner import PyrolysisRun
    from tests.test_web_functional_qa import (
        _close_web_driver,
        _create_web_driver,
        _drive,
        _patch_deterministic_web_run,
    )

    serial_green_rump_kg = 0.7042601172589825
    pinned_rump_kg = 0.7042714559225458
    report = {
        "serial_green_reference": {
            "source": "controller serial receipt at 2c60a4b72a",
            "freeze_gate_solidus_T_C": 918.75,
            "freeze_gate_liquidus_T_C": 1370.3125,
            "rump_Cr2O3_kg": serial_green_rump_kg,
            "pinned_rump_Cr2O3_kg": pinned_rump_kg,
            "rump_minus_pin_kg": serial_green_rump_kg - pinned_rump_kg,
        },
        "c0": {},
        "headless_web": {},
    }
    gate_inputs = []
    char_steps = []
    original_gate_record = PyrolysisSimulator._freeze_gate_curve_record
    original_char_reduction = PyrolysisSimulator._apply_char_feo_reduction

    def mol(sim, account, species):
        return float(
            sim.atom_ledger.mol_by_account(account).get(species, 0.0) or 0.0
        )

    def capture_char_reduction(sim):
        before = {
            "FeO": mol(sim, "process.cleaned_melt", "FeO"),
            "Fe2O3": mol(sim, "process.cleaned_melt", "Fe2O3"),
            "Fe": mol(sim, "process.metal_phase", "Fe"),
            "char_C": float(sim._solid_char_carbon_mol()),
        }
        diagnostic = original_char_reduction(sim)
        if (
            not getattr(sim, "_c0_forecast_context", False)
            and getattr(sim.melt.campaign, "name", "") == "C0"
        ):
            after = {
                "FeO": mol(sim, "process.cleaned_melt", "FeO"),
                "Fe2O3": mol(sim, "process.cleaned_melt", "Fe2O3"),
                "Fe": mol(sim, "process.metal_phase", "Fe"),
                "char_C": float(sim._solid_char_carbon_mol()),
            }
            char_steps.append(
                {
                    "hour": int(sim.melt.hour),
                    "campaign_hour": int(sim.melt.campaign_hour),
                    "temperature_C": float(sim.melt.temperature_C),
                    "Fe2O3_before_mol": before["Fe2O3"],
                    "Fe2O3_after_mol": after["Fe2O3"],
                    "Fe2O3_consumed_mol": max(
                        0.0, before["Fe2O3"] - after["Fe2O3"]
                    ),
                    "FeO_before_mol": before["FeO"],
                    "FeO_after_mol": after["FeO"],
                    "FeO_consumed_mol": max(
                        0.0, before["FeO"] - after["FeO"]
                    ),
                    "FeO_credited_mol": max(
                        0.0, after["FeO"] - before["FeO"]
                    ),
                    "char_C_before_mol": before["char_C"],
                    "char_C_after_mol": after["char_C"],
                    "char_C_consumed_mol": max(
                        0.0, before["char_C"] - after["char_C"]
                    ),
                    "Fe0_before_mol": before["Fe"],
                    "Fe0_after_mol": after["Fe"],
                    "Fe0_produced_mol": max(0.0, after["Fe"] - before["Fe"]),
                    "provider_status": diagnostic.get(
                        "provider_status", diagnostic.get("status")
                    ),
                }
            )
        return diagnostic

    def capture_gate_record(sim, *args, **kwargs):
        is_live_c0 = (
            not getattr(sim, "_c0_forecast_context", False)
            and getattr(sim.melt.campaign, "name", "") == "C0"
        )
        gate_input = None
        if is_live_c0:
            gate_input = {
                "hour": int(sim.melt.hour),
                "campaign_hour": int(sim.melt.campaign_hour),
                "temperature_C": float(sim.melt.temperature_C),
                "pressure_mbar": float(sim.melt.p_total_mbar),
                "fO2_log": float(sim._current_melt_redox_fO2_log()),
                "cleaned_melt_mol": dict(
                    sim.atom_ledger.mol_by_account("process.cleaned_melt")
                ),
                "shared_curve_cache_size": len(
                    getattr(sim, "_freeze_gate_shared_curve_cache", {}) or {}
                ),
                "local_curve_memo_size": len(
                    getattr(sim, "_freeze_gate_liquid_fraction_curve_memo", {})
                    or {}
                ),
                "FeO_mol": mol(sim, "process.cleaned_melt", "FeO"),
                "Fe2O3_mol": mol(sim, "process.cleaned_melt", "Fe2O3"),
                "Fe0_mol": mol(sim, "process.metal_phase", "Fe"),
                "char_steps_before_curve": len(char_steps),
            }
        record = original_gate_record(sim, *args, **kwargs)
        if gate_input is not None:
            gate_input["curve"] = {
                key: record["curve"].get(key)
                for key in ("source", "solidus_T_C", "liquidus_T_C")
            }
            gate_input["solidus_minus_green_C"] = (
                float(record["curve"].get("solidus_T_C") or 0.0) - 918.75
            )
            gate_input["liquidus_minus_green_C"] = (
                float(record["curve"].get("liquidus_T_C") or 0.0) - 1370.3125
            )
            gate_inputs.append(gate_input)
        return record

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                PyrolysisSimulator,
                "_apply_char_feo_reduction",
                capture_char_reduction,
            )
            patch.setattr(
                PyrolysisSimulator,
                "_freeze_gate_curve_record",
                capture_gate_record,
            )
            c0_result = PyrolysisRun(
                feedstock_id="lunar_mare_low_ti",
                campaign="C0",
                hours=24,
                additives_kg={},
                allow_fallback_vapor=True,
                allow_unmeasured_alpha_fallback=True,
                setpoints_patch={"freeze_gate": {"enabled": True}},
            ).run()
        report["c0"] = {
            "status": c0_result.get("status"),
            "gate_curve_inputs": gate_inputs,
            "char_steps": char_steps,
        }
    except Exception as exc:  # Preserve partial probe data in the failure log.
        report["c0"] = {
            "error": f"{type(exc).__name__}: {exc}",
            "gate_curve_inputs": gate_inputs,
            "char_steps": char_steps,
        }

    web_patch = pytest.MonkeyPatch()
    driver = None
    try:
        _patch_deterministic_web_run(web_patch)
        web_tmp_path = tmp_path / "headless-web"
        web_tmp_path.mkdir()
        driver = _create_web_driver(web_patch, web_tmp_path)
        sid, state, _events, _decisions, completion = _drive(
            driver,
            perturb_every_gate=True,
            reject_first=True,
        )
        sim = state["session"].simulator
        offgas = sim.atom_ledger.project_account_kg("terminal.offgas")
        from simulator.accounting.formulas import resolve_species_formula

        cr_formula = resolve_species_formula("Cr", sim.species_formula_registry)
        cr_molar_mass = cr_formula.molar_mass_kg_per_mol()
        cr_species_kg_by_account = {}
        cr_equiv_kg_by_account = {}
        for account, species_kg in sim.atom_ledger.kg_by_account().items():
            cr_species = {
                species: float(kg)
                for species, kg in species_kg.items()
                if "Cr" in str(species) and float(kg) != 0.0
            }
            if not cr_species:
                continue
            cr_species_kg_by_account[str(account)] = cr_species
            cr_equiv_kg_by_account[str(account)] = sum(
                float(kg)
                * resolve_species_formula(
                    str(species), sim.species_formula_registry
                ).atom_moles(1.0).get("Cr", 0.0)
                * cr_molar_mass
                / resolve_species_formula(
                    str(species), sim.species_formula_registry
                ).molar_mass_kg_per_mol()
                for species, kg in cr_species.items()
            )
        report["headless_web"] = {
            "sid": sid,
            "terminal_offgas_kg": {
                species: float(offgas.get(species, 0.0) or 0.0)
                for species in ("Cr", "CrO", "CrO2", "CrO3")
            },
            "rump_Cr2O3_kg": float(
                completion["terminal_rump_by_species"].get("Cr2O3", 0.0)
                or 0.0
            ),
            "rump_Cr2O3_minus_serial_green_kg": float(
                completion["terminal_rump_by_species"].get("Cr2O3", 0.0)
                or 0.0
            ) - serial_green_rump_kg,
            "Cr_species_kg_by_account": cr_species_kg_by_account,
            "Cr_equiv_kg_by_account": cr_equiv_kg_by_account,
            "total_Cr_equiv_kg": sum(cr_equiv_kg_by_account.values()),
        }
    except Exception as exc:  # Preserve partial probe data in the failure log.
        report["headless_web"] = {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        if driver is not None:
            _close_web_driver(driver)
        web_patch.undo()

    pytest.fail(json.dumps(report, sort_keys=True), pytrace=False)
