from __future__ import annotations

import copy
import json
import pickle
from types import SimpleNamespace

import pytest
import yaml

from simulator.diagnostics import _coating_wall_deposit_selection

import simulator.condensation as condensation_module
from simulator.condensation import CondensationModel
from simulator.core import CondensationTrain, EvaporationFlux, MeltState
from simulator.diagnostics import (
    WALL_STICKING_ALPHA_UNCERTIFIED_CODE,
    wall_deposit_sticking_authority_status,
)
from simulator.optimize.objective import _coating_product_summary
from simulator.optimize.physics import PhysicsConstraintSet, ThresholdSpec
from simulator.optimize.study import (
    _coating_leaderboard_fields,
    _coating_leaderboard_row,
    _product_summary_mapping,
)
from simulator.runner import _wall_fouling_lifespan_report, _wall_fouling_report
from simulator.state import HourSnapshot, PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX
from simulator.trace import PhysicsTrace, wall_deposit_by_segment_species_kg
from simulator.vapour_rail.instrumentation import (
    vapour_carrier_authority_status,
)
from web.routes import _coating_readout


pytestmark = pytest.mark.usefixtures("production_configured_condensation_route")


def _carrier_authority(
    species: str,
    *,
    status: str = "authoritative",
) -> dict[str, dict[str, object]]:
    if status == "refused":
        pressure = {"kind": "refusal", "code": "test_refusal"}
        flux = {"kind": "refusal", "code": "test_refusal"}
    elif status == "proven_zero":
        pressure = {"kind": "zero_by_physics", "evidence_ref": "test:zero"}
        flux = {"kind": "eligible", "alpha_ref": "test:alpha"}
    else:
        pressure = {"kind": "value", "pa": 1.0}
        flux = {"kind": "eligible", "alpha_ref": "test:alpha"}
    authoritative = status == "authoritative"
    return {
        species: {
            "species_id": species,
            "pressure": pressure,
            "flux": flux,
            "is_refused": status == "refused",
            "is_union_flux_eligible": status in {
                "authoritative", "status_bearing"
            },
            "is_flux_active": status in {
                "authoritative", "status_bearing"
            },
            "validation_status": (
                "validated" if authoritative else "modeled-PENDING"
            ),
            "verdict_status": (
                "authoritative"
                if authoritative
                else "status_bearing_non_authoritative"
            ),
            "certification_ceiling": (
                "validated_point" if authoritative else "never"
            ),
        }
    }


def _alpha_notice(species: str, *, cited: bool) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": _carrier_authority(species),
        "alpha_s_provenance_by_species": {
            species: {
                "hot_wall": {
                    "segment": "hot_wall",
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


def _cited_missing_alpha_notice(species: str) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": _carrier_authority(species),
        "alpha_s_provenance_by_species": {
            species: {
                "hot_wall": {
                    "segment": "hot_wall",
                    "species": species,
                    "citation_status": "CITED",
                    "status": "sourced",
                    "output_status": "sourced_with_surface_proxy",
                }
            }
        }
    }


def _missing_record_notice(species: str) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": _carrier_authority(species),
        "alpha_s_provenance_by_species": {species: {}},
    }


def _sourced_missing_output_notice(species: str) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": _carrier_authority(species),
        "alpha_s_provenance_by_species": {
            species: {
                "hot_wall": {
                    "segment": "hot_wall",
                    "species": species,
                    "alpha_s": 0.02,
                    "citation_status": "CITED",
                    "status": "sourced",
                }
            }
        }
    }


def _wall_pressure_refusal_notice(
    species: str = "Mg",
    *,
    segment: str = "hot_wall",
) -> dict[str, object]:
    return {
        "wall_saturation_pressure_refusals_by_species": {
            species: {
                segment: {
                    "status": "refused",
                    "reason": "wall_saturation_pressure_out_of_domain",
                    "output_status": "status_bearing",
                    "wall_temperature_K": 1800.0,
                    "wall_saturation_pressure_pa": None,
                }
            }
        }
    }


def _fake_sim(
    wall: dict[tuple[str, str], float],
    notice: dict[str, object],
    *,
    delta_wall: dict[tuple[str, str], float] | None = None,
) -> SimpleNamespace:
    class _Ledger:
        def __init__(self, wall_deposit: dict[tuple[str, str], float]) -> None:
            self._accounts: dict[str, dict[str, float]] = {}
            for (segment, species), kg in wall_deposit.items():
                account = f"{PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX}{segment}"
                self._accounts.setdefault(account, {})[species] = kg

        def kg_by_account(self, account: str | None = None):
            if account is None:
                return {key: dict(value) for key, value in self._accounts.items()}
            return dict(self._accounts.get(str(account), {}))

        def project_account_kg(self, account: str) -> dict[str, float]:
            return {
                species: float(kg)
                for species, kg in self.kg_by_account(account).items()
                if float(kg) > 0.0
            }

        def projected_total_kg_by_account(self, account: str) -> float:
            return sum(self.project_account_kg(account).values())

        def total_kg_by_account(self, account: str) -> float:
            return sum(self.kg_by_account(account).values())

        def origin_atom_moles_by_account(self, account=None) -> dict[str, dict[str, dict[str, float]]]:
            # This wall-only fixture has no vented oxygen to partition by origin.
            return {}

        def unresolved_origin_atom_moles_by_account(self, account=None) -> dict[str, dict[str, float]]:
            return {}

    snapshot = HourSnapshot(
        hour=1,
        wall_deposit_by_segment_species_delta=dict(
            wall if delta_wall is None else delta_wall
        ),
    )
    model = SimpleNamespace(
        last_sticking_alpha_provenance_notice=notice,
        operating_history=(
            {"hour": 1, "pipe_segment_temperatures_C": {"hot_wall": 1100.0}},
        ),
        pipe_segments=(),
        condensation_temperatures_C={},
    )
    sim = SimpleNamespace(
        atom_ledger=_Ledger(wall),
        record=SimpleNamespace(snapshots=(snapshot,)),
        condensation_model=model,
        train=SimpleNamespace(stages=()),
    )
    sim._unspent_additive_reagents_kg = lambda: {}
    sim._consumed_additive_reagents_kg = lambda: {}
    return sim


def _materials_with_stage_alpha(
    stage_number: int,
    species: str,
    entry: dict[str, object],
) -> dict[str, object]:
    materials = copy.deepcopy(condensation_module.MATERIALS_DATA)
    stage_config = materials["stages"][stage_number]
    stage_config["alpha_s_by_species"][species] = dict(entry)
    return materials


def _materials_with_wall_alpha(
    species: str,
    entry: dict[str, object],
) -> dict[str, object]:
    materials = copy.deepcopy(condensation_module.MATERIALS_DATA)
    materials["wall_surfaces"]["interstage_duct"]["alpha_s_by_species"][
        species
    ] = dict(entry)
    for liner_config in materials["liner_materials"].values():
        alpha_by_species = liner_config.get("alpha_s_by_species")
        if isinstance(alpha_by_species, dict):
            alpha_by_species[species] = None
    return materials


def _materials_with_liner_alpha(
    liner_material: str,
    species: str,
    entry: dict[str, object],
) -> dict[str, object]:
    materials = copy.deepcopy(condensation_module.MATERIALS_DATA)
    materials["liner_materials"][liner_material]["alpha_s_by_species"][
        species
    ] = dict(entry)
    return materials


def test_fused_silica_sio_stage_and_liner_share_uncertified_proxy() -> None:
    materials = condensation_module.MATERIALS_DATA
    owner_map = materials["fused_silica_alpha_s_by_species"]
    owner_entry = owner_map["SiO"]
    assert materials["stages"][3]["alpha_s_by_species"] == owner_map
    assert (
        materials["liner_materials"]["fused_silica_baffles"][
            "alpha_s_by_species"
        ]
        == owner_map
    )

    stage = next(
        stage
        for stage in CondensationTrain.create_default().stages
        if stage.stage_number == 3
    )
    temperature_K = condensation_module._stage_midpoint_temperature_K(stage)
    stage_record = condensation_module._stage_alpha_record(
        stage,
        "SiO",
        T_K=temperature_K,
    )
    sidecar_record = condensation_module._sidecar_alpha_record(
        "SiO",
        T_K=temperature_K,
    )

    assert stage_record["alpha_s"] == sidecar_record["alpha_s"]
    assert stage_record["value_ref"] == sidecar_record["value_ref"]
    assert stage_record["source_class"] == owner_entry["source_class"]
    assert stage_record["citation_status"] == "UNCERTIFIED"
    assert stage_record["output_status"] == "status_bearing"
    assert stage_record["uncertainty_flag"] == owner_entry["uncertainty_flag"]

    liner_record = condensation_module._wall_alpha_record(
        "SiO",
        segment=SimpleNamespace(
            name="stage_2_to_stage_3",
            liner_material="fused_silica_baffles",
            wall_temperature_C=stage.temp_range_C[0],
        ),
        T_K=temperature_K,
    )
    assert liner_record["alpha_s"] == stage_record["alpha_s"]
    assert liner_record["source_class"] == owner_entry["source_class"]
    assert liner_record["citation_status"] == "UNCERTIFIED"
    assert liner_record["output_status"] == "status_bearing"
    assert liner_record["uncertainty_flag"] == owner_entry["uncertainty_flag"]

    route, _ = _route_wall_deposit_authority(
        "SiO", wall_temperature_C=1700.0, stage3_route="through"
    )
    route_provenance = route.sticking_alpha_provenance_notice[
        "alpha_s_provenance_by_species"
    ]["SiO"]
    for surface in ("stage_3", "stage_2_to_stage_3"):
        assert route_provenance[surface]["uncertainty_flag"] == (
            owner_entry["uncertainty_flag"]
        )


@pytest.mark.parametrize("temperature_K", [1200.0, 1523.15])
@pytest.mark.parametrize("entrypoint", ["stage", "wall"])
@pytest.mark.parametrize(
    "invalid_case",
    [
        "missing_A",
        "nan_A",
        "negative_A",
        "zero_edge_hold",
        "high_edge_hold",
        "invalid_status",
    ],
)
def test_fe_condensation_edge_hold_refuses_invalid_explicit_material_specs(
    temperature_K: float,
    entrypoint: str,
    invalid_case: str,
) -> None:
    spec = copy.deepcopy(
        condensation_module.STICKING_DATA["species"]["Fe"]["condensation"][
            "value"
        ]
    )
    if invalid_case == "missing_A":
        del spec["A"]
    elif invalid_case == "nan_A":
        spec["A"] = float("nan")
    elif invalid_case == "negative_A":
        spec["A"] = -1.0
    elif invalid_case == "zero_edge_hold":
        spec["edge_hold_values"] = [0.0, 0.92]
    elif invalid_case == "high_edge_hold":
        spec["edge_hold_values"] = [0.83, 1.01]
    else:
        spec["status"] = "INVALID"
    entry = {
        "value": spec,
        "source": "test::explicit_fe_condensation_alpha",
        "source_class": "cited_pure_fe_condensation_kinetics",
        "status": "CITED",
        "output_status": "sourced_with_surface_proxy",
    }
    if entrypoint == "stage":
        materials = _materials_with_stage_alpha(1, "Fe", entry)
        with pytest.raises(ValueError):
            condensation_module._stage_alpha_record(
                CondensationTrain.create_default().stages[1],
                "Fe",
                materials,
                T_K=temperature_K,
            )
    else:
        materials = _materials_with_wall_alpha("Fe", entry)
        with pytest.raises(ValueError):
            condensation_module._wall_alpha_record(
                "Fe",
                materials,
                T_K=temperature_K,
            )


def test_fe_condensation_sidecar_loader_validates_nested_arrhenius_spec(
    tmp_path,
) -> None:
    raw = copy.deepcopy(condensation_module.STICKING_DATA)
    del raw["species"]["Fe"]["condensation"]["value"]["A"]
    path = tmp_path / "sticking.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ValueError):
        condensation_module._load_sticking_data(path)


def test_liner_wall_alpha_refuses_negative_declared_override() -> None:
    with pytest.raises(
        condensation_module.DepositionInputRefusal,
        match="wall_surface_state.alpha_s",
    ):
        condensation_module._wall_alpha_record(
            "Fe",
            T_K=1200.0,
            wall_surface_state={"alpha_s": -0.1, "P_eq_Pa": 0.0},
        )


def _analytical_value_ref_entry(source_class: str) -> dict[str, object]:
    return {
        "value_ref": (
            "data/literature/vacuum_pyrolysis_sticking.yaml::"
            "species.Fe.condensation.value"
        ),
        "citation_status": "CITED",
        "status": "sourced",
        "source_class": source_class,
        "source": "test::analytical_value_ref_alpha",
        "output_status": "sourced_with_surface_proxy",
    }


def _route_wall_deposit_authority(
    species: str,
    *,
    materials: dict[str, object] | None = None,
    wall_temperature_C: float = 900.0,
    stage3_route: str = "divert",
) -> tuple[object, dict[str, object]]:
    train = CondensationTrain.create_default()
    train.collection_route["stage3_route"] = stage3_route
    model = CondensationModel(
        train,
        wall_temperature_C=wall_temperature_C,
        materials=materials,
    )
    # These tests isolate sticking-alpha authority. Configure the direct route
    # without importing production's independently status-bearing geometry.
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={species: 1.0},
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        campaign_name="C0",
    )
    melt = MeltState()
    melt.temperature_C = 1700.0
    route = model.route(
        EvaporationFlux(
            species_kg_hr={species: 1.0},
            total_kg_hr=1.0,
            carrier_authority_by_species=_carrier_authority(species),
        ),
        melt,
    )
    authority = wall_deposit_sticking_authority_status(
        route.wall_deposit_by_segment_species,
        route.sticking_alpha_provenance_notice,
    )
    return route, authority


def _constraints(species: str) -> PhysicsConstraintSet:
    return PhysicsConstraintSet(
        allowable_wall_deposit_kg={
            ("hot_wall", species): ThresholdSpec(
                id=f"allowable_wall_deposit_kg.hot_wall.{species}",
                value=1.0,
                units="kg",
                source="engineering_envelope",
                source_ref="test profile coating capacity",
            )
        }
    )


def _coating_surfaces(
    species: str,
    notice: dict[str, object],
    *,
    kg: float = 0.05,
) -> dict[str, object]:
    notice = copy.deepcopy(notice)
    carrier_authority = notice.setdefault(
        "vapour_carrier_authority_by_species", {}
    )
    if isinstance(carrier_authority, dict):
        carrier_authority.setdefault(
            species, _carrier_authority(species)[species]
        )
    wall = {("hot_wall", species): kg}
    sim = _fake_sim(wall, notice)
    trace = PhysicsTrace.from_simulator(sim)
    coating = _constraints(species).coating(trace)
    fouling = _wall_fouling_report({species: kg}, alpha_notice=notice)
    product_summary = _coating_product_summary(
        SimpleNamespace(trace=trace, simulator=sim)
    )
    readout = _coating_readout(product_summary)
    record = SimpleNamespace(product_summary=product_summary)
    leaderboard_fields = _coating_leaderboard_fields((record,))
    leaderboard_row = _coating_leaderboard_row(record, leaderboard_fields)
    return {
        "trace": trace,
        "coating": coating,
        "fouling": fouling,
        "product_summary": product_summary,
        "readout": readout,
        "leaderboard_row": leaderboard_row,
    }


def _stale_coating_summary(
    species: str,
    *,
    cited: bool,
) -> dict[str, object]:
    wall = {"hot_wall": {species: 0.05}}
    return {
        "wall_deposit_kg_by_segment_species": wall,
        "wall_deposit_kg_by_zone_species": {"Hot": {species: 0.05}},
        "campaigns_to_resinter": 20.0,
        "coating_status": "available",
        "coating_authoritative": True,
        "coating_output_status": "authoritative",
        "coating_status_reason": "",
        "wall_deposit_sticking_authority": wall_deposit_sticking_authority_status(
            wall,
            _alpha_notice(species, cited=cited),
        ),
    }


def test_uncertified_deposited_alpha_status_reaches_all_coating_surfaces() -> None:
    notice = _alpha_notice("K", cited=False)

    surfaces = _coating_surfaces("K", notice)
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]
    leaderboard_row = surfaces["leaderboard_row"]

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status == "warning"
    assert coating.authoritative is False
    assert coating.output_status == "status_bearing"
    assert list(coating.status_payload["uncertified_alpha_species"]) == ["K"]
    assert "non-authoritative" in coating.detail

    assert fouling["status"] == "warning"
    assert fouling["authoritative_for_resinter"] is False
    assert fouling["verdict_authoritative"] is False
    assert fouling["verdict"] == "non-authoritative"
    assert fouling["nominal_verdict"] != "non-authoritative"

    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert readout["output_status"] == "status_bearing"
    assert "UNCERTIFIED" in readout["reason"]

    assert product_summary["coating_status"] == "warning"
    assert product_summary["coating_authoritative"] is False
    assert leaderboard_row["coating_status"] == "warning"
    assert leaderboard_row["coating_authoritative"] is False
    assert leaderboard_row["coating_output_status"] == "status_bearing"


def test_uncertified_stage_alpha_driving_wall_deposit_fails_closed() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 1.0,
                "status": "UNCERTIFIED",
                "output_status": "status_bearing",
                "source_class": "test_uncertified_stage_alpha",
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert "Fe" in authority["uncertified_alpha_species"]
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]
    assert provenance["stage_1"]["source_class"] == (
        "test_uncertified_stage_alpha"
    )


def test_stage_alpha_without_certification_status_fails_closed() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 1.0,
                "source_class": "test_missing_stage_alpha_certification",
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]["stage_1"]
    assert provenance["citation_status"] == "UNCERTIFIED"
    assert provenance["status"] == "UNCERTIFIED"
    assert provenance["output_status"] == "status_bearing"
    assert "CITED/UNCERTIFIED" in provenance["certification_status_reason"]


def test_internal_analytical_stage_alpha_cannot_certify_wall_deposit() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 1.0,
                "status": "CITED",
                "source_class": "internal-analytical",
                "source": "test::internal_analytical_alpha",
                "output_status": "sourced_with_surface_proxy",
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]["stage_1"]
    assert provenance["citation_status"] == "UNCERTIFIED"
    assert provenance["status"] == "UNCERTIFIED"
    assert provenance["output_status"] == "status_bearing"
    assert provenance["certification_status_reason"] == (
        "materials.yaml per-stage alpha_s source_class "
        "internal-analytical cannot certify"
    )


@pytest.mark.parametrize(
    "source_class_variant",
    (
        " internal-analytical",
        "internal-analytical ",
        " INTERNAL-ANALYTICAL ",
        "Internal-Analytical",
    ),
)
def test_internal_analytical_stage_alpha_variants_cannot_certify(
    source_class_variant: str,
) -> None:
    # F0 fail-open caught by cert-gate review 2026-06-30: source_class was
    # compared raw (unlike the .upper()-normalized status), so whitespace/case
    # variants of 'internal-analytical' with citation_status CITED certified as
    # authoritative wall-deposit alpha. They must all be denied.
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 1.0,
                "status": "CITED",
                "source_class": source_class_variant,
                "source": "test::internal_analytical_variant",
                "output_status": "sourced_with_surface_proxy",
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]["stage_1"]
    assert provenance["citation_status"] == "UNCERTIFIED"


def test_uncertified_non_condensing_stage_alpha_fails_closed() -> None:
    # Regression for the codex-caught F0 fail-open (2026-06-27): a stage whose
    # alpha is 0.0 does NOT condense, yet it still drives the final wall deposit
    # by passing all its vapor downstream to the wall sink, so its (uncertified)
    # provenance must still demote the deposit. Pre-fold this returned
    # authoritative=True with no stage_1 provenance key.
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 0.0,
                "status": "UNCERTIFIED",
                "output_status": "status_bearing",
                "source_class": "test_uncertified_noncondensing_stage_alpha",
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert "Fe" in authority["uncertified_alpha_species"]
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]
    assert provenance["stage_1"]["source_class"] == (
        "test_uncertified_noncondensing_stage_alpha"
    )


def test_null_wall_liner_alpha_falls_back_to_grounded_sidecar() -> None:
    # D-class sibling (codex round-2 catch): an explicit null wall/liner alpha
    # entry must fall back to the grounded sidecar coefficient, NOT collapse to
    # 0.0 -- otherwise a null override silently zeroes the wall deposit. Mirrors
    # the stage-null fallback.
    route_default, _ = _route_wall_deposit_authority("Fe")
    default_dep = route_default.wall_deposit_by_species.get("Fe", 0.0)
    assert default_dep > 0.0

    materials = copy.deepcopy(condensation_module.MATERIALS_DATA)
    materials["liner_materials"]["fe_condenser_liner"][
        "alpha_s_by_species"
    ]["Fe"] = None
    route_null, _ = _route_wall_deposit_authority("Fe", materials=materials)
    null_dep = route_null.wall_deposit_by_species.get("Fe", 0.0)

    # null -> sidecar == the grounded default; pre-fix this collapsed to 0.0.
    assert null_dep == pytest.approx(default_dep)




def test_cited_fe_collector_inference_cannot_certify_wall_deposit() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        wall_temperature_C=1250.0,
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value_ref": (
                    "data/literature/vacuum_pyrolysis_sticking.yaml::"
                    "species.Fe.condensation.value"
                ),
            },
        ),
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    # wall_temperature_C sets the interstage wall, not the condenser's stage
    # setpoints. Stage 1 stays at the shipped 1100 C (1373.15 K), below
    # the Tachibana band; its production-resolved Arrhenius value is flagged
    # out of domain, and transfer to this collector remains an inference.
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    provenance = authority["alpha_s_provenance_by_species"]["Fe"]
    assert provenance["stage_1"]["citation_status"] == "CITED"
    assert "capture_budget" not in provenance
    assert provenance["stage_1"]["alpha_s_form"] == "arrhenius"
    assert provenance["stage_1"]["alpha_s_domain_status"] == "out_of_domain"
    assert provenance["stage_1"]["output_status"] == "status_bearing"


def test_out_of_domain_cited_fe_alpha_computes_but_marks_wall_non_authoritative(
) -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        wall_temperature_C=900.0,
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    records = [
        record
        for record in route.sticking_alpha_provenance_notice[
            "alpha_s_provenance_by_species"
        ]["Fe"].values()
        if isinstance(record, dict)
    ]
    assert records
    extrapolated = [
        record for record in records if record["alpha_s_extrapolated"] is True
    ]
    assert extrapolated
    assert all(record["output_status"] == "status_bearing" for record in extrapolated)
    assert authority["authoritative_for_deposit_mass"] is False
    # b1113 evaluates Fe on every stage. Stage 2 is inside the cited
    # domain and its record is status_bearing, which
    # _uncertified_alpha_record ranks as uncertified. That outranks
    # the out-of-domain code. Fe stays out of domain on the other stages.
    assert authority["code"] == WALL_STICKING_ALPHA_UNCERTIFIED_CODE
    assert authority["uncertified_alpha_species"] == ["Fe"]
    assert authority["out_of_domain_alpha_species"] == ["Fe"]


@pytest.mark.parametrize(
    'projection, expect_authoritative, expect_code, why',
    [
        (
            {},
            False,
            'wall_deposit_coverage_unknown',
            'absent projection: nothing was measured, so nothing may be certified',
        ),
        (
            {'Hot': {'SiO': 0.0}, 'Rest': {'SiO': 0.0}},
            True,
            'wall_deposit_sticking_alpha_provenance',
            'measured zero: a populated projection totalling zero is a PROVEN zero',
        ),
    ],
    ids=['absent_is_unknown', 'measured_zero_is_proven'],
)
def test_absent_wall_deposit_is_not_certified_but_measured_zero_is(
    projection,
    expect_authoritative,
    expect_code,
    why,
):
    """An unmeasured deposit must not certify as clean (b-296).

    deposited_species is derived POSITIVE-ONLY, so an absent projection and a
    measured zero both arrive at the empty-species branch as an empty tuple.
    That branch reported "every deposited species carries cited sticking
    provenance" and set authoritative=True -- vacuously true with no species,
    which let the system claim a furnace never needs re-sintering on a deposit
    that was never measured.

    Both halves matter and they pull in opposite directions.  Refusing the
    empty case outright would be wrong for a genuine clean run: a populated
    projection summing to zero is a proven zero, and the doctrine keeps proven
    zeros authoritative.  So the split is on whether the projection carries
    evidence at all, not on whether any species is positive.
    """
    status = wall_deposit_sticking_authority_status(projection)

    assert status['authoritative'] is expect_authoritative, why
    assert status['code'] == expect_code, why


def test_trace_projection_preserves_measured_zero() -> None:
    account = f"{PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX}hot_wall"

    class ZeroDepositLedger:
        def kg_by_account(self) -> dict[str, dict[str, float]]:
            return {account: {"SiO": 0.0}}

        def project_account_kg(self, requested: str) -> dict[str, float]:
            assert requested == account
            return {"SiO": 0.0}

    assert wall_deposit_by_segment_species_kg(ZeroDepositLedger()) == {
        ("hot_wall", "SiO"): 0.0,
    }


def test_zero_delta_preserves_optimizer_coating_authority() -> None:
    zero_projection = {("hot_wall", "SiO"): 0.0}
    trace = SimpleNamespace(
        snapshots=(HourSnapshot(hour=1),),
        wall_deposit_by_segment_species_delta=(zero_projection,),
        wall_deposit_sticking_authority=(
            wall_deposit_sticking_authority_status(zero_projection)
        ),
    )

    coating = _constraints("SiO").coating(trace)

    assert coating.feasible is True
    assert coating.authoritative is True
    assert coating.status == "available"
    assert coating.status_reason == ""
    assert coating.status_payload["code"] == (
        "wall_deposit_sticking_alpha_provenance"
    )


def test_runner_fouling_authority_receives_unfiltered_zero_projection() -> None:
    report = _wall_fouling_report(
        {species: 0.0 for species in ("SiO", "Na", "K", "Mg", "Fe")}
    )

    assert report["dominant_species"] == "none"
    assert report["wall_deposit_kg_per_campaign"] == 0.0
    assert report["campaigns_to_resinter"] == "infinite"
    assert report["authoritative_for_resinter"] is True
    assert report["status_reason"] == ""
    assert report["sticking_alpha_authority"]["code"] == (
        "wall_deposit_sticking_alpha_provenance"
    )


def test_runner_wall_pressure_refusal_without_recorded_deposit_has_no_totals():
    report = _wall_fouling_report(
        {},
        alpha_notice=_wall_pressure_refusal_notice(),
    )

    assert report["sticking_alpha_authority"]["code"] == (
        "wall_deposit_saturation_pressure_refused"
    )
    assert report["authoritative_for_resinter"] is False
    assert report["dominant_species_wall_deposit_kg"] is None
    assert report["wall_deposit_kg_per_campaign"] is None
    assert report["campaigns_to_resinter"] is None
    assert report["aggregate_campaigns_to_resinter"] is None
    assert report["nominal_verdict"] is None


def test_runner_lifespan_report_propagates_empty_deposit_refusal() -> None:
    authority = wall_deposit_sticking_authority_status(
        {},
        _wall_pressure_refusal_notice(),
    )

    report = _wall_fouling_lifespan_report(
        per_campaign_by_segment_species_kg={},
        existing_by_segment_species_kg={},
        authority=authority,
    )

    assert report["wall_deposit_kg_per_campaign"] is None
    assert report["campaigns_to_resinter"] is None
    assert report["nominal_verdict"] is None
    assert report["authoritative_for_resinter"] is False
    assert report["refusal"]["reason"] == authority["message"]
    assert report["refusal"]["authority"] == authority
    assert report["refusal"]["count"] == 1


def test_web_coating_readout_preserves_empty_deposit_refusal_details() -> None:
    authority = wall_deposit_sticking_authority_status(
        {},
        _wall_pressure_refusal_notice(),
    )

    readout = _coating_readout(
        {
            "wall_deposit_kg_by_segment_species": {},
            "campaigns_to_resinter": None,
            "wall_deposit_sticking_authority": authority,
            "coating_authoritative": False,
            "coating_status_reason": authority["message"],
        }
    )

    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert readout["reason"] == (
        authority["message"] + " (status-bearing refusals: 1)"
    )
    assert readout["status_bearing_refusal_count"] == 1
    assert readout["refusal"]["reason"] == authority["message"]
    assert readout["refusal"]["authority"] == authority
    assert readout["refusal"]["count"] == 1


def test_positive_wall_deposit_still_reaches_the_species_bearing_branch():
    """The b-296 split must not swallow the case it was never about.

    A positive deposit has to keep flowing into the per-species authority
    logic rather than being answered by either empty-projection branch, so
    this pins that its verdict is still derived from species evidence.
    """
    status = wall_deposit_sticking_authority_status({'Hot': {'SiO': 1.5}})

    assert status['code'] != 'wall_deposit_coverage_unknown'
    assert tuple(status['deposited_species']) == ('SiO',)


@pytest.mark.parametrize(
    ("temperature_K", "in_range"),
    ((1523.15, True), (1633.1, False)),
)
def test_fe_collector_inference_is_non_authoritative_inside_and_above_band(
    temperature_K: float,
    in_range: bool,
) -> None:
    record = condensation_module._alpha_record(
        species="Fe",
        entry={
            "value_ref": (
                "data/literature/vacuum_pyrolysis_sticking.yaml::"
                "species.Fe.condensation.value"
            )
        },
        source="test::Fe",
        T_K=temperature_K,
    )
    notice = {
        "alpha_s_provenance_by_species": {
            "Fe": {"hot_wall": record}
        },
        "vapour_carrier_authority_by_species": _carrier_authority("Fe"),
    }

    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Fe": 0.1}},
        notice,
    )

    assert authority["authoritative_for_deposit_mass"] is False
    assert record["citation_status"] == "CITED"
    if in_range:
        assert record["alpha_s_domain_status"] == "in_domain"
        assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    else:
        assert record["alpha_s_domain_status"] == "out_of_domain"
        assert authority["code"] == "wall_deposit_sticking_alpha_out_of_domain"


def test_later_no_deposit_route_cannot_erase_prior_out_of_domain_authority(
) -> None:
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    flux = EvaporationFlux(
        species_kg_hr={"Fe": 1.0},
        total_kg_hr=1.0,
        carrier_authority_by_species=_carrier_authority("Fe"),
    )
    first = model.route(flux, MeltState(temperature_C=1700.0))
    assert first.wall_deposit_by_species["Fe"] > 0.0

    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        wall_temperature_C=2000.0,
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    second = model.route(flux, MeltState(temperature_C=1700.0))
    cumulative = wall_deposit_sticking_authority_status(
        first.wall_deposit_by_segment_species,
        second.sticking_alpha_provenance_notice,
    )

    assert second.wall_deposit_by_species.get("Fe", 0.0) == pytest.approx(0.0)
    assert cumulative["authoritative_for_deposit_mass"] is False
    # The later notice still carries the in-domain status-bearing stage-2
    # record, so the fold stays uncertified. It does not become authoritative.
    assert cumulative["code"] == WALL_STICKING_ALPHA_UNCERTIFIED_CODE
    assert cumulative["uncertified_alpha_species"] == ["Fe"]
    assert cumulative["out_of_domain_alpha_species"] == ["Fe"]


@pytest.mark.parametrize(
    ("first_status", "second_status", "expected_status"),
    (
        ("status_bearing", "refused", "refused"),
        ("refused", "status_bearing", "refused"),
        ("status_bearing", "proven_zero", "proven_zero"),
        ("proven_zero", "authoritative", "proven_zero"),
    ),
)
def test_cumulative_carrier_authority_preserves_worst_status(
    first_status: str,
    second_status: str,
    expected_status: str,
) -> None:
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    for status in (first_status, second_status):
        model.route(
            EvaporationFlux(
                species_kg_hr={"Fe": 1.0},
                total_kg_hr=1.0,
                carrier_authority_by_species=_carrier_authority(
                    "Fe",
                    status=status,
                ),
            ),
            MeltState(temperature_C=1700.0),
        )

    carrier = model.last_sticking_alpha_provenance_notice[
        "vapour_carrier_authority_by_species"
    ]["Fe"]
    assert vapour_carrier_authority_status(
        carrier,
        expected_species_id="Fe",
    ) == expected_status


def test_returned_authority_notice_cannot_mutate_model_history() -> None:
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    model.stage_area_geometry_provenance_notice = {"areas": {"Fe": 1.0}}
    carriers = _carrier_authority("Fe")
    route = model.route(
        EvaporationFlux(
            species_kg_hr={"Fe": 1.0},
            total_kg_hr=1.0,
            carrier_authority_by_species=carriers,
        ),
        MeltState(temperature_C=1700.0),
    )

    model.stage_area_geometry_provenance_notice["areas"]["Fe"] = 2.0
    route.sticking_alpha_provenance_notice["surface_geometry_provenance"]["areas"]["Fe"] = 3.0
    stored = model.last_sticking_alpha_provenance_notice
    assert stored["surface_geometry_provenance"]["areas"]["Fe"] == 1.0
    stored["surface_geometry_provenance"]["areas"]["Fe"] = 4.0
    history = model.operating_history[-1]["wall_sticking_alpha_provenance_notice"]
    assert history["surface_geometry_provenance"]["areas"]["Fe"] == 1.0
    route.carrier_authority_by_species["Fe"]["pressure"]["kind"] = "tampered"
    assert carriers["Fe"]["pressure"]["kind"] == "value"
    assert route.condensation_authority_by_species["Fe"]["carrier_authority"]["pressure"]["kind"] == "value"

    returned_record = route.sticking_alpha_provenance_notice[
        "vapour_carrier_authority_by_species"
    ]["Fe"]
    returned_record["pressure"]["kind"] = "tampered"

    stored_record = model.last_sticking_alpha_provenance_notice[
        "vapour_carrier_authority_by_species"
    ]["Fe"]
    assert stored_record["pressure"]["kind"] == "value"
    returned_transport = route.transport_parameter_notice[
        "by_species"
    ]["Fe"]["rows"]["Fe"]
    returned_transport["status"] = "tampered"
    assert model.last_transport_parameter_notice[
        "by_species"
    ]["Fe"]["rows"]["Fe"]["status"] != "tampered"


def test_status_bearing_carrier_keeps_mass_but_cannot_certify_wall_deposit(
) -> None:
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=1476.85,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    route = model.route(
        EvaporationFlux(
            species_kg_hr={"Fe": 1.0},
            total_kg_hr=1.0,
            carrier_authority_by_species=_carrier_authority(
                "Fe", status="status_bearing"
            ),
        ),
        MeltState(temperature_C=1700.0),
    )
    authority = wall_deposit_sticking_authority_status(
        route.wall_deposit_by_segment_species,
        route.sticking_alpha_provenance_notice,
    )

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert route.remaining_by_species["Fe"] < 1.0
    assert route.condensation_authority_by_species["Fe"]["status"] == (
        "status_bearing"
    )
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_vapour_carrier_non_authoritative"
    assert authority["non_authoritative_carrier_species"] == ["Fe"]


def test_malformed_carrier_missing_effective_activity_cannot_certify_deposit(
) -> None:
    notice = _alpha_notice("Fe", cited=True)
    notice["vapour_carrier_authority_by_species"]["Fe"].pop(
        "is_flux_active"
    )

    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Fe": 0.1}},
        notice,
    )

    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_vapour_carrier_non_authoritative"
    assert authority["non_authoritative_carrier_species"] == ["Fe"]


def test_miskeyed_carrier_record_cannot_certify_another_species() -> None:
    notice = _alpha_notice("Fe", cited=True)
    notice["vapour_carrier_authority_by_species"]["Fe"]["species_id"] = "Na"

    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Fe": 0.1}},
        notice,
    )

    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["non_authoritative_carrier_species"] == ["Fe"]


def test_reactive_wall_products_inherit_input_carrier_authority() -> None:
    notice = _alpha_notice("SiO", cited=True)
    notice["vapour_carrier_lineage_by_deposited_species"] = {
        "Si": "SiO",
        "SiO2": "SiO",
    }

    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Si": 0.02, "SiO2": 0.03}},
        notice,
    )

    assert authority["missing_carrier_authority_species"] == []
    assert authority["non_authoritative_carrier_species"] == []
    assert authority["authoritative_for_deposit_mass"] is True
    assert authority["vapour_carrier_lineage_by_deposited_species"] == {
        "Si": "SiO",
        "SiO2": "SiO",
    }


@pytest.mark.parametrize(
    ("carrier_status", "expected_status", "expected_reason"),
    (
        ("refused", "refused", "upstream_vapour_carrier_refused"),
        (
            "proven_zero",
            "proven_zero",
            "positive_mass_conflicts_with_upstream_proven_zero",
        ),
    ),
)
def test_non_debiting_carrier_states_remain_distinct_and_mass_explicit(
    carrier_status: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=1476.85,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    route = model.route(
        EvaporationFlux(
            species_kg_hr={"Fe": 1.0},
            total_kg_hr=1.0,
            carrier_authority_by_species=_carrier_authority(
                "Fe", status=carrier_status
            ),
        ),
        MeltState(temperature_C=1700.0),
    )

    assert route.wall_deposit_by_species == {}
    assert route.remaining_by_species == {"Fe": 0.0}
    assert route.retained_in_source_by_species == {"Fe": 1.0}
    refusal = route.condensation_refusals_by_species["Fe"]
    assert refusal["upstream_authority_status"] == expected_status
    assert refusal["reason"] == expected_reason
    assert refusal["input_mass_kg_hr"] == pytest.approx(1.0)
    assert refusal["remaining_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["retained_in_source_mass_kg_hr"] == pytest.approx(1.0)
    assert refusal["mass_closure_error_kg_hr"] == pytest.approx(0.0)
    wall_authority = wall_deposit_sticking_authority_status(
        {},
        route.sticking_alpha_provenance_notice,
    )
    assert wall_authority["authoritative_for_deposit_mass"] is False
    assert wall_authority[f"{carrier_status}_carrier_species"] == ["Fe"]


@pytest.mark.parametrize(
    ("materials_case", "provenance_key", "reason_label"),
    (
        ("stage", "stage_1", "materials.yaml per-stage alpha_s"),
        ("wall", "stage_0_to_stage_1", "materials.yaml wall alpha_s"),
        ("liner", "stage_0_to_stage_1", "materials.yaml liner alpha_s"),
    ),
)
@pytest.mark.parametrize(
    "source_class_variant",
    ("stub", "internal_analytical", "internal-analytical"),
)
def test_analytical_value_ref_material_alpha_cannot_certify_wall_deposit(
    materials_case: str,
    provenance_key: str,
    reason_label: str,
    source_class_variant: str,
) -> None:
    entry = _analytical_value_ref_entry(source_class_variant)
    if materials_case == "stage":
        materials = _materials_with_stage_alpha(1, "Fe", entry)
    elif materials_case == "wall":
        materials = _materials_with_wall_alpha("Fe", entry)
    else:
        materials = _materials_with_liner_alpha(
            "fe_condenser_liner",
            "Fe",
            entry,
        )

    route, authority = _route_wall_deposit_authority("Fe", materials=materials)

    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    record = authority["alpha_s_provenance_by_species"]["Fe"][provenance_key]
    assert record["citation_status"] == "UNCERTIFIED"
    assert record["status"] == "UNCERTIFIED"
    assert record["output_status"] == "status_bearing"
    assert record["source_class"] == source_class_variant
    assert reason_label in record["certification_status_reason"]
    assert "cannot certify" in record["certification_status_reason"]


def test_zero_deposit_stage_alpha_status_remains_non_authoritative() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        materials=_materials_with_stage_alpha(
            1,
            "Fe",
            {
                "value": 1.0,
                "status": "UNCERTIFIED",
                "output_status": "status_bearing",
                "source_class": "test_uncertified_stage_alpha",
            },
        ),
        wall_temperature_C=2000.0,
    )

    assert route.wall_deposit_by_species.get("Fe", 0.0) == pytest.approx(0.0)
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert authority["uncertified_alpha_species"] == ["Fe"]
    assert authority["out_of_domain_alpha_species"] == ["Fe"]
    assert authority["deposited_species"] == []


def test_zero_deposit_out_of_domain_alpha_remains_non_authoritative() -> None:
    route, authority = _route_wall_deposit_authority(
        "Fe",
        wall_temperature_C=2000.0,
    )

    assert route.wall_deposit_by_species.get("Fe", 0.0) == pytest.approx(0.0)
    assert authority["authoritative_for_deposit_mass"] is False
    # Same fold as the depositing route: the in-domain status-bearing
    # stage-2 record keeps the code uncertified when nothing deposits.
    assert authority["code"] == WALL_STICKING_ALPHA_UNCERTIFIED_CODE
    assert authority["uncertified_alpha_species"] == ["Fe"]
    assert authority["out_of_domain_alpha_species"] == ["Fe"]
    assert authority["deposited_species"] == []


def test_out_of_domain_wall_psat_extrapolation_is_status_bearing() -> None:
    magnesium_vapor = condensation_module._species_vapor_data(
        "Mg",
        vapor_pressure_data=condensation_module.VAPOR_PRESSURE_DATA,
    )
    certified_range_K = magnesium_vapor["pure_component_antoine"][
        "source_certified_range_K"
    ]
    # The midpoint stays inside Mg's total certified data rail while exceeding
    # the pure-component range required by the wall-saturation consumer.
    wall_temperature_K = (
        float(certified_range_K[1])
        + float(magnesium_vapor["total_source_certified_range_K"][1])
    ) / 2.0
    assert wall_temperature_K > float(certified_range_K[1])
    assert wall_temperature_K <= float(
        magnesium_vapor["total_source_certified_range_K"][1]
    )

    route, authority = _route_wall_deposit_authority(
        "Mg",
        wall_temperature_C=(
            wall_temperature_K - condensation_module.CELSIUS_TO_KELVIN_OFFSET
        ),
    )

    # b24e17095 predicts and flags this finite out-of-range wall Antoine
    # value. The same temperature is an extrapolation, not a refusal, in
    # test_wall_deposit_query_reports_out_of_domain_antoine_prediction.
    assert route.wall_deposit_by_species.get("Mg", 0.0) == pytest.approx(0.0)
    assert (
        "wall_saturation_pressure_refusals_by_species"
        not in route.sticking_alpha_provenance_notice
    )
    extrapolation = route.sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]["Mg"]["stage_0_to_stage_1"]
    assert extrapolation["status"] == "extrapolated"
    assert extrapolation["authority_level"] == "extrapolated"
    assert extrapolation["temperature_K"] == pytest.approx(wall_temperature_K)
    assert extrapolation["valid_range_K"] == list(certified_range_K)
    assert any(
        "metal_vapor_pressure_out_of_source_certified_range: species=Mg"
        in warning
        for warning in route.antoine_extrapolation_warnings
    )

    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["output_status"] == "status_bearing"
    assert authority["code"] == "wall_deposit_sticking_alpha_out_of_domain"
    assert authority["out_of_domain_alpha_species"] == ["Mg"]
    fouling = _wall_fouling_report(
        route.wall_deposit_by_species,
        alpha_notice=route.sticking_alpha_provenance_notice,
    )
    assert fouling["output_status"] == "status_bearing"
    assert fouling["verdict_authoritative"] is False
    assert fouling["verdict"] == "non-authoritative"


def test_wall_psat_extrapolation_survives_a_later_non_refusing_route() -> None:
    magnesium_vapor = condensation_module._species_vapor_data(
        "Mg",
        vapor_pressure_data=condensation_module.VAPOR_PRESSURE_DATA,
    )
    pure_range_K = magnesium_vapor["pure_component_antoine"][
        "source_certified_range_K"
    ]
    wall_temperature_K = (
        float(pure_range_K[1])
        + float(magnesium_vapor["total_source_certified_range_K"][1])
    ) / 2.0
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=(
            wall_temperature_K - condensation_module.CELSIUS_TO_KELVIN_OFFSET
        ),
    )
    melt = MeltState()
    melt.temperature_C = 1700.0
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Mg": 1.0},
        campaign_name="C0",
    )

    first = model.route(
        EvaporationFlux(species_kg_hr={"Mg": 1.0}, total_kg_hr=1.0),
        melt,
    )
    model.configure_operating_conditions(
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        campaign_name="C0",
    )
    second = model.route(
        EvaporationFlux(species_kg_hr={"Fe": 1.0}, total_kg_hr=1.0),
        melt,
    )

    assert "Mg" in first.sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]
    assert not any(
        bool(rate_diagnostic.get("wall_saturation_pressure_refused", False))
        for by_species in model.last_wall_deposition_rate_shadow_candidate.values()
        for rate_diagnostic in by_species.values()
    )
    final_notice = model.last_sticking_alpha_provenance_notice
    assert "Mg" in final_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]
    assert "Mg" in second.sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]

    final_wall = {
        (segment, species): kg
        for segment, by_species in second.wall_deposit_by_segment_species.items()
        for species, kg in by_species.items()
    }
    trace = PhysicsTrace.from_simulator(_fake_sim(final_wall, final_notice))
    assert trace.wall_deposit_sticking_authority[
        "authoritative_for_deposit_mass"
    ] is False
    fouling = _wall_fouling_report(
        second.wall_deposit_by_species,
        wall_deposit_by_segment_species=second.wall_deposit_by_segment_species,
        alpha_notice=final_notice,
    )
    assert fouling["output_status"] == "status_bearing"
    assert fouling["verdict_authoritative"] is False

    model.reset_run_sticking_authority()
    assert model.last_sticking_alpha_provenance_notice == {}


@pytest.mark.parametrize(
    ("alpha_notice", "alpha_code"),
    (
        (
            _alpha_notice("Fe", cited=False),
            "wall_deposit_sticking_alpha_uncertified",
        ),
        (
            _missing_record_notice("Fe"),
            "wall_deposit_sticking_alpha_provenance_missing",
        ),
    ),
)
def test_wall_psat_refusal_reports_concurrent_alpha_authority_codes(
    alpha_notice: dict[str, object],
    alpha_code: str,
) -> None:
    notice = copy.deepcopy(alpha_notice)
    notice.update(_wall_pressure_refusal_notice())

    authority = wall_deposit_sticking_authority_status(
        {("hot_wall", "Fe"): 0.05},
        notice,
    )

    assert authority["code"] == "wall_deposit_saturation_pressure_refused"
    assert set(authority["codes"]) == {
        "wall_deposit_saturation_pressure_refused",
        alpha_code,
    }
    assert authority["uncertified_alpha_species"] == ["Fe"]
    assert authority["status_bearing_alpha_count"] == 1
    assert authority["status_bearing_refusal_count"] == 1


def test_zero_deposit_refusal_reaches_product_web_and_leaderboard_surfaces() -> None:
    surfaces = _coating_surfaces(
        "Mg",
        _wall_pressure_refusal_notice(),
        kg=0.0,
    )

    trace_authority = surfaces["trace"].wall_deposit_sticking_authority
    assert trace_authority["authoritative_for_coating"] is False
    assert surfaces["product_summary"]["coating_authoritative"] is False
    assert surfaces["product_summary"]["coating_status"] == "unavailable"
    assert surfaces["readout"]["authoritative"] is False
    assert surfaces["readout"]["output_status"] == "status_bearing"
    assert surfaces["leaderboard_row"]["coating_authoritative"] is False
    assert surfaces["leaderboard_row"]["coating_output_status"] == "status_bearing"


def test_missing_output_status_is_status_bearing_for_deposited_alpha() -> None:
    surfaces = _coating_surfaces("K", _sourced_missing_output_notice("K"))
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]

    assert coating.status == "warning"
    assert coating.authoritative is False
    assert coating.status_payload["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert fouling["status"] == "warning"
    assert fouling["authoritative_for_resinter"] is False
    assert product_summary["coating_status"] == "warning"
    assert product_summary["coating_authoritative"] is False
    assert readout["status"] == "warning"
    assert readout["authoritative"] is False


@pytest.mark.parametrize(
    ("notice", "reason_fragment"),
    (
        (_missing_record_notice("K"), "provenance is missing"),
        (_alpha_notice("SiO", cited=True), "provenance is missing"),
    ),
)
def test_missing_or_wrong_species_alpha_status_reaches_all_coating_surfaces(
    notice: dict[str, object],
    reason_fragment: str,
) -> None:
    surfaces = _coating_surfaces("K", notice)
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]
    leaderboard_row = surfaces["leaderboard_row"]

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status == "warning"
    assert coating.authoritative is False
    assert coating.output_status == "status_bearing"
    assert coating.status_payload["code"] == (
        "wall_deposit_sticking_alpha_provenance_missing"
    )
    assert list(coating.status_payload["uncertified_alpha_species"]) == ["K"]
    assert reason_fragment in coating.status_reason

    assert fouling["status"] == "warning"
    assert fouling["authoritative_for_resinter"] is False
    assert fouling["verdict_authoritative"] is False
    assert fouling["verdict"] == "non-authoritative"
    assert fouling["nominal_verdict"] != "non-authoritative"

    assert product_summary["coating_status"] == "warning"
    assert product_summary["coating_authoritative"] is False
    assert product_summary["coating_output_status"] == "status_bearing"
    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert reason_fragment in readout["reason"]
    assert leaderboard_row["coating_status"] == "warning"
    assert leaderboard_row["coating_authoritative"] is False
    assert leaderboard_row["coating_output_status"] == "status_bearing"


def test_zero_deposit_uncertified_alpha_status_remains_non_authoritative() -> None:
    notice = _alpha_notice("K", cited=False)

    surfaces = _coating_surfaces("K", notice, kg=0.0)
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]
    leaderboard_row = surfaces["leaderboard_row"]

    assert coating.status == "warning"
    assert coating.authoritative is False
    assert fouling["status"] == "warning"
    assert fouling["authoritative_for_resinter"] is False
    assert product_summary["coating_status"] == "warning"
    assert product_summary["coating_authoritative"] is False
    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert leaderboard_row["coating_status"] == "warning"
    assert leaderboard_row["coating_authoritative"] is False


def test_web_positive_deposit_without_authority_defaults_non_authoritative() -> None:
    readout = _coating_readout(
        {
            "wall_deposit_kg_by_segment_species": {
                "hot_wall": {"K": 0.05},
            },
            "campaigns_to_resinter": 20.0,
        }
    )
    zero_readout = _coating_readout(
        {
            "wall_deposit_kg_by_segment_species": {
                "hot_wall": {"K": 0.0},
            },
            "campaigns_to_resinter": "infinite",
        }
    )

    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert readout["output_status"] == "status_bearing"
    assert "authority missing" in readout["reason"]
    assert zero_readout["status"] == "available"
    assert zero_readout["authoritative"] is True


def test_web_zero_deposit_reclassifies_status_bearing_authority_evidence(
) -> None:
    notice = _alpha_notice("Fe", cited=True)
    notice["vapour_carrier_authority_by_species"] = _carrier_authority(
        "Fe", status="status_bearing"
    )
    readout = _coating_readout({
        "wall_deposit_kg_by_segment_species": {"hot_wall": {"Fe": 0.0}},
        "campaigns_to_resinter": "infinite",
        "coating_authoritative": True,
        "wall_deposit_sticking_authority": notice,
    })

    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert readout["output_status"] == "status_bearing"


def test_web_wall_alias_selection_prefers_nonempty_and_rejects_conflict(
) -> None:
    notice = _alpha_notice("Fe", cited=True)
    nonempty_after_empty = _coating_readout({
        "wall_deposit_kg_by_segment_species": {},
        "wall_deposit_kg_by_zone_species": {"hot_wall": {"Fe": 0.25}},
        "campaigns_to_resinter": 5.0,
        "wall_deposit_sticking_authority": notice,
    })
    conflicting = _coating_readout({
        "wall_deposit_kg_by_segment_species": {"hot_wall": {"Fe": 0.25}},
        "wall_deposit_kg_by_zone_species": {"hot_wall": {"Fe": 0.5}},
        "campaigns_to_resinter": 5.0,
        "wall_deposit_sticking_authority": notice,
    })

    assert nonempty_after_empty["total_kg"] == pytest.approx(0.25)
    assert nonempty_after_empty["authoritative"] is True
    assert conflicting["status"] == "warning"
    assert conflicting["authoritative"] is False
    assert "aliases contain conflicting" in conflicting["reason"]


def test_web_readout_provenance_overrides_stale_true_summary_bool() -> None:
    readout = _coating_readout(_stale_coating_summary("K", cited=False))

    assert readout["status"] == "warning"
    assert readout["authoritative"] is False
    assert readout["output_status"] == "status_bearing"


def test_grounded_true_coating_authority_is_not_demoted() -> None:
    readout = _coating_readout(_stale_coating_summary("Fe", cited=True))

    assert readout["status"] == "available"
    assert readout["authoritative"] is True


def test_leaderboard_provenance_overrides_stale_true_summary_bool() -> None:
    record = SimpleNamespace(product_summary=_stale_coating_summary("K", cited=False))
    leaderboard_fields = _coating_leaderboard_fields((record,))
    row = _coating_leaderboard_row(record, leaderboard_fields)

    assert row["coating_status"] == "warning"
    assert row["coating_authoritative"] is False
    assert row["coating_output_status"] == "status_bearing"


def test_study_record_product_summary_provenance_overrides_stale_true_bool() -> None:
    reference = SimpleNamespace(product_summary=_stale_coating_summary("K", cited=False), trace={})
    summary = _product_summary_mapping(reference)

    assert summary["coating_status"] == "warning"
    assert summary["coating_authoritative"] is False
    assert summary["coating_output_status"] == "status_bearing"


@pytest.mark.parametrize("species", ("Fe", "SiO", "Mg", "Na"))
def test_cited_deposited_alpha_status_stays_authoritative(species: str) -> None:
    notice = _alpha_notice(species, cited=True)

    surfaces = _coating_surfaces(species, notice)
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]
    leaderboard_row = surfaces["leaderboard_row"]

    assert coating.status == "available"
    assert coating.authoritative is True
    assert list(coating.status_payload["uncertified_alpha_species"]) == []
    assert "non-authoritative" not in coating.detail

    assert fouling["status"] == "available"
    assert fouling["authoritative_for_resinter"] is True
    assert fouling["verdict_authoritative"] is True
    assert fouling["verdict"] != "non-authoritative"

    assert readout["status"] == "available"
    assert readout["authoritative"] is True
    assert product_summary["coating_status"] == "available"
    assert product_summary["coating_authoritative"] is True
    assert leaderboard_row["coating_status"] == "available"
    assert leaderboard_row["coating_authoritative"] is True


def test_cited_cumulative_authority_subset_deposit_stays_authoritative() -> None:
    notice = _alpha_notice("Fe", cited=True)
    notice["alpha_s_provenance_by_species"].update(
        _alpha_notice("Mg", cited=True)["alpha_s_provenance_by_species"]
    )
    notice["vapour_carrier_authority_by_species"].update(
        _carrier_authority("Mg")
    )
    sim = _fake_sim(
        {("hot_wall", "Fe"): 0.05, ("hot_wall", "Mg"): 0.02},
        notice,
        delta_wall={("hot_wall", "Fe"): 0.05},
    )
    trace = PhysicsTrace.from_simulator(sim)

    coating = _constraints("Fe").coating(trace)
    product_summary = _coating_product_summary(
        SimpleNamespace(trace=trace, simulator=sim)
    )

    assert product_summary["coating_authoritative"] is True
    assert coating.authoritative == product_summary["coating_authoritative"]
    assert coating.status == product_summary["coating_status"] == "available"


def test_forged_precomputed_authority_without_grounding_fails_closed() -> None:
    forged = {
        "authoritative": True,
        "authoritative_for_deposit_mass": True,
        "authoritative_for_coating": True,
        "authoritative_for_resinter": True,
        "output_status": "authoritative",
        "deposited_species": ["K"],
        "uncertified_alpha_species": [],
        "alpha_s_provenance_by_species": {
            "K": {
                "hot_wall": {
                    "segment": "hot_wall",
                    "species": "K",
                    "citation_status": "CITED",
                    "status": "sourced",
                    "output_status": "sourced_with_surface_proxy",
                }
            }
        },
    }

    surfaces = _coating_surfaces("K", forged)
    coating = surfaces["coating"]
    product_summary = surfaces["product_summary"]
    readout = surfaces["readout"]

    assert coating.authoritative is False
    assert coating.status_payload["code"] == (
        "wall_deposit_sticking_alpha_provenance_missing"
    )
    assert product_summary["coating_authoritative"] is False
    assert readout["authoritative"] is False


def test_segment_deposit_without_matching_alpha_record_fails_closed() -> None:
    payload = wall_deposit_sticking_authority_status(
        {
            "hot_wall": {"Fe": 0.05},
            "cold_wall": {"Fe": 0.02},
        },
        _alpha_notice("Fe", cited=True),
    )

    assert payload["authoritative_for_coating"] is False
    assert payload["code"] == "wall_deposit_sticking_alpha_provenance_missing"
    assert payload["uncertified_alpha_species"] == ["Fe"]
    assert payload["missing_alpha_segment_species"] == [
        {"segment": "cold_wall", "species": "Fe"}
    ]


def test_cited_deposited_alpha_without_value_fails_closed() -> None:
    surfaces = _coating_surfaces("Fe", _cited_missing_alpha_notice("Fe"))
    coating = surfaces["coating"]
    fouling = surfaces["fouling"]
    product_summary = surfaces["product_summary"]

    assert coating.authoritative is False
    assert coating.status == "warning"
    assert coating.status_payload["code"] == (
        "wall_deposit_sticking_alpha_provenance_missing"
    )
    assert fouling["authoritative_for_resinter"] is False
    assert product_summary["coating_authoritative"] is False


def test_authority_payload_with_sets_is_pickle_and_json_safe() -> None:
    payload = wall_deposit_sticking_authority_status(
        {("hot_wall", "Fe"): 0.05},
        {
            "alpha_s_provenance_by_species": {
                "Fe": {
                    "hot_wall": {
                        "segment": "hot_wall",
                        "species": "Fe",
                        "alpha_s": 0.02,
                        "citation_status": "CITED",
                        "status": "sourced",
                        "output_status": "sourced_with_surface_proxy",
                        "tags": {"beta", "alpha"},
                        "frozen": frozenset({"delta", "gamma"}),
                    }
                }
            }
        },
    )

    pickle.loads(pickle.dumps(payload))
    json.dumps(payload, sort_keys=True)
    record = payload["alpha_s_provenance_by_species"]["Fe"]["hot_wall"]
    assert record["tags"] == ["alpha", "beta"]
    assert record["frozen"] == ["delta", "gamma"]


def test_unknown_wall_deposit_does_not_inherit_a_proven_zero_authority() -> None:
    """An UNKNOWN deposit must not render as a never-resinter claim.

    `_sum_nested_numbers` distinguishes three states, and the readout used to
    collapse two of them:

        {Hot:{}, Hottest:{}, Rest:{}} -> None   deposit UNKNOWN
        {Hot:{K: 0.0}}                -> 0.0    deposit PROVEN ZERO
        {Hot:{K: 0.05}}               -> 0.05   deposit POSITIVE

    Authority was `not positive_deposit`, which is True for BOTH None and 0.0.
    So a row with empty zone maps and no authority record claimed authority and
    printed "campaigns to resinter: infinite" under status `available` --
    absence of evidence becoming a never-resinter claim on the Mandate's own
    failure-mode #2 (furnace coating).

    BOTH halves are pinned here on purpose. Asserting only the unknown case
    would leave a future change free to "fix" it by refusing the proven zero
    too, which would destroy a legitimate measured result to silence a warning.
    """
    unknown = _coating_readout(
        {
            "wall_deposit_kg_by_zone_species": {"Hot": {}, "Hottest": {}, "Rest": {}},
            "campaigns_to_resinter": "infinite",
        }
    )
    assert unknown["authoritative"] is False
    assert unknown["status"] == "warning"
    assert "coverage unknown" in unknown["reason"]

    # A MEASURED zero is a real result and keeps its authority.
    proven_zero = _coating_readout(
        {
            "wall_deposit_kg_by_zone_species": {"Hot": {"K": 0.0}},
            "campaigns_to_resinter": "infinite",
        }
    )
    assert proven_zero["authoritative"] is True
    assert proven_zero["status"] == "available"

    # An explicit authority verdict still wins over the derived one.
    explicit = _coating_readout(
        {
            "wall_deposit_kg_by_zone_species": {"Hot": {}},
            "coating_authoritative": True,
            "campaigns_to_resinter": "infinite",
        }
    )
    assert explicit["authoritative"] is True


def test_measured_zero_alias_conflicts_with_a_positive_alias() -> None:
    """A measured zero is EVIDENCE; an absent projection is not.

    _coating_wall_deposit_selection filtered aliases to positive values before
    comparing them, so an alias reporting a measured 0.0 kg against another
    reporting 0.25 kg raised no conflict: the contradicting evidence was removed
    before the comparison ran, and the flattering positive value was published
    as authoritative.

    ★ THE EXISTING ALIAS TEST COULD NOT SEE THIS. It covers empty-versus-positive
    and positive-versus-positive -- the two cases where the old filter happens to
    be right -- and omits the one where it is wrong. All three states must be
    exercised, because the defect lives exactly in the state that was skipped.

    _sum_wall_deposit_kg already distinguishes the three: None for an absent
    projection, 0.0 for a measured zero, positive otherwise. The bug was one line
    later, where `(sum or 0.0) > _EPS` collapsed the first two together.
    """
    zero_vs_positive = {
        "wall_deposit_kg_by_segment_species": {"hot_wall": {"Fe": 0.0}},
        "wall_deposit_kg_by_zone_species": {"hot_wall": {"Fe": 0.25}},
    }
    _selected, conflicts = _coating_wall_deposit_selection(zero_vs_positive)
    assert conflicts, (
        "a measured zero did not conflict with a positive alias; contradicting "
        "evidence was filtered out instead of being reported"
    )

    # absence is still NOT evidence, so it must still not conflict
    empty_vs_positive = {
        "wall_deposit_kg_by_segment_species": {},
        "wall_deposit_kg_by_zone_species": {"hot_wall": {"Fe": 0.25}},
    }
    assert not _coating_wall_deposit_selection(empty_vs_positive)[1]

    # and agreeing evidence must not be manufactured into a conflict
    zero_vs_zero = {
        "wall_deposit_kg_by_segment_species": {"hot_wall": {"Fe": 0.0}},
        "wall_deposit_kg_by_zone_species": {"hot_wall": {"Fe": 0.0}},
    }
    assert not _coating_wall_deposit_selection(zero_vs_zero)[1]


@pytest.mark.parametrize("species_list", [False, True])
def test_species_only_wall_pressure_refusal_survives_normalization(species_list):
    from simulator.config import DEFAULT_DATA_DIR
    from simulator.yaml_cache import load_cached_safe_yaml

    catalog = load_cached_safe_yaml(
        (DEFAULT_DATA_DIR / "species_catalog.yaml").read_text(encoding="utf-8")
    )
    for row in catalog["species"]:
        species = row["id"]
        notice = {
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": (
                [species] if species_list else species
            ),
        }
        authority = wall_deposit_sticking_authority_status({}, notice)
        if row.get("direct_vapour_flux") is False:
            assert species not in authority.get(
                "wall_saturation_pressure_refused_species", (),
            )
            continue
        for _ in range(2):
            assert authority["wall_saturation_pressure_refused_species"] == [species]
            assert authority["wall_saturation_pressure_refusals_by_species"] == {
                species: {},
            }
            assert authority["authoritative_for_deposit_mass"] is False
            authority = wall_deposit_sticking_authority_status({}, authority)


@pytest.mark.parametrize("species", ["Cr2O3_gas", "CrO"])
def test_wall_supply_refusal_uses_catalog_direct_flux_declaration(species):
    from simulator.config import DEFAULT_DATA_DIR
    from simulator.optimize.physics import _classify_wall_supply_interval
    from simulator.wall_deposit_availability import wall_deposit_figure_availability
    from simulator.yaml_cache import load_cached_safe_yaml

    catalog = load_cached_safe_yaml(
        (DEFAULT_DATA_DIR / "species_catalog.yaml").read_text(encoding="utf-8")
    )
    declaration = next(row for row in catalog["species"] if row["id"] == species)
    direct_flux = declaration["direct_vapour_flux"]
    assert direct_flux is (species == "CrO")
    carriers = _carrier_authority(species, status="refused")
    for key in ("pressure", "flux"):
        carriers[species][key] = {
            "kind": "refusal", "code": "missing_channel_contract",
            "detail": "no flux law or computable activity-1 pressure",
        }
    interval = _classify_wall_supply_interval(
        SimpleNamespace(
            temperature_C=1600.0, duration_h=1.0,
            oxygen_reservoir={"headspace_transport_pO2_bar": 1.0e-3},
            evap_flux=SimpleNamespace(
                published_species_kg_hr={}, species_kg_hr={},
                melt_surface_area_m2=0.2, carrier_authority_by_species=carriers,
            ),
        ),
        species,
    )
    assert interval.kind == "unavailable"
    assert interval.evidence == "no_flux_law_and_no_psat"
    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Fe": 0.1}},
        {"vapour_carrier_authority_by_species": carriers},
    )
    assert (species in authority["refused_carrier_species"]) is direct_flux
    # Keep the refusal audit even when the catalog declares no melt supply.
    assert authority["vapour_carrier_authority_by_species"][species] == carriers[species]
    figure = wall_deposit_figure_availability(
        has_positive_deposit=True, authority=authority,
    )
    assert figure.status == ("refused" if direct_flux else "available")


@pytest.mark.parametrize("has_positive_deposit", [False, True])
@pytest.mark.parametrize("carrier_status", ["refused", "status_bearing", "authoritative"])
def test_wall_figure_preserves_upstream_carrier_refusal(
    has_positive_deposit, carrier_status,
):
    from simulator.wall_deposit_availability import wall_deposit_figure_availability

    authority = wall_deposit_sticking_authority_status(
        {"hot_wall": {"Fe": 0.1}} if has_positive_deposit else {},
        {
            **_alpha_notice("Fe", cited=True),
            "vapour_carrier_authority_by_species": _carrier_authority(
                "Fe", status=carrier_status,
            ),
        },
    )
    figure = wall_deposit_figure_availability(
        has_positive_deposit=has_positive_deposit, authority=authority,
    )
    if carrier_status == "refused":
        assert figure.status == "refused"
        assert figure.refusal["authority"] == authority
        assert figure.refusal["authority"]["refused_carrier_species"] == ["Fe"]
    else:
        assert figure.status == ("available" if has_positive_deposit else "measured_empty")
        assert figure.refusal is None


@pytest.mark.parametrize("has_positive_deposit", [False, True])
@pytest.mark.parametrize("booked", [(), ("Fe",), ("Fe", "CrO2")])
def test_wall_figure_only_prices_fully_booked_refused_carriers(has_positive_deposit, booked):
    from simulator.wall_deposit_availability import wall_deposit_figure_availability

    authority = {
        "refused_carrier_species": ["Fe", "CrO2"],
        "wall_supply_bound_bookings": [
            {"species": species, "supply_upper_bound_kg": 0.0, "deposit_kg": 0.0}
            for species in booked
        ],
        "output_status": "status_bearing",
        "authoritative_for_resinter": False,
    }
    figure = wall_deposit_figure_availability(
        has_positive_deposit=has_positive_deposit, authority=authority,
    )
    if len(booked) < 2:
        assert figure.status == "refused"
        assert figure.refusal["authority"] == authority
    else:
        assert figure.status == ("available" if has_positive_deposit else "measured_empty")
        assert figure.refusal is None
    assert authority["refused_carrier_species"] == ["Fe", "CrO2"]
