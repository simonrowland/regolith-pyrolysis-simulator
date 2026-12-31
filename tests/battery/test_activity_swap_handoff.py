from __future__ import annotations

import math
from types import SimpleNamespace

from simulator.chemistry.activity_swap import ActivityReceipt, ActivitySwapMap
from simulator.chemistry.melt_activity import melt_oxide_activity
from simulator.chemistry.openvapour import evaluate_gas_row_Pa
from simulator.diagnostic_helpers.binary_pot_battery import (
    PO2_COMMANDED,
    PO2_OXYGEN_BALANCE_EFFUSION,
    _OpenImccBatteryBackend,
    Po2Request,
    _internal_analytical_vapor_pressure_adapter,
    _new_internal_analytical_core,
    internal_analytical_residue_vapor_pressure,
)
from simulator.physical_constants import (
    MELT_DISSOCIATION_PO2_MAX_BAR,
    MELT_DISSOCIATION_PO2_MIN_BAR,
)


_LIQUID_REFERENCE = {
    "convention": "raoultian_pure_endmember",
    "phase": "liquid",
    "reference_pressure_bar": 1.0,
    "component_basis": "raoultian_pure_endmember",
    "component_id": "NiO",
}


def _run_point(
    core,
    composition_mol,
    *,
    temperature_C: float = 1226.85,
    po2_bar: float = 0.1,
):
    return internal_analytical_residue_vapor_pressure(
        core=core,
        temperature_C=temperature_C,
        pressure_bar=1.0e-6,
        composition_kg=None,
        composition_mol=composition_mol,
        fO2_log=math.log10(po2_bar),
        po2_request=Po2Request(mode=PO2_COMMANDED, po2_bar=po2_bar),
        include_diagnostic_shadows=False,
    )


def _identity_map(
    composition_mol, *, temperature_K: float = 1500.0
) -> ActivitySwapMap:
    # NiO's battery row and this fixture share the declared liquid Raoultian
    # reference. Its activity is dimensionless and is passed on the same
    # single-cation basis, so the seam must consume it without conversion.
    activity = melt_oxide_activity(
        "NiO", composition_mol, temperature_K=temperature_K
    )
    assert activity is not None
    return ActivitySwapMap(
        activities={"NiO": activity.activity},
        receipts={
            "NiO": ActivityReceipt(
                provider_pack="measured-activity:battery-fixture",
                component_id="NiO",
                phase="liquid",
                standard_state=dict(_LIQUID_REFERENCE),
                basis="single_cation",
                temperature_K=temperature_K,
            )
        },
    )


def _oxygen_dependent_nio_row() -> dict[str, object]:
    return {
        "species": "Ni",
        "source_activity_basis": "single_cation",
        "activity_exponent": 1.0,
        "pO2_exponent": -0.5,
        "pO2_reference_bar": 1.0,
        "oxygen_fugacity_channel": "transport_headspace",
        "pressure_kind": "equilibrium_partial_pressure",
        "source_reaction_id": "liquid_nio_to_ni_gas_test",
        "source_reactions": [
            {
                "id": "liquid_nio_to_ni_gas_test",
                "thermodynamic_standard_state": dict(_LIQUID_REFERENCE),
                "reactants": [{"formula": "NiO"}],
                "products": [
                    {"formula": "Ni", "stoichiometry": 1.0},
                    {"formula": "O2", "stoichiometry": 0.5},
                ],
                "activity_input": {"component_id": "NiO"},
            }
        ],
    }


def _evaluate_oxygen_dependent_handoff(
    swap_map: ActivitySwapMap,
    *,
    transport_pO2_bar: float,
) -> None:
    evaluate_gas_row_Pa(
        _oxygen_dependent_nio_row(),
        1500.0,
        activity_callback=lambda: swap_map.activities["NiO"],
        oxygen_channels_bar={
            "intrinsic_melt": 0.1,
            "transport_headspace": transport_pO2_bar,
        },
        reference_pressure_kind="standard_pressure",
        reference_pressure_Pa=1.0e5,
        oxygen_channel="transport_headspace",
        activity_map=swap_map,
    )


def test_activity_swap_handoff_is_uncached_and_order_independent(monkeypatch) -> None:
    from simulator import engine_cache

    cached_calls: list[str] = []

    def run_cached(engine_id, _inputs, solve, *, disclosure_runtime=None):
        from simulator.engine_cache import live_hot

        cached_calls.append(engine_id)
        return live_hot(solve())

    monkeypatch.setattr(engine_cache, "_configured_engine_cache_path", lambda: "/cache")
    monkeypatch.setattr(engine_cache, "cached_engine_call", run_cached)

    composition_mol = {"NiO": 1.0, "SiO2": 1.0}
    pressure_by_order = []
    handoff_records = []
    for order in (("default", "swap"), ("swap", "default")):
        core = _new_internal_analytical_core()
        core._high_t_melt_activity = "constant_gamma"
        swap_map = _identity_map(composition_mol, temperature_K=2300.0)
        outputs = {}
        for arm in order:
            if arm == "swap":
                core._activity_swap_map = swap_map
            else:
                core.__dict__.pop("_activity_swap_map", None)
            outputs[arm] = _run_point(
                core,
                composition_mol,
                temperature_C=2026.85,
                po2_bar=5.0e-31,
            )
        pressure_by_order.append(
            {arm: dict(result.vapor_pressures_Pa) for arm, result in outputs.items()}
        )
        handoff_records.append(
            outputs["swap"].diagnostics["vapor_pressure_diagnostic"][
                "activity_swap"
            ]
        )

    assert cached_calls == ["internal-analytical", "internal-analytical"]
    assert pressure_by_order[0]["default"] == pressure_by_order[0]["swap"]
    assert pressure_by_order[1]["default"] == pressure_by_order[1]["swap"]
    assert pressure_by_order[0] == pressure_by_order[1]

    diagnostic = handoff_records[0]
    pair = next(
        row
        for row in diagnostic["records"]
        if row["reaction_id"] == "liquid_nio_to_nio_gas"
    )
    assert pair["disposition"] == "admitted"
    assert pair["activities"]["built_in"] == pair["activities"]["provider"]
    assert pair["activities"]["consumed"] == pair["activities"]["provider"]
    assert pair["oxygen_channels"]["intrinsic_melt"]["origin"] == "imposed"
    assert pair["oxygen_channels"]["transport_headspace"]["origin"] == "imposed"
    assert pair["oxygen_channels"]["intrinsic_melt"]["value_bar"] == (
        MELT_DISSOCIATION_PO2_MIN_BAR
    )
    assert pair["oxygen_channels"]["transport_headspace"]["value_bar"] == 5.0e-31
    assert pair["row_disposition"] == "out_of_range"
    assert pair["exposure"]["out_of_range"] is True
    # NiO(l) -> NiO(g) has zero net O2 exponent, so this row does not consume
    # an out-of-band oxygen potential; the dependent-row handoff is checked below.
    assert pair["exposure"]["extrapolation_notice"] is None
    assert pair["delta_pressure_Pa"] == 0.0


def test_effusion_oxygen_origin_tracks_scored_pressure_dependency() -> None:
    assert _OpenImccBatteryBackend.scored_pressure_is_oxygen_input is False

    class OxygenBalanceBackend:
        def __init__(self, scored_pressure_is_oxygen_input: bool) -> None:
            self.scored_pressure_is_oxygen_input = (
                scored_pressure_is_oxygen_input
            )

        def equilibrate(self, *, pressure_bar: float, **_kwargs):
            # The modeled solve uses a fixed condition. The inferred solve uses
            # the pressure being scored as an input to derive oxygen.
            pO2_bar = (
                pressure_bar
                if self.scored_pressure_is_oxygen_input
                else 0.1
            )
            return SimpleNamespace(
                status="ok",
                diagnostics={
                    "imcc_notices": [
                        {
                            "kind": "fo2_oxygen_balance_effusion_solved",
                            "pO2_bar": pO2_bar,
                        }
                    ]
                },
            )

    composition_mol = {"NiO": 1.0, "SiO2": 1.0}
    for pressure_is_input, expected_origin in (
        (False, "model_conditioned"),
        (True, "pressure_inferred"),
    ):
        core = _new_internal_analytical_core()
        core._high_t_melt_activity = "constant_gamma"
        swap_map = _identity_map(composition_mol)
        core._activity_swap_map = swap_map
        result = _internal_analytical_vapor_pressure_adapter(
            core=core,
            temperature_C=1226.85,
            pressure_bar=1.0e-6,
            composition_kg=None,
            composition_mol=composition_mol,
            fO2_log=None,
            po2_request=Po2Request(
                mode=PO2_OXYGEN_BALANCE_EFFUSION,
                po2_bar=None,
            ),
            oxygen_balance_backend=OxygenBalanceBackend(pressure_is_input),
            include_diagnostic_shadows=False,
        )

        assert swap_map.oxygen_origins["intrinsic_melt"] == expected_origin
        pair = next(
            row
            for row in result.diagnostics["vapor_pressure_diagnostic"][
                "activity_swap"
            ]["records"]
            if row["reaction_id"] == "liquid_nio_to_nio_gas"
        )
        assert pair["oxygen_channels"]["intrinsic_melt"]["origin"] == (
            expected_origin
        )
        # NiO(l) -> NiO(g) is oxygen-independent. Verify that the adapter's
        # classification reaches an oxygen-dependent row before testing its gate.
        _evaluate_oxygen_dependent_handoff(
            swap_map,
            transport_pO2_bar=0.1,
        )
        dependent_pair = swap_map.diagnostics[-1]
        if pressure_is_input:
            assert dependent_pair["disposition"] == "circular_oxygen"
        else:
            assert dependent_pair["disposition"] == "admitted"
            assert dependent_pair["oxygen_disclosure"] == (
                "model_conditioned_oxygen_disclosed"
            )


def test_oxygen_dependent_handoff_preserves_evaluator_extrapolation_notice() -> None:
    composition_mol = {"NiO": 1.0, "SiO2": 1.0}
    swap_map = _identity_map(composition_mol)
    swap_map.oxygen_origins.update(
        {
            "intrinsic_melt": "imposed",
            "transport_headspace": "imposed",
        }
    )

    _evaluate_oxygen_dependent_handoff(
        swap_map,
        transport_pO2_bar=5.0e-31,
    )

    pair = swap_map.diagnostics[-1]
    assert pair["disposition"] == "admitted"
    assert pair["exposure"]["extrapolation_notice"] == {
        "reason": "pO2_outside_evaluator_band",
        "authority_level": "extrapolated",
        "certified_band": {
            "pO2_bar": (
                MELT_DISSOCIATION_PO2_MIN_BAR,
                MELT_DISSOCIATION_PO2_MAX_BAR,
            )
        },
        "pO2_bar_used": 5.0e-31,
        "was_clamped": False,
    }
