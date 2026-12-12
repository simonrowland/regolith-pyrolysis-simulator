from __future__ import annotations

from decimal import Decimal

from simulator.battery.enums import Engine, ExecutionState, Quantity, RefusalReason
from simulator.battery.score import (
    load_score_context,
    point_magnitude,
    predict_with_engine,
    quantity_token,
)


def test_census_true_engine_gap_keeps_the_typed_quantity_gate() -> None:
    source_id = "floss-1998-corundum-hibonite-evaporation-residues"
    context = load_score_context(sources=(source_id,))
    # The regen canonicalized source_path in uncertainty and fO2 locator
    # metadata from corpus/raw/... to raw/...; the row hash changes while the
    # measured 0.47 wt% value and its table locator stay the same.
    row = context.observations[
        f"{source_id}::floss_1998_p005_t03_r03_c04_mh_7_al2o3::T=2373.15:row=$al_2o_3$:h=172b85449321"
    ]

    assert quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
    assert point_magnitude(row.value) == Decimal("0.47")

    prediction = predict_with_engine(
        Engine.OPENIMCC,
        row,
        experiment=context.experiments[row.experiment_id],
    )

    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "quantity_not_predicted"


def test_census_typed_input_gap_keeps_the_unknown_temperature_gate() -> None:
    source_id = "su-zhang-2023-lunar-orange-glass-na-k-cu-degassing"
    context = load_score_context(sources=(source_id,))
    row = context.observations[
        f"{source_id}::su_zhang_2023_table_s2_empa_al2o3_profile::point:1"
    ]
    assert quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
    assert point_magnitude(row.value) == Decimal("5.79")
    temperature = (row.point_conditions or {}).get("temperature_K")

    assert temperature is not None
    assert not temperature.state.is_value
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        row,
        experiment=context.experiments[row.experiment_id],
    )

    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "quantity_not_predicted"
