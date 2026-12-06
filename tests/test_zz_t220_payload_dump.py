"""Temporary diagnostic dump for the t-220 web payload cross-revision diff."""

import copy
import hashlib
import json
import sys

from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.runner import PyrolysisRun
from simulator.session import SimSession
from web import events as web_events


def test_dump_t220_zero_hour_web_payload():
    refusal_by_species = {
        "Mg": {
            "hot_wall": {
                "status": "refused",
                "reason": "wall_saturation_pressure_out_of_domain",
                "output_status": "status_bearing",
                "wall_temperature_K": 1800.0,
                "wall_saturation_pressure_pa": None,
            },
        },
    }
    sticking_notice = {
        "wall_saturation_pressure_refusals_by_species": refusal_by_species,
        "wall_saturation_pressure_extrapolations_by_species": {
            "Na": {"hot_wall": {"status": "extrapolated"}},
        },
        "evaporation_transport_notices_by_species": {
            "Fe": {"status": "notice", "reason": "parity fixture"},
        },
    }
    operator_decision = {
        "event": "operator_decision",
        "decision_type": "C0_PROCEED",
        "choice": "yes",
        "recommendation": "yes",
        "context": "web projection parity fixture",
    }

    projector = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        run_metadata_overrides={
            "started_at_utc": "2026-11-01T00:00:00Z",
            "kernel_commit_sha": "web-green-path-parity",
        },
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(projector._session_config(), backend=backend)
    session.advance()

    model = session.simulator.condensation_model
    model.last_sticking_alpha_provenance_notice = copy.deepcopy(sticking_notice)
    model.last_condensation_refusals_by_species = copy.deepcopy(
        refusal_by_species
    )
    model.last_condensation_authority_by_species = {
        "Mg": {"status": "refused", "reason": "parity fixture"},
    }
    session._record_operator_decision(copy.deepcopy(operator_decision))

    actual = web_events._full_runner_payload(
        session,
        projector=projector,
        status="partial",
        reason="cancelled",
        error_message="",
    )
    payload_bytes = json.dumps(
        actual,
        sort_keys=True,
        allow_nan=False,
    ).encode()
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    print("T220-PAYLOAD-BEGIN", flush=True)
    sys.stdout.buffer.write(payload_bytes)
    sys.stdout.buffer.write(b"\nT220-PAYLOAD-END\n")
    sys.stdout.flush()
    print(f"T220-PAYLOAD-SHA256 {payload_sha256}", flush=True)
