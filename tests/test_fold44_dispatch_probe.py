import json

import pytest

import tests.test_web_functional_qa as qa
import web.events as web_events
from simulator.evaporation import EvaporationMixin


def test_capture_alternate_path_b_terminal_failure_and_balance_terms(
    monkeypatch, tmp_path
):
    balance_samples = []
    original_vector = EvaporationMixin._surface_backpressure_vector_for_flux

    def observe_vector(self, *args, **kwargs):
        result = original_vector(self, *args, **kwargs)
        diagnostic = dict(
            getattr(self, "_surface_backpressure_diagnostic", {}) or {}
        )
        terms = dict(diagnostic.get("closed_form_terms") or {})
        if diagnostic.get("regime") == "carrier_balance" and terms:
            balance_samples.append(
                {
                    "campaign": str(
                        getattr(
                            getattr(self.melt, "campaign", None), "name", ""
                        )
                    ),
                    "hour": float(
                        getattr(self.melt, "campaign_hour", 0.0) or 0.0
                    ),
                    "T_C": float(
                        getattr(self.melt, "temperature_C", 0.0) or 0.0
                    ),
                    "P_Pa": float(diagnostic.get("total_pressure_Pa") or 0.0),
                    "terms": {
                        species: dict(term)
                        for species, term in terms.items()
                        if species in ("Fe", "Cr", "CrO", "CrO2", "CrO3", "SiO")
                    },
                }
            )
        return result

    monkeypatch.setattr(
        EvaporationMixin,
        "_surface_backpressure_vector_for_flux",
        observe_vector,
    )
    terminal_capture = []
    original_persist = web_events.persist_run_artifact

    def observe_persist(payload, run_id, *args, **kwargs):
        artifact = original_persist(payload, run_id, *args, **kwargs)
        if artifact is not None and artifact.get("execution_status") != "ok":
            terminal_capture.append(
                {
                    "runner_status": payload.get("status"),
                    "runner_reason": payload.get("reason"),
                    "runner_error_message": payload.get("error_message"),
                    "artifact_status": artifact.get("execution_status"),
                    "artifact_failure": artifact.get("failure"),
                    "run_id": run_id,
                }
            )
        return artifact

    monkeypatch.setattr(web_events, "persist_run_artifact", observe_persist)
    qa._patch_deterministic_web_run(monkeypatch)
    driver = qa._create_web_driver(monkeypatch, tmp_path)
    drive_error = None
    artifact = None
    try:
        try:
            qa._drive(
                driver,
                alternate_path=True,
                perturb_every_gate=True,
            )
        except Exception as exc:
            drive_error = f"{type(exc).__name__}: {exc}"
        new_sids = set(qa._simulations) - driver["before"]
        if len(new_sids) == 1:
            state = qa._simulations[next(iter(new_sids))]
            artifact = qa.RunArtifactStore(driver["run_dir"]).load(
                state["run_id"]
            )
        cr_candidates = [
            (sample, species)
            for sample in balance_samples
            if sample["campaign"] in ("C2A", "C2A_STAGED")
            for species in ("Cr", "CrO", "CrO2", "CrO3")
            if species in sample["terms"]
        ]
        cr_sample = max(
            cr_candidates,
            key=lambda item: float(
                item[0]["terms"][item[1]].get("q_mol_s") or 0.0
            ),
        ) if cr_candidates else None
        report = {
            "drive_error": drive_error,
            "terminal_capture": terminal_capture,
            "artifact": {
                "execution_status": artifact.get("execution_status"),
                "failure": artifact.get("failure"),
            } if artifact else None,
            "web_cr_sample": {
                "campaign": cr_sample[0]["campaign"],
                "hour": cr_sample[0]["hour"],
                "T_C": cr_sample[0]["T_C"],
                "P_Pa": cr_sample[0]["P_Pa"],
                "species": cr_sample[1],
                "term": cr_sample[0]["terms"][cr_sample[1]],
                "S_mol_s": (
                    cr_sample[0]["terms"][cr_sample[1]]["C_mol_s_Pa"]
                    * cr_sample[0]["P_Pa"]
                ),
                "K_P_over_S": (
                    cr_sample[0]["terms"][cr_sample[1]]["K_mol_s_Pa"]
                    / cr_sample[0]["terms"][cr_sample[1]]["C_mol_s_Pa"]
                ),
            } if cr_sample else None,
            "balance_sample_count": len(balance_samples),
        }
        pytest.fail(json.dumps(report, sort_keys=True))
    finally:
        qa._close_web_driver(driver)
