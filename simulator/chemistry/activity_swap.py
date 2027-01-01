"""Receipt-gated activity inputs for the internal gas-row diagnostic seam."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
import math
from typing import Any, Literal

from simulator.scalar_boundary import finite_float, is_declared_real_scalar


class ActivitySwapFlag(str, Enum):
    ADMITTED = "admitted"
    SKIPPED_ACTIVITY_OMITTED = "activity_omitted"
    SKIPPED_COMPONENT_MISMATCH = "component_mismatch"
    SKIPPED_PHASE_MISMATCH = "phase_mismatch"
    SKIPPED_STANDARD_STATE_MISMATCH = "standard_state_mismatch"
    SKIPPED_REFERENCE_UNDECLARED = "physical_reference_undeclared"
    SKIPPED_RECEIPT_MISSING = "receipt_missing"
    SKIPPED_RECEIPT_INVALID = "receipt_invalid"
    SKIPPED_CIRCULAR_ACTIVITY = "circular_activity"
    SKIPPED_CIRCULAR_OXYGEN = "circular_oxygen"
    SKIPPED_OXYGEN_ORIGIN_UNPROVEN = "oxygen_origin_unproven"
    SKIPPED_FORBIDDEN_PROVIDER = "forbidden_provider"
    SKIPPED_PSEUDO_SATURATION = "pseudo_saturation_row"
    SKIPPED_ACTIVITY_INVALID = "activity_invalid"
    SKIPPED_BASIS_UNSUPPORTED = "activity_basis_unsupported"
    SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE = (
        "standard_state_correction_unavailable"
    )
    SKIPPED_UNSUPPORTED_ROW_KIND = "unsupported_row_kind"
    SKIPPED_EXECUTED_RAIL_UNSUPPORTED = "executed_rail_unsupported"
    SKIPPED_BUILTIN_EXCLUSION = "builtin_activity_exclusion"


_ADMISSIBLE_ACTIVITY_PRESSURE_KINDS = frozenset(
    {"equilibrium_partial_pressure", "association_partial_pressure"}
)


@dataclass(frozen=True)
class ActivityReceipt:
    """Provider evidence for one activity value and its thermodynamic basis."""

    provider_pack: str
    component_id: str
    phase: str
    standard_state: Mapping[str, Any]
    basis: Literal["parent", "single_cation"]
    dependency: Literal[
        "independent", "model_conditioned", "pressure_inferred"
    ] = "independent"
    temperature_K: float | None = None
    pressure_bar: float | None = None
    provider_mu0_J_per_mol: float | None = None
    reference_mu0_J_per_mol: float | None = None


@dataclass
class ActivitySwapMap:
    """One diagnostic activity map with receipts and per-call row evidence.

    ``activities`` and ``receipts`` use the reaction component ID as their
    key. A receipt may be present without a value to make an omitted activity
    an explicit skipped pair. Values with neither entry are not requested.
    """

    activities: Mapping[str, float]
    receipts: Mapping[str, ActivityReceipt | None]
    oxygen_origins: dict[str, str] = field(default_factory=dict)
    diagnostics: list[dict[str, Any]] = field(default_factory=list, init=False)
    policy_exclusions: dict[str, ActivitySwapFlag] = field(
        default_factory=dict, init=False
    )
    _openimcc_pack_digest: str | None = field(default=None, init=False, repr=False)
    _row_references: dict[
        str, tuple[Mapping[str, Any], str, Mapping[str, Any]]
    ] = field(
        default_factory=dict, init=False, repr=False
    )

    def clear_diagnostics(self) -> None:
        """Start a new core-refresh call without retaining old row evidence."""

        self.diagnostics.clear()
        self.policy_exclusions.clear()
        self._row_references.clear()
        self._openimcc_pack_digest = None

    def _set_row_reference(
        self,
        species: str,
        reaction: Mapping[str, Any],
        basis: str,
        pressure_model: Mapping[str, Any],
    ) -> None:
        self._row_references[species] = (reaction, basis, pressure_model)

    def diagnostic_payload(self) -> dict[str, Any]:
        admitted = sum(
            row.get("disposition") == ActivitySwapFlag.ADMITTED.value
            for row in self.diagnostics
        )
        skipped = len(self.diagnostics) - admitted
        return {
            "records": [dict(row) for row in self.diagnostics],
            "admitted_pairs": admitted,
            "skipped_pairs": skipped,
        }


@dataclass(frozen=True)
class ActivitySwapResolution:
    activity: float
    built_in_activity: float
    provider_activity: float | None
    component_id: str | None
    reaction_id: str | None
    provider_pack: str | None
    disposition: ActivitySwapFlag | None
    detail: str | None = None
    oxygen_disclosure: str | None = None

    @property
    def admitted(self) -> bool:
        return self.disposition is ActivitySwapFlag.ADMITTED


def _plain_standard_state(value: Any) -> Mapping[str, Any] | None:
    state = value
    if not isinstance(value, Mapping):
        as_mapping = getattr(value, "as_mapping", None)
        state = as_mapping() if callable(as_mapping) else None
    if not isinstance(state, Mapping):
        return None
    # StandardStateIdentity.as_mapping casts pressure to float. Check the
    # original attributes too, before a boolean can stand in for one bar.
    for key in ("reference_pressure_bar", "P_bar", "reference_temperature_K", "T_K"):
        for number in (getattr(value, key, None), state.get(key)):
            if number is not None and not is_declared_real_scalar(number):
                return None
    return state


def _same_standard_state(
    expected: Mapping[str, Any], actual: Mapping[str, Any]
) -> bool:
    """Compare exact standard-state identity fields, never a phase label alone."""

    aliases = {
        "reference_pressure_bar": "P_bar",
        "reference_temperature_K": "T_K",
        "component_basis": "basis",
        "identity_id": "id",
    }
    required = ("convention", "phase", "reference_pressure_bar", "component_basis")
    for key in required:
        actual_key = key if key in actual else aliases.get(key)
        if (
            key not in expected
            or actual_key is None
            or actual_key not in actual
            or expected[key] != actual[actual_key]
        ):
            return False
    for key in ("reference_temperature_K", "identity_id"):
        if key in expected:
            actual_key = key if key in actual else aliases.get(key)
            if (
                actual_key is None
                or actual_key not in actual
                or expected[key] != actual[actual_key]
            ):
                return False
    return True


def _selected_source_reaction(row: Any) -> Mapping[str, Any] | None:
    if not isinstance(row, Mapping):
        return None
    reaction_id = row.get("source_reaction_id")
    reactions = row.get("source_reactions")
    if not isinstance(reaction_id, str) or not isinstance(reactions, (tuple, list)):
        return None
    matches = [
        reaction
        for reaction in reactions
        if isinstance(reaction, Mapping) and reaction.get("id") == reaction_id
    ]
    return matches[0] if len(matches) == 1 else None


def _pressure_model(
    row: Any,
    source_reaction: Mapping[str, Any] | None,
    row_reference: tuple[Mapping[str, Any], str, Mapping[str, Any]] | None,
) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        models = row.get("pressure_models")
        reaction_id = (
            source_reaction.get("id")
            if source_reaction is not None
            else row.get("source_reaction_id")
        )
        if isinstance(models, (tuple, list)):
            matches = [
                model
                for model in models
                if isinstance(model, Mapping)
                and model.get("source_reaction_id") == reaction_id
            ]
            if len(matches) == 1:
                return matches[0]
    if row_reference is not None:
        return row_reference[2]
    return {}


def _row_skip_flag(
    row: Any,
    *,
    source_reaction: Mapping[str, Any] | None,
    row_reference: tuple[Mapping[str, Any], str, Mapping[str, Any]] | None,
) -> ActivitySwapFlag | None:
    """Admit only gas pressure row kinds backed by source reaction activity."""

    model = _pressure_model(row, source_reaction, row_reference)
    direct: Mapping[str, Any] = row if isinstance(row, Mapping) else {}
    fit_targets = (direct.get("fit_target"), model.get("fit_target"))
    activity_semantics = (
        direct.get("activity_semantics"),
        model.get("activity_semantics"),
    )
    if any(
        value == "effective_pressure_reference_fit"
        for value in activity_semantics
    ) or any(
        marker in str(fit_target or "").casefold()
        for fit_target in fit_targets
        for marker in ("pseudo", "backsolve", "back-solve", "back_solve")
    ):
        return ActivitySwapFlag.SKIPPED_PSEUDO_SATURATION

    observable = direct.get("pressure_kind") or direct.get("pressure_observable")
    if observable is None:
        observable = model.get("pressure_kind") or model.get("pressure_observable")
    if observable is None:
        observable = getattr(row, "pressure_observable", None)
    observable = getattr(observable, "value", observable)
    pressure_kind = str(observable or "")
    if pressure_kind == "pure_component_saturation_pressure":
        return ActivitySwapFlag.SKIPPED_PSEUDO_SATURATION
    if pressure_kind not in _ADMISSIBLE_ACTIVITY_PRESSURE_KINDS:
        return ActivitySwapFlag.SKIPPED_UNSUPPORTED_ROW_KIND
    return None


def _row_component_basis(row: Any) -> str:
    basis = (
        row.get("activity_basis", row.get("source_activity_basis"))
        if isinstance(row, Mapping)
        else None
    )
    return "parent" if basis in {"parent", "parent_oxide"} else "single_cation"


def _row_oxygen_channel(
    row: Any,
    *,
    oxygen_channel: str | None,
    pO2_exponent: float,
) -> str | None:
    channel = oxygen_channel
    if channel is None:
        channel = getattr(row, "oxygen_fugacity_channel", None)
    if channel is None and isinstance(row, Mapping):
        channel = row.get("oxygen_fugacity_channel")
    if channel == "pO2":
        channel = "transport_headspace"
    if channel is None and pO2_exponent:
        channel = "transport_headspace"
    return None if channel is None else str(channel)


def _receipt_activity(
    *,
    component_id: str,
    target_basis: str,
    provider_activity: float,
    receipt: ActivityReceipt,
    reference_state: Mapping[str, Any],
    temperature_K: float,
) -> tuple[float | None, ActivitySwapFlag | None, str | None]:
    try:
        receipt_temperature = finite_float(receipt.temperature_K)
    except OverflowError:
        receipt_temperature = None
    if receipt_temperature is None:
        return (
            None,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE,
            "receipt temperature is missing or non-finite",
        )
    if not math.isclose(receipt_temperature, temperature_K, rel_tol=0.0, abs_tol=1e-9):
        return (
            None,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE,
            "receipt temperature does not match the evaluated row",
        )
    if receipt.basis == target_basis:
        if receipt.component_id != component_id:
            return None, ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH, None
        return provider_activity, None, None

    if receipt.basis != "parent" or target_basis != "single_cation":
        return None, ActivitySwapFlag.SKIPPED_BASIS_UNSUPPORTED, None

    from simulator.chemistry.melt_activity import (
        MELT_OXIDE_CATIONS_PER_FORMULA,
        single_cation_component_formula,
    )
    from simulator.physical_constants import GAS_CONSTANT

    cations = MELT_OXIDE_CATIONS_PER_FORMULA.get(receipt.component_id)
    if (
        cations is None
        or single_cation_component_formula(receipt.component_id) != component_id
    ):
        return None, ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH, None
    try:
        cation_count = float(cations)
        provider_mu0 = float(receipt.provider_mu0_J_per_mol)
        reference_mu0 = float(receipt.reference_mu0_J_per_mol)
        receipt_pressure = float(receipt.pressure_bar)
        reference_pressure = float(reference_state["reference_pressure_bar"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return (
            None,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE,
            None,
        )
    if not all(
        math.isfinite(value)
        for value in (
            cation_count,
            provider_mu0,
            reference_mu0,
            receipt_pressure,
            reference_pressure,
        )
    ) or cation_count <= 0.0:
        return (
            None,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE,
            None,
        )
    if not math.isclose(receipt_pressure, reference_pressure, rel_tol=0.0, abs_tol=1e-12):
        return (
            None,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE,
            "receipt pressure does not match the physical reference",
        )

    # Premise: parent and single-cation chemical potentials are compared at
    # the same T and P. Algebra: ln(a_single) = ln(a_parent)/n +
    # (mu0_parent/n - mu0_single)/(R*T). Units: J/mol divided by J/(mol K)*K
    # is dimensionless. Sanity: for Na2O, n=2 and mu0_parent=2*mu0_half,
    # a_parent=0.04 gives a(NaO0.5)=sqrt(0.04)=0.2.
    mu0_offset = (provider_mu0 / cation_count - reference_mu0) / (
        GAS_CONSTANT * temperature_K
    )
    try:
        if mu0_offset == 0.0 and cation_count == 2.0:
            converted = math.sqrt(provider_activity)
        else:
            converted = math.exp(
                math.log(provider_activity) / cation_count + mu0_offset
            )
    except OverflowError as exc:
        return None, ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID, str(exc)
    if not math.isfinite(converted) or converted <= 0.0:
        return None, ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID, f"converted activity {converted!r}"
    return converted, None, None


def resolve_activity_swap(
    row: Any,
    *,
    species: str,
    built_in_activity: float,
    activity_map: ActivitySwapMap,
    temperature_K: float,
    oxygen_channel: str | None,
    pO2_exponent: float,
    activity_exponent: float,
) -> ActivitySwapResolution:
    """Resolve one row against its receipt and physical reaction reference."""

    row_reference = activity_map._row_references.get(species)
    source_reaction = _selected_source_reaction(row)
    if source_reaction is None and row_reference is not None:
        source_reaction = row_reference[0]
    row_skip = _row_skip_flag(
        row,
        source_reaction=source_reaction,
        row_reference=row_reference,
    )
    if row_skip is not None:
        activity_input = (
            source_reaction.get("activity_input")
            if source_reaction is not None
            else None
        )
        component_id = (
            activity_input.get("component_id")
            if isinstance(activity_input, Mapping)
            else None
        )
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            component_id if isinstance(component_id, str) else None,
            source_reaction.get("id") if source_reaction is not None else None,
            None,
            row_skip,
        )
    if source_reaction is None:
        if activity_exponent:
            disposition = ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED
        else:
            disposition = None
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            None,
            (
                row.get("source_reaction_id")
                if isinstance(row, Mapping)
                else None
            ),
            None,
            disposition,
        )
    if not activity_exponent:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            None,
            source_reaction.get("id"),
            None,
            None,
        )
    activity_input = source_reaction.get("activity_input")
    if not isinstance(activity_input, Mapping):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            None,
            source_reaction.get("id"),
            None,
            ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED,
        )
    component_id = activity_input.get("component_id")
    if not isinstance(component_id, str) or not component_id:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            None,
            source_reaction.get("id"),
            None,
            ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED,
        )

    target_basis = (
        row_reference[1]
        if row_reference is not None
        else _row_component_basis(row)
    )
    target_component_id = component_id
    if target_basis == "single_cation":
        from simulator.chemistry.melt_activity import (
            MELT_OXIDE_CATIONS_PER_FORMULA,
            single_cation_component_formula,
        )

        target_component_id = single_cation_component_formula(component_id)
    candidate_ids = [target_component_id]
    if component_id != target_component_id:
        candidate_ids.append(component_id)
    if target_basis == "single_cation":
        candidate_ids.extend(
            parent
            for parent in MELT_OXIDE_CATIONS_PER_FORMULA
            if parent not in candidate_ids
            and single_cation_component_formula(parent) == target_component_id
        )
    excluded_component_id = next(
        (
            candidate
            for candidate in candidate_ids
            if candidate in activity_map.policy_exclusions
        ),
        None,
    )
    if excluded_component_id is not None:
        provider_activity = next(
            (
                activity_map.activities[candidate]
                for candidate in candidate_ids
                if candidate in activity_map.activities
            ),
            None,
        )
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            None,
            activity_map.policy_exclusions[excluded_component_id],
            "the built-in activity authority excludes this component",
        )

    # Provider mappings and standard-state objects can execute code during
    # lookup or normalization. Only the alternate input is isolated here.
    try:
        return _resolve_candidate(
            row, source_reaction, activity_map, candidate_ids,
            target_component_id, target_basis, built_in_activity,
            temperature_K, oxygen_channel, pO2_exponent,
        )
    except Exception as exc:
        return ActivitySwapResolution(
            built_in_activity, built_in_activity, None, target_component_id,
            source_reaction.get("id"), None, ActivitySwapFlag.SKIPPED_RECEIPT_INVALID,
            f"{type(exc).__name__}: {exc}",
        )


def _resolve_candidate(
    row: Any,
    source_reaction: Mapping[str, Any],
    activity_map: ActivitySwapMap,
    candidate_ids: list[str],
    target_component_id: str,
    target_basis: str,
    built_in_activity: float,
    temperature_K: float,
    oxygen_channel: str | None,
    pO2_exponent: float,
) -> ActivitySwapResolution:
    selected_component_id = next(
        (
            candidate
            for candidate in candidate_ids
            if candidate in activity_map.activities
            or candidate in activity_map.receipts
        ),
        None,
    )
    if selected_component_id is None or selected_component_id not in activity_map.activities:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            None,
            target_component_id,
            source_reaction.get("id"),
            None,
            ActivitySwapFlag.SKIPPED_ACTIVITY_OMITTED,
        )
    raw_activity = activity_map.activities[selected_component_id]
    try:
        provider_activity = float(raw_activity) if is_declared_real_scalar(raw_activity) else math.nan
    except (TypeError, ValueError, OverflowError):
        provider_activity = math.nan
    if not math.isfinite(provider_activity) or provider_activity <= 0.0:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            None,
            ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID,
        )

    receipt = activity_map.receipts.get(selected_component_id)
    if not isinstance(receipt, ActivityReceipt):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            None,
            ActivitySwapFlag.SKIPPED_RECEIPT_MISSING,
        )
    if not isinstance(receipt.component_id, str) or receipt.component_id != selected_component_id:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH,
        )
    pack = receipt.provider_pack if isinstance(receipt.provider_pack, str) else ""
    family, _, source = pack.partition(":")
    digest = activity_map._openimcc_pack_digest
    if not (
        (family in {"measured-activity", "measured_activity"} and source.strip())
        or (isinstance(digest, str) and digest.strip() and pack == f"openimcc:{digest}")
    ):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER,
        )
    if (
        any(
            number is not None and not is_declared_real_scalar(number)
            for number in (
                receipt.temperature_K, receipt.pressure_bar,
                receipt.provider_mu0_J_per_mol, receipt.reference_mu0_J_per_mol,
            )
        )
        or not isinstance(receipt.phase, str)
        or not isinstance(receipt.basis, str)
        or not isinstance(receipt.dependency, str)
        or receipt.basis not in {"parent", "single_cation"}
        or receipt.dependency not in {"independent", "model_conditioned", "pressure_inferred"}
    ):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_RECEIPT_INVALID,
        )

    if receipt.dependency == "pressure_inferred":
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_CIRCULAR_ACTIVITY,
        )

    from simulator.chemistry.standard_state import catalog_standard_state_roles

    roles = catalog_standard_state_roles(source_reaction)
    # The producer handshake is deliberately not the admission reference.
    # Receipt comparison uses the resolver's physical declaration, so a
    # liquid producer label cannot admit a crystalline-reference row.
    reference_state = roles.thermodynamic_declaration
    if not reference_state:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED,
        )
    receipt_state = _plain_standard_state(receipt.standard_state)
    if receipt_state is None:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_RECEIPT_INVALID,
        )
    state_component_id = receipt_state.get("component_id")
    if (
        not isinstance(state_component_id, str)
        or state_component_id != receipt.component_id
    ):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH,
            "receipt standard state names a different component",
        )
    if receipt.phase != receipt_state.get("phase"):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_PHASE_MISMATCH,
        )
    if receipt.phase != reference_state.get("phase"):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_PHASE_MISMATCH,
            "receipt phase differs from the physical reaction reference",
        )
    if not _same_standard_state(reference_state, receipt_state):
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_MISMATCH,
            "receipt standard state differs from the physical reaction reference",
        )

    used_oxygen_channel = _row_oxygen_channel(
        row,
        oxygen_channel=oxygen_channel,
        pO2_exponent=pO2_exponent,
    )
    oxygen_disclosure = None
    if pO2_exponent and used_oxygen_channel is not None:
        oxygen_origin = activity_map.oxygen_origins.get(used_oxygen_channel)
        if oxygen_origin in {
            "pressure_inferred",
            "inferred_from_scored_pressure",
            "scored_pressure",
        }:
            return ActivitySwapResolution(
                built_in_activity,
                built_in_activity,
                provider_activity,
                target_component_id,
                source_reaction.get("id"),
                receipt.provider_pack,
                ActivitySwapFlag.SKIPPED_CIRCULAR_OXYGEN,
            )
        if oxygen_origin in {"imposed", "measured", "imposed_or_measured"}:
            oxygen_disclosure = "independent_oxygen"
        elif oxygen_origin == "model_conditioned":
            oxygen_disclosure = "model_conditioned_oxygen_disclosed"
        else:
            return ActivitySwapResolution(
                built_in_activity,
                built_in_activity,
                provider_activity,
                target_component_id,
                source_reaction.get("id"),
                receipt.provider_pack,
                ActivitySwapFlag.SKIPPED_OXYGEN_ORIGIN_UNPROVEN,
            )

    converted, conversion_flag, detail = _receipt_activity(
        component_id=target_component_id,
        target_basis=target_basis,
        provider_activity=provider_activity,
        receipt=receipt,
        reference_state=reference_state,
        temperature_K=temperature_K,
    )
    if conversion_flag is not None or converted is None:
        return ActivitySwapResolution(
            built_in_activity,
            built_in_activity,
            provider_activity,
            target_component_id,
            source_reaction.get("id"),
            receipt.provider_pack,
            conversion_flag or ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID,
            detail,
        )
    return ActivitySwapResolution(
        converted,
        built_in_activity,
        provider_activity,
        target_component_id,
        source_reaction.get("id"),
        receipt.provider_pack,
        ActivitySwapFlag.ADMITTED,
        oxygen_disclosure=oxygen_disclosure,
    )


def evaluate_alternate(
    resolution: ActivitySwapResolution,
    evaluate: Callable[[float], Any],
) -> tuple[ActivitySwapResolution, Any]:
    """Isolate only the diagnostic arm. The caller has evaluated the default."""

    if not resolution.admitted:
        return resolution, None
    try:
        result = evaluate(resolution.activity)
        # Compiled pressure can be floored even after a factor becomes zero.
        for field_name in ("activity_factor", "oxygen_factor", "pressure_Pa"):
            value = getattr(result, field_name)
            if not math.isfinite(value) or value <= 0.0:
                raise ValueError(f"non-positive or non-finite {field_name}={value!r}")
        if result.status in ("numerical_underflow_floor", "numerical_overflow_ceiling"):
            raise ValueError(result.status)
    except Exception as exc:
        return replace(
            resolution,
            activity=resolution.built_in_activity,
            disposition=ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID,
            detail=f"{type(exc).__name__}: {exc}",
        ), None
    return resolution, result


def record_activity_swap(
    activity_map: ActivitySwapMap,
    resolution: ActivitySwapResolution,
    *,
    species: str,
    temperature_K: float,
    oxygen_channels_bar: Mapping[str, float],
    baseline_pressure_Pa: float | None,
    swap_pressure_Pa: float | None,
    row_disposition: str,
    exposure: Mapping[str, Any] | None,
) -> None:
    """Append one row pair without turning a skipped pair into zero delta."""

    if resolution.disposition is None:
        return
    admitted = resolution.admitted
    oxygen_channels = {}
    for channel in ("intrinsic_melt", "transport_headspace"):
        oxygen_channels[channel] = {
            "value_bar": oxygen_channels_bar.get(channel),
            "origin": activity_map.oxygen_origins.get(channel, "unknown"),
        }
    record: dict[str, Any] = {
        "species": species,
        "reaction_id": resolution.reaction_id,
        "component_id": resolution.component_id,
        "provider_pack": resolution.provider_pack,
        "disposition": resolution.disposition.value,
        "detail": resolution.detail,
        "oxygen_disclosure": resolution.oxygen_disclosure,
        "activities": {
            "built_in": resolution.built_in_activity,
            "provider": resolution.provider_activity,
            "consumed": resolution.activity if admitted else resolution.built_in_activity,
        },
        "oxygen_channels": oxygen_channels,
        "temperature_K": float(temperature_K),
        "row_disposition": row_disposition,
        "exposure": dict(exposure or {}),
        "pressure_builtin_Pa": baseline_pressure_Pa,
        "pressure_provider_Pa": swap_pressure_Pa if admitted else None,
        "delta_pressure_Pa": (
            None
            if not admitted or baseline_pressure_Pa is None or swap_pressure_Pa is None
            else swap_pressure_Pa - baseline_pressure_Pa
        ),
    }
    activity_map.diagnostics.append(record)
