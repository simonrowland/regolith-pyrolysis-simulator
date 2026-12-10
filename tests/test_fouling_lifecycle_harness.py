from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import ast
import json
import math

import pytest

from simulator.accounting.formulas import parse_formula
from simulator.coating_lifespan import CampaignsToResinterTotal, FoulingProjectionError
from simulator.liner_corrosion import build_liner_state_segment
from simulator.optimize.fouling_lifecycle import (
    FoulingLifecycleHarness,
    FoulingRunArtifact,
)
from simulator.runner import _wall_fouling_report


def _artifact(
    deposit,
    *,
    ledger=None,
    mass_balance_error_pct: float = 0.0,
    authority=None,
    campaigns_total=None,
    result_document=None,
    c4b_state=None,
) -> FoulingRunArtifact:
    trace = SimpleNamespace(
        wall_deposit_by_segment_species_kg=deposit,
        wall_deposit_sticking_authority=(
            {"authoritative_for_resinter": True} if authority is None else authority
        ),
        snapshots=(SimpleNamespace(mass_balance_error_pct=mass_balance_error_pct),),
    )
    return FoulingRunArtifact(
        trace=trace,
        simulator=SimpleNamespace(atom_ledger=ledger) if ledger is not None else None,
        snapshots=trace.snapshots,
        c4b_binding_substrate_state=c4b_state,
        campaigns_to_resinter_total=campaigns_total,
        result_document=result_document,
    )


def _liner_state_for_accumulated_deposit(current, initial):
    liner = {"SiO2": 50.0, "Al2O3": 30.0, "CaO": 20.0}
    chemistry = {
        "composition": liner,
        "criterion_tier": "B",
        "density_kg_m3": 1.0,
        "reacted_layer_depth_m": 1.0,
        "margin_C": 0.0,
        "horizon_campaigns": 5,
        "porosity_fraction": 0.0,
    }

    def sampler(composition, temperature_C, _pressure_bar):
        pure = (
            0.0
            if temperature_C < 1550.0
            else 0.05
            if temperature_C < 1575.0
            else 1.0
        )
        return max(pure, 1.0 if composition.get("Na2O", 0.0) >= 50.0 else 0.0)

    accumulated = dict(initial)
    for species, mass_kg in current.items():
        accumulated[species] = accumulated.get(species, 0.0) + mass_kg
    return build_liner_state_segment(
        chemistry,
        accumulated,
        area_m2=1.0,
        service_temperature_C=1500.0,
        pressure_bar=1.0e-6,
        sampler=sampler,
        deposit_inert_kg_by_species=current,
        deposit_reactive_kg_by_species=current,
        initial_deposit_kg_by_species=initial,
    )


def _refusal_notice(species: str, reason: str) -> dict[str, object]:
    return {
        "wall_saturation_pressure_refusals_by_species": {
            species: {
                "hot_wall": {
                    "status": "refused",
                    "reason": reason,
                    "output_status": "status_bearing",
                }
            }
        }
    }


def _authoritative_carrier_record(species: str) -> dict[str, object]:
    """A vapour-carrier record that establishes authority for one species.

    Coating authority needs TWO axes: the alpha/sticking provenance below, and
    vapour_carrier_authority_by_species, which is one of
    _WALL_DEPOSIT_AUTHORITY_PAYLOAD_KEYS. Supplying only the first left the
    rederivation correctly reporting a missing vapour carrier, so this fixture
    asserted authority on a payload that no longer establishes it (b-274).

    Same repair as the sibling fixtures in tests/test_optimizer_physics.py and
    tests/test_optimizer_results_store.py; shape follows
    vapour_carrier_authority_status.
    """
    return {
        "species_id": species,
        "pressure": {"kind": "value"},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "melts",
        "validation_status": "validated",
        "is_flux_active": True,
    }


def test_accumulated_na_deposit_fires_on_second_campaign_at_one_kg_oxide():
    initial = {}
    states = []

    def run_campaign(na_mass_kg):
        nonlocal initial
        current = {"Na": na_mass_kg}
        segment_state = _liner_state_for_accumulated_deposit(current, initial)
        states.append(segment_state)
        prior = dict(initial)
        initial = {"Na": prior.get("Na", 0.0) + na_mass_kg}
        return _artifact(
            {("hot_wall", "Na"): na_mass_kg},
            result_document={
                "run_metadata": {
                    "liner_state": {
                        "schema": "liner-state-v1",
                        "segments": {"hot_wall": segment_state},
                    }
                }
            },
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={},
    ).run((0.6, 0.4))

    interface = result.lifecycle_projection.to_dict()["interface_first_melt"]
    assert interface["fired"] is True
    assert interface["segment"] == "hot_wall"
    assert interface["campaign_index"] == 2
    # 0.6 kg Na produces 0.808775 kg Na2O, below the 1 kg threshold;
    # adding 0.4 kg Na produces 1.347959 kg cumulative Na2O, above it.
    na2o_per_na = parse_formula("Na2O").molar_mass_g_per_mol() / (
        2.0 * parse_formula("Na").molar_mass_g_per_mol()
    )
    assert states[0]["onset"] is False
    assert states[1]["onset"] is True
    assert states[1]["cumulative_deposit_oxide_equivalent_kg_by_oxide"][
        "Na2O"
    ] == pytest.approx(na2o_per_na)


def test_liner_onset_counts_from_first_campaign_with_metadata():
    initial = {}

    def run_campaign(has_liner):
        nonlocal initial
        if not has_liner:
            return _artifact({}, result_document={"run_metadata": {}})
        current = {"Na": 0.6 if not initial else 0.4}
        segment_state = _liner_state_for_accumulated_deposit(current, initial)
        initial = {"Na": initial.get("Na", 0.0) + current["Na"]}
        return _artifact(
            {("hot_wall", "Na"): current["Na"]},
            result_document={
                "run_metadata": {
                    "liner_state": {
                        "schema": "liner-state-v1",
                        "segments": {"hot_wall": segment_state},
                    }
                }
            },
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={},
    ).run((False, False, True, True))

    interface = result.lifecycle_projection.to_dict()["interface_first_melt"]
    assert interface["fired"] is True
    assert interface["campaign_index"] == 4


def test_accumulated_changing_deposit_mix_keeps_oxide_species_separate():
    initial = {}
    states = []

    def run_campaign(deposit):
        nonlocal initial
        species, mass_kg = deposit
        current = {species: mass_kg}
        segment_state = _liner_state_for_accumulated_deposit(current, initial)
        states.append(segment_state)
        initial = {
            species_name: initial.get(species_name, 0.0)
            + current.get(species_name, 0.0)
            for species_name in set(initial) | set(current)
        }
        return _artifact(
            {("hot_wall", species): mass_kg},
            result_document={
                "run_metadata": {
                    "liner_state": {
                        "schema": "liner-state-v1",
                        "segments": {"hot_wall": segment_state},
                    }
                }
            },
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={},
    ).run((("Na", 0.6), ("K", 0.4)))

    interface = result.lifecycle_projection.to_dict()["interface_first_melt"]
    assert interface["fired"] is False
    na2o_per_na = parse_formula("Na2O").molar_mass_g_per_mol() / (
        2.0 * parse_formula("Na").molar_mass_g_per_mol()
    )
    k2o_per_k = parse_formula("K2O").molar_mass_g_per_mol() / (
        2.0 * parse_formula("K").molar_mass_g_per_mol()
    )
    # Although the cumulative oxide total exceeds 1 kg, the Na2O fraction
    # falls below the fixture's 50 wt% onset after K2O joins the interface.
    cumulative_oxides = states[-1][
        "cumulative_deposit_oxide_equivalent_kg_by_oxide"
    ]
    assert cumulative_oxides["K2O"] == pytest.approx(0.4 * k2o_per_k)
    assert cumulative_oxides["Na2O"] == pytest.approx(0.6 * na2o_per_na)
    assert states[-1]["onset"] is False


def test_production_liner_rebuild_uses_per_run_net_for_seeded_exports(monkeypatch):
    from simulator import furnace_materials, liner_corrosion
    from simulator.state import PipeSegment

    invariant_table = {
        "invariants": [
            {
                "composition_bounds_wt_pct": {
                    "CaO": [0.0, 100.0],
                    "Al2O3": [0.0, 100.0],
                    "Na2O": [0.0, 50.0],
                },
                "first_liquid_temperature_C": 1600.0,
            },
            {
                "composition_bounds_wt_pct": {
                    "CaO": [0.0, 100.0],
                    "Al2O3": [0.0, 100.0],
                    "Na2O": [50.0, 100.0],
                },
                "first_liquid_temperature_C": 1400.0,
            },
        ]
    }
    catalog = {
        "fixture-liner": {
            "interface_chemistry": {
                "composition": {"CaO": 50.0, "Al2O3": 50.0},
                "citation": "test fixture composition",
                "criterion_tier": "A",
                "invariant_table": invariant_table,
                "density_kg_m3": 1.0,
                "reacted_layer_depth_m": 1.0,
                "margin_C": 0.0,
                "horizon_campaigns": 3,
                "porosity_fraction": 0.0,
            }
        }
    }
    monkeypatch.setattr(
        furnace_materials, "load_furnace_materials", lambda _path=None: catalog
    )
    segment = PipeSegment(
        name="hot-wall",
        upstream_stage="stage_0",
        downstream_stage="stage_1",
        wall_temperature_C=1500.0,
        length_m=1.0,
        inner_diameter_m=0.12,
        declared_area_m2=1.0,
    )
    simulator = SimpleNamespace(
        condensation_model=SimpleNamespace(
            pipe_segments=(segment,),
            operating_history=(
                {"pipe_segment_temperatures_C": {"hot-wall": 1500.0}},
            ),
            overhead_pressure_mbar=10.0,
        ),
        melt=SimpleNamespace(temperature_C=1500.0),
    )

    def run_campaign(exported_na_kg):
        trace = SimpleNamespace(
            wall_deposit_by_segment_species_kg={
                ("hot-wall", "Na"): exported_na_kg
            },
            wall_deposit_sticking_authority={"authoritative_for_resinter": True},
            snapshots=(),
        )
        run_metadata = {"furnace_material_id": "fixture-liner"}
        liner_corrosion.attach_liner_state_metadata(
            run_metadata, "fixture-liner", simulator, trace
        )
        return FoulingRunArtifact(
            trace=trace,
            simulator=simulator,
            result_document={"run_metadata": run_metadata},
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={},
        export_includes_carried=True,
    ).run((0.6, 1.0))

    interface = result.lifecycle_projection.to_dict()["interface_first_melt"]
    assert interface["fired"] is True
    assert interface["campaign_index"] == 2
    assert result.run_records[1].per_run_net_deposit_by_segment_species_kg[
        "hot-wall"
    ]["Na"] == pytest.approx(0.4)
    assert result.run_records[1].cumulative_snapshot.deposit_plain()["hot-wall"][
        "Na"
    ] == pytest.approx(1.0)


def test_cool_segment_does_not_hide_hot_segment_refusal():
    cool_state = _liner_state_for_accumulated_deposit({}, {})
    hot_refusal = {
        "status": "refused",
        "refusal": {
            "reason": "liner_service_temperature_missing",
            "detail": "hot-wall",
        },
    }
    artifact = _artifact(
        {},
        result_document={
            "run_metadata": {
                "liner_state": {
                    "schema": "liner-state-v1",
                    "segments": {
                        "cool-wall": cool_state,
                        "hot-wall": hot_refusal,
                    },
                }
            }
        },
    )

    result = FoulingLifecycleHarness(lambda _input: artifact, segment_area_m2={}).run(
        (None,)
    )
    interface = result.lifecycle_projection.to_dict()["interface_first_melt"]

    assert interface["fired"] is False
    assert interface["refusal"]["reason"] == "liner_segment_coverage_incomplete"
    assert interface["refusal"]["no_onset_segments"] == ["cool-wall"]
    assert interface["refusal"]["refusals"] == [hot_refusal["refusal"]]


def _alpha_notice(species: str, *, cited: bool = True) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": {
            species: _authoritative_carrier_record(species),
        },
        "alpha_s_provenance_by_species": {
            species: {
                "duct_a": {
                    "segment": "duct_a",
                    "species": species,
                    "alpha_s": 0.02 if cited else 1.0,
                    "citation_status": "CITED" if cited else "UNCERTIFIED",
                    "status": "sourced" if cited else "proxy",
                    "output_status": (
                        "sourced_with_surface_proxy"
                        if cited
                        else "status_bearing"
                    ),
                }
            }
        }
    }


def test_harness_runs_n_iterations_without_ledger_reuse_or_closure_breach() -> None:
    ledgers = [object(), object(), object()]
    deposits = [
        {("duct_a", "SiO"): 0.1},
        {("duct_a", "SiO"): 0.2, ("duct_b", "Si"): 0.05},
        {("duct_a", "SiO"): 0.15},
    ]

    def run_campaign(index: int) -> FoulingRunArtifact:
        return _artifact(deposits[index], ledger=ledgers[index])

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0, "duct_b": 2.0},
        rho_deposit_kg_m3={"SiO": 1000.0, "Si": 2000.0},
        thickness_limit_m=0.00050,
    ).run((0, 1, 2))

    assert len(result.run_records) == 3
    assert len({record.atom_ledger for record in result.run_records}) == 3
    assert result.run_records[0].mass_balance_error_pct == pytest.approx(0.0)
    assert result.run_records[0].per_run_net_deposit_by_segment_species_kg["duct_a"]["SiO"] == pytest.approx(0.1)
    assert result.run_records[1].per_run_net_deposit_by_segment_species_kg["duct_a"]["SiO"] == pytest.approx(0.2)
    assert result.run_records[1].per_run_net_deposit_by_segment_species_kg["duct_b"]["Si"] == pytest.approx(0.05)
    assert result.run_records[2].per_run_net_deposit_by_segment_species_kg["duct_a"]["SiO"] == pytest.approx(0.15)
    assert result.fouling_state_trajectory[0]["duct_a"]["SiO"] == pytest.approx(0.1)
    assert result.fouling_state_trajectory[1]["duct_a"]["SiO"] == pytest.approx(0.3)
    assert result.fouling_state_trajectory[-1]["duct_a"]["SiO"] == pytest.approx(0.45)
    assert result.fouling_state_trajectory[-1]["duct_b"]["Si"] == pytest.approx(0.05)
    assert result.lifecycle_projection.service_life_authoritative is False
    assert result.lifecycle_projection.service_life_campaigns == pytest.approx(10 / 3)
    assert result.lifecycle_projection.cascade_knee_provisional is None


def test_harness_keeps_refused_empty_deposit_lifetime_unavailable() -> None:
    result = FoulingLifecycleHarness(
        lambda _index: _artifact(
            {},
            authority=_refusal_notice(
                "Mg",
                "wall_saturation_pressure_out_of_domain",
            ),
        ),
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
        resinter_threshold_kg=10.0,
    ).run((0,))

    total = result.campaigns_to_resinter_total
    assert total.value is None
    assert total.authoritative_for_resinter is False
    assert total.refusal is not None
    assert total.refusal["reason"]
    assert total.refusal["count"] == 1
    assert total.refusal["authority"]["code"] == (
        "wall_deposit_saturation_pressure_refused"
    )
    assert total.notices[-1]["status_bearing_refusal_count"] == 1
    assert total.notices[-1]["wall_saturation_pressure_refused_species"] == (
        "Mg",
    )


def test_harness_retains_refusal_across_later_measured_zero_campaign() -> None:
    artifacts = (
        _artifact(
            {},
            authority=_refusal_notice(
                "Mg",
                "wall_saturation_pressure_out_of_domain",
            ),
        ),
        _artifact({}),
    )

    result = FoulingLifecycleHarness(
        lambda index: artifacts[index],
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
        resinter_threshold_kg=10.0,
    ).run((0, 1))

    first_total = result.run_records[0].campaigns_to_resinter_total
    second_record = result.run_records[1]
    cumulative_authority = (
        second_record.cumulative_snapshot.wall_deposit_sticking_authority
    )
    second_total = second_record.campaigns_to_resinter_total
    assert first_total.value is None
    assert first_total.refusal is not None
    assert cumulative_authority is not None
    assert cumulative_authority["status_bearing_refusal_count"] == 1
    assert cumulative_authority["wall_saturation_pressure_refused_species"] == (
        "Mg",
    )
    assert second_total.value is None
    assert second_total.refusal is not None
    assert second_total.refusal["count"] == 1
    assert second_total.refusal["authority"]["code"] == (
        "wall_deposit_saturation_pressure_refused"
    )
    assert second_total.refusal["authority"][
        "wall_saturation_pressure_refused_species"
    ] == ("Mg",)
    assert (
        second_total.refusal["authority"]["status_bearing_refusal_count"] == 1
    )
    assert result.campaigns_to_resinter_total.value is None
    assert result.campaigns_to_resinter_total.refusal == second_total.refusal


def test_harness_aggregates_refusals_across_campaigns() -> None:
    artifacts = (
        _artifact(
            {},
            authority=_refusal_notice("Mg", "Mg_pressure_out_of_domain"),
        ),
        _artifact(
            {},
            authority=_refusal_notice("Na", "Na_pressure_out_of_domain"),
        ),
    )
    result = FoulingLifecycleHarness(
        lambda index: artifacts[index],
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
        resinter_threshold_kg=10.0,
    ).run((0, 1))

    total = result.campaigns_to_resinter_total
    assert total.value is None
    assert total.refusal is not None
    assert total.refusal["count"] == 2
    authority = total.refusal["authority"]
    assert authority["wall_saturation_pressure_refused_species"] == (
        "Mg",
        "Na",
    )
    assert authority["status_bearing_refusal_count"] == 2
    wire_refusal = total.to_dict()["refusal"]
    assert wire_refusal["refusal_events"] == 2
    assert wire_refusal["reasons"] == [
        {
            "campaign": 1,
            "species": "Mg",
            "segment": "hot_wall",
            "reason": "Mg_pressure_out_of_domain",
            "authority": {
                "status": "refused",
                "reason": "Mg_pressure_out_of_domain",
                "output_status": "status_bearing",
            },
        },
        {
            "campaign": 2,
            "species": "Na",
            "segment": "hot_wall",
            "reason": "Na_pressure_out_of_domain",
            "authority": {
                "status": "refused",
                "reason": "Na_pressure_out_of_domain",
                "output_status": "status_bearing",
            },
        },
    ]
    records = authority["wall_saturation_pressure_refusals_by_species"]
    assert records["Mg"]["hot_wall"]["reason"] == "Mg_pressure_out_of_domain"
    assert records["Na"]["hot_wall"]["reason"] == "Na_pressure_out_of_domain"


def test_harness_keeps_refusal_events_for_repeated_species() -> None:
    artifacts = (
        _artifact(
            {},
            authority=_refusal_notice(
                "Mg", "Mg_campaign_1_pressure_out_of_domain"
            ),
        ),
        _artifact(
            {},
            authority=_refusal_notice(
                "Mg", "Mg_campaign_2_pressure_out_of_domain"
            ),
        ),
    )
    result = FoulingLifecycleHarness(
        lambda index: artifacts[index],
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
        resinter_threshold_kg=10.0,
    ).run((0, 1))

    total = result.campaigns_to_resinter_total
    assert total.value is None
    assert total.refusal is not None
    assert total.refusal["count"] == 1
    authority = total.refusal["authority"]
    assert authority["status_bearing_refusal_count"] == 1
    assert authority["wall_saturation_pressure_refused_species"] == ("Mg",)
    wire_refusal = total.to_dict()["refusal"]
    assert wire_refusal["refusal_events"] == 2
    assert wire_refusal["reasons"] == [
        {
            "campaign": 1,
            "species": "Mg",
            "segment": "hot_wall",
            "reason": "Mg_campaign_1_pressure_out_of_domain",
            "authority": {
                "status": "refused",
                "reason": "Mg_campaign_1_pressure_out_of_domain",
                "output_status": "status_bearing",
            },
        },
        {
            "campaign": 2,
            "species": "Mg",
            "segment": "hot_wall",
            "reason": "Mg_campaign_2_pressure_out_of_domain",
            "authority": {
                "status": "refused",
                "reason": "Mg_campaign_2_pressure_out_of_domain",
                "output_status": "status_bearing",
            },
        },
    ]


def test_harness_rejects_warm_worker_reused_atom_ledger() -> None:
    ledger = object()

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact({("duct_a", "SiO"): 0.1}, ledger=ledger)

    harness = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
    )

    with pytest.raises(FoulingProjectionError, match="reused atom_ledger"):
        harness.run((0, 1))


def test_harness_rejects_constituent_mass_balance_regression() -> None:
    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.1},
            ledger=object(),
            mass_balance_error_pct=6e-12,
        )

    harness = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
    )

    with pytest.raises(FoulingProjectionError, match="mass balance closure"):
        harness.run((0,))


def test_harness_namespaces_live_runner_aggregate_parity_from_lifecycle_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "simulator.runner._wall_liner_resinter_config",
        lambda: {
            "liner_material": "test-liner",
            "resinter_threshold_kg": 10.0,
            "resinter_threshold_basis": "test basis",
            "fast_fouling_campaign_threshold": 10,
        },
    )
    deposits = {
        ("hot_duct", "SiO"): 2.0,
        ("cold_duct", "Na"): 0.2,
    }
    runner_verdict = _wall_fouling_report(
        {"SiO": 2.0, "Na": 0.2},
        wall_deposit_by_segment_species=deposits,
    )

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            deposits,
            ledger=object(),
            result_document={"fouling_rate": runner_verdict},
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=None,
        thickness_limit_m=None,
        resinter_threshold_kg=None,
    ).run((0,))

    assert runner_verdict["campaigns_to_resinter"] == pytest.approx(5.0)
    assert result.campaigns_to_resinter_total.value == runner_verdict["aggregate_campaigns_to_resinter"]
    assert result.campaigns_to_resinter_total.authoritative_for_resinter is runner_verdict["authoritative_for_resinter"]
    assert result.campaigns_to_resinter_total.notices
    assert result.campaigns_to_resinter_total.value == pytest.approx(10.0 / 2.2)


def test_runner_resinter_verdict_uses_worst_segment_liner_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "simulator.runner._wall_liner_resinter_config",
        lambda: {
            "liner_material": "test-liner",
            "resinter_threshold_kg": 10.0,
            "resinter_threshold_basis": "test",
            "fast_fouling_campaign_threshold": 10,
        },
    )
    deposits = {
        ("hot_duct", "SiO"): 2.0,
        ("cold_duct", "Na"): 0.2,
    }

    report = _wall_fouling_report(
        {"SiO": 2.0, "Na": 0.2},
        wall_deposit_by_segment_species=deposits,
    )

    assert set(report) == {
        "aggregate_campaigns_to_resinter",
        "authoritative",
        "authoritative_for_resinter",
        "campaigns_to_resinter",
        "campaigns_to_resinter_by_segment",
        "dominant_species",
        "dominant_species_wall_deposit_kg",
        "fast_fouling_campaign_threshold",
        "liner_material",
        "nominal_verdict",
        "output_status",
        "resinter_threshold_basis",
        "resinter_threshold_kg",
        "status",
        "status_reason",
        "sticking_alpha_authority",
        "verdict",
        "verdict_authoritative",
        "wall_deposit_basis",
        "wall_deposit_kg_per_campaign",
    }
    assert report["campaigns_to_resinter"] == pytest.approx(5.0)
    assert report["campaigns_to_resinter_by_segment"] == {
        "cold_duct": pytest.approx(50.0),
        "hot_duct": pytest.approx(5.0),
    }
    assert report["aggregate_campaigns_to_resinter"] == pytest.approx(10.0 / 2.2)
    assert report["nominal_verdict"] == "fast-fouling"


def test_runner_parametric_resinter_uses_worst_segment_and_keeps_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "simulator.runner._wall_liner_resinter_config",
        lambda: {
            "liner_material": "test-liner",
            "resinter_threshold_kg": None,
            "resinter_threshold_basis": "parameter required",
            "fast_fouling_campaign_threshold": 10,
        },
    )

    report = _wall_fouling_report(
        {"SiO": 2.0, "Na": 0.2},
        wall_deposit_by_segment_species={
            ("hot_duct", "SiO"): 2.0,
            ("cold_duct", "Na"): 0.2,
        },
    )

    assert report["campaigns_to_resinter"] == "resinter_threshold_kg / 2"
    assert report["aggregate_campaigns_to_resinter"] == (
        "resinter_threshold_kg / 2.2"
    )
    assert report["campaigns_to_resinter_by_segment"] == {
        "cold_duct": "resinter_threshold_kg / 0.2",
        "hot_duct": "resinter_threshold_kg / 2",
    }


def test_runner_non_finite_resinter_threshold_fails_closed_as_unqualified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "simulator.runner._wall_liner_resinter_config",
        lambda: {
            "liner_material": "test-liner",
            "resinter_threshold_kg": math.inf,
            "resinter_threshold_basis": "invalid non-finite capacity",
            "fast_fouling_campaign_threshold": 10,
        },
    )

    report = _wall_fouling_report({"SiO": 0.5})

    assert report["campaigns_to_resinter"] == "resinter_threshold_kg / 0.5"
    assert report["aggregate_campaigns_to_resinter"] == (
        "resinter_threshold_kg / 0.5"
    )


def test_harness_derived_total_fails_closed_when_runner_authority_absent() -> None:
    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.3},
            ledger=object(),
            authority={},
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        resinter_threshold_kg=None,
    ).run((0,))

    assert result.campaigns_to_resinter_total.value == "resinter_threshold_kg / 0.3"
    assert result.campaigns_to_resinter_total.authoritative_for_resinter is False
    assert result.campaigns_to_resinter_total.notices


def test_harness_derived_total_fails_closed_for_keyless_partial_authority_payload() -> None:
    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.3},
            ledger=object(),
            authority={
                "code": "wall_deposit_sticking_alpha_certified",
                "deposited_species": ("SiO",),
            },
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        resinter_threshold_kg=None,
    ).run((0,))

    assert result.campaigns_to_resinter_total.value == "resinter_threshold_kg / 0.3"
    assert result.campaigns_to_resinter_total.authoritative_for_resinter is False
    assert result.campaigns_to_resinter_total.notices


def test_harness_rederives_resinter_authority_from_snapshot_provenance() -> None:
    authority = {
        **_alpha_notice("SiO", cited=True),
        "authoritative_for_resinter": False,
    }

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.3},
            ledger=object(),
            authority=authority,
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        resinter_threshold_kg=None,
    ).run((0,))

    assert result.campaigns_to_resinter_total.to_dict() == {
        "value": "resinter_threshold_kg / 0.3",
        "authoritative_for_resinter": True,
        "notices": [],
    }


def test_harness_report_total_keeps_value_but_rederives_authority() -> None:
    forged_report = {
        "campaigns_to_resinter": 99,
        "authoritative_for_resinter": True,
    }

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.3},
            ledger=object(),
            authority={},
            result_document={"fouling_rate": forged_report},
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=None,
        thickness_limit_m=None,
        resinter_threshold_kg=None,
    ).run((0,))

    assert result.campaigns_to_resinter_total.value == 99
    assert result.campaigns_to_resinter_total.authoritative_for_resinter is False
    assert result.campaigns_to_resinter_total.notices


def test_harness_accepts_explicit_total_struct_and_preserves_authority_namespace() -> None:
    total = CampaignsToResinterTotal(value=7.5, authoritative_for_resinter=True)

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.1},
            ledger=object(),
            campaigns_total=total,
            authority=_alpha_notice("SiO"),
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
    ).run((0,))

    assert result.campaigns_to_resinter_total == total
    assert result.lifecycle_projection.service_life_authoritative is False


@pytest.mark.parametrize("total_source", ["typed", "mapping", "report", "derived"])
@pytest.mark.parametrize(
    "statuses",
    [
        ("certified", "certified"),
        ("certified", "extrapolated"),
        ("extrapolated", "certified"),
        ("certified", "unavailable"),
        ("unavailable", "certified"),
    ],
    ids=["certified", "extrapolated-last", "extrapolated-first", "unavailable-last", "unavailable-first"],
)
def test_harness_total_tracks_all_snapshot_authority(statuses, total_source) -> None:
    extrapolation = {
        "alpha_s_extrapolated": True,
        "alpha_s_domain_status": "out_of_domain",
        "alpha_s_authoritative_at_temperature": False,
        "output_status": "status_bearing",
        "reason": "temperature outside certified band",
        "certified_temperature_range_k": [800.0, 1200.0],
    }

    def run_campaign(status: str) -> FoulingRunArtifact:
        authority = _alpha_notice("SiO") if status != "unavailable" else {}
        if status == "extrapolated":
            authority["alpha_s_provenance_by_species"]["SiO"]["duct_a"].update(
                extrapolation
            )
        total = CampaignsToResinterTotal(10.0, True)
        return _artifact(
            {("duct_a", "SiO"): 0.1},
            authority=authority,
            campaigns_total=(
                total if total_source == "typed"
                else total.to_dict() if total_source == "mapping"
                else None
            ),
            result_document=(
                {"fouling_rate": {"campaigns_to_resinter": 10.0,
                                  "authoritative_for_resinter": True}}
                if total_source == "report" else None
            ),
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        resinter_threshold_kg=1.0,
    ).run(statuses)

    expected_authority = all(status == "certified" for status in statuses)
    total = result.campaigns_to_resinter_total
    assert total.value == 10.0
    assert total.authoritative_for_resinter is expected_authority
    assert len(total.notices) == sum(status != "certified" for status in statuses)
    payload = json.loads(json.dumps(result.to_dict()))
    assert payload["campaigns_to_resinter_total"] == total.to_dict()
    for index, record in enumerate(payload["run_records"]):
        recorded_total = record["campaigns_to_resinter_total"]
        assert recorded_total["value"] == 10.0
        assert recorded_total["authoritative_for_resinter"] is all(
            status == "certified" for status in statuses[:index + 1]
        )
        assert len(recorded_total["notices"]) == sum(
            status != "certified" for status in statuses[:index + 1]
        )
    if "extrapolated" in statuses:
        notice = payload["campaigns_to_resinter_total"]["notices"][0]
        assert notice["authoritative_for_resinter"] is False
        alpha = notice["alpha_s_provenance_by_species"]["SiO"]["duct_a"]
        assert {key: alpha[key] for key in extrapolation} == extrapolation
    if "unavailable" in statuses:
        notice = payload["campaigns_to_resinter_total"]["notices"][0]
        assert notice["authoritative_for_resinter"] is False
        assert notice["missing_carrier_authority_species"] == ["SiO"]


@pytest.mark.parametrize("total_source", ["typed", "mapping", "report"])
def test_harness_preserves_uncertified_total_and_notices(total_source) -> None:
    total = CampaignsToResinterTotal(
        10.0, False, ({"reason": "extrapolated total", "authority": "extrapolated"},)
    )

    def run_campaign(_index: int) -> FoulingRunArtifact:
        payload = total.to_dict()
        return _artifact(
            {("duct_a", "SiO"): 0.1},
            authority=_alpha_notice("SiO"),
            campaigns_total=(
                total if total_source == "typed"
                else payload if total_source == "mapping"
                else None
            ),
            result_document=(
                {"fouling_rate": {**payload, "campaigns_to_resinter": total.value}}
                if total_source == "report" else None
            ),
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
    ).run((0, 1))

    assert result.campaigns_to_resinter_total.to_dict() == total.to_dict()


def test_worst_segment_projection_stays_separate_from_total_resinter_basis() -> None:
    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.2, ("duct_b", "SiO"): 0.1},
            ledger=object(),
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0, "duct_b": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.001,
        resinter_threshold_kg=1.0,
    ).run((0,))

    assert result.campaigns_to_resinter_total.value == pytest.approx(1.0 / 0.3)
    assert (
        result.lifecycle_projection.worst_segment_campaigns_provisional
        == pytest.approx(5.0)
    )
    assert result.campaigns_to_resinter_total.value != pytest.approx(
        result.lifecycle_projection.worst_segment_campaigns_provisional
    )


def test_cascade_knee_is_reported_as_provisional_shape_indicator() -> None:
    deposits = [
        {("duct_a", "SiO"): 0.1},
        {("duct_a", "SiO"): 0.2},
        {("duct_a", "SiO"): 0.5},
    ]

    def run_campaign(index: int) -> FoulingRunArtifact:
        return _artifact(deposits[index], ledger=object())

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
        rho_deposit_kg_m3=1000.0,
        thickness_limit_m=0.01,
    ).run((0, 1, 2))

    assert result.lifecycle_projection.cascade_knee_provisional == 3
    assert result.lifecycle_projection.service_life_authoritative is False


def test_harness_carries_explicit_c4b_deferred_seam_without_live_harvest() -> None:
    c4b_state = {"hot_wall": {"available_si_mol": [0.25]}}

    def run_campaign(_index: int) -> FoulingRunArtifact:
        return _artifact(
            {("duct_a", "SiO"): 0.1},
            ledger=object(),
            c4b_state=c4b_state,
        )

    result = FoulingLifecycleHarness(
        run_campaign,
        segment_area_m2={"duct_a": 1.0},
    ).run((0,))

    c4b_state["hot_wall"]["available_si_mol"].append(9.0)
    snapshot = result.run_records[0].snapshot
    assert tuple(
        snapshot.c4b_binding_substrate_state["hot_wall"]["available_si_mol"]
    ) == (0.25,)


def test_projection_result_is_deterministic_for_same_run_order() -> None:
    deposits = {
        "low": {("duct_a", "SiO"): 0.1},
        "high": {("duct_a", "SiO"): 0.2},
    }

    def run_campaign(name: str) -> FoulingRunArtifact:
        return _artifact(deposits[name], ledger=object())

    kwargs = {
        "segment_area_m2": {"duct_a": 1.0},
        "rho_deposit_kg_m3": 1000.0,
        "thickness_limit_m": 0.001,
    }
    first = FoulingLifecycleHarness(run_campaign, **kwargs).run(("low", "high"))
    second = FoulingLifecycleHarness(run_campaign, **kwargs).run(("low", "high"))

    assert first.lifecycle_projection.to_dict() == second.lifecycle_projection.to_dict()
    assert first.fouling_state_trajectory[-1]["duct_a"]["SiO"] == pytest.approx(
        second.fouling_state_trajectory[-1]["duct_a"]["SiO"]
    )


def test_final_cumulative_deposit_is_order_independent_under_accumulation() -> None:
    deposits = {
        "low": {("duct_a", "SiO"): 0.1},
        "high": {("duct_a", "SiO"): 0.2},
    }

    def run_campaign(name: str) -> FoulingRunArtifact:
        return _artifact(deposits[name], ledger=object())

    kwargs = {
        "segment_area_m2": {"duct_a": 1.0},
        "rho_deposit_kg_m3": 1000.0,
        "thickness_limit_m": 0.001,
    }
    low_high = FoulingLifecycleHarness(run_campaign, **kwargs).run(("low", "high"))
    high_low = FoulingLifecycleHarness(run_campaign, **kwargs).run(("high", "low"))

    assert low_high.fouling_state_trajectory[-1]["duct_a"]["SiO"] == pytest.approx(0.3)
    assert high_low.fouling_state_trajectory[-1]["duct_a"]["SiO"] == pytest.approx(0.3)


def test_import_isolation_from_runner_core_and_optimizer_boundaries() -> None:
    forbidden_modules = {
        "simulator.coating_lifespan",
        "simulator.optimize.fouling_lifecycle",
    }
    scanned = (
        Path("simulator/runner/__init__.py"),  # t-421 package move
        Path("simulator/core.py"),
        Path("simulator/optimize/evaluate.py"),
        Path("simulator/optimize/objective.py"),
    )
    offenders: list[str] = []
    for path in scanned:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_modules:
                        offenders.append(f"{path}:{alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module in forbidden_modules:
                offenders.append(f"{path}:{node.module}")

    assert offenders == []


def test_harness_module_has_no_commit_batch_or_atomledger_dependency() -> None:
    tree = ast.parse(Path("simulator/optimize/fouling_lifecycle.py").read_text())
    calls = [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "commit_batch"
    ]
    names = [
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "AtomLedger"
    ]

    assert calls == []
    assert names == []
