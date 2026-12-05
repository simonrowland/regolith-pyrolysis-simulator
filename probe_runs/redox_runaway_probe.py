"""Print one REDOXPROBE JSON line per C6 hour, then one run line.

Same feedstock, mass, hours, vapor fallbacks, and AUTO_APPLY driver as
``test_default_lunar_redox_runaway_acceptance``. That test builds the
run inline; it has no extracted fixture. This file imports that test's
O2-lot helper and does not call ``_make_sim`` (a loaded batch, not the
campaign). It does not recompute a liquidus and does not change
production.

The C6 liquidus pin is established at the start of the hour, before
thermite. Cleaned-melt fractions on each C6 line are that gate
composition. ``liquid_fraction`` is this hour's value only when the
stored curve's liquidus matches the respeciation-gate diagnostic. A
stale fraction from the previous hour is reported as null.

Green, October 29 pin 44fbcae74b, comment in that test: the old Kress
floor treated a 0.14 wt% SiO2 solid residue as liquid. The MAGEMin
silica-domain gate refuses that extrapolation, so the first C6
snapshot is a solid residue, SiO2 mass fraction about 0.0014, the real
liquidus gate is engaged (fallback not engaged), a C6 diagnostic
reason is ``fe_redox_respeciation_not_liquid``, and c6_releases O2
is empty.

Tip expectation, conditional, for this measurement to confirm or
refute. Fold 22 showed C4 sodium is duct-limited, K/C about 47-58,
through the defaulted 0.12 m by 1.0 m duct. That measurement is Na,
not SiO. If the evaporation hours that feed C6 carry
``defaulted_duct_geometry`` and SiO is likewise C-limited, the residue
entering C6 stays SiO2-richer than 0.0014 mass fraction, its liquidus
falls to the C6 temperature, ``liquid_fraction`` is above 0, the gate
fallback stays not engaged, and the solid-refusal reason is absent.
O2 may then be released. A Kress-floor fallback that calls a hot hour
liquid is a different mechanism: ``fallback_status`` would be
``liquidus_unavailable_floor_fallback``. Refutation of the residue
claim is SiO2 still about 0.0014 at the first C6 gate, or a richer
residue whose gate is still not liquid.

SiO2 evaporated kg is the cleaned-melt SiO2 debit on ``evaporate_*``
transitions. Fe, Mg, and Na are the credited vapor kilograms on those
same transitions.

Run: ``.venv/bin/python -I probe_runs/redox_runaway_probe.py``
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from simulator.melt_regime import MeltRegime, melt_regime
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
from simulator.runner import PyrolysisRun
from simulator.session import DecisionPolicy, drive_session
from simulator.state import EVAPORATION_ROUTE_PHASES, CampaignPhase
from tests.test_sso_r_r20_state import _transition_account_species_mol

_CLEANED_MELT_OXIDES = ("SiO2", "FeO", "MgO", "CaO", "Al2O3")
_VAPOR_METALS = ("Fe", "Mg", "Na")
_O2_RELEASE_ACCOUNTS = ("process.overhead_gas", "reservoir.fo2_buffer")
_LIQUIDUS_MATCH_C = 1.0e-9


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _plain(value):
    if isinstance(value, str):
        enum_value = getattr(value, "value", None)
        if isinstance(enum_value, str) and type(value) is not str:
            return enum_value
        return value
    if value is None or isinstance(value, (int, bool)):
        return value
    number = _number(value)
    if number is not None:
        return number
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value
    return str(value)


def _same_liquidus(left, right) -> bool:
    left_number = _number(left)
    right_number = _number(right)
    if left_number is None or right_number is None:
        return False
    return math.isclose(
        left_number,
        right_number,
        rel_tol=0.0,
        abs_tol=_LIQUIDUS_MATCH_C,
    )


def _cleaned_melt_mass_fractions(sim) -> dict[str, float | None]:
    kg = sim.atom_ledger.kg_by_account("process.cleaned_melt")
    total = 0.0
    parsed: dict[str, float] = {}
    for species, raw in kg.items():
        number = _number(raw)
        if number is not None and number > 0.0:
            parsed[str(species)] = number
            total += number
    fractions: dict[str, float | None] = {}
    for species in _CLEANED_MELT_OXIDES:
        if total <= 0.0:
            fractions[species] = None
        else:
            fractions[species] = parsed.get(species, 0.0) / total
    return fractions


def _campaign_name(campaign) -> str:
    return str(getattr(campaign, "name", campaign))


def _flux_kg(snapshot) -> float:
    flux = getattr(snapshot, "evap_flux", None)
    species = getattr(flux, "species_kg_hr", None) or {}
    duration = _number(getattr(snapshot, "duration_h", 1.0))
    if duration is None:
        duration = 1.0
    total = 0.0
    for rate in species.values():
        number = _number(rate)
        if number is not None and number > 0.0:
            total += number * duration
    return total


def _duct_flag_set(sim) -> bool:
    diagnostic = getattr(sim, "_surface_backpressure_diagnostic", None)
    if not isinstance(diagnostic, dict):
        return False
    flags = diagnostic.get("flags") or []
    return "defaulted_duct_geometry" in flags


def _is_liquid(regime: dict, temperature_C) -> bool | None:
    stored = regime.get("is_liquid")
    if isinstance(stored, bool):
        return stored
    # The real curve does not store the boolean. The gate's predicate is
    # melt_regime at the recorded threshold with the liquid solidus boundary.
    threshold_C = _number(regime.get("redox_temperature_shift_threshold_T_C"))
    temperature = _number(temperature_C)
    if threshold_C is None or temperature is None:
        return None
    classified = melt_regime(
        temperature_K=temperature + CELSIUS_TO_KELVIN_OFFSET,
        solidus_K=threshold_C + CELSIUS_TO_KELVIN_OFFSET,
        epsilon=0.0,
        solidus_boundary="liquid",
    )
    return classified != MeltRegime.FROZEN


def _liquid_fraction(sim, snapshot, regime: dict):
    status = str(regime.get("status") or "")
    if status == "liquidus_unavailable_floor_fallback":
        is_liquid = regime.get("is_liquid")
        if isinstance(is_liquid, bool):
            return (1.0 if is_liquid else 0.0), "floor_fallback"
        return None, "floor_fallback_missing_is_liquid"

    # Interpolate this hour's cached curve at this hour's temperature.
    # The stored fraction diagnostic does not carry its temperature, so a
    # matching liquidus from an earlier hour would report the wrong fraction.
    regime_liquidus = regime.get("liquidus_T_C")
    cache = getattr(sim, "_freeze_gate_liquid_fraction_cache", None)
    curve = cache.get("curve") if isinstance(cache, dict) else None
    if isinstance(curve, dict) and _same_liquidus(
        curve.get("liquidus_T_C"),
        regime_liquidus,
    ):
        temperature_C = _number(snapshot.temperature_C)
        if temperature_C is None:
            return None, "missing_temperature"
        try:
            fraction = sim._interpolate_freeze_gate_curve(curve, temperature_C)
        except (IndexError, KeyError, TypeError, ValueError):
            return None, "curve_interpolate_failed"
        return _number(fraction), "cached_gate_curve"
    return None, "not_this_hour_curve"


def _provider_outcome(sim, regime: dict):
    cache = getattr(sim, "_freeze_gate_liquid_fraction_cache", None)
    if not isinstance(cache, dict):
        return None
    curve = cache.get("curve")
    if not isinstance(curve, dict):
        return None
    if not _same_liquidus(curve.get("liquidus_T_C"), regime.get("liquidus_T_C")):
        return None
    return _plain(cache.get("provider_outcome"))


def _gate(sim, snapshot, regime: dict) -> dict:
    stored = getattr(snapshot, "liquid_fraction_gate", None) or {}
    redox = stored.get("redox") or {}
    status = str(regime.get("status") or redox.get("status") or "")
    if status == "liquidus_unavailable_floor_fallback":
        fallback_status = status
    elif status == "ok":
        fallback_status = "not_engaged"
    elif status == "unavailable" or str(
        regime.get("source") or ""
    ).startswith("none:"):
        fallback_status = status or "unavailable"
    elif regime.get("liquidus_T_C") is not None:
        fallback_status = "not_engaged"
    else:
        fallback_status = status or "unknown"
    source = regime.get("liquidus_source")
    if source is None:
        source = regime.get("source")
    if source is None:
        source = redox.get("source")
    return {
        "provider": _plain(stored.get("provider")),
        "fallback_status": fallback_status,
        "source": _plain(source),
        "liquidus_status": _plain(regime.get("liquidus_status")),
        "is_liquid": _is_liquid(regime, snapshot.temperature_C),
        "redox_temperature_shift_threshold_T_C": _number(
            regime.get("redox_temperature_shift_threshold_T_C")
        ),
        "provider_outcome": _provider_outcome(sim, regime),
    }


def _c6_o2_mol(sim, transition_count: int) -> tuple[float, int]:
    released = 0.0
    count = 0
    for transition in sim.atom_ledger.transitions[transition_count:]:
        if transition.name != "fe_redox_respeciation":
            continue
        o2 = sum(
            _transition_account_species_mol(
                sim,
                transition,
                side="credits",
                account=account,
                species="O2",
            )
            for account in _O2_RELEASE_ACCOUNTS
        )
        if o2 > 0.0:
            released += o2
            count += 1
    return released, count


def _evaporated_kg(sim) -> dict[str, float]:
    sio2 = 0.0
    metals = {species: 0.0 for species in _VAPOR_METALS}
    for transition in sim.atom_ledger.transitions:
        if not str(transition.name).startswith("evaporate_"):
            continue
        for lot in transition.debits:
            if lot.account != "process.cleaned_melt":
                continue
            number = _number(lot.species_kg.get("SiO2", 0.0))
            if number is not None and number > 0.0:
                sio2 += number
        for lot in transition.credits:
            for species in _VAPOR_METALS:
                number = _number(lot.species_kg.get(species, 0.0))
                if number is not None and number > 0.0:
                    metals[species] += number
    return {
        "SiO2": sio2,
        "Fe": metals["Fe"],
        "Mg": metals["Mg"],
        "Na": metals["Na"],
    }


def _emit(record: dict) -> None:
    print("REDOXPROBE " + json.dumps(record, sort_keys=True), flush=True)


def _duct_record(feeding_flags: list[bool]) -> dict:
    with_flag = sum(1 for flag in feeding_flags if flag)
    count = len(feeding_flags)
    if count == 0:
        all_set = None
    else:
        all_set = with_flag == count
    return {
        "defaulted_duct_geometry_on_evaporation_hours_feeding_c6": all_set,
        "evaporation_hours_feeding_c6": count,
        "evaporation_hours_feeding_c6_with_defaulted_duct_geometry": with_flag,
    }


def main() -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=400,
        mass_kg=1000.0,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    sim = session.simulator
    original_advance = session.advance
    gate_compositions: list[dict[str, float | None]] = []

    def _advance_recording_c6_gate():
        # The pin for this step is the composition already on the ledger.
        if sim.melt.campaign == CampaignPhase.C6:
            gate_compositions.append(_cleaned_melt_mass_fractions(sim))
        return original_advance()

    session.advance = _advance_recording_c6_gate

    hot_hours: set[int] = set()
    feeding_flags: list[bool] = []
    seen_c6 = False
    transition_count = len(sim.atom_ledger.transitions)
    gate_index = 0
    c6_hours = 0
    last_summary: dict | None = None
    driver = drive_session(session, 400, DecisionPolicy.AUTO_APPLY)
    driver_stop = None
    while True:
        try:
            result = next(driver)
        except StopIteration as stop:
            driver_stop = stop.value
            break
        snapshot = result.snapshot
        if sim.melt.hour in (167, 168):
            hot_hours.add(sim.melt.hour)
        if result.campaign_summary:
            last_summary = result.campaign_summary
        campaign = snapshot.campaign
        if (
            not seen_c6
            and campaign in EVAPORATION_ROUTE_PHASES
            and _flux_kg(snapshot) > 0.0
        ):
            feeding_flags.append(_duct_flag_set(sim))
        if campaign == CampaignPhase.C6:
            seen_c6 = True
            c6_hours += 1
            if gate_index < len(gate_compositions):
                fractions = gate_compositions[gate_index]
                fraction_at = "c6_hour_gate"
                gate_index += 1
            else:
                fractions = {species: None for species in _CLEANED_MELT_OXIDES}
                fraction_at = "missing"
            regime = dict(getattr(sim, "_last_melt_regime_diagnostic", None) or {})
            reasons = []
            for diagnostic in (
                getattr(sim, "_fe_redox_respeciation_diagnostics_this_hr", [])
                or []
            ):
                if isinstance(diagnostic, dict):
                    reasons.append(diagnostic.get("reason"))
            o2_mol, release_count = _c6_o2_mol(sim, transition_count)
            liquid_fraction, liquid_fraction_source = _liquid_fraction(
                sim,
                snapshot,
                regime,
            )
            _emit({
                "record": "c6_hour",
                "hour": snapshot.hour,
                "campaign": _campaign_name(campaign),
                "T_C": _number(snapshot.temperature_C),
                "liquidus_T_C": _number(regime.get("liquidus_T_C")),
                "liquid_fraction": liquid_fraction,
                "liquid_fraction_source": liquid_fraction_source,
                "gate": _gate(sim, snapshot, regime),
                "cleaned_melt_mass_fraction": fractions,
                "cleaned_melt_mass_fraction_at": fraction_at,
                "c6_diagnostic_reasons": [_plain(reason) for reason in reasons],
                "c6_releases_o2_mol": o2_mol,
                "c6_release_count": release_count,
                **_duct_record(feeding_flags),
            })
        transition_count = len(sim.atom_ledger.transitions)

    last_stop = getattr(sim.campaign_mgr, "last_campaign_stop", None)
    if not isinstance(last_stop, dict):
        last_stop = {}
    summary = last_summary or {}
    _emit({
        "record": "run",
        "is_complete": bool(sim.is_complete()),
        "final_campaign": _campaign_name(sim.melt.campaign),
        "stop_reason": _plain(driver_stop),
        "last_finished_campaign": _plain(summary.get("campaign")),
        "last_campaign_stop_reason": _plain(
            last_stop.get("stop_reason") or summary.get("stop_reason")
        ),
        "hot_hours": sorted(hot_hours),
        "c6_hour_count": c6_hours,
        "evaporated_kg": _evaporated_kg(sim),
        **_duct_record(feeding_flags),
    })


if __name__ == "__main__":
    main()
