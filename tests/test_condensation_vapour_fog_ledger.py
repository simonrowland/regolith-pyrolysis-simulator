"""The fog flag does not move mass. Digests pin post-condenser fog-census ledger bytes.

Mars basalt will not start without its declared Stage 0 carbon reductant.
That mass comes from the feedstock owner, not from a nucleation constant.
The zero-additive call is the typed refusal. The pinned Mars ledger is the
run with that declared reductant.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from simulator.core import PyrolysisSimulator
from simulator.nucleation import NOTICE_FOG, NOTICE_UNEVALUABLE
from simulator.optimize.evaluate import _build_eval_inputs
from simulator.optimize.recipe import RecipePatch, RecipeSchema
from simulator.runner import PyrolysisRun, RunnerError
from tests.test_optimizer_evalspec import _c2a_window_profile

# sha256 of float.hex kg_by_account plus product_ledger. Re-read from the
# production runs after the approved condenser stack (film temperature,
# every-species cold capture, e-NTU, the freeze-out cartridge, and the
# 14.7388 m2 area). Those moves change ledger bytes. This pin is not a
# with/without check of the fog flag; the history assertion below is.
_LEDGER_DIGEST = {
    # Green bb88aafd93b3022d1692d30004c8e087ff554a0ed347314b962fd4a014730f14.
    # 5bda, before the chamber total,
    # b0ee12f5c3363420812f7ebe31b7404abc2b2f25b10ab4ad8b09c8f507e15bca.
    # This tip, s3 -n 0, environment guard passed:
    # f2ad0a5e5f5331a4e746fd3d8b2d916f5d1bc2875107d6a8aae013a6b0d71986.
    # Fold14 sets the condenser operating pressure to the chamber total
    # max(transport pressure, sum of surface partials) instead of the
    # partial sum (simulator/core.py chamber_total_mbar and the direct
    # route in simulator/evaporation.py). That total is Dalton P in
    # _inlet_carrier_molar_flow_mol_s:
    # n_carrier = n_vapour * (P - sum p) / sum p. A positive remainder
    # is added to the inlet mixture and dilutes the wall partials, so
    # captured kg moves on process.condensation_train,
    # process.alkali_cartridge, process.alkali_cartridge_solid_residue,
    # and terminal.chromium_condensed_oxide_stored. Uncaptured remainder
    # moves on process.overhead_gas and terminal.offgas. product_ledger
    # merges those product accounts and escaped species; kg_by_account
    # hashes every account. The fold14 zero-drive series skip books
    # 0 kg/h either way and does not move these bytes. The fog flag
    # does not move mass.
    "lunar_c2a_18h": "f2ad0a5e5f5331a4e746fd3d8b2d916f5d1bc2875107d6a8aae013a6b0d71986",
    # Green ac611224a755ad99d474794ccc36c5ef73ea47748e75d6e3affd574c15207d9c
    # passes (greenfog.log, s3 -n 0). 5bda, before the chamber total,
    # 5d745e1b7e8979aae849548428087ecd708d1a09d75fe8867912a862a59ec127:
    # surface-closed evaporation changed the committed vapour. This tip,
    # f14B at 90a557 and f17B at 786c, guard passed:
    # 04928a24e59270760aa00ded844c2a43271281e5fc73c8f79fe290e565791efb.
    # Same chamber-total carrier as lunar C2A. P is max(transport
    # pressure, sum of surface partials). n_carrier = n_vapour *
    # (P - sum p) / sum p dilutes the wall partials, so captured kg
    # moves on process.condensation_train, process.alkali_cartridge,
    # process.alkali_cartridge_solid_residue, and
    # terminal.chromium_condensed_oxide_stored. Uncaptured remainder
    # moves on process.overhead_gas and terminal.offgas. The pipe cap
    # does not run outside C0. The fog flag does not move mass.
    "mars_c2a_18h_declared_carbon": (
        "04928a24e59270760aa00ded844c2a43271281e5fc73c8f79fe290e565791efb"
    ),
    # ci moved when the condenser operating pressure became the chamber
    # total. Green 4a46c2783fa6027b1a70d5c8283ce74c98e5c0e492f87d7221af1d87cedcd748,
    # 5bda aa1178c68d3314def95b3f3fbf47124f7f720477e7b43594b2089051e48bd79b,
    # this tip ddf7e34074c1f033d2751dd5c56c280986ef5b26fd88056a0c775f2c235102d0.
    "ci_c2a_18h": "ddf7e34074c1f033d2751dd5c56c280986ef5b26fd88056a0c775f2c235102d0",
    # Green 4cc08d07f14f337cf710ebe4dce80dffa4f46ae9f68193fd0dd1d70b2ad74038
    # passes (greenfog.log). 5bda, f14B, f15B, and f16B all obtain
    # f4d68f9e743817e56955b0054776372dd1f03edb01e6aa0d4a65840074fed9c8.
    # The chamber-total carrier does not move this digest: C0 is the
    # 1.0 mbar Ar cleanup campaign (data/setpoints.yaml
    # p_total_mbar_default), and the hash is unchanged from 5bda to
    # 90a557. The mover is the surface-closed evaporation through
    # 5bda, and the C0-only commit floor.
    # _cap_c0_joint_release_to_pipe_capacity returns the flux unchanged
    # outside C0. When a scaled vapour's parent debit or oxygen leg is
    # at or below 1e-12 kg/h, 5bda withholds that rate instead of
    # folding it onto an admitted species (7ca2d5bfa6). The withheld
    # kg stays in the melt parent-oxide accounts and off
    # process.overhead_gas, process.condensation_train, and
    # terminal.offgas. The flag is coupled_stoichiometric_leg_floor,
    # not a ledger account. Rates that still commit move on those
    # vapour accounts because the surface closure changed them. The
    # fog flag does not move mass.
    "lunar_c0_24h": "f4d68f9e743817e56955b0054776372dd1f03edb01e6aa0d4a65840074fed9c8",
}


def _hexify(value):
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return float.hex(value)
    if isinstance(value, dict):
        return {
            str(key): _hexify(value[key])
            for key in sorted(value, key=lambda item: str(item))
        }
    raise TypeError(f"unsupported ledger value {type(value).__name__}")


def ledger_digest(accounts, products) -> str:
    payload = {
        "kg_by_account": _hexify(accounts),
        "product_ledger": _hexify(products),
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _c2a_run(feedstock_id: str, *, additives_kg: dict[str, float] | None = None) -> PyrolysisRun:
    profile = _c2a_window_profile(1400.0, 1450.0, 18)
    profile["feedstock"] = feedstock_id
    _spec, run_config = _build_eval_inputs(
        RecipePatch({}),
        feedstock_id,
        "internal-analytical",
        profile,
        RecipeSchema(),
    )
    return PyrolysisRun(
        feedstock_id=feedstock_id,
        campaign=run_config.campaign,
        hours=run_config.hours,
        mass_kg=run_config.mass_kg,
        backend_name=run_config.backend_name,
        runtime_campaign_overrides=run_config.runtime_campaign_overrides,
        additives_kg=additives_kg or {},
        force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )


def _declared_mars_carbon_kg(mass_kg: float) -> float:
    from simulator.config import load_config_bundle

    feedstock = load_config_bundle().feedstocks["mars_basalt"]
    return PyrolysisSimulator._carbon_reductant_required_kg(feedstock, mass_kg)


def _fog_summary(model) -> dict:
    history = list(getattr(model, "vapour_fog_history", ()) or ())
    fog = []
    clear_na = []
    unevaluable_keys: dict[tuple, int] = {}
    for notice in history:
        code = notice.get("code")
        if code == NOTICE_UNEVALUABLE:
            key = (
                notice.get("species"),
                notice.get("stage_number"),
                notice.get("sub_order"),
                notice.get("stage_key"),
                notice.get("label"),
            )
            unevaluable_keys[key] = unevaluable_keys.get(key, 0) + 1
            continue
        row = {
            "hour": notice.get("hour"),
            "campaign_hour": notice.get("campaign_hour"),
            "stage_number": notice.get("stage_number"),
            "sub_order": notice.get("sub_order"),
            "stage_key": notice.get("stage_key"),
            "label": notice.get("label"),
            "species": notice.get("species"),
            "T_K": notice.get("T_K"),
            "p_Pa": notice.get("p_Pa"),
            "J_m3_s": notice.get("J_m3_s"),
            "saturation_ratio": notice.get("saturation_ratio"),
            "eta_molecular": notice.get("eta_molecular"),
            "eta_role": notice.get("eta_role"),
            "critical_cluster_molecules": notice.get("critical_cluster_molecules"),
            "property_notice": notice.get("property_notice"),
            "code": code,
        }
        if code == NOTICE_FOG:
            fog.append(row)
        elif notice.get("species") == "Na":
            clear_na.append(row)
    return {
        "n_notices": len(history),
        "fog": fog,
        "clear_na": clear_na,
        "unevaluable": [
            {
                "species": key[0],
                "stage_number": key[1],
                "sub_order": key[2],
                "stage_key": key[3],
                "label": key[4],
                "n": count,
            }
            for key, count in sorted(unevaluable_keys.items(), key=lambda item: str(item[0]))
        ],
    }


def _record(name: str, session, result) -> None:
    directory = Path(os.environ.get("TMPDIR", "/tmp"))
    model = getattr(session.simulator, "_condensation_model", None)
    record = getattr(session.simulator, "record", None)
    snapshots = getattr(record, "snapshots", None) if record is not None else None
    last = snapshots[-1] if snapshots else None
    payload = {
        "name": name,
        "status": result.get("status") if isinstance(result, dict) else None,
        "n_snapshots": len(snapshots) if snapshots else 0,
        "last_snapshot_hour": getattr(last, "hour", None) if last is not None else None,
        "last_snapshot_mass_balance_error_pct": (
            getattr(last, "mass_balance_error_pct", None) if last is not None else None
        ),
        "fog": _fog_summary(model),
    }
    path = directory / "t1605-fog-census.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, default=str) + "\n")


def _assert_ledger(name: str, run: PyrolysisRun) -> None:
    session = run._start_session()
    result = run._run_session(session)
    _record(name, session, result)
    assert result["status"] == "ok"
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(session.simulator)
    digest = ledger_digest(
        session.simulator.atom_ledger.kg_by_account(),
        session.simulator.product_ledger(),
    )
    assert digest == _LEDGER_DIGEST[name]
    model = session.simulator._condensation_model
    # The hook ran on the campaign model. Which stages fog is reported from
    # the census file; a hot collector can strip Na before a cold wall.
    assert model.vapour_fog_history


def test_lunar_c2a_pins_post_condenser_fog_census_ledger_digest() -> None:
    _assert_ledger("lunar_c2a_18h", _c2a_run("lunar_mare_low_ti"))


def test_mars_c2a_pins_post_condenser_fog_census_ledger_digest() -> None:
    carbon_kg = _declared_mars_carbon_kg(1000.0)
    assert carbon_kg == pytest.approx(30.0)
    _assert_ledger(
        "mars_c2a_18h_declared_carbon",
        _c2a_run("mars_basalt", additives_kg={"C": carbon_kg}),
    )


def test_mars_c2a_without_declared_carbon_is_refused() -> None:
    run = _c2a_run("mars_basalt")
    with pytest.raises(RunnerError, match="requires 30 kg C reductant"):
        run._start_session()


def test_ci_c2a_pins_post_condenser_fog_census_ledger_digest() -> None:
    _assert_ledger("ci_c2a_18h", _c2a_run("ci_carbonaceous_chondrite"))


def test_lunar_c0_pins_post_condenser_fog_census_ledger_digest() -> None:
    _assert_ledger(
        "lunar_c0_24h",
        PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=24,
            mass_kg=1000.0,
            backend_name="internal-analytical",
            force_builtin_vapor_pressure=True,
            allow_fallback_vapor=True,
            allow_unmeasured_alpha_fallback=True,
        ),
    )
