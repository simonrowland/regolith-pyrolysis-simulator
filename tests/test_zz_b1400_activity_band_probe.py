"""Throwaway probe for the b-1318/b-1400 C2A activity-band transition."""

import json
import sys
from collections.abc import Mapping


def test_b1400_c2a_activity_band_probe():
    from simulator.chemistry.melt_activity import (
        MELT_OXIDE_CATIONS_PER_FORMULA,
        single_cation_mole_fractions,
    )
    from simulator.runner import PyrolysisRun
    from simulator.session import DecisionPolicy, drive_session
    from simulator.state import CampaignPhase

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
    catalog = sim.vapour_rail_catalog
    original_resolve = catalog.resolve_batch
    captures = []

    def capture_resolve(*args, **kwargs):
        ledger = args[0] if args else kwargs["ledger_snapshot"]
        state = args[1] if len(args) > 1 else kwargs.get("state")
        batch = original_resolve(*args, **kwargs)
        temperature_K = (
            state.get("temperature_K")
            if isinstance(state, Mapping)
            else getattr(state, "temperature_K", None)
        )
        source_mols = (
            ledger.get("process.cleaned_melt", {})
            if isinstance(ledger, Mapping)
            else {}
        )
        fractions = single_cation_mole_fractions(source_mols)
        composition = {
            oxide: float(fractions.get(oxide, 0.0))
            for oxide in sorted(MELT_OXIDE_CATIONS_PER_FORMULA)
        }
        activation = kwargs.get("flux_activation_context")
        captures.append(
            {
                "temperature_K": temperature_K,
                "composition_mole_fraction": composition,
                "activation_epoch": getattr(activation, "epoch", None),
                "batch": batch,
            }
        )
        return batch

    catalog.resolve_batch = capture_resolve
    selected_hours = set(range(140, 181)) | set(range(190, 251, 10))
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snapshot = result.snapshot
        hour = int(sim.melt.hour)
        rows = captures[:]
        captures.clear()
        if snapshot.campaign != CampaignPhase.C2A or hour not in selected_hours:
            continue
        if not rows:
            print(
                json.dumps(
                    {
                        "hour": hour,
                        "campaign_hour": int(sim.melt.campaign_hour),
                        "temperature_C": float(sim.melt.temperature_C),
                        "vapour_resolutions": [],
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
            continue
        for row in rows:
            batch = row.pop("batch")
            species = {}
            if batch is not None:
                for species_id, answer in sorted(
                    batch.channels_by_species.items()
                ):
                    activity = answer.source_reaction_activity
                    derivation = (
                        dict(activity.derivation)
                        if activity is not None
                        else {}
                    )
                    species[species_id] = {
                        "activity_component_id": (
                            activity.component_id if activity is not None else None
                        ),
                        "activity_value": (
                            activity.value if activity is not None else None
                        ),
                        "activity_verdict": (
                            activity.verdict.value
                            if activity is not None
                            else None
                        ),
                        "activity_reason": (
                            activity.reason if activity is not None else None
                        ),
                        "activity_refusal_code": (
                            activity.refusal_code.value
                            if activity is not None
                            and activity.refusal_code is not None
                            else None
                        ),
                        "channel_refusal_code": answer.refusal_code,
                        "authority": (
                            bool(activity.authority)
                            if activity is not None
                            else None
                        ),
                        "input_temperature_K": derivation.get(
                            "input_temperature_K"
                        ),
                        "input_parent_oxide_mole_fraction": derivation.get(
                            "input_parent_oxide_mole_fraction"
                        ),
                        "certified_band": derivation.get("certified_band"),
                        "crossed_band_edges": derivation.get(
                            "crossed_band_edges", []
                        ),
                    }
            temperature_K = row["temperature_K"]
            print(
                json.dumps(
                    {
                        "hour": hour,
                        "campaign_hour": int(sim.melt.campaign_hour),
                        "temperature_C": (
                            float(temperature_K) - 273.15
                            if temperature_K is not None
                            else None
                        ),
                        "activity_input_composition_mole_fraction": row[
                            "composition_mole_fraction"
                        ],
                        "activation_epoch": row["activation_epoch"],
                        "species": species,
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
    raise AssertionError("probe: output captured for controller review")
