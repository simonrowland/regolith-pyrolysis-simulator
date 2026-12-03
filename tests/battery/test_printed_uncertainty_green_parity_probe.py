"""Full-store parity probe for printed and graph-derived uncertainty scoring."""

from __future__ import annotations

import inspect
import json

from simulator.battery.enums import UncertaintyKind
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.migrate import REPO_ROOT, load_migrated_store
from simulator.battery.records import State
from simulator.battery import score as score_module


def _exact_fields(observation, quantity) -> list[str]:
    fields: list[str] = []
    derivation = observation.derivation
    if derivation is not None:
        fields.extend(
            name.removeprefix("original_")
            for name, _value in getattr(derivation, "parameters", ())
            if name.startswith("original_")
        )
    identity = observation.identity
    if isinstance(identity, Identity):
        subtype = identity.subtype
        if isinstance(subtype, State) and subtype.is_value and subtype.value:
            fields.append(str(subtype.value))
    fields.append(quantity.value)
    return fields


def test_printed_uncertainty_green_parity_probe() -> None:
    _works, _experiments, observations = load_migrated_store(REPO_ROOT)
    resolver = score_module._uncertainty_unit
    resolver_parameters = inspect.signature(resolver).parameters
    source_parser = score_module._printed_uncertainty_source
    parser_parameters = inspect.signature(source_parser).parameters
    emitted = 0

    for observation in observations.values():
        uncertainty = observation.uncertainty
        uncertainty_relation = (
            None
            if uncertainty.derivation is None
            else uncertainty.derivation.relation
        )
        graph_digitization_allowance = (
            uncertainty.kind is UncertaintyKind.DERIVED
            and uncertainty_relation == "graph_digitization_allowance"
        )
        if (
            uncertainty.kind is not UncertaintyKind.PRINTED
            and not graph_digitization_allowance
        ):
            continue

        identity = observation.identity
        quantity = quantity_token(identity) if isinstance(identity, Identity) else None
        output_unit = (
            None
            if observation.derivation is None
            else observation.derivation.output_unit
        )
        point = observation.value.point
        resolved_unit = None
        band_value = None
        band_unit = None
        refusal_reason = None

        if quantity is not None and uncertainty.kind is UncertaintyKind.PRINTED:
            parser_kwargs = {
                "exact_fields": _exact_fields(observation, quantity),
            }
            if "quantity" in parser_parameters:
                parser_kwargs["quantity"] = quantity
            source_value, _shape, mapped_unit = source_parser(
                uncertainty, **parser_kwargs
            )

            if source_value is not None:
                resolver_args = [
                    quantity,
                    uncertainty,
                    observation,
                    mapped_unit,
                    source_value,
                ]
                if "raw_text" in resolver_parameters:
                    resolver_args.append(
                        score_module._uncertainty_original(uncertainty)
                    )
                resolved_unit = resolver(*resolver_args)

        if quantity is None:
            refusal_reason = "quantity_missing"
        elif point is None:
            refusal_reason = "point_missing"
        else:
            resolution = score_module._printed_uncertainty_band(
                quantity,
                uncertainty,
                point,
                source_observation=observation,
            )
            band = getattr(resolution, "band", None)
            refusal = getattr(resolution, "refusal", None)
            if band is not None:
                band_value = str(band.value)
                band_unit = band.unit
            else:
                refusal_reason = (
                    "no_band"
                    if refusal is None
                    else refusal.get("reason", "unknown_refusal")
                )

        row = {
            "source": observation.source_id,
            "observation_id": observation.observation_id,
            "quantity": None if quantity is None else quantity.value,
            "uncertainty_kind": uncertainty.kind.value,
            "uncertainty_relation": uncertainty_relation,
            "output_unit": output_unit,
            "unit": resolved_unit,
            "band_value": band_value,
            "band_unit": band_unit,
            "outcome": "scored" if refusal_reason is None else "refusal",
            "refusal_reason": refusal_reason,
        }
        if (
            uncertainty.kind is UncertaintyKind.PRINTED
            and quantity in score_module._CONVERTED_PRINTED_UNIT_QUANTITIES
        ):
            row["printed_uncertainty_text"] = score_module._uncertainty_original(
                uncertainty
            )
        print(json.dumps(row, sort_keys=True, default=str))
        emitted += 1

    assert emitted > 0
