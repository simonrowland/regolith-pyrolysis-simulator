from __future__ import annotations

import math
import pickle
from dataclasses import dataclass
from enum import Enum
from types import SimpleNamespace

import pytest

from simulator.diagnostics import wall_deposit_sticking_authority_status
from simulator.accounting.yield_disposition import (
    YIELD_DISPOSITION_MELT_BOUNDARY_PARTITION,
)
from simulator.optimize.physics import (
    CoatingFeasibilityReportError,
    GateMargin,
    GATE_ORDER,
    PhysicsConstraintSet,
    ThresholdSpec,
    _activity_one_bound_rate_kg_hr,
    _classify_wall_supply_interval,
    extraction_completeness_report,
    physics_constraints_digest,
)
from simulator.optimize import physics as physics_module
from simulator.optimize.objective import product_summary
from simulator.optimize.profiles import physics_constraints_from_profile
from simulator.state import CampaignPhase, HourSnapshot
from simulator.state import MOLAR_MASS
from simulator.trace import PhysicsTrace


_DEFAULT_YIELD_DISPOSITION_ROWS = (
    {
        "element": "Si",
        "destination_mol_atoms": {
            "product_condensed": 99.0,
            "melt_retained": 1.0,
        },
    },
)


def _kn_snapshot(
    *,
    temperature_C: float = 1600.0,
    campaign: CampaignPhase = CampaignPhase.C2A,
    knudsen_number: float = 0.001,
    knudsen_regime_summary: dict[str, object] | None = None,
) -> HourSnapshot:
    return HourSnapshot(
        hour=1,
        campaign=campaign,
        temperature_C=temperature_C,
        knudsen_regime_summary=knudsen_regime_summary or {
            "status": "ok",
            "regime": "viscous",
            "knudsen_number": knudsen_number,
            "segments": [
                {
                    "name": "hot_wall",
                    "knudsen_number": knudsen_number,
                    "regime": "viscous",
                }
            ],
        },
    )


def _authoritative_carrier_record(species: str) -> dict[str, object]:
    """A vapour-carrier record that establishes authority for one species.

    Coating authority needs TWO axes: the alpha/sticking provenance below, and
    vapour_carrier_authority_by_species, which is one of
    _WALL_DEPOSIT_AUTHORITY_PAYLOAD_KEYS. Supplying only the first left the
    rederivation correctly reporting a missing vapour carrier, so these
    fixtures asserted authority on a payload that no longer establishes it.

    Same repair as the sibling fixtures in tests/test_optimizer_results_store.py;
    shape follows vapour_carrier_authority_status.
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


def _alpha_notice(species: str, *, cited: bool) -> dict[str, object]:
    return {
        "vapour_carrier_authority_by_species": {
            species: _authoritative_carrier_record(species),
        },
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


def _wall_deposit_sticking_authority(
    species: str,
    *,
    cited: bool,
) -> dict[str, object]:
    return wall_deposit_sticking_authority_status(
        {("hot_wall", species): 0.05},
        _alpha_notice(species, cited=cited),
    )


def _trace(
    *,
    condensed: tuple[dict[tuple[int, str], float], ...],
    products: dict[str, float] | None = None,
    rump: dict[str, float] | None = None,
    wall: tuple[dict[tuple[str, str], float], ...] | None = None,
    wall_zone_by_segment: dict[str, str] | None = None,
    wall_deposit_sticking_authority: dict[str, object] | None = None,
    extraction_completeness_by_target: (
        dict[str, dict[str, object]] | None
    ) = None,
    yield_disposition_fraction_table_rows: tuple[
        dict[str, object], ...
    ] | None = _DEFAULT_YIELD_DISPOSITION_ROWS,
    yield_disposition_fraction_table_error: str = "",
    temperature_C: float = 1600.0,
    knudsen_number: float = 0.001,
    ) -> PhysicsTrace:
    snapshots = tuple(
        _kn_snapshot(temperature_C=temperature_C, knudsen_number=knudsen_number)
        for _ in condensed
    )
    wall_delta = wall or tuple({} for _ in condensed)
    inferred_zones = {
        str(segment): "Hottest"
        for tick in wall_delta
        for segment, _species in tick
    }
    inferred_zones.update(wall_zone_by_segment or {})
    return PhysicsTrace(
        snapshots=snapshots,
        product_ledger_kg={"SiO": 95.0} if products is None else products,
        terminal_rump_by_species_kg={"SiO2": 1.0} if rump is None else rump,
        condensed_by_stage_species_delta=condensed,
        wall_deposit_by_segment_species_delta=wall_delta,
        wall_zone_by_segment=inferred_zones,
        wall_deposit_sticking_authority=wall_deposit_sticking_authority or {},
        extraction_completeness_by_target=(
            extraction_completeness_by_target or {}
        ),
        yield_disposition_fraction_table_rows=(
            yield_disposition_fraction_table_rows
        ),
        yield_disposition_fraction_table_error=(
            yield_disposition_fraction_table_error
        ),
    )


def _valid_trace_object(**overrides: object) -> SimpleNamespace:
    fields = {
        "snapshots": (_kn_snapshot(),),
        "product_ledger_kg": {"SiO": 95.0},
        "terminal_rump_by_species_kg": {"SiO2": 1.0},
        "condensed_by_stage_species_delta": ({(3, "SiO"): 20.0},),
        "wall_deposit_by_segment_species_delta": ({},),
        "yield_disposition_fraction_table_rows": (
            _DEFAULT_YIELD_DISPOSITION_ROWS
        ),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _d045_report(**overrides: object) -> dict[str, object]:
    report: dict[str, object] = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "authoritative_for_resinter": False,
        "output_status": "non-authoritative-threshold",
        "status_reason": "resinter threshold is not grounded",
        "feedstock_charge_mass_kg": 1.0,
        "coating_constraint_mode": "upstream_deposit_fraction",
        "coating_constraint_authoritative": True,
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": True,
        },
    }
    report.update(overrides)
    return report


def _assert_insufficient_target_evidence_is_unknown(
    target: dict[str, object],
) -> None:
    assert target["status"] == "insufficient-evidence"
    assert target["completeness_fraction"] is None
    assert target["allowed_residual"]["target_equiv_mol"] is None
    for key in (
        "product_target_equiv_mol",
        "residual_target_equiv_mol",
        "denominator_target_equiv_mol",
    ):
        assert key in target
        assert target[key] is None


def test_catalog_bounded_refused_interval_reads_compiled_publisher_mass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.evaporation import production_vapor_molar_mass_g_per_mol
    from simulator.vapour_rail.catalog import VapourRailCatalog

    projection = {
        "metals": {"Ca": {"publisher": "compiled"}},
        "oxide_vapors": {},
    }
    catalog = VapourRailCatalog(species={}, legacy_projection=projection)
    legacy_view_calls = 0
    original_legacy_view = VapourRailCatalog.legacy_view

    def count_legacy_view(self: VapourRailCatalog) -> dict[str, object]:
        nonlocal legacy_view_calls
        legacy_view_calls += 1
        return original_legacy_view(self)

    monkeypatch.setattr(VapourRailCatalog, "legacy_view", count_legacy_view)
    snapshot = SimpleNamespace(
        duration_h=1.0,
        temperature_C=1600.0,
        melt_surface_area_m2=0.2,
        evap_flux=SimpleNamespace(
            published_species_kg_hr={},
            species_kg_hr={},
            carrier_authority_by_species={
                "Ca": {
                    "pressure": {"kind": "refusal"},
                    "flux": {"kind": "refusal"},
                    "is_refused": True,
                    "activity_one_psat_pa": 12.0,
                },
            },
        ),
    )

    interval = _classify_wall_supply_interval(snapshot, "Ca", catalog)
    publisher_mass_g_mol = production_vapor_molar_mass_g_per_mol(
        catalog._legacy_projection,
        "Ca",
    )
    expected_rate = _activity_one_bound_rate_kg_hr(
        temperature_K=1600.0 + 273.15,
        pressure_pa=12.0,
        molar_mass_kg_per_mol=float(publisher_mass_g_mol) / 1000.0,
        area_m2=0.2,
        alpha=1.0,
    )

    assert interval.kind == "supply_interval_upper_bound"
    assert interval.evidence == "supply_interval_upper_bound_used"
    assert interval.rate_kg_hr == pytest.approx(expected_rate)
    assert legacy_view_calls == 0


def test_delivered_stream_purity_is_diagnostic_until_explicitly_enabled() -> None:
    trace = _trace(
        condensed=({(3, "SiO"): 19.0, (3, "Fe"): 2.0},),
        yield_disposition_fraction_table_rows=(
            {
                "element": "Si",
                "destination_mol_atoms": {
                    "product_condensed": 99.0,
                    "melt_retained": 1.0,
                },
            },
        ),
    )

    result = PhysicsConstraintSet().evaluate(trace)
    enforced = PhysicsConstraintSet(
        enforce_delivered_stream_purity=True,
    ).evaluate(trace)

    diagnostic = result.margins["delivered_stream_purity"]
    hard_gate = enforced.margins["delivered_stream_purity"]
    assert result.feasible
    assert not result.failing_gates
    assert diagnostic.feasible
    assert diagnostic.margin == pytest.approx(hard_gate.margin)
    assert diagnostic.observed == pytest.approx(hard_gate.observed)
    assert diagnostic.detail == hard_gate.detail
    assert "stage 3 purity" in diagnostic.detail
    assert "contaminants={'Fe': 2.0}" in diagnostic.detail
    assert diagnostic.status == "warning"
    assert diagnostic.authoritative is False
    assert "provisional condenser capture" in diagnostic.detail
    assert not enforced.feasible
    assert enforced.failing_gates == ("delivered_stream_purity",)
    assert not hard_gate.feasible
    assert hard_gate.margin < 0.0
    assert hard_gate.status == "available"
    assert hard_gate.authoritative is True
    assert physics_constraints_digest(PhysicsConstraintSet()) != (
        physics_constraints_digest(PhysicsConstraintSet(
            enforce_delivered_stream_purity=True,
        ))
    )
    for gate in (
        "coating",
        "extraction_completeness",
        "knudsen_viscous",
        "furnace_temperature",
    ):
        assert result.margins[gate].feasible
        assert result.margins[gate].margin >= 0.0


def test_delivered_stream_purity_zero_delivery_is_infeasible_not_nan() -> None:
    trace = _trace(condensed=({(3, "SiO"): 0.0},))

    margin = PhysicsConstraintSet().delivered_stream_purity(trace)
    assert not margin.feasible
    assert margin.observed == pytest.approx(0.0)
    assert margin.margin == pytest.approx(-margin.threshold.value)
    assert math.isfinite(margin.observed)
    assert math.isfinite(margin.margin)


def test_extraction_completeness_gate_reports_left_melt_and_captured_basis() -> None:
    trace = _trace(
        condensed=({(1, "Fe"): 0.2},),
        products={"Fe": 0.2 * MOLAR_MASS["Fe"] / 1000.0},
        rump={"FeO": 0.3 * MOLAR_MASS["FeO"] / 1000.0},
        yield_disposition_fraction_table_rows=(
            {
                "element": "Fe",
                "destination_mol_atoms": {
                    "product_condensed": 0.2,
                    "offgas_vented": 0.4,
                    "wall_deposit": 0.1,
                    "melt_retained": 0.3,
                },
            },
        ),
    )
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
        active_gates=("extraction_completeness",),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)
    target = report["targets"]["Fe"]

    assert margin.observed == pytest.approx(0.7)
    assert target["terminal_offgas_target_equiv_mol"] == pytest.approx(0.4)
    assert target["wall_deposit_target_equiv_mol"] == pytest.approx(0.1)
    assert target["left_melt_target_equiv_mol"] == pytest.approx(0.7)
    assert target["captured_basis_completeness_fraction"] == pytest.approx(0.4)
    assert target["denominator_account"] == (
        "yield_disposition.fraction_table.destination_mol_atoms"
    )
    assert target["allowed_residual"]["bins"] == (
        "melt_retained",
        "metal_phase_retained",
        "redox_buffer_retained",
        "charge_unprocessed",
    )
    assert target["allowed_residual"]["fraction"] == pytest.approx(0.05)
    assert target["denominator_basis"] == (
        "target-equivalent amount in the melt at the start of the evaluated "
        "span, partitioned into left and not-left yield-disposition bins; "
        "cleanup-sequestered amount is reported separately"
    )


@pytest.mark.parametrize(
    ("rows", "reason"),
    (
        (
            ({"element": "Mg", "destination_mol_atoms": {}},),
            "missing target element Fe",
        ),
        (
            ({"element": "Fe", "destination_mol_atoms": {}},),
            "empty left-plus-not-left denominator for Fe",
        ),
        (
            (
                {
                    "element": "Fe",
                    "destination_mol_atoms": {"offgas_vented": math.nan},
                },
            ),
            "yield-disposition Fe.offgas_vented mol-atoms must be finite",
        ),
    ),
)
def test_undefined_melt_boundary_target_is_unavailable_without_nan(
    rows: tuple[dict[str, object], ...],
    reason: str,
) -> None:
    trace = _trace(
        condensed=({(1, "Fe"): 0.0},),
        products={"Fe": 0.2 * MOLAR_MASS["Fe"] / 1000.0},
        rump={"FeO": 0.3 * MOLAR_MASS["FeO"] / 1000.0},
        yield_disposition_fraction_table_rows=rows,
    )
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
        active_gates=("extraction_completeness",),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)
    target = report["targets"]["Fe"]

    assert not margin.feasible
    assert margin.status == "unavailable"
    assert margin.observed is None
    assert margin.margin == -math.inf
    assert reason in margin.detail
    assert report["status"] == "insufficient-evidence"
    assert target["status"] == "insufficient-evidence"
    assert reason in target["reason"]
    assert target["captured_basis_completeness_fraction"] == pytest.approx(0.4)
    assert target["denominator_account"] == (
        "yield_disposition.fraction_table.destination_mol_atoms"
    )


def test_unavailable_melt_boundary_keeps_captured_basis_diagnostic() -> None:
    trace = _trace(
        condensed=(),
        products={"Fe": 0.2 * MOLAR_MASS["Fe"] / 1000.0},
        rump={"FeO": 0.3 * MOLAR_MASS["FeO"] / 1000.0},
        yield_disposition_fraction_table_rows=(),
        yield_disposition_fraction_table_error="origin attribution unresolved",
    )
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
        active_gates=("extraction_completeness",),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)

    assert margin.status == "unavailable"
    assert margin.observed is None
    assert report["targets"]["Fe"][
        "captured_basis_completeness_fraction"
    ] == pytest.approx(0.4)
    assert report["targets"]["Fe"]["captured_basis_label"].startswith(
        "provisional product-ledger recovery"
    )


def test_nonfinite_carried_completeness_is_unavailable_without_yield_table() -> None:
    trace = _trace(
        condensed=(),
        extraction_completeness_by_target={
            "Fe": {"completeness_fraction": math.nan},
        },
        yield_disposition_fraction_table_rows=None,
    )
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
        active_gates=("extraction_completeness",),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)

    assert margin.status == "unavailable"
    assert margin.observed is None
    assert "yield-disposition fraction table is unavailable" in margin.detail
    assert report["status"] == "insufficient-evidence"
    assert "yield-disposition fraction table is unavailable" in report["reason"]
    assert report["targets"]["Fe"]["completeness_fraction"] is None


def test_clean_selective_recipe_trace_is_feasible_with_signed_margins() -> None:
    constraints = PhysicsConstraintSet()
    trace = _trace(condensed=({(1, "Fe"): 5.0, (3, "SiO"): 20.0},))

    result = constraints.evaluate(trace)

    assert result.feasible
    assert tuple(result.margins) == constraints.active_gates
    assert not result.failing_gates
    for margin in result.margins.values():
        assert margin.feasible
        assert isinstance(margin.margin, float)
        assert margin.margin >= -margin.threshold.tolerance


def test_all_default_gates_are_computed_from_physics_trace() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "SiO"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.SiO",
            value=1.0,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
        yield_disposition_fraction_table_rows=(
            {
                "element": "Si",
                "destination_mol_atoms": {
                    "product_condensed": 99.0,
                    "melt_retained": 1.0,
                },
            },
        ),
    )

    result = constraints.evaluate(trace)

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert set(result.margins) == set(constraints.active_gates)
    assert result.margins["coating"].observed == pytest.approx(20.0)


def test_profile_furnace_temperature_threshold_drives_gate() -> None:
    constraints = physics_constraints_from_profile(
        {
            "constraints": {
                "gates": list(GATE_ORDER),
                "furnace_T_max_C": 1300.0,
            }
        },
        source="profiles/test.yaml",
    )

    hot = constraints.evaluate(_trace(condensed=({(3, "SiO"): 20.0},), temperature_C=1300.1))
    cool = constraints.evaluate(_trace(condensed=({(3, "SiO"): 20.0},), temperature_C=1299.9))

    assert hot.failing_gates == ("furnace_temperature",)
    assert cool.feasible
    assert constraints.furnace_T_max_C.source == "profile"
    assert constraints.furnace_T_max_C.source_ref == "profiles/test.yaml:constraints.furnace_T_max_C"


def test_profile_cycle_time_threshold_drives_optional_gate() -> None:
    constraints = physics_constraints_from_profile(
        {
            "constraints": {
                "gates": ["cycle_time"],
                "cycle_time_max_h": 2.0,
            }
        },
        source="profiles/test.yaml",
    )

    slow = constraints.evaluate(SimpleNamespace(snapshots=(SimpleNamespace(hour=2.1),)))
    fast = constraints.evaluate(SimpleNamespace(snapshots=(SimpleNamespace(hour=1.9),)))

    assert slow.failing_gates == ("cycle_time",)
    assert fast.feasible
    assert constraints.cycle_time_max_h.source == "profile"
    assert constraints.cycle_time_max_h.source_ref == "profiles/test.yaml:constraints.cycle_time_max_h"


def test_profile_gates_limit_active_physics_evaluation() -> None:
    constraints = physics_constraints_from_profile(
        {
            "constraints": {
                "gates": ["delivered_stream_purity"],
            }
        },
        source="profiles/test.yaml",
    )
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        temperature_C=2500.0,
        knudsen_number=10.0,
    )

    result = constraints.evaluate(trace)

    assert result.feasible
    assert tuple(result.margins) == ("delivered_stream_purity",)
    assert constraints.active_gates == ("delivered_stream_purity",)


def test_physics_constraint_set_is_picklable_for_parallel_evaluation() -> None:
    restored = pickle.loads(pickle.dumps(PhysicsConstraintSet()))

    assert isinstance(restored, PhysicsConstraintSet)
    assert restored.furnace_T_max_C.value == pytest.approx(1800.0)


def test_thresholds_are_non_null_and_have_declared_provenance() -> None:
    constraints = PhysicsConstraintSet()
    allowed_sources = {
        "code_default",
        "literature",
        "materials.yaml",
        "profile",
        "engineering_envelope",
    }

    for threshold in constraints.thresholds:
        assert threshold.value is not None
        assert math.isfinite(threshold.value)
        assert threshold.source in allowed_sources
        assert threshold.source_ref

    rows = constraints.threshold_provenance_table()
    assert {row[0] for row in rows} == set(constraints.active_gates)
    assert all(row[2] in allowed_sources for row in rows)
    hardcoded_defaults = (
        constraints.extraction_min_fraction,
        constraints.knudsen_max,
        constraints.furnace_T_max_C,
    )
    assert {threshold.source for threshold in hardcoded_defaults} == {"code_default"}
    assert all("profile.feasibility" not in threshold.source_ref for threshold in hardcoded_defaults)


def test_clean_zero_wall_deposit_coating_margin_is_feasible_infinity() -> None:
    result = PhysicsConstraintSet().evaluate(_trace(condensed=({(3, "SiO"): 20.0},)))

    coating = result.margins["coating"]
    assert result.feasible
    assert coating.feasible
    assert coating.detail == (
        "non-authoritative: grounded coating criterion not enforced; no wall deposit"
    )
    assert coating.margin == math.inf
    assert coating.observed == math.inf


def test_non_authoritative_coating_readout_reports_negative_margin_and_fails_gate() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "SiO"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.SiO",
            value=0.01,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
    )

    result = constraints.evaluate(trace)
    coating = result.margins["coating"]

    # A predicted deposit remains a hard no-coating violation when flagged.
    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.authoritative is False
    assert coating.status == "warning"
    assert coating.margin < 0.0
    assert coating.observed == pytest.approx(0.2)
    assert "coating constraint violated" in coating.detail
    assert "non-authoritative prediction" in coating.detail
    assert "reported-only" in coating.detail
    assert "Hottest/hot_wall/SiO" in coating.detail


def test_authoritative_bad_coating_fails_grounded_campaign_gate() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "SiO"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.SiO",
            value=0.01,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
        wall_deposit_sticking_authority=_wall_deposit_sticking_authority(
            "SiO",
            cited=True,
        ),
    )

    result = constraints.evaluate(trace)
    coating = result.margins["coating"]

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.authoritative is True
    assert coating.status == "available"
    assert coating.observed == pytest.approx(0.2)
    assert coating.threshold.value == pytest.approx(10.0)
    assert "coating constraint violated" in coating.detail
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "positive_upstream_wall_deposit"
    )


def test_runner_fouling_report_binds_authoritative_coating_gate() -> None:
    trace = _valid_trace_object(
        wall_fouling_report={
            "campaigns_to_resinter_total": 20.0,
            "campaigns_to_resinter_worst_segment": 9.5,
            "authoritative_for_resinter": True,
            "output_status": "authoritative",
            "status_reason": "",
        }
    )

    result = PhysicsConstraintSet().evaluate(trace)

    assert result.feasible
    assert result.failing_gates == ()
    assert result.margins["coating"].observed == pytest.approx(9.5)


def test_runner_fouling_report_non_authoritative_is_unconstrained_and_surfaced() -> None:
    trace = _valid_trace_object(
        wall_fouling_report={
            "campaigns_to_resinter_total": 0.5,
            "authoritative_for_resinter": False,
            "output_status": "non-authoritative-threshold",
            "status_reason": "resinter threshold is not grounded",
        }
    )

    result = PhysicsConstraintSet().evaluate(trace)
    coating = result.margins["coating"]

    assert result.feasible
    assert coating.feasible
    assert coating.authoritative is False
    assert coating.output_status == "non-authoritative-threshold"
    assert "resinter threshold is not grounded" in coating.detail


@pytest.mark.parametrize(
    "nominal_load",
    [0.0, 0.1, None],
    ids=["measured-zero", "positive-rate", "unavailable-rate"],
)
@pytest.mark.parametrize("output_status", ["status_bearing", "non-authoritative-threshold"])
def test_null_threshold_unavailable_wall_channel_is_not_an_authoritative_pass(
    nominal_load: float | None, output_status: str,
) -> None:
    from simulator.optimize.results_store import (
        _deserialize_grounding_margins, _serialize_margins,
    )
    from simulator.optimize.study import _assert_finite_margins, _margin_payload
    from simulator.optimize.strategy.staged import _margin_view
    from simulator.optimize.sso2_evidence import _gate_margin_payload
    from web.routes import (
        _constraint_margin_readout, _constraint_margin_summary,
        _result_row_constraint_margins,
    )

    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": nominal_load,
        "authoritative_for_resinter": False,
        "output_status": output_status,
        "status_reason": "wall saturation unavailable: above_source_certified_range",
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["Na"],
            "wall_saturation_pressure_refusals_by_species": {
                "Na": "above_source_certified_range",
            },
        },
    }
    constraints = PhysicsConstraintSet(active_gates=("coating",))
    result = constraints.evaluate(_valid_trace_object(wall_fouling_report=report))
    coating = result.margins["coating"]
    _assert_finite_margins(SimpleNamespace(feasibility_margins=result.margins))
    finite_threshold = constraints.coating_from_fouling_report(
        {**report, "resinter_threshold_kg": 1.0}
    )

    assert not coating.feasible
    assert not finite_threshold.feasible
    assert coating.margin == -math.inf
    assert coating.status == "unavailable"
    assert coating.authoritative is False
    assert coating.observed is None
    assert coating.status_payload["wall_deposit_kg_per_campaign"] == nominal_load
    assert coating.status_payload["coating_constraint_authoritative"] is False
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_reason == report["status_reason"]
    assert _margin_view(coating)[9] is None
    exported = _gate_margin_payload(coating)
    assert exported["status"] == "unavailable"
    assert exported["observed"] is None
    assert _margin_payload(coating)["observed"] is None
    readout = _constraint_margin_readout(coating)
    assert readout["verdict"] == "unavailable"
    assert readout["observed"] is None
    assert readout["observed_label"] != "0.0"
    assert _constraint_margin_summary([readout]) == [readout]
    stored = _serialize_margins({"coating": coating})
    restored = _deserialize_grounding_margins(stored)["coating"]
    assert restored.status == "unavailable"
    assert restored.observed is None
    assert restored.authoritative is False
    assert restored.status_payload["coating_constraint_authoritative"] is False
    tampered = {
        **stored,
        "coating": {**stored["coating"], "feasible": True},
    }
    tampered_restored = _deserialize_grounding_margins(tampered)["coating"]
    assert tampered_restored.feasible is False
    persisted_readouts = _result_row_constraint_margins({"feasibility_margins": stored})
    assert len(persisted_readouts) == 1
    persisted = persisted_readouts[0]
    for field in ("gate", "verdict", "status", "status_reason", "observed", "observed_label"):
        assert persisted[field] == readout[field]
    assert persisted["status_payload"]["coating_constraint_authoritative"] is False
    assert _constraint_margin_summary(persisted_readouts) == persisted_readouts


def test_direct_null_threshold_report_binds_no_unqualified_deposition() -> None:
    trace = _valid_trace_object(
        wall_fouling_report={
            "campaigns_to_resinter_total": math.inf,
            "resinter_threshold_kg": None,
            "wall_deposit_kg_per_campaign": 0.5,
            "authoritative_for_resinter": False,
            "output_status": "non-authoritative-threshold",
            "status_reason": "resinter threshold is not grounded",
        }
    )

    result = PhysicsConstraintSet().evaluate(trace)
    coating = result.margins["coating"]

    assert not result.feasible
    assert not coating.feasible
    assert coating.authoritative is False
    assert coating.status == "warning"
    assert coating.margin == pytest.approx(-0.5)
    assert coating.status_payload["coating_constraint_mode"] == (
        "no_unqualified_deposition"
    )


def test_d045_threshold_just_below_is_feasible() -> None:
    report = _d045_report(
        wall_deposit_kg_per_campaign=4.999e-4,
        unqualified_deposition_rate_kg_per_campaign=4.999e-4,
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.observed == pytest.approx(4.999e-4)
    assert coating.margin > 0.0
    assert coating.threshold.id == (
        "coating_max_upstream_wall_deposit_fraction_per_campaign"
    )


def test_d045_threshold_just_above_is_a_violation() -> None:
    report = _d045_report(
        wall_deposit_kg_per_campaign=5.001e-4,
        unqualified_deposition_rate_kg_per_campaign=5.001e-4,
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "upstream_wall_deposit_fraction_exceeded"
    )


def test_d045_flagged_deposit_below_threshold_passes_with_flag() -> None:
    report = _d045_report(
        wall_deposit_kg_per_campaign=4.0e-4,
        unqualified_deposition_rate_kg_per_campaign=4.0e-4,
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_extrapolated",
            "wall_saturation_pressure_extrapolations_by_species": {
                "Fe": {"wall_temperature_C": 1400.0},
            },
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status == "warning"
    assert coating.status_payload["coating_warning_flags"][0]["reason"] == (
        "flagged_upstream_wall_deposit_below_threshold"
    )


def test_coating_warning_authority_is_shared_and_read_only() -> None:
    authority = {
        "carrier_authority": {
            "SiO": {"status": "status_bearing", "detail": "wall evidence"},
        },
        "extrapolations": [{"wall_temperature_C": 1400.0}],
    }
    shared_authority, shared_flags = physics_module._coating_authority_values(
        authority
    )
    warnings = [
        physics_module._coating_reason_record(
            f"warning-{index}",
            authority=shared_authority,
            authority_flags=shared_flags,
        )
        for index in range(2)
    ]
    margin = GateMargin(
        gate="coating",
        feasible=True,
        margin=1.0,
        threshold=ThresholdSpec(
            id="coating",
            value=1.0,
            units="campaigns",
            source="test",
            source_ref="test",
        ),
        observed=2.0,
        detail="shared warning authority",
        status_payload={
            "coating_verdict": "clear",
            "coating_warning_flags": warnings,
        },
    )
    first, second = margin.status_payload["coating_warning_flags"]

    # Plain built-ins preserve engine-worker pickling and Flask JSON encoding.
    assert type(first["authority"]) is dict
    assert type(first["flags"]) is dict
    assert first["authority"] is second["authority"]
    assert first["flags"] is second["flags"]
    pickle.dumps(margin)
    import json

    json.dumps(margin.status_payload)

    # Shared authority trees follow a read-only-by-contract rule. Exercise the
    # result encoder and decoder, which are the readers that receive these refs.
    from simulator.optimize.results_store import (
        _decode_result_payload,
        _encode_result_payload,
    )

    encoded_margins, result_blob = _encode_result_payload(
        {"coating": margin},
        {"backend_status": "ok"},
    )
    decoded, _trace = _decode_result_payload(encoded_margins, result_blob)
    loaded_warnings = decoded["coating"].status_payload["coating_warning_flags"]
    assert loaded_warnings[0]["authority"] is loaded_warnings[1]["authority"]
    assert loaded_warnings[0]["flags"] is loaded_warnings[1]["flags"]
    assert shared_authority == authority
    assert first["authority"] == authority
    first["reason"] = "edited warning"
    assert second["reason"] == "warning-1"


def test_d045_silica_exposure_fails_at_zero_wall_deposit_mass() -> None:
    report = _d045_report(
        wall_deposit_kg_per_campaign=0.0,
        coating_diagnostics={
            "silica_exposed_to_alkali_findings": [{
                "key": "silica_exposed_to_alkali",
                "stage_number": 3,
            }],
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert any(
        reason["reason"] == "silica_exposed_to_alkali"
        for reason in coating.status_payload["coating_violation_reasons"]
    )


def test_equal_nested_coating_reasons_keep_content_based_deduplication() -> None:
    class DetailKind(Enum):
        SOURCE = "source"

    @dataclass(frozen=True)
    class DetailRecord:
        source: str

    finding = {
        "key": "silica_exposed_to_alkali",
        "stage_number": 3,
        "evidence": {"excess": 0.1, "source": "wall"},
    }
    explicit_reason_a = {
        "reason": "explicit_coating_violation",
        "detail": {"species": "SiO", "segment": "hot_wall"},
    }
    explicit_reason_b = {
        "reason": "explicit_coating_violation",
        "detail": {"segment": "hot_wall", "species": "SiO"},
    }
    equivalent_details = (
        ("positive_infinity", float("inf"), float("inf")),
        ("nan", float("nan"), float("nan")),
        ("negative_zero", -0.0, -0.0),
        ("set", {"wall", "source"}, {"source", "wall"}),
        ("tuple", tuple(["wall", 3]), tuple(["wall", 3])),
        ("enum", DetailKind.SOURCE, DetailKind.SOURCE),
        ("dataclass", DetailRecord("wall"), DetailRecord("wall")),
    )
    explicit_reasons = [explicit_reason_a, explicit_reason_b]
    for name, first_value, second_value in equivalent_details:
        reason_name = f"explicit_{name}"
        explicit_reasons.extend((
            {"reason": reason_name, "detail": {"value": first_value}},
            {"reason": reason_name, "detail": {"value": second_value}},
        ))

    reasons = physics_module._coating_violation_reasons(
        authority={"code": "test-authority"},
        diagnostics={
            "silica_exposed_to_alkali_findings": [dict(finding), dict(finding)],
        },
        explicit_reasons=explicit_reasons,
    )

    assert sum(
        reason["reason"] == "silica_exposed_to_alkali" for reason in reasons
    ) == 1
    assert sum(
        reason["reason"] == "explicit_coating_violation" for reason in reasons
    ) == 1
    for name, _first_value, _second_value in equivalent_details:
        reason_name = f"explicit_{name}"
        assert sum(reason["reason"] == reason_name for reason in reasons) == 1


def test_d045_dew_point_finding_below_threshold_is_a_warning() -> None:
    report = _d045_report(
        coating_diagnostics={
            "upstream_hot_wall_findings": [{
                "segment": "stage_0_to_stage_1",
                "species": "Fe",
                "finding": "p_i > P_sat,i(T_wall)",
            }],
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status == "warning"
    assert coating.status_payload["coating_violation_reasons"] == []
    assert coating.status_payload["coating_warning_flags"][0]["reason"] == (
        "upstream_hot_wall_supersaturation"
    )


def test_d045_refused_species_bound_below_threshold_is_feasible_with_flag() -> None:
    report = _d045_report(
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": 4.0e-4,
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status == "warning"
    flag = coating.status_payload["coating_warning_flags"][0]
    assert flag["reason"] == "wall_saturation_pressure_refused_bounded"
    assert flag["species"] == "CrO2"
    assert flag["flux_upper_bound_kg_per_campaign"] == pytest.approx(4.0e-4)


def test_coating_status_payload_normalizes_shared_maps_for_211_records() -> None:
    import json

    from optimizer_fixtures import large_coating_margin
    from simulator.optimize.objective import ObjectiveValue, ObjectiveVector
    from simulator.optimize.results_store import _serialize_margins, _serialize_objectives
    from simulator.optimize.sso2_evidence import _gate_margin_payload

    margin = large_coating_margin(211)
    payload = margin.status_payload
    authority = payload["sticking_alpha_authority"]
    flags = payload["coating_authority_flags"]
    assert len(authority) >= 10_000
    assert len(payload["coating_warning_flags"]) == 211
    assert len(payload["coating_violation_reasons"]) == 211
    assert all(
        "authority" not in record and "flags" not in record
        for field in ("coating_warning_flags", "coating_violation_reasons")
        for record in payload[field]
    )
    assert flags["code"] == authority["code"]
    assert payload["coating_verdict"] == "violated"
    assert margin.feasible is False
    expected_warnings = [
        {
            "reason": "upstream_hot_wall_refused",
            "species": f"synthetic_species_{hour:05d}",
            "segment": "stage_0_to_stage_1",
            "hour": hour,
            "finding": {"hour": hour, "status": "refused"},
        }
        for hour in range(211)
    ]
    expected_violations = [
        {
            "reason": "positive_upstream_wall_deposit",
            "species": f"synthetic_species_{hour:05d}",
            "hour": hour,
            "deposit_kg_per_campaign": float(hour + 1),
        }
        for hour in range(211)
    ]
    assert payload["coating_warning_flags"] == expected_warnings
    assert payload["coating_violation_reasons"] == expected_violations
    assert [
        {**record, "authority": authority, "flags": flags}
        for record in payload["coating_warning_flags"]
    ] == [
        {**record, "authority": authority, "flags": flags}
        for record in expected_warnings
    ]
    assert [
        {**record, "authority": authority, "flags": flags}
        for record in payload["coating_violation_reasons"]
    ] == [
        {**record, "authority": authority, "flags": flags}
        for record in expected_violations
    ]

    metric = "sso2_pn2_fe_drain_silica"
    objectives = ObjectiveVector(
        (ObjectiveValue(metric, "maximize", 0.5, "score_0_1"),),
        evidence={metric: _gate_margin_payload(margin)},
    )
    stored_margins = _serialize_margins({"coating": margin})
    stored_objectives = _serialize_objectives(objectives)
    authority_bytes = len(json.dumps(
        authority, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    record_count = 422
    bound = 2 * authority_bytes + record_count * 1024
    feasibility_bytes = len(json.dumps(
        stored_margins, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    objective_bytes = len(json.dumps(
        stored_objectives, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))
    assert feasibility_bytes < bound
    assert objective_bytes < bound


def test_coating_record_dedup_preserves_type_distinct_authority_maps() -> None:
    from simulator.optimize.physics import (
        _coating_values_equal,
        _unique_coating_records,
    )

    assert not _coating_values_equal(
        {"nested": [{"k": 1}]},
        {"nested": [{"k": 1.0}]},
    )
    assert _coating_values_equal(
        {"value": float("nan")},
        {"value": float("nan")},
    )

    records = [
        {"reason": "same visible finding", "authority": {"k": 1}},
        {"reason": "same visible finding", "authority": {"k": 1.0}},
    ]

    unique = _unique_coating_records(records)

    assert len(unique) == 2
    assert [type(record["authority"]["k"]) for record in unique] == [int, float]


def test_coating_mapping_equality_is_linear_and_type_strict(monkeypatch) -> None:
    from collections import UserDict

    import simulator.optimize.physics as physics

    entry_count = 20_000
    left = UserDict({
        f"key-{index:05d}": {"nested": [index, {"leaf": index % 2}]}
        for index in range(entry_count)
    })
    right = UserDict({
        f"key-{index:05d}": {"nested": [index, {"leaf": index % 2}]}
        for index in reversed(range(entry_count))
    })
    assert left is not right
    assert left == right

    original_equal = physics._coating_values_equal
    call_count = 0

    def counted_equal(left_value, right_value):
        nonlocal call_count
        call_count += 1
        return original_equal(left_value, right_value)

    monkeypatch.setattr(physics, "_coating_values_equal", counted_equal)

    assert physics._coating_values_equal(left, right)
    assert call_count <= 10 * entry_count

    call_count = 0
    different = UserDict(dict(right))
    different["key-10001"] = {"nested": [10_001, {"leaf": 1.0}]}

    assert not physics._coating_values_equal(left, different)
    assert call_count <= 10 * entry_count


def test_d045_refused_species_bound_above_threshold_is_unavailable() -> None:
    report = _d045_report(
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": 6.0e-4,
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_payload["coating_excluded_species"] == [{
        "species": "CrO2",
        "status": "unavailable",
        "reason": "wall_saturation_pressure_refused",
    }]


def test_d045_certain_deposit_over_limit_violates_with_bounded_refused_species() -> None:
    coating = _d045_coating(
        wall_deposit_kg_per_campaign=6.0e-4,
        unqualified_deposition_rate_kg_per_campaign=6.0e-4,
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": 1.0e-4,
        },
    )

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "upstream_wall_deposit_fraction_exceeded"
    )
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] == pytest.approx(7.0e-4)
    assert coating.observed == pytest.approx(7.0e-4)


def test_d045_certain_deposit_over_limit_violates_with_unbounded_refused_species() -> None:
    coating = _d045_coating(
        wall_deposit_kg_per_campaign=6.0e-4,
        unqualified_deposition_rate_kg_per_campaign=6.0e-4,
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
    )

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "upstream_wall_deposit_fraction_exceeded"
    )
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None
    assert coating.observed == pytest.approx(6.0e-4)


def test_d045_over_limit_with_partial_refused_bounds_does_not_zero_fill_total() -> None:
    coating = _d045_coating(
        wall_deposit_kg_per_campaign=6.0e-4,
        unqualified_deposition_rate_kg_per_campaign=6.0e-4,
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2", "SiO"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": 1.0e-4,
        },
    )

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None
    assert coating.observed == pytest.approx(6.0e-4)


def test_d045_two_refused_species_bounds_are_summed_before_limit_check() -> None:
    coating = _d045_coating(
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2", "SiO"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": 3.0e-4,
            "SiO": 3.0e-4,
        },
    )

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] == pytest.approx(6.0e-4)
    # The bound is known and already over the limit, so this branch
    # keeps the non-finite margin. The missing-bound branch does not.
    assert coating.margin == -math.inf


def test_d045_certain_deposit_equal_to_limit_is_clear_without_refused_species() -> None:
    coating = _d045_coating(
        wall_deposit_kg_per_campaign=5.0e-4,
        unqualified_deposition_rate_kg_per_campaign=5.0e-4,
    )

    certain = coating.status_payload["certain_upstream_deposit_kg_per_campaign"]
    limit = coating.status_payload["upstream_wall_deposit_limit_kg_per_campaign"]
    assert certain == limit
    assert coating.feasible
    assert coating.status_payload["coating_verdict"] == "clear"
    assert coating.status_payload["coating_violation_reasons"] == []


def test_d045_refused_flux_upper_bound_equal_to_limit_is_clear() -> None:
    limit = _d045_coating().status_payload[
        "upstream_wall_deposit_limit_kg_per_campaign"
    ]
    coating = _d045_coating(
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
        wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign={
            "CrO2": limit,
        },
    )

    upper = coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ]
    assert upper == limit
    assert coating.feasible
    assert coating.status_payload["coating_verdict"] == "clear"


def _booking_record(
    deposit_kg: float,
    *,
    species: str | None = None,
    segment: str = "A",
) -> dict[str, object]:
    record: dict[str, object] = {
        "scope": "upstream",
        "segment": segment,
        "deposit_kg_per_campaign": deposit_kg,
    }
    if species is not None:
        record["species"] = species
    return record


# Input classes for the refused-species booking identity. ``bounds`` None
# means the report carries no supply map. Mutation names the broken
# pricer that must disagree with the oracle.
_REFUSED_BOOKING_CASES = (
    {
        "name": "measured_replaced_by_supply",
        "charge_kg": 1000.0,
        "records": (_booking_record(0.2, species="SiO"),),
        "refused": ("SiO",),
        "bounds": {"SiO": 0.4},
        "mutation": "add_measured",
        "broken_priced": 0.2,
        "broken_upper": 0.6,
        "broken_verdict": "unavailable",
    },
    {
        "name": "two_segments_booked_once",
        "charge_kg": 1000.0,
        "records": (
            _booking_record(0.2, species="SiO", segment="A"),
            _booking_record(0.15, species="SiO", segment="B"),
        ),
        "refused": ("SiO",),
        "bounds": {"SiO": 0.4},
        "mutation": "add_measured",
        "broken_priced": 0.35,
        "broken_upper": 0.75,
        "broken_verdict": "unavailable",
    },
    {
        "name": "other_species_stays",
        "charge_kg": 1000.0,
        "records": (
            _booking_record(0.1, species="Fe"),
            _booking_record(0.2, species="SiO"),
        ),
        "refused": ("SiO",),
        "bounds": {"SiO": 0.4},
        "mutation": "add_measured",
        "broken_priced": 0.3,
        "broken_upper": 0.7,
        "broken_verdict": "unavailable",
    },
    {
        "name": "other_species_record_order_swapped",
        "charge_kg": 1000.0,
        "records": (
            _booking_record(0.2, species="SiO"),
            _booking_record(0.1, species="Fe"),
        ),
        "refused": ("SiO",),
        "bounds": {"SiO": 0.4},
        "mutation": "add_measured",
        "broken_priced": 0.3,
        "broken_upper": 0.7,
        "broken_verdict": "unavailable",
    },
    {
        "name": "unlabeled_aggregate_stays",
        "charge_kg": 1.0,
        "records": (_booking_record(6.0e-4),),
        "refused": ("CrO2",),
        "bounds": {"CrO2": 1.0e-4},
        "mutation": "drop_unlabeled",
        "broken_priced": 0.0,
        "broken_upper": 1.0e-4,
        "broken_verdict": "clear",
    },
    {
        "name": "authorized_zero_drops_measured",
        "charge_kg": 1000.0,
        "records": (_booking_record(0.2, species="SiO"),),
        "refused": ("SiO",),
        "bounds": {"SiO": 1.0e-15},
        "mutation": "add_measured",
        "broken_priced": 0.2,
        "broken_upper": 0.2,
        "broken_verdict": "clear",
    },
    {
        "name": "measured_over_limit_is_replaced",
        "charge_kg": 1000.0,
        "records": (_booking_record(0.6, species="SiO"),),
        "refused": ("SiO",),
        "bounds": {"SiO": 0.4},
        "mutation": "add_measured",
        "broken_priced": 0.6,
        "broken_upper": 1.0,
        "broken_verdict": "violated",
    },
    {
        "name": "two_supplies_sum_sio_first",
        "charge_kg": 1000.0,
        "records": (),
        "refused": ("SiO", "CrO2"),
        "bounds": {"CrO2": 0.15, "SiO": 0.25},
        "mutation": "first_species_only",
        "broken_priced": 0.0,
        "broken_upper": 0.15,
        "broken_verdict": "clear",
    },
    {
        "name": "two_supplies_sum_cro2_first",
        "charge_kg": 1000.0,
        "records": (),
        "refused": ("CrO2", "SiO"),
        "bounds": {"CrO2": 0.15, "SiO": 0.25},
        "mutation": "first_species_only",
        "broken_priced": 0.0,
        "broken_upper": 0.15,
        "broken_verdict": "clear",
    },
    {
        "name": "missing_bound_keeps_measured",
        "charge_kg": 1000.0,
        "records": (_booking_record(0.2, species="SiO"),),
        "refused": ("SiO",),
        "bounds": None,
        "mutation": "zero_fill_missing",
        "broken_priced": 0.0,
        "broken_upper": None,
        "broken_verdict": "unavailable",
    },
    {
        "name": "one_of_two_bounds_missing",
        "charge_kg": 1000.0,
        "records": (_booking_record(0.1, species="Mg"),),
        "refused": ("SiO", "Mg"),
        "bounds": {"SiO": 0.2},
        "mutation": "zero_fill_missing",
        "broken_priced": 0.0,
        "broken_upper": None,
        "broken_verdict": "unavailable",
    },
)


def _oracle_refused_species_booking(
    charge_kg: float,
    records: tuple[dict[str, object], ...],
    refused: tuple[str, ...],
    bounds: dict[str, float] | None,
) -> dict[str, object]:
    """Booked mass of refused wall species, written from the rule.

    A refused species with a supply is booked once: the supply, or an
    authorized zero when the supply is at or below
    ``charge * MASS_BALANCE_ABORT_PCT / 100``. Measured kilograms of
    that species are the same vapour and are omitted. An unlabeled
    record and a species that was not refused stay. A refused species
    with no supply leaves the upper bound unavailable and keeps its
    measured mass. This does not call the pricer or the product booker.
    """

    from simulator.optimize.evaluate import MASS_BALANCE_ABORT_PCT
    from simulator.optimize.physics import (
        MAX_UPSTREAM_WALL_DEPOSIT_FRACTION_PER_CAMPAIGN,
    )

    bound_map = {} if bounds is None else bounds
    resolution_kg = float(charge_kg) * float(MASS_BALANCE_ABORT_PCT) / 100.0
    limit_kg = (
        float(MAX_UPSTREAM_WALL_DEPOSIT_FRACTION_PER_CAMPAIGN) * float(charge_kg)
    )
    bounded = {species for species in refused if species in bound_map}
    missing = tuple(species for species in refused if species not in bound_map)
    priced = 0.0
    for record in records:
        amount = float(record["deposit_kg_per_campaign"])
        species = record.get("species")
        if species is not None and str(species) in bounded:
            continue
        priced += amount
    if missing:
        upper = None
    else:
        booked = 0.0
        for species in refused:
            supply = float(bound_map[species])
            if supply <= resolution_kg:
                continue
            booked += supply
        upper = priced + booked
    if missing and priced <= limit_kg:
        verdict = "unavailable"
    elif upper is not None and priced <= limit_kg and upper > limit_kg:
        verdict = "unavailable"
    elif priced > limit_kg or (upper is not None and upper > limit_kg):
        verdict = "violated"
    else:
        verdict = "clear"
    return {"priced": priced, "upper": upper, "verdict": verdict}


def _run_refused_booking_case(case: dict[str, object]):
    overrides: dict[str, object] = {
        "feedstock_charge_mass_kg": case["charge_kg"],
        "upstream_wall_deposit_records": [
            dict(record) for record in case["records"]
        ],
        "wall_deposit_kg_per_campaign": 0.0,
        "unqualified_deposition_rate_kg_per_campaign": 0.0,
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": list(case["refused"]),
        },
    }
    if case["bounds"] is not None:
        overrides[
            "wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign"
        ] = dict(case["bounds"])
    return _d045_coating(**overrides)


def _assert_booking_fields(
    coating: object,
    *,
    priced: float,
    upper: float | None,
    verdict: str,
) -> None:
    payload = coating.status_payload
    assert payload["coating_verdict"] == verdict
    assert payload["certain_upstream_deposit_kg_per_campaign"] == pytest.approx(
        priced
    )
    reported = payload["upstream_wall_deposit_upper_bound_kg_per_campaign"]
    if verdict == "unavailable":
        assert coating.status == "unavailable"
        assert coating.feasible is False
    if upper is None:
        assert reported is None
        return
    assert reported == pytest.approx(upper)
    if verdict == "clear":
        assert coating.feasible is True
        return
    if verdict != "unavailable":
        assert coating.feasible is False


def _install_booking_mutation(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Replace the one pricer with a broken copy of the same signature."""

    import simulator.optimize.physics as physics_module

    def _booked_bounds(refused: tuple[str, ...], bounds: dict[str, float]) -> float:
        booked = 0.0
        for species in refused:
            if species in bounds:
                booked += float(bounds[species])
        return booked

    def _add_measured(certain, records, refused, bounds, classified_supply):
        return certain, _booked_bounds(refused, bounds)

    def _drop_unlabeled(certain, records, refused, bounds, classified_supply):
        dropped = 0.0
        for record in records:
            if record.get("species") is None:
                dropped += float(record["deposit_kg_per_campaign"])
        return certain - dropped, _booked_bounds(refused, bounds)

    def _first_species_only(certain, records, refused, bounds, classified_supply):
        for species in refused:
            if species in bounds:
                return certain, float(bounds[species])
        return certain, 0.0

    def _zero_fill_missing(certain, records, refused, bounds, classified_supply):
        replaced = 0.0
        refused_names = {str(species) for species in refused}
        for record in records:
            species = record.get("species")
            if species is not None and str(species) in refused_names:
                replaced += float(record["deposit_kg_per_campaign"])
        return certain - replaced, 0.0

    mutations = {
        "add_measured": _add_measured,
        "drop_unlabeled": _drop_unlabeled,
        "first_species_only": _first_species_only,
        "zero_fill_missing": _zero_fill_missing,
    }
    monkeypatch.setattr(
        physics_module,
        "_priced_upstream_deposit_kg",
        mutations[name],
    )


@pytest.mark.parametrize(
    "case",
    _REFUSED_BOOKING_CASES,
    ids=[case["name"] for case in _REFUSED_BOOKING_CASES],
)
def test_refused_species_supply_is_booked_once_on_the_fraction_gate(
    case: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measured mass of a bounded refused species is not added to its supply.

    0.2 kg measured SiO plus a 0.4 kg supply is 0.4 kg, inside a 0.5 kg
    limit. Adding both is 0.6 kg and rejects the candidate. The same
    identity covers two segments, an unlabeled aggregate, an authorized
    zero, a measurement above the limit, a sum of supplies, and a
    missing bound. Each class has a pricer mutation that publishes the
    other mass.
    """

    oracle = _oracle_refused_species_booking(
        float(case["charge_kg"]),
        case["records"],
        case["refused"],
        case["bounds"],
    )
    coating = _run_refused_booking_case(case)
    _assert_booking_fields(
        coating,
        priced=float(oracle["priced"]),
        upper=oracle["upper"],
        verdict=str(oracle["verdict"]),
    )
    _install_booking_mutation(monkeypatch, str(case["mutation"]))
    mutated = _run_refused_booking_case(case)
    _assert_booking_fields(
        mutated,
        priced=float(case["broken_priced"]),
        upper=case["broken_upper"],
        verdict=str(case["broken_verdict"]),
    )
    assert (
        mutated.status_payload["upstream_wall_deposit_upper_bound_kg_per_campaign"]
        != coating.status_payload["upstream_wall_deposit_upper_bound_kg_per_campaign"]
        or mutated.status_payload["certain_upstream_deposit_kg_per_campaign"]
        != coating.status_payload["certain_upstream_deposit_kg_per_campaign"]
        or mutated.status_payload["coating_verdict"]
        != coating.status_payload["coating_verdict"]
    )


def _species_deposit_kg(deposit: dict[object, object], species: str) -> float:
    total = 0.0
    for key, kg in deposit.items():
        if isinstance(key, tuple) and len(key) == 2 and str(key[1]) == species:
            total += float(kg)
    return total


def test_product_booking_replaces_measured_mass_with_the_same_supply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fraction gate and the product booker both price SiO at 0.4 kg.

    Keeping the 0.2 kg measurement and writing the 0.4 kg supply books
    0.6 kg. ``_replace_species_deposit_with_supply`` is the product
    write. An adder at that function leaves the measurement in place.
    """

    import simulator.optimize.objective as objective_module

    charge_kg = 1000.0
    measured_kg = 0.2
    supply_kg = 0.4
    case = {
        "charge_kg": charge_kg,
        "records": (_booking_record(measured_kg, species="SiO", segment="upstream"),),
        "refused": ("SiO",),
        "bounds": {"SiO": supply_kg},
    }
    oracle = _oracle_refused_species_booking(
        charge_kg,
        case["records"],
        case["refused"],
        case["bounds"],
    )
    coating = _run_refused_booking_case(case)
    _assert_booking_fields(
        coating,
        priced=float(oracle["priced"]),
        upper=oracle["upper"],
        verdict=str(oracle["verdict"]),
    )
    assert oracle["upper"] == pytest.approx(supply_kg)
    from simulator.optimize.physics import _WallSupplyIntegral, _WallSupplyWindow

    supply_window = _WallSupplyWindow(
        run_total_kg={"SiO": supply_kg},
        campaigns_elapsed=1.0,
    )
    monkeypatch.setattr(
        objective_module,
        "_refused_vapour_supply_kg",
        lambda *args, **kwargs: _WallSupplyIntegral(supply_window),
    )
    authority = {
        "authoritative_for_deposit_mass": False,
        "code": "wall_saturation_pressure_refused",
        "wall_saturation_pressure_refused_species": ["SiO"],
        "wall_saturation_pressure_refusals_by_species": {
            "SiO": {"upstream": {"reason": "wall saturation pressure refused"}},
        },
    }
    execution = SimpleNamespace(
        simulator=SimpleNamespace(record=SimpleNamespace(batch_mass_kg=charge_kg)),
        snapshots=(),
    )
    wall = {("upstream", "SiO"): measured_kg}
    booked = objective_module._book_wall_deposits_at_vapour_supply(
        wall,
        authority,
        execution,
    )
    assert _species_deposit_kg(booked["deposit"], "SiO") == pytest.approx(supply_kg)
    assert _species_deposit_kg(booked["deposit"], "SiO") != pytest.approx(
        measured_kg + supply_kg
    )

    def _add_supply(wall_deposit, species, segment, supply):
        key = (segment, species)
        previous = float(wall_deposit.get(key, 0.0))
        wall_deposit[key] = previous + float(supply)

    monkeypatch.setattr(
        objective_module,
        "_replace_species_deposit_with_supply",
        _add_supply,
    )
    added = objective_module._book_wall_deposits_at_vapour_supply(
        {("upstream", "SiO"): measured_kg},
        authority,
        execution,
    )
    assert _species_deposit_kg(added["deposit"], "SiO") == pytest.approx(
        measured_kg + supply_kg
    )


def test_d045_refused_species_without_flux_bound_is_unavailable() -> None:
    report = _d045_report(
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["CrO2"],
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert "upper bound unavailable" in coating.status_reason
    # Certain deposit is 0 on a 1 kg charge. The fraction limit is 5e-4.
    # The missing bound stays unavailable. It is not stored as -inf.
    assert coating.margin == pytest.approx(5.0e-4)
    assert math.isfinite(coating.margin)


def test_d045_inapplicable_carrier_is_excluded_and_feasible() -> None:
    report = _d045_report(
        output_status="status_bearing",
        status_reason=(
            "Wall routing carried non-authoritative vapour evidence "
            "(P2=refused); zero wall deposition cannot be certified. "
            "Wall saturation includes EXTRAPOLATED quantities."
        ),
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": True,
            "vapour_carrier_authority_by_species": {
                "P2": {
                    "species_id": "P2",
                    "refusal_code": "inapplicable_by_declared_predicate",
                    "is_refused": True,
                    "extra": {
                        "applicability_evidence": {
                            "code": "inapplicable_by_declared_predicate",
                            "flux_dormant": True,
                        },
                    },
                },
            },
        },
    )

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status_payload["not_applicable_carrier_species"] == ["P2"]
    assert coating.status_payload["not_applicable_by_species"]["P2"][
        "refusal_code"
    ] == "inapplicable_by_declared_predicate"


def test_wall_authority_records_inapplicable_carrier_without_unknown_status() -> None:
    authority = wall_deposit_sticking_authority_status(
        {("hot_wall", "Fe"): 0.0},
        {
            "vapour_carrier_authority_by_species": {
                "P2": {
                    "species_id": "P2",
                    "refusal_code": "inapplicable_by_declared_predicate",
                    "is_refused": True,
                    "extra": {
                        "applicability_evidence": {
                            "code": "inapplicable_by_declared_predicate",
                            "flux_dormant": True,
                        },
                    },
                },
            },
        },
    )

    assert authority["not_applicable_carrier_species"] == ["P2"]
    assert authority["not_applicable_by_species"]["P2"]["refusal_code"] == (
        "inapplicable_by_declared_predicate"
    )
    assert "P2" not in authority["non_authoritative_carrier_species"]
    assert "P2" not in authority["refused_carrier_species"]


@pytest.mark.parametrize(
    ("species", "wall_temperature_C", "pressure_pa", "deposit_kg"),
    (
        ("Na", 400.0, 100.0, 0.3164430882678186),
        ("Na", 20.0, 100.0, 0.3164430882678186),
        ("K", 400.0, 100.0, 0.2821829005105212),
        ("Mg", 400.0, 100.0, 0.1290796280282575),
        ("Fe", 1400.0, 100.0, 0.078721439669855),
        ("SiO", 20.0, 100.0, 0.5888592104624205),
    ),
)
def test_review_table_flagged_upstream_deposits_fail_no_coating_gate(
    species: str,
    wall_temperature_C: float,
    pressure_pa: float,
    deposit_kg: float,
) -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": deposit_kg,
        "unqualified_deposition_rate_kg_per_campaign": deposit_kg,
        "authoritative_for_resinter": False,
        "output_status": "non-authoritative-threshold",
        "status_reason": "wall saturation pressure extrapolated",
        "coating_constraint_mode": "no_unqualified_deposition",
        "coating_constraint_authoritative": True,
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_extrapolated",
            "wall_saturation_pressure_extrapolations_by_species": {
                species: {"wall_temperature_C": wall_temperature_C},
            },
        },
        "upstream_wall_deposit_records": [{
            "scope": "upstream",
            "segment": "hot_wall",
            "species": species,
            "wall_temperature_C": wall_temperature_C,
            "pressure_pa": pressure_pa,
            "deposit_kg_per_campaign": deposit_kg,
        }],
    }

    result = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    )
    coating = result.margins["coating"]

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.status == "warning"
    assert coating.authoritative is False
    reason = coating.status_payload["coating_violation_reasons"][0]
    assert reason["reason"] == "positive_upstream_wall_deposit"
    assert reason["species"] == species
    assert reason["deposit_kg_per_campaign"] == pytest.approx(deposit_kg)
    assert coating.status_payload["coating_authority_flags"]["code"] == (
        "wall_saturation_pressure_extrapolated"
    )


def test_review_table_clean_na_500_c_is_feasible() -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "unqualified_deposition_rate_kg_per_campaign": 0.0,
        "authoritative_for_resinter": False,
        "output_status": "non-authoritative-threshold",
        "status_reason": "resinter threshold is not grounded",
        "coating_constraint_mode": "no_unqualified_deposition",
        "coating_constraint_authoritative": True,
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": True,
            "code": "wall_deposit_sticking_alpha_provenance",
        },
    }

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status == "available"
    assert coating.status_payload["coating_violation_reasons"] == []


def test_review_table_fe_1400_c_100_pa_fails_from_dew_point_finding() -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "authoritative_for_resinter": True,
        "output_status": "authoritative",
        "status_reason": "",
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": True,
        },
        "coating_diagnostics": {
            "upstream_hot_wall_findings": [{
                "segment": "stage_0_to_stage_1",
                "species": "Fe",
                "wall_temperature_C": 1400.0,
                "pressure_pa": 100.0,
                "finding": "p_i > P_sat,i(T_wall)",
            }],
        },
    }

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status == "warning"
    assert coating.status_payload["coating_verdict"] == "clear"
    assert coating.status_payload["coating_violation_reasons"] == []
    assert coating.status_payload["coating_warning_flags"][0]["reason"] == (
        "upstream_hot_wall_supersaturation"
    )


def test_refused_wall_quantity_is_unavailable_not_zero() -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "authoritative_for_resinter": False,
        "output_status": "status_bearing",
        "status_reason": "wall saturation pressure refused",
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["Na"],
        },
    }

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_reason == "wall saturation pressure refused"


def test_silica_exposed_to_alkali_finding_fails_coating_gate() -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "authoritative_for_resinter": True,
        "output_status": "authoritative",
        "status_reason": "",
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": True,
        },
        "coating_diagnostics": {
            "silica_exposed_to_alkali_findings": [{
                "key": "silica_exposed_to_alkali",
                "stage_number": 3,
                "species": "Na",
            }],
        },
    }

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert not coating.feasible
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "silica_exposed_to_alkali"
    )


def test_designated_condenser_capture_only_is_not_coating() -> None:
    result = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _trace(condensed=({(3, "Na"): 0.316},))
    )

    assert result.feasible
    assert result.margins["coating"].feasible
    assert result.margins["coating"].status_payload["coating_verdict"] == "clear"


def test_designated_condenser_record_blocks_aggregate_upstream_fallback() -> None:
    report = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.5,
        "unqualified_deposition_rate_kg_per_campaign": 0.5,
        "authoritative_for_resinter": True,
        "output_status": "authoritative",
        "status_reason": "",
        "coating_constraint_mode": "no_unqualified_deposition",
        "coating_constraint_authoritative": True,
        "upstream_wall_deposit_records": [{
            "scope": "designated_condenser",
            "segment": "stage_3_to_condenser",
            "species": "Na",
            "deposit_kg_per_campaign": 0.5,
        }],
    }

    coating = PhysicsConstraintSet(active_gates=("coating",)).evaluate(
        _valid_trace_object(wall_fouling_report=report)
    ).margins["coating"]

    assert coating.feasible
    assert coating.status_payload["coating_verdict"] == "clear"
    assert coating.status_payload["coating_violation_reasons"] == []


@pytest.mark.parametrize(
    "report",
    (
        None,
        {},
        {"campaigns_to_resinter_total": "unknown"},
    ),
)
def test_malformed_runner_fouling_report_fails_loud(report: object) -> None:
    with pytest.raises(CoatingFeasibilityReportError):
        PhysicsConstraintSet().evaluate(
            _valid_trace_object(wall_fouling_report=report)
        )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("output_status", None),
        ("status_reason", {"message": "bad"}),
    ),
)
def test_malformed_runner_fouling_status_fields_fail_loud(
    field: str,
    value: object,
) -> None:
    report = {
        "campaigns_to_resinter_total": 9.5,
        "authoritative_for_resinter": True,
        "output_status": "authoritative",
        "status_reason": "",
    }
    report[field] = value

    with pytest.raises(CoatingFeasibilityReportError, match=field):
        PhysicsConstraintSet().evaluate(
            _valid_trace_object(wall_fouling_report=report)
        )


def test_non_authoritative_bad_coating_fails_with_warning() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "K"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.K",
            value=0.01,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "K"): 0.05},),
        wall_deposit_sticking_authority=_wall_deposit_sticking_authority(
            "K",
            cited=False,
        ),
    )

    result = constraints.evaluate(trace)
    coating = result.margins["coating"]

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.authoritative is False
    assert coating.status == "warning"
    assert coating.observed == pytest.approx(0.2)
    assert "coating constraint violated" in coating.detail
    assert "non-authoritative" in coating.detail


def test_authoritative_positive_coating_fails_no_coating_gate() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "SiO"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.SiO",
            value=1.0,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
        wall_deposit_sticking_authority=_wall_deposit_sticking_authority(
            "SiO",
            cited=True,
        ),
    )

    result = constraints.evaluate(trace)
    coating = result.margins["coating"]

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.authoritative is True
    assert coating.observed == pytest.approx(20.0)
    assert "coating constraint violated" in coating.detail


def test_unconfigured_kg_limit_still_fails_authoritative_coating_gate() -> None:
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
        wall_deposit_sticking_authority=_wall_deposit_sticking_authority(
            "SiO",
            cited=True,
        ),
    )

    coating = PhysicsConstraintSet().coating(trace)

    assert not coating.feasible
    assert coating.authoritative is True
    assert coating.margin == pytest.approx(0.0)
    assert coating.observed == math.inf
    assert "absolute kg limit unconfigured" in coating.detail
    assert coating.status_payload["coating_verdict"] == "violated"


def test_wall_pressure_refusal_without_deposit_is_unavailable_for_direct_gate() -> None:
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({},),
        wall_deposit_sticking_authority={
            "wall_saturation_pressure_refusals_by_species": {
                "SiO": {
                    "hot_wall": {
                        "status": "refused",
                        "output_status": "status_bearing",
                    }
                }
            }
        },
    )

    coating = PhysicsConstraintSet().coating(trace)

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.authoritative is False
    assert coating.observed is None
    assert coating.margin == -math.inf
    assert coating.status_payload["coating_verdict"] == "unavailable"
    refusals = coating.status_payload[
        "wall_saturation_pressure_refusals_by_species"
    ]
    assert refusals["SiO"]["hot_wall"]["status"] == "refused"


def test_coating_and_segment_allowable_readout_reports_small_wall_deposit_margin() -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        ("hot_wall", "SiO"): ThresholdSpec(
            id="allowable_wall_deposit_kg.hot_wall.SiO",
            value=1.0,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({("hot_wall", "SiO"): 0.05},),
        wall_zone_by_segment={"hot_wall": "Hottest"},
    )

    result = constraints.evaluate(trace)
    coating = result.margins["coating"]

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    assert not coating.feasible
    assert coating.observed == pytest.approx(20.0)
    assert coating.margin > 0.0
    assert "Hottest/hot_wall/SiO" in coating.detail


@pytest.mark.parametrize(
    ("trace", "expected_detail"),
    (
        (
            _valid_trace_object(
                wall_deposit_by_segment_species_delta=(
                    {("hot_wall", "SiO"): 0.05},
                ),
            ),
            "wall_zone_by_segment trace is missing for wall deposit",
        ),
        (
            _valid_trace_object(
                wall_deposit_by_segment_species_delta=(
                    {("hot_wall", "SiO"): 0.05},
                ),
                wall_zone_by_segment={},
            ),
            "missing wall zone for segment hot_wall",
        ),
    ),
)
def test_coating_positive_wall_deposit_requires_real_zone_trace(
    trace: object,
    expected_detail: str,
) -> None:
    coating = PhysicsConstraintSet().coating(trace)

    assert not coating.feasible
    assert "fail-closed" in coating.detail
    assert expected_detail in coating.detail
    assert "unbucketed" not in coating.detail


@pytest.mark.parametrize(
    ("segment", "zone"),
    (
        ("hot_wall", "Hottest"),
        ("mid_wall", "Hot"),
        ("cool_wall", "Rest"),
    ),
)
def test_non_authoritative_coating_readout_uses_declared_wall_zone_buckets(
    segment: str,
    zone: str,
) -> None:
    constraints = PhysicsConstraintSet(allowable_wall_deposit_kg={
        (segment, "SiO"): ThresholdSpec(
            id=f"allowable_wall_deposit_kg.{segment}.SiO",
            value=0.01,
            units="kg",
            source="engineering_envelope",
            source_ref="test profile coating capacity",
        )
    })
    trace = _trace(
        condensed=({(3, "SiO"): 20.0},),
        wall=({(segment, "SiO"): 0.05},),
        wall_zone_by_segment={segment: zone},
    )

    coating = constraints.coating(trace)

    # The flag changes the label, not the no-coating verdict.
    assert not coating.feasible
    assert coating.authoritative is False
    assert coating.status == "warning"
    assert coating.margin < 0.0
    assert "coating constraint violated" in coating.detail
    assert "reported-only" in coating.detail
    assert f"{zone}/{segment}/SiO" in coating.detail
    assert "unbucketed" not in coating.detail


@pytest.mark.parametrize(
    ("gate", "trace"),
    (
        (
            "delivered_stream_purity",
            _valid_trace_object(condensed_by_stage_species_delta=()),
        ),
        (
            "coating",
            _valid_trace_object(wall_deposit_by_segment_species_delta=None),
        ),
        (
            "extraction_completeness",
            _valid_trace_object(
                product_ledger_kg={},
                terminal_rump_by_species_kg={},
                yield_disposition_fraction_table_rows=None,
            ),
        ),
        (
            "knudsen_viscous",
            _valid_trace_object(
                snapshots=(
                    _kn_snapshot(
                        knudsen_regime_summary={
                            "status": "ok",
                            "regime": "viscous",
                            "knudsen_number": 0.001,
                        }
                    ),
                )
            ),
        ),
        (
            "furnace_temperature",
            _valid_trace_object(
                snapshots=(),
                condensed_by_stage_species_delta=(),
                wall_deposit_by_segment_species_delta=(),
            ),
        ),
    ),
)
def test_missing_required_trace_data_fails_closed_for_all_gates(
    gate: str,
    trace: object,
) -> None:
    result = PhysicsConstraintSet(active_gates=(gate,)).evaluate(trace)

    assert result.feasible is (gate == "delivered_stream_purity")
    assert result.margins[gate].feasible is (gate == "delivered_stream_purity")
    assert result.margins[gate].margin < 0.0
    if gate == "extraction_completeness":
        assert result.margins[gate].status == "unavailable"
        assert result.margins[gate].observed is None
    else:
        assert "fail-closed" in result.margins[gate].detail


@pytest.mark.parametrize(
    "condensed",
    (
        ({},),
        ({(3, "SiO"): 0.0},),
    ),
)
def test_delivered_stream_purity_empty_or_zero_stream_is_finite_infeasible(
    condensed: tuple[dict[tuple[int, str], float], ...],
) -> None:
    margin = PhysicsConstraintSet().delivered_stream_purity(_trace(condensed=condensed))

    assert not margin.feasible
    assert margin.margin < 0.0
    assert margin.observed == pytest.approx(0.0)
    assert math.isfinite(margin.margin)
    assert math.isfinite(margin.observed)
    assert "zero delivered stream" in margin.detail


def test_delivered_stream_purity_delta_count_mismatch_fails_closed() -> None:
    trace = _valid_trace_object(condensed_by_stage_species_delta=())

    margin = PhysicsConstraintSet().delivered_stream_purity(trace)

    assert not margin.feasible
    assert margin.margin < 0.0
    assert "does not match snapshots" in margin.detail


def test_knudsen_viscous_global_only_summary_fails_closed() -> None:
    trace = _valid_trace_object(
        snapshots=(
            _kn_snapshot(
                knudsen_regime_summary={
                    "status": "ok",
                    "regime": "viscous",
                    "knudsen_number": 0.001,
                }
            ),
        )
    )

    margin = PhysicsConstraintSet().knudsen_viscous(trace)

    assert not margin.feasible
    assert margin.margin < 0.0
    assert "fail-closed" in margin.detail


def test_knudsen_nonviscous_segment_is_finite_continuous_constraint() -> None:
    trace = _valid_trace_object(
        snapshots=(
            _kn_snapshot(
                knudsen_regime_summary={
                    "status": "ok",
                    "regime": "viscous",
                    "knudsen_number": 0.001,
                    "segments": [
                        {
                            "name": "hot_wall",
                            "knudsen_number": 0.02,
                            "regime": "transition",
                        }
                    ],
                }
            ),
        )
    )

    margin = PhysicsConstraintSet().knudsen_viscous(trace)

    assert margin.feasible
    assert margin.margin < 0.0
    assert math.isfinite(margin.margin)


def test_extraction_completeness_counts_cr2o3_as_two_cr_equivalent_mol() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Cr",),
        residual_species_by_target={"Cr": ("Cr2O3", "Cr")},
    )
    trace = _trace(
        condensed=({(1, "Cr"): 1.0},),
        products={"Cr": MOLAR_MASS["Cr"] / 1000.0},
        rump={"Cr2O3": MOLAR_MASS["Cr2O3"] / 1000.0},
        yield_disposition_fraction_table_rows=(
            {
                "element": "Cr",
                "destination_mol_atoms": {
                    "product_condensed": 1.0,
                    "melt_retained": 2.0,
                    "cleanup_sequestered": 0.25,
                },
            },
        ),
    )

    margin = constraints.extraction_completeness(trace)

    assert not margin.feasible
    assert margin.observed == pytest.approx(1.0 / 3.0)
    assert "denominator_target_equiv_mol=3" in margin.detail


def test_extraction_completeness_uses_per_species_minimum() -> None:
    def fe_threshold(value: float) -> ThresholdSpec:
        return ThresholdSpec(
            id="extraction_completeness_min[Fe]",
            value=value,
            units="fraction",
            source="profile",
            source_ref="test target.extraction.completeness_min.Fe",
        )

    products = {"Fe": 0.86 * MOLAR_MASS["Fe"] / 1000.0}
    rump = {"FeO": 0.14 * MOLAR_MASS["FeO"] / 1000.0}
    trace = _trace(
        condensed=({(1, "Fe"): 1.0},),
        products=products,
        rump=rump,
        yield_disposition_fraction_table_rows=(
            {
                "element": "Fe",
                "destination_mol_atoms": {
                    "product_condensed": 0.86,
                    "melt_retained": 0.14,
                },
            },
        ),
    )
    loose = PhysicsConstraintSet(
        target_species=("Fe",),
        extraction_min_fraction_by_species={"Fe": fe_threshold(0.85)},
    )
    tight = PhysicsConstraintSet(
        target_species=("Fe",),
        extraction_min_fraction_by_species={"Fe": fe_threshold(0.95)},
    )

    loose_margin = loose.extraction_completeness(trace)
    tight_margin = tight.extraction_completeness(trace)

    assert loose_margin.feasible
    assert loose_margin.observed == pytest.approx(0.86)
    assert loose_margin.margin == pytest.approx(0.01)
    assert loose_margin.threshold.value == pytest.approx(0.85)
    assert not tight_margin.feasible
    assert tight_margin.observed == pytest.approx(0.86)
    assert tight_margin.margin == pytest.approx(-0.09)
    assert tight_margin.threshold.value == pytest.approx(0.95)


def test_extraction_completeness_gate_uses_yield_disposition_over_provenance() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("K",),
        residual_species_by_target={"K": ("K2O", "K")},
    )
    trace = _trace(
        condensed=({(4, "K"): 1.0},),
        products={"K": MOLAR_MASS["K"] / 1000.0},
        rump={"K2O": MOLAR_MASS["K2O"] / 1000.0},
        extraction_completeness_by_target={
            "K": {
                "completeness_fraction": 1.0,
                "product_target_equiv_mol": 1.0,
                "residual_target_equiv_mol": 0.0,
                "denominator_target_equiv_mol": 1.0,
                "reason": "legacy carried value",
            },
        },
        yield_disposition_fraction_table_rows=(
            {
                "element": "K",
                "destination_mol_atoms": {
                    "product_condensed": 3.0,
                    "melt_retained": 1.0,
                },
            },
        ),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)

    assert not margin.feasible
    assert margin.observed == pytest.approx(0.75)
    assert "legacy carried value" not in margin.detail
    target = report["targets"]["K"]
    assert target["completeness_fraction"] == pytest.approx(0.75)
    assert target["left_melt_target_equiv_mol"] == pytest.approx(3.0)
    assert report["status"] == "reported"


def test_extraction_completeness_gate_ignores_conflicting_legacy_provenance() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
    )
    trace = _trace(
        condensed=({(3, "Fe"): 1.0},),
        products={},
        rump={"FeO": 100.0},
        extraction_completeness_by_target={
            "Fe": {
                "completeness_fraction": 1.0,
                "product_target_equiv_mol": 1.0,
                "residual_target_equiv_mol": 0.0,
                "denominator_target_equiv_mol": 1.0,
                "reason": "self-certified",
            },
        },
        yield_disposition_fraction_table_rows=(
            {
                "element": "Fe",
                "destination_mol_atoms": {
                    "product_condensed": 1.0,
                    "melt_retained": 1.0,
                },
            },
        ),
    )

    margin = constraints.extraction_completeness(trace)

    assert not margin.feasible
    assert margin.observed == pytest.approx(0.5)
    assert "contradicts ledger" not in margin.detail


def test_extraction_completeness_gate_uses_yield_disposition_without_product_ledgers() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("FeO", "Fe")},
    )
    trace = SimpleNamespace(
        extraction_completeness_by_target={
            "Fe": {
                "completeness_fraction": 1.0,
                "product_target_equiv_mol": 1.0,
                "residual_target_equiv_mol": 0.0,
                "denominator_target_equiv_mol": 1.0,
                "reason": "self-certified",
            },
        },
        yield_disposition_fraction_table_rows=(
            {
                "element": "Fe",
                "destination_mol_atoms": {
                    "offgas_vented": 0.95,
                    "melt_retained": 0.05,
                },
            },
        ),
    )

    margin = constraints.extraction_completeness(trace)
    report = extraction_completeness_report(trace, constraints)

    assert not hasattr(trace, "product_ledger_kg")
    assert not hasattr(trace, "terminal_rump_by_species_kg")
    assert margin.feasible
    assert margin.margin == pytest.approx(0.0)
    assert margin.observed == pytest.approx(0.95)
    assert margin.status == "available"
    assert report["completeness_fraction"] == pytest.approx(0.95)
    assert report["status"] == "reported"
    assert not report["reason"]


def test_per_species_extraction_thresholds_must_cover_targets() -> None:
    threshold = ThresholdSpec(
        id="extraction_completeness_min[Fe]",
        value=0.85,
        units="fraction",
        source="profile",
        source_ref="test target.extraction.completeness_min.Fe",
    )

    with pytest.raises(ValueError, match="missing thresholds"):
        PhysicsConstraintSet(
            target_species=("Fe", "K"),
            extraction_min_fraction_by_species={"Fe": threshold},
        )


def test_extraction_completeness_reports_target_denominator_residual_and_product_bin() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Cr",),
        residual_species_by_target={"Cr": ("Cr2O3", "Cr")},
    )
    trace = _trace(
        condensed=({(1, "Cr"): 1.0},),
        products={"Cr": MOLAR_MASS["Cr"] / 1000.0},
        rump={"Cr2O3": MOLAR_MASS["Cr2O3"] / 1000.0},
        yield_disposition_fraction_table_rows=(
            {
                "element": "Cr",
                "destination_mol_atoms": {
                    "product_condensed": 1.0,
                    "melt_retained": 2.0,
                    "cleanup_sequestered": 0.25,
                },
            },
        ),
    )

    report = extraction_completeness_report(trace, constraints)
    target = report["targets"]["Cr"]

    assert report["status"] == "reported"
    assert report["conclusion"] == "reported"
    assert report["worst_target_species"] == "Cr"
    assert report["completeness_fraction"] == pytest.approx(1.0 / 3.0)
    assert target["target_species"] == "Cr"
    assert target["status"] == "reported"
    assert target["denominator_account"] == (
        "yield_disposition.fraction_table.destination_mol_atoms"
    )
    assert target["denominator_basis"] == (
        "target-equivalent amount in the melt at the start of the evaluated "
        "span, partitioned into left and not-left yield-disposition bins; "
        "cleanup-sequestered amount is reported separately"
    )
    assert target["completeness_basis"] == "material_that_left_the_melt"
    assert target["allowed_residual"]["account"] == (
        "yield_disposition.fraction_table.destination_mol_atoms"
    )
    assert target["allowed_residual"]["bins"] == (
        YIELD_DISPOSITION_MELT_BOUNDARY_PARTITION.not_left_melt
    )
    assert target["allowed_residual"]["fraction"] == pytest.approx(0.05)
    assert target["allowed_residual"]["target_equiv_mol"] == pytest.approx(0.15)
    assert target["product_bin"] == "Cr"
    assert target["product_account"] == "product_ledger_kg"
    assert target["product_target_equiv_mol"] == pytest.approx(1.0)
    assert target["residual_target_equiv_mol"] == pytest.approx(2.0)
    assert target["denominator_target_equiv_mol"] == pytest.approx(3.0)
    assert target["feedstock_recovered_reagent_target_equiv_mol"] == pytest.approx(
        0.0
    )
    assert target["credit_line_reagent_target_equiv_mol"] == pytest.approx(0.0)
    assert target["external_additive_reagent_target_equiv_mol"] == pytest.approx(0.0)
    assert target["denominator_basis_source"] == (
        "yield_disposition_left_plus_not_left_target_element_mol"
    )
    assert target["cleanup_sequestered_target_equiv_mol"] == pytest.approx(0.25)
    assert target["captured_basis_completeness_fraction"] == pytest.approx(1.0 / 3.0)

    missing = extraction_completeness_report(
        _trace(
            condensed=({(1, "Cr"): 1.0},),
            products={},
            rump={},
            yield_disposition_fraction_table_rows=None,
        ),
        constraints,
    )
    missing_target = missing["targets"]["Cr"]
    assert missing["status"] == "insufficient-evidence"
    assert missing["conclusion"] == "inconclusive"
    assert missing["completeness_fraction"] is None
    _assert_insufficient_target_evidence_is_unknown(missing_target)
    assert "yield-disposition fraction table is unavailable" in missing_target[
        "reason"
    ]

    sim = SimpleNamespace(
        train=SimpleNamespace(stages=()),
        product_ledger=lambda: {"Cr": MOLAR_MASS["Cr"] / 1000.0},
        _terminal_rump_by_species=lambda: {
            "Cr2O3": MOLAR_MASS["Cr2O3"] / 1000.0,
        },
    )
    summary = product_summary(
        SimpleNamespace(simulator=sim, trace=trace),
        {"constraints": {"target_species": ["Cr"]}},
    )

    assert summary["extraction_completeness"]["targets"]["Cr"]["product_bin"] == "Cr"
    assert "campaigns_to_resinter_total" not in summary


@pytest.mark.parametrize(
    "trace",
    (
        None,
        SimpleNamespace(product_ledger_kg={"Cr": MOLAR_MASS["Cr"] / 1000.0}),
    ),
)
def test_extraction_completeness_report_missing_melt_boundary_never_zero_fills(
    trace: object,
) -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Cr",),
        residual_species_by_target={"Cr": ("Cr2O3", "Cr")},
    )

    report = extraction_completeness_report(trace, constraints)
    target = report["targets"]["Cr"]

    assert report["status"] == "insufficient-evidence"
    assert report["conclusion"] == "inconclusive"
    assert report["completeness_fraction"] is None
    assert "yield-disposition fraction table is unavailable" in report["reason"]
    assert "yield-disposition fraction table is unavailable" in target["reason"]
    _assert_insufficient_target_evidence_is_unknown(target)


def test_extraction_completeness_report_unknown_residual_map_never_zero_fills() -> None:
    constraints = PhysicsConstraintSet(
        target_species=("Cr",),
        residual_species_by_target={},
    )
    trace = _trace(
        condensed=({(1, "Cr"): 1.0},),
        products={"Cr": MOLAR_MASS["Cr"] / 1000.0},
        rump={"Cr2O3": MOLAR_MASS["Cr2O3"] / 1000.0},
        yield_disposition_fraction_table_rows=None,
    )

    report = extraction_completeness_report(trace, constraints)
    target = report["targets"]["Cr"]

    assert report["status"] == "insufficient-evidence"
    assert report["conclusion"] == "inconclusive"
    assert "no residual species map for Cr" in report["reason"]
    assert "no residual species map for Cr" in target["reason"]
    _assert_insufficient_target_evidence_is_unknown(target)


def test_constraint_digest_changes_when_threshold_changes() -> None:
    base = PhysicsConstraintSet()
    tightened = PhysicsConstraintSet(
        furnace_T_max_C=ThresholdSpec(
            id="furnace_T_max_C",
            value=1700.0,
            units="degC",
            source="code_default",
            source_ref="test tightened furnace ceiling",
        )
    )

    assert physics_constraints_digest(tightened) != physics_constraints_digest(base)


def test_extraction_completeness_gate_margin_matches_7913470_golden() -> None:
    """GateMargin follows the melt-boundary rows, not provisional capture."""

    # The old captured-ledger margins were +0.04233584 for SiO and
    # +0.04176683 for the multi-target case. The rows below now own those
    # values: SiO has 9.5 left / 0.5 not-left, so 9.5 / 10 - 0.95 = 0;
    # K is the multi-target minimum at 98 / (98 + 2) - 0.95 = +0.03.

    constraints = PhysicsConstraintSet()
    threshold = constraints.extraction_min_fraction

    zero_denom = constraints.extraction_completeness(
        _trace(
            condensed=({(3, "SiO"): 20.0},),
            products={},
            rump={},
            yield_disposition_fraction_table_rows=(
                {
                    "element": "Si",
                    "destination_mol_atoms": {
                        "product_condensed": 0.0,
                        "melt_retained": 0.0,
                    },
                },
            ),
        )
    )
    assert zero_denom.gate == "extraction_completeness"
    assert zero_denom.feasible is False
    assert zero_denom.margin == -math.inf
    assert zero_denom.observed is None
    assert zero_denom.status == "unavailable"
    assert zero_denom.threshold == threshold
    assert zero_denom.detail == (
        "fail-closed: SiO: empty left-plus-not-left denominator "
        "for SiO"
    )

    cr_constraints = PhysicsConstraintSet(
        target_species=("Cr",),
        residual_species_by_target={"Cr": ("Cr2O3", "Cr")},
    )
    cr_trace = _trace(
        condensed=({(1, "Cr"): 1.0},),
        products={"Cr": MOLAR_MASS["Cr"] / 1000.0},
        rump={"Cr2O3": MOLAR_MASS["Cr2O3"] / 1000.0},
        yield_disposition_fraction_table_rows=(
            {
                "element": "Cr",
                "destination_mol_atoms": {
                    "product_condensed": 1.0,
                    "melt_retained": 2.0,
                },
            },
        ),
    )
    cr_margin = cr_constraints.extraction_completeness(cr_trace)
    assert cr_margin.feasible is False
    assert cr_margin.margin == pytest.approx(-0.6166666666666667)
    assert cr_margin.observed == pytest.approx(1.0 / 3.0)
    assert "left_melt_target_equiv_mol=1" in cr_margin.detail
    assert "not_left_melt_target_equiv_mol=2" in cr_margin.detail

    sio_margin = constraints.extraction_completeness(
        _trace(
            condensed=({(3, "SiO"): 20.0},),
            yield_disposition_fraction_table_rows=(
                {
                    "element": "Si",
                    "destination_mol_atoms": {
                        "product_condensed": 9.5,
                        "melt_retained": 0.5,
                    },
                },
            ),
        )
    )
    assert sio_margin.feasible is True
    assert sio_margin.margin == pytest.approx(0.0)
    assert sio_margin.observed == pytest.approx(0.95)
    assert "left_melt_target_equiv_mol=9.5" in sio_margin.detail
    assert "not_left_melt_target_equiv_mol=0.5" in sio_margin.detail

    multi_constraints = PhysicsConstraintSet(
        target_species=("Na", "K", "Fe", "SiO"),
    )
    multi_trace = _trace(
        condensed=({(1, "Fe"): 5.0, (3, "SiO"): 20.0},),
        products={"SiO": 95.0, "Fe": 10.0, "Na": 1.0, "K": 1.0},
        rump={"SiO2": 0.1, "FeO": 0.1, "Na2O": 0.01, "K2O": 0.01},
        yield_disposition_fraction_table_rows=(
            {
                "element": "Na",
                "destination_mol_atoms": {
                    "product_condensed": 99.0,
                    "melt_retained": 1.0,
                },
            },
            {
                "element": "K",
                "destination_mol_atoms": {
                    "product_condensed": 98.0,
                    "melt_retained": 2.0,
                },
            },
            {
                "element": "Fe",
                "destination_mol_atoms": {
                    "product_condensed": 99.0,
                    "melt_retained": 1.0,
                },
            },
            {
                "element": "Si",
                "destination_mol_atoms": {
                    "product_condensed": 99.0,
                    "melt_retained": 1.0,
                },
            },
        ),
    )
    multi_margin = multi_constraints.extraction_completeness(multi_trace)
    assert multi_margin.feasible is True
    assert multi_margin.margin == pytest.approx(0.03)
    assert multi_margin.observed == pytest.approx(0.98)
    assert "not_left_melt_target_equiv_mol=2" in multi_margin.detail

    exc_constraints = PhysicsConstraintSet(
        target_species=("Fe",),
        residual_species_by_target={"Fe": ("NotARealFormula",)},
    )
    exc_margin = exc_constraints.extraction_completeness(
        _trace(
            condensed=({(1, "Fe"): 1.0},),
            products={},
            rump={"NotARealFormula": 1.0},
            yield_disposition_fraction_table_rows=(
                {
                    "element": "Fe",
                    "destination_mol_atoms": {
                        "product_condensed": 90.0,
                        "melt_retained": 10.0,
                    },
                },
            ),
        )
    )
    # Previously the invalid captured residual formula made this unavailable
    # (margin=-inf, observed=None). Its independent boundary row is 90 left /
    # 10 not-left, so 90 / 100 - 0.95 = -0.05.
    assert exc_margin.feasible is False
    assert exc_margin.margin == pytest.approx(-0.05)
    assert exc_margin.observed == pytest.approx(0.9)
    assert exc_margin.status == "available"
    assert "captured_basis_completeness_fraction=unavailable" in exc_margin.detail


def test_extraction_completeness_counts_cartridge_residue_with_the_vapor_contract() -> None:
    """Residue Fe stays off the separated ledger and in the captured numerator.

    Element balance, mol Fe / mol Fe. The condensation train holds 0.25 mol
    Fe and the cartridge residue holds another 0.25 mol Fe. Cleaned-melt
    FeO holds 0.5 mol, and FeO has one Fe atom, so the residual is 0.5 mol
    Fe. Captured / (captured + residual) = 0.50 / 1.00 = 0.50. Dropping
    the residue parcel is 0.25 / 0.75. The vapour contract counts the
    residue account. The report must match 0.50 with the carried
    provenance and without it. A non-iron residue species must not raise.
    """
    from dataclasses import replace
    from pathlib import Path

    import yaml

    from simulator.account_ids import ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
    from simulator.accounting import AtomLedger
    from simulator.accounting.completeness import (
        completion_contracts_from_setpoints,
        vapor_contract_completeness,
    )
    from simulator.accounting.queries import AccountingQueries

    train_mol = 0.25
    residue_fe_mol = 0.25
    residual_feo_mol = 0.5
    captured_mol = train_mol + residue_fe_mol
    expected_fraction = captured_mol / (captured_mol + residual_feo_mol)
    omitted_fraction = train_mol / (train_mol + residual_feo_mol)

    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.condensation_train",
        {"Fe": train_mol},
        source="condensation train",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
        {"Fe": residue_fe_mol, "SiO2": 1.0},
        source="stage-4 cartridge solids",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"FeO": residual_feo_mol},
        source="cleaned melt",
        material_origin="feedstock",
    )
    sim = SimpleNamespace(
        atom_ledger=ledger,
        train=SimpleNamespace(stages=[]),
        _unspent_additive_reagents_kg=lambda: {},
        record=SimpleNamespace(snapshots=(), additives_kg={}),
        condensation_model=None,
    )
    queries = AccountingQueries(sim)
    setpoints = yaml.safe_load(
        (
            Path(__file__).resolve().parent.parent / "data" / "setpoints.yaml"
        ).read_text()
    )
    contract = next(
        item
        for item in completion_contracts_from_setpoints(setpoints)
        if item.contract_id == "C2A_continuous.Fe.vapor"
    )
    vapor = vapor_contract_completeness(contract, queries)
    assert vapor.completeness_fraction == pytest.approx(expected_fraction)
    assert vapor.completeness_fraction != pytest.approx(omitted_fraction)

    sim._last_extraction_completeness_diagnostic = {
        "detail_by_target_species": {
            "Fe": {
                "product_target_equiv_mol": vapor.product_target_equiv_mol,
                "residual_target_equiv_mol": vapor.residual_target_equiv_mol,
                "denominator_target_equiv_mol": (
                    vapor.denominator_target_equiv_mol
                ),
                "wall_deposit_target_equiv_mol": (
                    vapor.wall_deposit_target_equiv_mol
                ),
                "reagent_target_equiv_mol": vapor.reagent_target_equiv_mol,
                "gross_product_target_equiv_mol": (
                    vapor.gross_product_target_equiv_mol
                ),
                "contract_id": vapor.contract_id,
                "feedstock_recovered_reagent_target_equiv_mol": (
                    vapor.feedstock_recovered_reagent_target_equiv_mol
                ),
                "credit_line_reagent_target_equiv_mol": (
                    vapor.credit_line_reagent_target_equiv_mol
                ),
                "external_additive_reagent_target_equiv_mol": (
                    vapor.external_additive_reagent_target_equiv_mol
                ),
                "denominator_basis_source": vapor.denominator_basis_source,
                "reason": vapor.reason,
            },
        },
        "completeness_by_target_species": {
            "Fe": vapor.completeness_fraction,
        },
    }
    trace = PhysicsTrace.from_simulator(sim)
    train_kg = ledger.project_account_kg("process.condensation_train")["Fe"]
    residue_kg = ledger.project_account_kg(
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
    )
    assert trace.product_ledger_kg["Fe"] == pytest.approx(train_kg)
    assert "SiO2" not in trace.product_ledger_kg
    assert trace.alkali_cartridge_solid_residue_kg["Fe"] == pytest.approx(
        residue_kg["Fe"]
    )
    assert trace.alkali_cartridge_solid_residue_kg["SiO2"] == pytest.approx(
        residue_kg["SiO2"]
    )

    constraints = PhysicsConstraintSet(target_species=("Fe",))
    report = extraction_completeness_report(trace, constraints)
    margin = constraints.extraction_completeness(trace)

    assert report["status"] == "reported"
    assert report["completeness_fraction"] == pytest.approx(expected_fraction)
    assert "contradicts ledger" not in str(report["reason"])
    assert margin.observed == pytest.approx(expected_fraction)
    assert "contradicts ledger" not in margin.detail
    assert "insufficient-evidence" not in margin.detail

    bare = replace(trace, extraction_completeness_by_target={})
    bare_report = extraction_completeness_report(bare, constraints)
    bare_margin = constraints.extraction_completeness(bare)

    assert bare_report["status"] == "reported"
    assert bare_report["completeness_fraction"] == pytest.approx(
        expected_fraction
    )
    assert bare_margin.observed == pytest.approx(expected_fraction)


def test_physics_gates_do_not_restore_ellingham_or_mre_gate() -> None:
    assert all("ellingham" not in gate for gate in GATE_ORDER)
    assert all("mre" not in gate.lower() for gate in GATE_ORDER)


# d-045 (2026-09-26). Charge basis in these reports is 1 kg, so the no-coating
# envelope is 5e-4 kg of upstream wall deposit per campaign (0.05 % of charge).
_D045_CHARGE_KG = 1.0


def _d045_gate_report(**overrides: object) -> dict[str, object]:
    report: dict[str, object] = {
        "campaigns_to_resinter_total": math.inf,
        "resinter_threshold_kg": None,
        "wall_deposit_kg_per_campaign": 0.0,
        "authoritative_for_resinter": False,
        "output_status": "non-authoritative-threshold",
        "status_reason": "resinter threshold is not grounded",
        "feedstock_charge_mass_kg": _D045_CHARGE_KG,
        "coating_constraint_mode": "upstream_deposit_fraction",
        "coating_constraint_authoritative": True,
        "sticking_alpha_authority": {
            "authoritative_for_deposit_mass": True,
        },
    }
    report.update(overrides)
    return report


def _d045_coating(**overrides: object):
    return PhysicsConstraintSet(active_gates=("coating",)).coating_from_fouling_report(
        _d045_gate_report(**overrides)
    )


def test_flagged_extrapolated_upstream_deposit_above_charge_fraction_is_infeasible() -> None:
    """(a) A flagged deposit above 0.05 % of charge violates no-coating."""

    coating = _d045_coating(
        wall_deposit_kg_per_campaign=5.001e-4,
        unqualified_deposition_rate_kg_per_campaign=5.001e-4,
        status_reason="wall saturation pressure extrapolated",
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_extrapolated",
            "wall_saturation_pressure_extrapolations_by_species": {
                "Fe": {"wall_temperature_C": 1400.0},
            },
        },
    )

    assert not coating.feasible
    assert coating.status_payload["coating_verdict"] == "violated"
    assert coating.status_payload["coating_violation_reasons"][0]["reason"] == (
        "upstream_wall_deposit_fraction_exceeded"
    )


def test_flagged_extrapolated_upstream_deposit_below_charge_fraction_stays_feasible() -> None:
    """(b) The same flagged deposit under 0.05 % of charge stays feasible."""

    coating = _d045_coating(
        wall_deposit_kg_per_campaign=4.0e-4,
        unqualified_deposition_rate_kg_per_campaign=4.0e-4,
        status_reason="wall saturation pressure extrapolated",
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_extrapolated",
            "wall_saturation_pressure_extrapolations_by_species": {
                "Fe": {"wall_temperature_C": 1400.0},
            },
        },
    )

    assert coating.feasible
    assert coating.status == "warning"
    assert coating.status_payload["coating_warning_flags"][0]["reason"] == (
        "flagged_upstream_wall_deposit_below_threshold"
    )
    assert coating.status_payload["sticking_alpha_authority"]["code"] == (
        "wall_saturation_pressure_extrapolated"
    )


def test_refused_wall_psat_without_computable_deposit_is_never_feasible() -> None:
    """(c) Refused wall P_sat with no deposit quantity is unavailable."""

    coating = _d045_coating(
        wall_deposit_kg_per_campaign=None,
        output_status="status_bearing",
        status_reason="wall saturation pressure refused",
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "code": "wall_saturation_pressure_refused",
            "wall_saturation_pressure_refused_species": ["SiO"],
        },
    )

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"


def test_null_wall_deposit_quantity_is_unavailable_not_zero() -> None:
    """b-808: a null deposit is excluded, not priced as a measured zero."""

    coating = _d045_coating(
        wall_deposit_kg_per_campaign=None,
        output_status="status_bearing",
        status_reason="wall deposit quantity is null",
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": False,
            "wall_quantity_unavailable": True,
        },
    )

    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"


def test_measured_zero_upstream_deposit_stays_feasible() -> None:
    """(d) A measured zero upstream deposit remains a feasible recipe."""

    coating = _d045_coating(
        wall_deposit_kg_per_campaign=0.0,
        unqualified_deposition_rate_kg_per_campaign=0.0,
        authoritative_for_resinter=True,
        output_status="authoritative",
        status_reason="",
        sticking_alpha_authority={
            "authoritative_for_deposit_mass": True,
            "code": "wall_deposit_sticking_alpha_provenance",
        },
    )

    assert coating.feasible
    assert coating.status != "unavailable"
    assert coating.observed == pytest.approx(0.0)
    assert coating.status_payload.get("coating_verdict") != "unavailable"
