"""Emit a campaign-level chromium trace for the lunar web run.

Run from the repository root with the project virtualenv Python. The JSON
includes raw campaign account changes so separate green and car runs can be
compared without reducing the atom ledger to a product-story subset.
"""

from __future__ import annotations

import copy
import json
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
import sys
import tempfile


ROOT = Path.cwd()
if not (ROOT / "tests/test_web_functional_qa.py").is_file():
    raise RuntimeError("run this probe from the repository root")
sys.path.insert(0, str(ROOT))

import pytest

import web.events as web_events
from simulator.account_ids import METAL_PHASE_ACCOUNTS, TERMINAL_DRAIN_TAP_ACCOUNT
from simulator.accounting.formulas import resolve_species_formula
from tests.test_web_functional_qa import (
    _close_web_driver,
    _create_web_driver,
    _drive,
    _patch_deterministic_web_run,
)


def _cr_equivalent_kg_by_account(balances, registry) -> dict[str, float]:
    cr_formula = resolve_species_formula("Cr", registry)
    cr_kg_per_mol = cr_formula.molar_mass_kg_per_mol()
    result: dict[str, float] = {}
    for account, species_moles in balances.items():
        cr_kg = 0.0
        for species, raw_moles in species_moles.items():
            formula = resolve_species_formula(str(species), registry)
            cr_kg += (
                formula.atom_moles(float(raw_moles)).get("Cr", 0.0)
                * cr_kg_per_mol
            )
        if cr_kg != 0.0:
            result[str(account)] = cr_kg
    return dict(sorted(result.items()))


def _subtract_accounts(after, before) -> dict[str, float]:
    return {
        account: after.get(account, 0.0) - before.get(account, 0.0)
        for account in sorted(set(after) | set(before))
        if after.get(account, 0.0) != before.get(account, 0.0)
    }


def _snapshot_campaign_name(snapshot) -> str:
    campaign = getattr(snapshot, "campaign", None)
    return str(getattr(campaign, "name", campaign or "unknown"))


def _snapshot_redox_and_flux(snapshot) -> tuple[float | None, dict[str, float]]:
    reservoir = getattr(snapshot, "oxygen_reservoir", {}) or {}
    if not isinstance(reservoir, Mapping):
        reservoir = {}
    f_o2_log = reservoir.get("melt_intrinsic_fO2_log")
    if f_o2_log is None:
        split = getattr(snapshot, "fe_redox_split", {}) or {}
        if isinstance(split, Mapping):
            f_o2_log = split.get("fO2_log")

    evaporation = getattr(snapshot, "evap_flux", None)
    species_flux = getattr(evaporation, "species_kg_hr", {}) or {}
    if not isinstance(species_flux, Mapping):
        species_flux = {}
    cr_flux = {
        species: float(species_flux.get(species, 0.0) or 0.0)
        for species in ("Cr", "CrO")
    }
    return (
        None if f_o2_log is None else float(f_o2_log),
        cr_flux,
    )


def _elemental_cr_kg_by_account(balances, account_names, registry):
    cr_kg_per_mol = resolve_species_formula(
        "Cr", registry
    ).molar_mass_kg_per_mol()
    result = {}
    for account in account_names:
        species_moles = balances.get(account, {})
        if isinstance(species_moles, Mapping):
            cr_mol = float(species_moles.get("Cr", 0.0) or 0.0)
            if cr_mol != 0.0:
                result[account] = cr_mol * cr_kg_per_mol
    return dict(sorted(result.items()))


def _trace() -> dict[str, object]:
    monkeypatch = pytest.MonkeyPatch()
    driver = None
    try:
        _patch_deterministic_web_run(monkeypatch)
        replace_state = web_events._replace_simulation_state

        def capture_initial_ledger(*args, **kwargs):
            state, lock = replace_state(*args, **kwargs)
            session = args[1] if len(args) > 1 else kwargs.get("session")
            simulator = getattr(session, "simulator", None)
            ledger = getattr(simulator, "atom_ledger", None)
            mol_by_account = getattr(ledger, "mol_by_account", None)
            if callable(mol_by_account):
                state["initial_ledger_mol"] = copy.deepcopy(mol_by_account())
            return state, lock

        monkeypatch.setattr(
            web_events,
            "_replace_simulation_state",
            capture_initial_ledger,
        )
        with tempfile.TemporaryDirectory(prefix="b776-web-cr-trace-") as temp:
            driver = _create_web_driver(monkeypatch, Path(temp))
            _sid, state, _events, _decisions, completion = _drive(
                driver,
                perturb_every_gate=True,
                reject_first=True,
            )
            session = state["session"]
            simulator = session.simulator
            registry = getattr(simulator, "species_formula_registry", {})
            snapshots = list(
                getattr(getattr(simulator, "record", None), "snapshots", ())
                or ()
            )
            snapshots_by_hour = {
                int(getattr(snapshot, "hour", 0)): snapshot
                for snapshot in snapshots
            }
            hour_ledgers = state.get("per_hour_ledger", {})
            if not isinstance(hour_ledgers, Mapping):
                hour_ledgers = {}
            initial_ledger = state.get("initial_ledger_mol", {})
            if not isinstance(initial_ledger, Mapping):
                initial_ledger = {}

            hours_by_campaign: dict[str, list[int]] = defaultdict(list)
            for hour, snapshot in snapshots_by_hour.items():
                hours_by_campaign[_snapshot_campaign_name(snapshot)].append(hour)

            campaigns = []
            for campaign, campaign_hours in sorted(
                hours_by_campaign.items(),
                key=lambda item: min(item[1]),
            ):
                campaign_hours.sort()
                first_hour, last_hour = campaign_hours[0], campaign_hours[-1]
                ending_mol = hour_ledgers.get(str(last_hour), {})
                if not isinstance(ending_mol, Mapping):
                    ending_mol = {}
                if first_hour == 1:
                    starting_mol = initial_ledger
                else:
                    starting_mol = hour_ledgers.get(str(first_hour - 1), {})
                    if not isinstance(starting_mol, Mapping):
                        starting_mol = {}
                start_cr = _cr_equivalent_kg_by_account(
                    starting_mol, registry
                )
                end_cr = _cr_equivalent_kg_by_account(ending_mol, registry)
                campaign_record = {
                    "campaign": campaign,
                    "first_hour": first_hour,
                    "last_hour": last_hour,
                    "cr_equivalent_kg_by_account_at_start": start_cr,
                    "cr_equivalent_kg_by_account_at_end": end_cr,
                    "cr_equivalent_kg_delta_by_account": _subtract_accounts(
                        end_cr, start_cr
                    ),
                    "melt_fO2_log_by_hour": {},
                    "evaporation_flux_kg_hr_by_hour": {},
                    "cr_in_fe_metal_kg_by_account_at_end": (
                        _elemental_cr_kg_by_account(
                            ending_mol,
                            (*METAL_PHASE_ACCOUNTS, TERMINAL_DRAIN_TAP_ACCOUNT),
                            registry,
                        )
                    ),
                }
                for hour in campaign_hours:
                    snapshot = snapshots_by_hour[hour]
                    f_o2_log, flux = _snapshot_redox_and_flux(snapshot)
                    campaign_record["melt_fO2_log_by_hour"][str(hour)] = f_o2_log
                    campaign_record["evaporation_flux_kg_hr_by_hour"][
                        str(hour)
                    ] = flux
                campaigns.append(campaign_record)

            final_ledger = simulator.atom_ledger.mol_by_account()
            full_cr_by_account = _cr_equivalent_kg_by_account(
                final_ledger, registry
            )
            story = completion.get("product_story", {})
            metal_ingots = (
                story.get("metal_ingots", {})
                if isinstance(story, Mapping)
                else {}
            )
            ingot_species = (
                metal_ingots.get("species_kg", {})
                if isinstance(metal_ingots, Mapping)
                else {}
            )
            return {
                "feedstock": "lunar_mare_low_ti",
                "mass_kg": 1000,
                "status": completion.get("status"),
                "mass_balance_error_pct": completion.get(
                    "mass_balance_error_pct"
                ),
                "full_ledger_cr_equivalent_kg": sum(
                    full_cr_by_account.values()
                ),
                "full_ledger_cr_equivalent_kg_by_account": full_cr_by_account,
                "campaigns": campaigns,
                "final_product_story_metal_ingot_cr_kg": float(
                    ingot_species.get("Cr", 0.0) or 0.0
                )
                if isinstance(ingot_species, Mapping)
                else 0.0,
            }
    finally:
        try:
            if driver is not None:
                _close_web_driver(driver)
        finally:
            monkeypatch.undo()


if __name__ == "__main__":
    print(json.dumps(_trace(), indent=2, sort_keys=True, allow_nan=False))
