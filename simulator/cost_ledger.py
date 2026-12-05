"""Parallel cost-of-goods ledger for traceable additive diagnostics."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import wraps
from types import MappingProxyType
from typing import Any

from simulator.account_ids import (
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    METAL_PHASE_ACCOUNTS,
)
from simulator.accounting.completeness import (
    product_class_availability,
    product_class_target_species,
)
from simulator.accounting.ledger import LedgerTransition
from simulator.accounting.queries import (
    AccountingQueries,
    is_reagent_bookkeeping_product,
)
from simulator.cost_energy import (
    furnace_thermal_flux_hours,
    is_unavailable_quantity,
    json_safe_number,
    owner_ratify_cost_placeholders,
    project_owner_ratify_money,
    unavailable_quantity,
    unavailable_reason_of,
)
from simulator.pumping_cost import (
    EXTRAPOLATED_AUTHORITY,
    estimate_subambient_pump_cost,
    pumping_cost_parameters,
)
from simulator.config_flags import bool_feature_flag
from simulator.scalar_boundary import is_declared_real_scalar

VECTOR_TOLERANCE = 1e-12
COST_LEDGER_SCHEMA_VERSION = "cost-ledger-v1"
COST_POLICY_ID = "mass-allocation-default__reagent-full-cost-v1"
# The residue is captured process inventory, so a credit stays on an
# active lot under that account. It is not one of the metal-phase
# accounts: residue Fe does not join process.metal_phase Fe.
COST_BEARING_ACCOUNTS = frozenset({
    "process.reagent_inventory",
    *METAL_PHASE_ACCOUNTS,
    "process.condensation_train",
    "process.c7_al_credit",
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
})
MRE_ELECTRICAL_CAMPAIGNS = frozenset({"C5", "MRE_BASELINE"})
_AUXILIARY_ELECTRICAL_BREAKDOWN_FIELDS = (
    "energy_electrical_breakdown_kWh",
    "electrical_breakdown_kWh",
)
_AUXILIARY_ELECTRICAL_COMPONENT_ALIASES = MappingProxyType({
    "turbine": ("turbine_kWh", "turbine"),
    "condenser": ("condenser_kWh", "condenser"),
    "pumping": ("pumping_electrical_kWh", "pumping_kWh", "pumping"),
})
_RETURN_NONE = object()
_RETURN_EMPTY_TUPLE = object()
_RETURN_SUMMARY = object()


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _best_effort_cost_entrypoint(
    warning_prefix: str,
    *,
    fallback: object = _RETURN_NONE,
):
    def decorate(method):
        @wraps(method)
        def guarded(self, *args, **kwargs):
            snapshot = self._state_snapshot()
            try:
                return method(self, *args, **kwargs)
            except Exception as exc:  # noqa: BLE001 -- cost diagnostics must not abort chemistry
                self._restore_state_snapshot(snapshot)
                self._record_best_effort_error(warning_prefix, method.__name__, exc)
                if fallback is _RETURN_EMPTY_TUPLE:
                    return ()
                if fallback is _RETURN_SUMMARY:
                    return self._summary_fallback()
                return None

        return guarded

    return decorate


@dataclass(frozen=True)
class CostVector:
    electrical_kWh: float = 0.0
    thermal_flux_h: float = 0.0
    furnace_h: float = 0.0
    launch_penalty_kg: float = 0.0
    external_reagent_kg: float = 0.0

    def __post_init__(self) -> None:
        for name in self._fields():
            raw_value = getattr(self, name)
            if not is_declared_real_scalar(raw_value, allow_numeric_str=True):
                raise TypeError(f"{name} must be numeric")
            value = float(raw_value)
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            object.__setattr__(self, name, 0.0 if abs(value) <= VECTOR_TOLERANCE else value)

    @staticmethod
    def _fields() -> tuple[str, ...]:
        return (
            "electrical_kWh",
            "thermal_flux_h",
            "furnace_h",
            "launch_penalty_kg",
            "external_reagent_kg",
        )

    def __add__(self, other: "CostVector") -> "CostVector":
        return CostVector(
            **{name: getattr(self, name) + getattr(other, name) for name in self._fields()}
        )

    def __sub__(self, other: "CostVector") -> "CostVector":
        return CostVector(
            **{name: getattr(self, name) - getattr(other, name) for name in self._fields()}
        )

    def scale(self, factor: float) -> "CostVector":
        if not is_declared_real_scalar(factor, allow_numeric_str=True):
            raise TypeError("cost scale factor must be numeric")
        factor = float(factor)
        if not math.isfinite(factor):
            raise ValueError("cost scale factor must be finite")
        return CostVector(**{name: getattr(self, name) * factor for name in self._fields()})

    def is_zero(self, tolerance: float = VECTOR_TOLERANCE) -> bool:
        return all(abs(getattr(self, name)) <= tolerance for name in self._fields())

    def max_abs(self) -> float:
        return max(abs(getattr(self, name)) for name in self._fields())

    def close_to(self, other: "CostVector", tolerance: float = VECTOR_TOLERANCE) -> bool:
        return (self - other).max_abs() <= tolerance

    def to_json(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in self._fields()}


ZERO_COST = CostVector()


@dataclass(frozen=True)
class CostLot:
    lot_id: str
    material_account: str
    species_or_product: str
    quantity_kg: float
    accumulated_cost: CostVector
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not is_declared_real_scalar(
            self.quantity_kg,
            allow_numeric_str=True,
        ):
            raise TypeError("CostLot quantity_kg must be numeric")
        quantity = float(self.quantity_kg)
        if not math.isfinite(quantity) or quantity < -VECTOR_TOLERANCE:
            raise ValueError("CostLot quantity_kg must be finite and non-negative")
        object.__setattr__(self, "quantity_kg", 0.0 if abs(quantity) <= VECTOR_TOLERANCE else quantity)
        object.__setattr__(self, "material_account", str(self.material_account))
        object.__setattr__(self, "species_or_product", str(self.species_or_product))
        object.__setattr__(self, "provenance", MappingProxyType(dict(self.provenance or {})))

    def slice(self, lot_id: str, quantity_kg: float) -> "CostLot":
        if self.quantity_kg <= VECTOR_TOLERANCE:
            fraction = 0.0
        else:
            fraction = max(0.0, min(1.0, float(quantity_kg) / self.quantity_kg))
        return CostLot(
            lot_id=lot_id,
            material_account=self.material_account,
            species_or_product=self.species_or_product,
            quantity_kg=quantity_kg,
            accumulated_cost=self.accumulated_cost.scale(fraction),
            provenance=self.provenance,
        )

    def moved(self, lot_id: str, material_account: str) -> "CostLot":
        return CostLot(
            lot_id=lot_id,
            material_account=material_account,
            species_or_product=self.species_or_product,
            quantity_kg=self.quantity_kg,
            accumulated_cost=self.accumulated_cost,
            provenance=self.provenance,
        )

    def with_cost(self, lot_id: str, cost: CostVector) -> "CostLot":
        return CostLot(
            lot_id=lot_id,
            material_account=self.material_account,
            species_or_product=self.species_or_product,
            quantity_kg=self.quantity_kg,
            accumulated_cost=cost,
            provenance=self.provenance,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "material_account": self.material_account,
            "species_or_product": self.species_or_product,
            "quantity_kg": float(self.quantity_kg),
            "accumulated_cost": self.accumulated_cost.to_json(),
            "provenance": dict(self.provenance),
        }


@dataclass(frozen=True)
class CostTransition:
    transition_id: str
    process_step: str
    mass_transition_refs: tuple[str, ...]
    input_cost_debits: tuple[CostLot, ...]
    processing_cost_added: CostVector
    allocation_policy_id: str
    output_cost_credits: tuple[CostLot, ...]
    audit_notes: tuple[str, ...] = ()

    def input_total(self) -> CostVector:
        return _sum_cost(lot.accumulated_cost for lot in self.input_cost_debits)

    def output_total(self) -> CostVector:
        return _sum_cost(lot.accumulated_cost for lot in self.output_cost_credits)

    def validate_balance(self, tolerance: float = VECTOR_TOLERANCE) -> None:
        expected = self.input_total() + self.processing_cost_added
        actual = self.output_total()
        if not actual.close_to(expected, tolerance):
            raise ValueError(
                f"cost transition {self.transition_id!r} does not balance: "
                f"expected={expected.to_json()} actual={actual.to_json()}"
            )

    def to_json(self) -> dict[str, Any]:
        return {
            "transition_id": self.transition_id,
            "process_step": self.process_step,
            "mass_transition_refs": list(self.mass_transition_refs),
            "input_cost_debits": [lot.to_json() for lot in self.input_cost_debits],
            "processing_cost_added": self.processing_cost_added.to_json(),
            "allocation_policy_id": self.allocation_policy_id,
            "output_cost_credits": [lot.to_json() for lot in self.output_cost_credits],
            "audit_notes": list(self.audit_notes),
        }


@dataclass(frozen=True)
class CostImportContext:
    mode: str = "mature"
    import_flag_enabled: bool = False
    available_supplier_species: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", str(self.mode or "mature"))
        object.__setattr__(
            self,
            "available_supplier_species",
            frozenset(str(s) for s in self.available_supplier_species),
        )

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "CostImportContext":
        cfg = dict(config or {})
        mode = str(cfg.get("mode") or "mature")
        # The string branch that used to sit here carried its own copy of
        # {"", "0", "false", "no", "off"}. bool_feature_flag now owns that set
        # (e0b1ed2a), so keeping a second one would be a copy free to drift --
        # and it was the ORIGINAL of the two: this key is a member of
        # CONSERVATIVE_BOOL_FEATURE_FLAGS, so before e0b1ed2a two of the four
        # admitted flags were governed by two different rules in one codebase.
        # Behaviour is unchanged: a string resolves against the same set either
        # way, and neither path consults the default for a string.
        import_flag_enabled = bool_feature_flag(
            cfg,
            "import_flag_enabled",
            mode == "bootstrap_narrative",
        )
        suppliers = cfg.get("available_supplier_species") or ()
        return cls(
            mode=mode,
            import_flag_enabled=import_flag_enabled,
            available_supplier_species=frozenset(str(s) for s in suppliers),
        )

    @classmethod
    def mature(cls, available_supplier_species: tuple[str, ...] = ()) -> "CostImportContext":
        return cls(
            mode="mature",
            import_flag_enabled=False,
            available_supplier_species=frozenset(available_supplier_species),
        )

    @classmethod
    def bootstrap_narrative(
        cls,
        available_supplier_species: tuple[str, ...] = (),
    ) -> "CostImportContext":
        return cls(
            mode="bootstrap_narrative",
            import_flag_enabled=True,
            available_supplier_species=frozenset(available_supplier_species),
        )

    def classify(self, species: str) -> str:
        if not self.import_flag_enabled:
            return "isru_local"
        return "isru_local" if str(species) in self.available_supplier_species else "import_penalty"

    def route_option_visible(self, _species: str) -> bool:
        return True

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "import_flag_enabled": bool(self.import_flag_enabled),
            "available_supplier_species": sorted(self.available_supplier_species),
            "classifier_scope": "reporting_only_not_optimizer_gate",
            "all_options_visible": True,
        }


class CostLedger:
    def __init__(
        self,
        *,
        allocation_policy_id: str = COST_POLICY_ID,
        import_context: CostImportContext | None = None,
    ) -> None:
        self.allocation_policy_id = str(allocation_policy_id)
        self.import_context = import_context or CostImportContext.mature()
        self._active_lots: list[CostLot] = []
        self._product_lots: list[CostLot] = []
        self._transitions: list[CostTransition] = []
        self._warnings: list[str] = []
        self._sequence = 0

    @property
    def transitions(self) -> tuple[CostTransition, ...]:
        return tuple(self._transitions)

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    @_best_effort_cost_entrypoint("cost_seed_error")
    def seed_external_material(
        self,
        *,
        account: str,
        species: str,
        quantity_kg: float,
        provenance: Mapping[str, Any] | None = None,
        cost: CostVector | None = None,
    ) -> CostLot | None:
        quantity = _finite(quantity_kg)
        if quantity <= VECTOR_TOLERANCE:
            return None
        classification = self.import_context.classify(species)
        seed_cost = cost or CostVector(
            launch_penalty_kg=quantity if classification == "import_penalty" else 0.0,
            external_reagent_kg=quantity,
        )
        lot = CostLot(
            lot_id=self._next_id("costlot"),
            material_account=account,
            species_or_product=species,
            quantity_kg=quantity,
            accumulated_cost=seed_cost,
            provenance={
                "source": "external_seed",
                "import_classification": classification,
                **dict(provenance or {}),
            },
        )
        self._active_lots.append(lot)
        return lot

    @_best_effort_cost_entrypoint("cost_observation_error", fallback=_RETURN_EMPTY_TUPLE)
    def move_inventory_lots(
        self,
        *,
        source_account: str,
        destination_account: str,
        species: str,
        quantity_kg: float,
        reason: str,
    ) -> tuple[CostLot, ...]:
        debits = self._debit_lots(source_account, species, quantity_kg, strict=False)
        moved = tuple(
            lot.moved(self._next_id("costlot"), destination_account)
            for lot in debits
        )
        self._active_lots.extend(moved)
        if quantity_kg > VECTOR_TOLERANCE and not moved:
            self._warnings.append(
                f"zero_by_policy: no cost lot for {source_account}:{species} during {reason}"
            )
        return moved

    @_best_effort_cost_entrypoint("cost_observation_error", fallback=_RETURN_EMPTY_TUPLE)
    def move_product_lots(
        self,
        *,
        source_account: str,
        destination_account: str,
        species: str,
        quantity_kg: float,
        reason: str,
    ) -> tuple[CostLot, ...]:
        requested = max(0.0, _finite(quantity_kg))
        remaining = requested
        kept: list[CostLot] = []
        moved: list[CostLot] = []
        for lot in self._product_lots:
            if (
                remaining > VECTOR_TOLERANCE
                and lot.material_account == source_account
                and lot.species_or_product == species
            ):
                take = min(lot.quantity_kg, remaining)
                if take > VECTOR_TOLERANCE:
                    moved_slice = lot.slice(self._next_id("costlot"), take)
                    moved.append(
                        moved_slice.moved(
                            self._next_id("costlot"), destination_account
                        )
                    )
                    leftover = lot.quantity_kg - take
                    if leftover > VECTOR_TOLERANCE:
                        kept.append(lot.slice(self._next_id("costlot"), leftover))
                    remaining -= take
                    continue
            kept.append(lot)
        self._product_lots = kept + moved
        if _is_cost_bearing_account(destination_account):
            self._active_lots.extend(moved)
        if requested > VECTOR_TOLERANCE and not moved:
            self._warnings.append(
                f"zero_by_policy: no product cost lot for "
                f"{source_account}:{species} during {reason}"
            )
        return tuple(moved)

    @_best_effort_cost_entrypoint("cost_observation_error")
    def apply_mass_allocated_event(
        self,
        *,
        process_step: str,
        outputs_kg: Mapping[Any, float],
        processing_cost: CostVector = ZERO_COST,
        input_lots: tuple[CostLot, ...] = (),
        mass_transition_refs: tuple[str, ...] = (),
        audit_notes: tuple[str, ...] = (),
    ) -> CostTransition:
        outputs = _clean_outputs(outputs_kg)
        input_cost = _sum_cost(lot.accumulated_cost for lot in input_lots)
        allocatable = input_cost + processing_cost
        allocations = _allocate_by_mass(outputs, allocatable)
        credits = tuple(
            self._credit_output(key, outputs[key], allocations[key], process_step)
            for key in sorted(outputs, key=_output_sort_key)
        )
        return self._append_transition(
            process_step=process_step,
            mass_transition_refs=mass_transition_refs,
            input_lots=input_lots,
            processing_cost=processing_cost,
            credits=credits,
            audit_notes=audit_notes,
        )

    @_best_effort_cost_entrypoint("cost_observation_error")
    def apply_reagent_full_cost_event(
        self,
        *,
        process_step: str,
        reagent_account: str,
        reagent_species: str,
        reagent_quantity_kg: float,
        beneficiary_outputs_kg: Mapping[Any, float],
        coproduct_outputs_kg: Mapping[Any, float] | None = None,
        processing_cost: CostVector = ZERO_COST,
        mass_transition_refs: tuple[str, ...] = (),
        strict: bool = True,
    ) -> CostTransition:
        debits = self._debit_lots(
            reagent_account,
            reagent_species,
            reagent_quantity_kg,
            strict=strict,
        )
        return self._apply_reagent_full_cost_from_debits(
            process_step=process_step,
            input_lots=debits,
            beneficiary_outputs_kg=beneficiary_outputs_kg,
            coproduct_outputs_kg=coproduct_outputs_kg or {},
            processing_cost=processing_cost,
            mass_transition_refs=mass_transition_refs,
            audit_notes=("reagent-full-cost exception",),
        )

    @_best_effort_cost_entrypoint("cost_observation_error")
    def observe_transition(
        self,
        *,
        intent: Any,
        transition: LedgerTransition,
        diagnostic: Mapping[str, Any] | None = None,
        control_inputs: Mapping[str, Any] | None = None,
        temperature_C: float | None = None,
        strict: bool = False,
    ) -> CostTransition | None:
        diagnostic = dict(diagnostic or {})
        controls = dict(control_inputs or {})
        process_step = _process_step(intent, controls)
        energy_kWh = diagnostic.get("energy_kWh")
        reason = diagnostic.get("reason_refused")
        is_electrolysis = _process_step(intent, {}) == "ELECTROLYSIS_STEP"
        if reason or (
            energy_kWh is None
            and (is_electrolysis or "energy_kWh" in diagnostic)
        ):
            self._warnings.append(
                f"cost_observation_unavailable: {process_step}: "
                f"{reason or 'missing_energy_kWh'}"
            )
            return None
        # Non-electrical intents have no energy channel; only they use policy zero.
        processing_cost = (
            ZERO_COST if energy_kWh is None else
            CostVector(electrical_kWh=max(0.0, _finite(energy_kWh)))
        )
        input_lots: list[CostLot] = []
        saw_cost_bearing_debit = False
        skipped_floor_keys = 0
        skipped_floor_kg = 0.0
        for lot in transition.debits:
            if not _is_cost_bearing_account(lot.account):
                continue
            for species, kg in lot.species_kg.items():
                # VECTOR_TOLERANCE is the CostLot quantity floor (1e-12 kg).
                # At the shipped maximum unit charge (LAUNCH_USD_PER_KG =
                # $10,000/kg in cost_energy.py), one skipped key is at most
                # $1e-8; the cost report displays USD to cents, so this per-key
                # floor cannot move a reported cost.
                if kg <= VECTOR_TOLERANCE:
                    if kg > 0.0:
                        skipped_floor_keys += 1
                        skipped_floor_kg += float(kg)
                    continue
                saw_cost_bearing_debit = True
                input_lots.extend(
                    self._debit_lots(lot.account, species, kg, strict=strict)
                )
        if skipped_floor_keys:
            self._warnings.append(
                "cost_debit_below_quantity_floor: "
                f"skipped_keys={skipped_floor_keys} "
                f"total_kg={skipped_floor_kg:.12g} "
                f"floor_kg={VECTOR_TOLERANCE:.1e}"
            )

        outputs = _outputs_from_lots(transition.credits)
        if not outputs:
            if input_lots or not processing_cost.is_zero():
                if strict:
                    raise ValueError(f"cost-bearing transition {transition.name!r} has no outputs")
                self._warnings.append(
                    f"zero_by_policy: no cost outputs for mass transition {transition.name}"
                )
            return None

        if input_lots:
            beneficiary, coproduct = _split_beneficiary_outputs(transition.credits)
            return self._apply_reagent_full_cost_from_debits(
                process_step=process_step,
                input_lots=tuple(input_lots),
                beneficiary_outputs_kg=beneficiary or outputs,
                coproduct_outputs_kg=coproduct if beneficiary else {},
                processing_cost=processing_cost,
                mass_transition_refs=(transition.name,),
                audit_notes=("observed AtomLedger transition", "reagent-full-cost exception"),
            )

        if saw_cost_bearing_debit and strict:
            raise ValueError(f"missing cost lots for cost-bearing transition {transition.name!r}")
        if saw_cost_bearing_debit:
            self._warnings.append(
                f"zero_by_policy: no seeded cost lot for mass transition {transition.name}"
            )
        if processing_cost.is_zero():
            return None
        return self.apply_mass_allocated_event(
            process_step=process_step,
            outputs_kg=outputs,
            processing_cost=processing_cost,
            mass_transition_refs=(transition.name,),
            audit_notes=("observed AtomLedger transition",),
        )

    @_best_effort_cost_entrypoint("cost_observation_error", fallback=_RETURN_SUMMARY)
    def summary(self) -> dict[str, Any]:
        product_totals: dict[str, CostVector] = defaultdict(lambda: ZERO_COST)
        product_quantities: dict[str, float] = defaultdict(float)
        for lot in self._product_lots:
            key = f"{lot.material_account}:{lot.species_or_product}"
            product_totals[key] = product_totals[key] + lot.accumulated_cost
            product_quantities[key] += lot.quantity_kg

        inventory_totals: dict[str, CostVector] = defaultdict(lambda: ZERO_COST)
        for lot in self._active_lots:
            key = f"{lot.material_account}:{lot.species_or_product}"
            inventory_totals[key] = inventory_totals[key] + lot.accumulated_cost

        transition_balance_max = 0.0
        for transition in self._transitions:
            diff = (
                transition.output_total()
                - (transition.input_total() + transition.processing_cost_added)
            )
            transition_balance_max = max(transition_balance_max, diff.max_abs())

        placeholders = [p.to_json() for p in owner_ratify_cost_placeholders()]
        return {
            "schema_version": COST_LEDGER_SCHEMA_VERSION,
            "policy_id": self.allocation_policy_id,
            "import_context": self.import_context.to_json(),
            "transition_count": len(self._transitions),
            "transition_balance_max_abs": float(transition_balance_max),
            "product_costs": {
                key: {
                    "quantity_kg": float(product_quantities[key]),
                    "accumulated_cost": product_totals[key].to_json(),
                    "owner_ratify_money_projection": project_owner_ratify_money(product_totals[key]),
                }
                for key in sorted(product_totals)
            },
            "active_inventory_costs": {
                key: inventory_totals[key].to_json()
                for key in sorted(inventory_totals)
            },
            "warnings": list(self._warnings),
            "owner_ratify_placeholders": placeholders,
            "owner_ratify_placeholder_count": len(placeholders),
        }

    def _state_snapshot(
        self,
    ) -> tuple[list[CostLot], list[CostLot], list[CostTransition], list[str], int]:
        return (
            list(self._active_lots),
            list(self._product_lots),
            list(self._transitions),
            list(self._warnings),
            int(self._sequence),
        )

    def _restore_state_snapshot(
        self,
        snapshot: tuple[list[CostLot], list[CostLot], list[CostTransition], list[str], int],
    ) -> None:
        (
            self._active_lots,
            self._product_lots,
            self._transitions,
            self._warnings,
            self._sequence,
        ) = snapshot

    def _record_best_effort_error(
        self,
        warning_prefix: str,
        context: str,
        exc: Exception,
    ) -> None:
        try:
            self._warnings.append(
                f"{warning_prefix}: {context}: {type(exc).__name__}: {exc}"
            )
        except Exception:
            pass

    def _summary_fallback(self) -> dict[str, Any]:
        try:
            import_context = self.import_context.to_json()
        except Exception:
            import_context = {
                "mode": "unknown",
                "import_flag_enabled": False,
                "available_supplier_species": [],
                "classifier_scope": "unavailable_after_cost_summary_error",
                "all_options_visible": True,
            }
        try:
            warnings = list(self._warnings)
        except Exception:
            warnings = []
        try:
            placeholders = [p.to_json() for p in owner_ratify_cost_placeholders()]
        except Exception:
            placeholders = []
        return {
            "schema_version": COST_LEDGER_SCHEMA_VERSION,
            "policy_id": str(getattr(self, "allocation_policy_id", COST_POLICY_ID)),
            "import_context": import_context,
            "product_costs": {},
            "active_inventory_costs": {},
            "warnings": warnings,
            "owner_ratify_placeholders": placeholders,
            "owner_ratify_placeholder_count": len(placeholders),
        }

    def _apply_reagent_full_cost_from_debits(
        self,
        *,
        process_step: str,
        input_lots: tuple[CostLot, ...],
        beneficiary_outputs_kg: Mapping[Any, float],
        coproduct_outputs_kg: Mapping[Any, float],
        processing_cost: CostVector,
        mass_transition_refs: tuple[str, ...],
        audit_notes: tuple[str, ...],
    ) -> CostTransition:
        beneficiary_outputs = _clean_outputs(beneficiary_outputs_kg)
        coproduct_outputs = _clean_outputs(coproduct_outputs_kg)
        all_outputs = dict(coproduct_outputs)
        all_outputs.update({
            key: all_outputs.get(key, 0.0) + value
            for key, value in beneficiary_outputs.items()
        })
        inherited_cost = _sum_cost(lot.accumulated_cost for lot in input_lots)
        inherited_alloc = _allocate_by_mass(beneficiary_outputs, inherited_cost)
        direct_alloc = _allocate_by_mass(all_outputs, processing_cost)
        credits = []
        for key in sorted(all_outputs, key=_output_sort_key):
            cost = direct_alloc.get(key, ZERO_COST)
            if key in inherited_alloc:
                cost = cost + inherited_alloc[key]
            credits.append(self._credit_output(key, all_outputs[key], cost, process_step))
        return self._append_transition(
            process_step=process_step,
            mass_transition_refs=mass_transition_refs,
            input_lots=input_lots,
            processing_cost=processing_cost,
            credits=tuple(credits),
            audit_notes=audit_notes,
        )

    def _append_transition(
        self,
        *,
        process_step: str,
        mass_transition_refs: tuple[str, ...],
        input_lots: tuple[CostLot, ...],
        processing_cost: CostVector,
        credits: tuple[CostLot, ...],
        audit_notes: tuple[str, ...],
    ) -> CostTransition:
        transition = CostTransition(
            transition_id=self._next_id("costtx"),
            process_step=process_step,
            mass_transition_refs=tuple(str(ref) for ref in mass_transition_refs),
            input_cost_debits=tuple(input_lots),
            processing_cost_added=processing_cost,
            allocation_policy_id=self.allocation_policy_id,
            output_cost_credits=credits,
            audit_notes=tuple(audit_notes),
        )
        transition.validate_balance()
        self._transitions.append(transition)
        return transition

    def _credit_output(
        self,
        key: Any,
        quantity_kg: float,
        cost: CostVector,
        process_step: str,
    ) -> CostLot:
        account, species = _normalize_output_key(key)
        lot = CostLot(
            lot_id=self._next_id("costlot"),
            material_account=account,
            species_or_product=species,
            quantity_kg=quantity_kg,
            accumulated_cost=cost,
            provenance={"source": process_step, "allocation_policy_id": self.allocation_policy_id},
        )
        self._product_lots.append(lot)
        if _is_cost_bearing_account(account):
            self._active_lots.append(lot)
        return lot

    def _debit_lots(
        self,
        account: str,
        species: str,
        quantity_kg: float | None,
        *,
        strict: bool,
    ) -> tuple[CostLot, ...]:
        requested = None if quantity_kg is None else max(0.0, _finite(quantity_kg))
        remaining = math.inf if requested is None else requested
        kept: list[CostLot] = []
        debits: list[CostLot] = []
        for lot in self._active_lots:
            if (
                remaining > VECTOR_TOLERANCE
                and lot.material_account == account
                and lot.species_or_product == species
            ):
                take = lot.quantity_kg if requested is None else min(lot.quantity_kg, remaining)
                if take > VECTOR_TOLERANCE:
                    debits.append(lot.slice(self._next_id("costlot"), take))
                    leftover = lot.quantity_kg - take
                    remainder = None
                    if leftover > VECTOR_TOLERANCE:
                        remainder = lot.slice(self._next_id("costlot"), leftover)
                        kept.append(remainder)
                    self._replace_product_lot_after_debit(lot.lot_id, remainder)
                    if requested is not None:
                        remaining -= take
                    continue
            kept.append(lot)
        self._active_lots = kept
        if strict and (not debits or (requested is not None and remaining > VECTOR_TOLERANCE)):
            raise ValueError(
                f"missing cost lot for {account}:{species} "
                f"quantity_kg={0.0 if requested is None else requested:.12g}"
            )
        return tuple(debits)

    def _replace_product_lot_after_debit(
        self,
        original_lot_id: str,
        remainder: CostLot | None,
    ) -> None:
        updated: list[CostLot] = []
        for lot in self._product_lots:
            if lot.lot_id == original_lot_id:
                if remainder is not None:
                    updated.append(remainder)
            else:
                updated.append(lot)
        self._product_lots = updated

    def _next_id(self, prefix: str) -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence:06d}"


def build_cost_rollup_diagnostic(
    *,
    sim: Any | None = None,
    cost_ledger: CostLedger,
    per_hour: tuple[dict[str, Any], ...],
    products_kg: Mapping[str, float],
    pumping_context: Mapping[str, Any] | None = None,
    snapshots: tuple[Any, ...] = (),
) -> dict[str, Any]:
    try:
        return _build_cost_rollup_diagnostic(
            sim=sim,
            cost_ledger=cost_ledger,
            per_hour=per_hour,
            products_kg=products_kg,
            pumping_context=pumping_context,
            snapshots=snapshots,
        )
    except Exception as exc:  # noqa: BLE001 -- cost diagnostics must not abort runner output
        cost_ledger._record_best_effort_error(
            "cost_observation_error",
            "build_cost_rollup_diagnostic",
            exc,
        )
        summary = cost_ledger._summary_fallback()
        error_reason = "unavailable_after_cost_observation_error"
        summary["run_input_cost"] = {
            "thermal_proxy": "thermal_flux_h = absolute_temperature_K * duration_h",
            "physical_cost": unavailable_quantity(
                reason=error_reason, units="cost-vector"
            ),
            "allocation_status": error_reason,
            "owner_ratify_money_projection": unavailable_quantity(
                reason=error_reason, units="USD"
            ),
        }
        return summary


def _build_cost_rollup_diagnostic(
    *,
    sim: Any | None = None,
    cost_ledger: CostLedger,
    per_hour: tuple[dict[str, Any], ...],
    products_kg: Mapping[str, float],
    pumping_context: Mapping[str, Any] | None = None,
    snapshots: tuple[Any, ...] = (),
) -> dict[str, Any]:
    # core imports cost_ledger before the evaporation module is loaded.
    from simulator.evaporation import (
        _CAPACITY_SOLVE_EXCLUDES_UNAVAILABLE_SPECIES,
    )

    per_hour = _per_hour_with_snapshot_electrical_breakdown(per_hour, snapshots)
    summary = cost_ledger.summary()
    furnace_input = _run_furnace_input_cost(per_hour)
    pumping_enabled = isinstance(pumping_context, Mapping)
    pumping_input, pumping_diagnostic = (
        run_pumping_input_cost(pumping_context)
        if pumping_enabled else (ZERO_COST, {})
    )
    auxiliary_electrical_input, auxiliary_electrical_components = (
        _run_auxiliary_electrical_input_cost(per_hour)
    )
    pumping_reason = _pumping_unavailable_reason(
        pumping_input, pumping_diagnostic
    ) if pumping_enabled else None
    if pumping_enabled:
        # pumping_context is authoritative when present; the per-hour breakdown
        # remains the fallback only when that typed context is absent.
        auxiliary_electrical_components = {
            **auxiliary_electrical_components,
            "pumping": 0.0,
        }
        auxiliary_electrical_input = CostVector(
            electrical_kWh=sum(auxiliary_electrical_components.values())
        )
    # Provenance: owner-approved wave-5 cost-ledger behavior, present in v0.5.10;
    # pumping/turbine/condenser electrical is allocated per component to products.
    # Unavailable pumping is not a measured zero: omit it from the numeric
    # allocation and mark every total that would have contained it incomplete.
    if pumping_reason is None and pumping_input is not None:
        product_allocation_input = (
            furnace_input + pumping_input + auxiliary_electrical_input
        )
    else:
        product_allocation_input = furnace_input + auxiliary_electrical_input
    product_inputs = _cost_allocation_product_inputs(
        products_kg,
        residue_kg=_cartridge_residue_kg(sim),
    )
    product_availability = product_class_availability(
        sim,
        product_class_target_species(),
        {str(key): value for key, value in product_inputs.items()},
        has_computed_part=bool(product_inputs),
        snapshots=snapshots,
    )
    product_unavailable = (
        product_availability if product_availability["status"] == "unavailable"
        else None
    )
    product_alloc = (
        _allocate_by_mass(product_inputs, product_allocation_input)
        if product_inputs and product_unavailable is None else {}
    )
    product_costs = {
        key: dict(value)
        for key, value in summary["product_costs"].items()
    }
    for key in sorted(product_alloc, key=_output_sort_key):
        account, species = _normalize_output_key(key)
        matches = _run_input_product_cost_matches(account, species, product_costs)
        if not matches:
            matches = [f"{account}:{species}"]
            allocation_weights = {matches[0]: 1.0}
        else:
            allocation_weights = {
                product_key: max(
                    0.0,
                    float(product_costs[product_key].get("quantity_kg", 0.0)),
                )
                for product_key in matches
            }
            if sum(allocation_weights.values()) <= VECTOR_TOLERANCE:
                allocation_weights = {product_key: 1.0 for product_key in matches}
        weight_total = sum(allocation_weights.values())
        terminal_quantity = float(product_inputs[key])
        # The reported quantity is this allocation key's mass. Lot quantities
        # only split that key across matching rows. Residue is its own key, so
        # a separated-product key must not match residue rows: a species-suffix
        # match would put the residue share back on terminal.product.
        quantities = {
            product_key: terminal_quantity * weight / weight_total
            for product_key, weight in allocation_weights.items()
        }
        split = _allocate_by_mass(allocation_weights, product_alloc[key])
        for product_key, added_cost in split.items():
            existing = CostVector(**product_costs.get(product_key, {}).get("accumulated_cost", {}))
            total = existing + added_cost
            product_costs[product_key] = {
                "quantity_kg": quantities[product_key],
                "accumulated_cost": total.to_json(),
                "owner_ratify_money_projection": project_owner_ratify_money(total),
            }
    for entry in product_costs.values():
        if product_availability["status"] != "available":
            entry["status"] = product_availability["status"]
            entry["excluded"] = product_availability["excluded"]
            entry["flag"] = product_availability["flag"]
    if pumping_reason is not None:
        product_costs = _mark_product_costs_incomplete(product_costs, pumping_reason)
    if product_unavailable is not None:
        reason = product_unavailable["reason"]
        for key, quantity in product_inputs.items():
            account, species = _normalize_output_key(key)
            if not any(
                product_key.rsplit(":", 1)[-1] == species
                for product_key in product_costs
            ):
                product_costs[f"{account}:{species}"] = {
                    "quantity_kg": quantity,
                }
        product_costs = _mark_product_costs_incomplete(
            product_costs,
            reason,
            entire_vector=True,
        )
    capacity_bounds: list[dict[str, Any]] = []
    for snapshot in snapshots or ():
        flux = getattr(snapshot, "evap_flux", None)
        rates = getattr(flux, "species_kg_hr", {}) or {}
        authorities = getattr(flux, "carrier_authority_by_species", {}) or {}
        if not isinstance(rates, Mapping) or not isinstance(authorities, Mapping):
            continue
        for species, rate in rates.items():
            if _finite(rate) <= 0.0:
                continue
            authority = authorities.get(str(species))
            bound = (
                authority.get(_CAPACITY_SOLVE_EXCLUDES_UNAVAILABLE_SPECIES)
                if isinstance(authority, Mapping)
                else None
            )
            if (
                not isinstance(bound, Mapping)
                or bound.get("kind")
                != _CAPACITY_SOLVE_EXCLUDES_UNAVAILABLE_SPECIES
            ):
                continue
            flag = dict(bound)
            if flag not in capacity_bounds:
                capacity_bounds.append(flag)
    if capacity_bounds:
        # The run-input allocation denominator includes every output mass, so
        # a bounded carrier can affect transformed products and every sibling
        # line sharing that allocation even when the species names differ.
        for key, entry in tuple(product_costs.items()):
            if not isinstance(entry, Mapping):
                continue
            updated = dict(entry)
            flag = dict(updated.get("flag") or {})
            flag[_CAPACITY_SOLVE_EXCLUDES_UNAVAILABLE_SPECIES] = (
                capacity_bounds
            )
            updated["flag"] = flag
            product_costs[key] = updated
    allocation_status = (
        "allocated_by_product_mass"
        if product_inputs else "unallocated_no_product_mass"
    )
    if pumping_reason is not None:
        allocation_status = "incomplete_unavailable_pumping"
    if product_unavailable is not None:
        allocation_status = "incomplete_unavailable_products"
    elif product_availability["status"] == "partial":
        allocation_status = "partial_by_available_product_mass"
    run_input_cost = {
        "thermal_proxy": "thermal_flux_h = absolute_temperature_K * duration_h",
        "physical_cost": furnace_input.to_json(),
        "allocation_status": allocation_status,
        "owner_ratify_money_projection": project_owner_ratify_money(furnace_input),
    }
    if product_unavailable is not None:
        run_input_cost["unavailable_reason"] = product_unavailable["reason"]
    elif product_availability["status"] == "partial":
        run_input_cost["excluded_products"] = product_availability["excluded"]
    if pumping_enabled:
        summary["pumping_diagnostic"] = {
            **pumping_diagnostic,
            "status": pumping_diagnostic.get("status", "unknown"),
        }
    if pumping_reason is not None:
        pumping_component: Any = unavailable_quantity(
            reason=pumping_reason, units="kWh"
        )
        auxiliary_total: Any = unavailable_quantity(
            reason=pumping_reason, units="kWh"
        )
        electrical_components = {
            **auxiliary_electrical_components,
            "pumping": pumping_component,
        }
        components_kWh = {
            component: electrical_components.get(component, 0.0)
            for component in sorted(_AUXILIARY_ELECTRICAL_COMPONENT_ALIASES)
        }
    else:
        pumping_kwh = (
            0.0 if pumping_input is None else pumping_input.electrical_kWh
        )
        electrical_components = {
            **auxiliary_electrical_components,
            "pumping": auxiliary_electrical_components.get("pumping", 0.0)
            + pumping_kwh,
        }
        components_kWh = {
            component: float(electrical_components.get(component, 0.0))
            for component in sorted(_AUXILIARY_ELECTRICAL_COMPONENT_ALIASES)
        }
        auxiliary_total = float(sum(electrical_components.values()))
    summary["auxiliary_electrical_diagnostic"] = {
        "schema_version": "auxiliary-electrical-rollup-v1",
        "components_kWh": components_kWh,
        "auxiliary_electrical_kWh": auxiliary_total,
    }
    summary["run_input_cost"] = run_input_cost
    if not product_inputs and not product_allocation_input.is_zero():
        summary["warnings"] = [
            *summary.get("warnings", []),
            "run_input_cost_unallocated_no_product_mass",
        ]
    summary["product_costs"] = product_costs
    return summary


def _cartridge_residue_kg(sim: Any | None) -> dict[str, float]:
    """Species kilograms on the cartridge residue account.

    The separated product ledger does not include this account. Furnace
    and pumping allocation reads it here so the share stays on the
    residue lot instead of being renormalised onto terminal.product.
    """
    if getattr(sim, "atom_ledger", None) is None:
        return {}
    return AccountingQueries(sim).species_kg_by_accounts(
        (ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,)
    )


def _cost_allocation_product_inputs(
    products_kg: Mapping[str, float],
    *,
    residue_kg: Mapping[str, float] | None = None,
) -> dict[Any, float]:
    outputs: dict[Any, float] = {
        ("terminal.product", species): kg
        for species, kg in dict(products_kg or {}).items()
        if not is_reagent_bookkeeping_product(species)
    }
    for species, kg in dict(residue_kg or {}).items():
        if is_reagent_bookkeeping_product(species):
            continue
        key = (ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT, str(species))
        outputs[key] = outputs.get(key, 0.0) + float(kg)
    return _clean_outputs(outputs)


def _run_input_product_cost_matches(
    account: str,
    species: str,
    product_costs: Mapping[str, Any],
) -> list[str]:
    residue_prefix = f"{ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT}:"
    if account == ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT:
        return [
            key for key in product_costs
            if key == f"{ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT}:{species}"
        ]
    return [
        key for key in product_costs
        if key.rsplit(":", 1)[-1] == species
        and not str(key).startswith(residue_prefix)
    ]


def _run_furnace_input_cost(per_hour: tuple[dict[str, Any], ...]) -> CostVector:
    thermal_flux_h = 0.0
    furnace_h = 0.0
    for row in per_hour:
        if not isinstance(row, Mapping):
            continue
        temperature_C = _finite(row.get("T_C"), default=math.nan)
        if not math.isfinite(temperature_C):
            continue
        thermal_flux_h += furnace_thermal_flux_hours(temperature_C, 1.0)
        furnace_h += 1.0
    return CostVector(thermal_flux_h=thermal_flux_h, furnace_h=furnace_h)


def _per_hour_with_snapshot_electrical_breakdown(
    per_hour: tuple[dict[str, Any], ...],
    snapshots: tuple[Any, ...],
) -> tuple[dict[str, Any], ...]:
    try:
        snapshot_rows = tuple(snapshots or ())
    except TypeError:
        snapshot_rows = ()
    if not snapshot_rows:
        return tuple(per_hour)
    snapshots_by_hour: dict[int, Any] = {}
    for snapshot in snapshot_rows:
        hour = _finite(getattr(snapshot, "hour", math.nan), default=math.nan)
        if math.isfinite(hour):
            snapshots_by_hour[int(hour)] = snapshot

    rows: list[dict[str, Any]] = []
    for index, row in enumerate(tuple(per_hour)):
        if not isinstance(row, Mapping):
            rows.append(row)
            continue
        augmented = dict(row)
        if not any(field in augmented for field in _AUXILIARY_ELECTRICAL_BREAKDOWN_FIELDS):
            snapshot = _snapshot_for_per_hour_row(
                augmented,
                index,
                snapshot_rows,
                snapshots_by_hour,
            )
            breakdown = _electrical_breakdown_from_snapshot(snapshot)
            if breakdown is not None:
                augmented["energy_electrical_breakdown_kWh"] = breakdown
        rows.append(augmented)
    return tuple(rows)


def _snapshot_for_per_hour_row(
    row: Mapping[str, Any],
    index: int,
    snapshots: tuple[Any, ...],
    snapshots_by_hour: Mapping[int, Any],
) -> Any:
    hour = _finite(row.get("hour"), default=math.nan)
    if math.isfinite(hour) and int(hour) in snapshots_by_hour:
        return snapshots_by_hour[int(hour)]
    if index < len(snapshots):
        return snapshots[index]
    return None


def _electrical_breakdown_from_snapshot(snapshot: Any) -> dict[str, float] | None:
    energy = getattr(snapshot, "energy", None)
    if energy is None:
        return None
    return {
        "turbine_kWh": max(0.0, _finite(getattr(energy, "turbine_kWh", 0.0))),
        "condenser_kWh": max(0.0, _finite(getattr(energy, "condenser_kWh", 0.0))),
        "mre_kWh": max(0.0, _finite(getattr(energy, "mre_kWh", 0.0))),
    }


def _run_auxiliary_electrical_input_cost(
    per_hour: tuple[dict[str, Any], ...],
) -> tuple[CostVector, dict[str, float]]:
    components = {
        component: 0.0
        for component in _AUXILIARY_ELECTRICAL_COMPONENT_ALIASES
    }
    for row in per_hour:
        if not isinstance(row, Mapping):
            continue
        row_components = _auxiliary_electrical_from_breakdown(row)
        if row_components is not None:
            for component, value in row_components.items():
                components[component] += value
            continue
        campaign = str(row.get("campaign", "")).split(".")[-1].upper()
        if not campaign or campaign in MRE_ELECTRICAL_CAMPAIGNS:
            continue
        components["turbine"] += max(0.0, _finite(row.get("energy_electrical_kWh")))
    return CostVector(electrical_kWh=sum(components.values())), components


def _auxiliary_electrical_from_breakdown(
    row: Mapping[str, Any],
) -> dict[str, float] | None:
    for field in _AUXILIARY_ELECTRICAL_BREAKDOWN_FIELDS:
        breakdown = row.get(field)
        if isinstance(breakdown, Mapping):
            return _canonical_auxiliary_electrical_components(breakdown)
    if any(
        alias in row
        for aliases in _AUXILIARY_ELECTRICAL_COMPONENT_ALIASES.values()
        for alias in aliases
    ):
        return _canonical_auxiliary_electrical_components(row)
    return None


def _canonical_auxiliary_electrical_components(
    values: Mapping[str, Any],
) -> dict[str, float]:
    components: dict[str, float] = {}
    for component, aliases in _AUXILIARY_ELECTRICAL_COMPONENT_ALIASES.items():
        components[component] = 0.0
        for alias in aliases:
            if alias in values:
                components[component] = max(0.0, _finite(values.get(alias)))
                break
    return components


def _lift_pumping_notice(
    notices: list[Mapping[str, Any]],
    *,
    unavailable: bool,
) -> Mapping[str, Any] | None:
    if not notices:
        return None
    if unavailable:
        return notices[0]
    for notice in notices:
        if str(notice.get("authority", "")) == EXTRAPOLATED_AUTHORITY:
            return notice
    return None


def _pumping_unavailable_reason(
    pumping_input: CostVector | None,
    pumping_diagnostic: Mapping[str, Any],
) -> str | None:
    energy = pumping_diagnostic.get("pumping_electrical_kWh")
    if is_unavailable_quantity(energy):
        return unavailable_reason_of(
            energy,
            default=str(pumping_diagnostic.get("reason") or "unavailable-pumping-energy"),
        )
    if pumping_input is None:
        return str(
            pumping_diagnostic.get("reason")
            or pumping_diagnostic.get("status")
            or "unavailable-pumping-energy"
        )
    return None


def _mark_product_costs_incomplete(
    product_costs: dict[str, Any],
    reason: str,
    *,
    entire_vector: bool = False,
) -> dict[str, Any]:
    marked: dict[str, Any] = {}
    for key, entry in product_costs.items():
        if not isinstance(entry, Mapping):
            marked[key] = entry
            continue
        updated = dict(entry)
        if entire_vector:
            updated["accumulated_cost"] = unavailable_quantity(
                reason=reason,
                units="cost-vector",
            )
        else:
            cost_json = dict(entry.get("accumulated_cost") or {})
            cost_json["electrical_kWh"] = unavailable_quantity(
                reason=reason,
                units="kWh",
            )
            updated["accumulated_cost"] = cost_json
        updated["owner_ratify_money_projection"] = unavailable_quantity(
            reason=reason, units="USD"
        )
        updated["completeness"] = "incomplete"
        updated["unavailable_reason"] = reason
        marked[key] = updated
    return marked


def run_pumping_input_cost(
    pumping_context: Mapping[str, Any] | None,
) -> tuple[CostVector | None, dict[str, Any]]:
    parameter_metadata = [p.to_json() for p in pumping_cost_parameters()]
    if not isinstance(pumping_context, Mapping):
        reason = "not_evaluated_no_pumping_context"
        return None, {
            "schema_version": "pumping-cost-rollup-v1",
            "status": reason,
            "reason": reason,
            "pumping_electrical_kWh": unavailable_quantity(
                reason=reason, units="kWh"
            ),
            "parameter_metadata": parameter_metadata,
            "rows": [],
        }
    if str(pumping_context.get("status", "")) == "refused":
        reason = str(pumping_context.get("reason", "unspecified") or "unspecified")
        return None, {
            "schema_version": "pumping-cost-rollup-v1",
            "status": "refused",
            "reason": reason,
            "feedstock_id": str(pumping_context.get("feedstock_id", "")),
            "body": str(pumping_context.get("body", "")),
            "ambient_pressure_pa": json_safe_number(
                pumping_context.get("ambient_pressure_pa"),
                reason=reason,
                units="Pa",
            ),
            "ambient_pressure_source": str(
                pumping_context.get("ambient_pressure_source", "")
            ),
            "pumping_electrical_kWh": unavailable_quantity(
                reason=reason, units="kWh"
            ),
            "feasible": False,
            "parameter_metadata": parameter_metadata,
            "rows": [],
        }
    ambient_pressure_pa = _finite(
        pumping_context.get("ambient_pressure_pa"),
        default=math.nan,
    )
    rows: list[dict[str, Any]] = []
    total_energy_kWh = 0.0
    any_infeasible = False
    any_unresolved = False
    unavailable_reason: str | None = None
    row_notices: list[Mapping[str, Any]] = []
    for raw_row in pumping_context.get("rows", ()) or ():
        if not isinstance(raw_row, Mapping):
            continue
        line_conductance = raw_row.get("validated_line_conductance_m3_s")
        result = estimate_subambient_pump_cost(
            target_pressure_pa=_finite(raw_row.get("target_pressure_pa"), math.nan),
            offgas_mol_per_s=_finite(raw_row.get("offgas_mol_per_s"), math.nan),
            duration_s=_finite(raw_row.get("duration_s"), math.nan),
            ambient_pressure_pa=ambient_pressure_pa,
            gas_temperature_K=_finite(raw_row.get("gas_temperature_K"), math.nan),
            validated_line_conductance_m3_s=(
                None
                if line_conductance is None
                else _finite(line_conductance, math.nan)
            ),
        )
        if result.energy_kWh is None:
            if unavailable_reason is None:
                unavailable_reason = str(result.status or "unavailable-pumping-energy")
        else:
            total_energy_kWh += max(0.0, float(result.energy_kWh))
        if result.feasible is None:
            any_unresolved = True
        elif not result.feasible:
            any_infeasible = True
        row_reason = str(result.status or "unspecified")
        if result.notice:
            row_notices.append(result.notice)
        rows.append({
            "hour": int(_finite(raw_row.get("hour"), len(rows))),
            "target_pressure_pa": json_safe_number(
                raw_row.get("target_pressure_pa"), reason=row_reason, units="Pa"
            ),
            "offgas_mol_per_s": json_safe_number(
                raw_row.get("offgas_mol_per_s"), reason=row_reason, units="mol/s"
            ),
            "duration_s": json_safe_number(
                raw_row.get("duration_s"), reason=row_reason, units="s"
            ),
            "gas_temperature_K": json_safe_number(
                raw_row.get("gas_temperature_K"), reason=row_reason, units="K"
            ),
            **result.to_json(),
        })
    if unavailable_reason is not None:
        cost = None
        energy_field: Any = unavailable_quantity(
            reason=unavailable_reason, units="kWh"
        )
        status = "refused"
        feasible: bool | None = False
    else:
        cost = CostVector(electrical_kWh=total_energy_kWh)
        energy_field = cost.electrical_kWh
        status = "ok"
        if not rows:
            status = "no_rows"
        elif any_infeasible:
            status = "infeasible_pumping_point"
        elif any_unresolved:
            status = "pumping_feasibility_unresolved"
        feasible = not any_infeasible
        if any_unresolved and not any_infeasible:
            feasible = None
    diagnostic = {
        "schema_version": "pumping-cost-rollup-v1",
        "status": status,
        "feedstock_id": str(pumping_context.get("feedstock_id", "")),
        "body": str(pumping_context.get("body", "")),
        "ambient_pressure_pa": json_safe_number(
            ambient_pressure_pa,
            reason=str(unavailable_reason or status or "unspecified"),
            units="Pa",
        ),
        "ambient_pressure_source": str(
            pumping_context.get("ambient_pressure_source", "")
        ),
        "pumping_electrical_kWh": energy_field,
        "feasible": feasible,
        "parameter_metadata": parameter_metadata,
        "rows": rows,
    }
    if unavailable_reason is not None:
        diagnostic["reason"] = unavailable_reason
    lifted_notice = _lift_pumping_notice(
        row_notices, unavailable=unavailable_reason is not None
    )
    if lifted_notice is not None:
        diagnostic["notice"] = dict(lifted_notice)
    return cost, diagnostic


def _sum_cost(costs: Any) -> CostVector:
    total = ZERO_COST
    for cost in costs:
        total = total + cost
    return total


def _clean_outputs(outputs_kg: Mapping[Any, float]) -> dict[Any, float]:
    result: dict[Any, float] = {}
    for key, value in dict(outputs_kg or {}).items():
        quantity = _finite(value)
        if quantity > VECTOR_TOLERANCE:
            result[key] = result.get(key, 0.0) + quantity
    return result


def _allocate_by_mass(outputs_kg: Mapping[Any, float], cost: CostVector) -> dict[Any, CostVector]:
    outputs = _clean_outputs(outputs_kg)
    if not outputs:
        if cost.is_zero():
            return {}
        raise ValueError("cannot allocate non-zero cost without output masses")
    total = sum(outputs.values())
    return {key: cost.scale(quantity / total) for key, quantity in outputs.items()}


def _normalize_output_key(key: Any) -> tuple[str, str]:
    if isinstance(key, tuple) and len(key) == 2:
        return str(key[0]), str(key[1])
    return "product", str(key)


def _output_sort_key(key: Any) -> tuple[str, str]:
    return _normalize_output_key(key)


def _is_cost_bearing_account(account: str) -> bool:
    account = str(account)
    return account in COST_BEARING_ACCOUNTS or account.startswith("reservoir.reagent.")


def _outputs_from_lots(lots: tuple[Any, ...]) -> dict[tuple[str, str], float]:
    outputs: dict[tuple[str, str], float] = {}
    for lot in lots:
        for species, kg in lot.species_kg.items():
            key = (lot.account, species)
            outputs[key] = outputs.get(key, 0.0) + max(0.0, _finite(kg))
    return _clean_outputs(outputs)


def _split_beneficiary_outputs(lots: tuple[Any, ...]) -> tuple[dict[Any, float], dict[Any, float]]:
    beneficiary: dict[Any, float] = {}
    coproduct: dict[Any, float] = {}
    for lot in lots:
        target = beneficiary if _is_target_product_account(lot.account) else coproduct
        for species, kg in lot.species_kg.items():
            key = (lot.account, species)
            target[key] = target.get(key, 0.0) + max(0.0, _finite(kg))
    return _clean_outputs(beneficiary), _clean_outputs(coproduct)


def _is_target_product_account(account: str) -> bool:
    """Beneficiary product, as opposed to slag or a non-product coproduct.

    The cartridge residue is its own captured product class, so reagent
    cost may land on it. The lot key stays on the residue account and
    is not merged into a metal-phase product.
    """
    account = str(account)
    return (
        account in METAL_PHASE_ACCOUNTS
        or account == "process.condensation_train"
        or account == ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
        or (
            account.startswith("terminal.")
            and account not in {"terminal.slag"}
        )
    )


def _process_step(intent: Any, controls: Mapping[str, Any]) -> str:
    intent_name = getattr(intent, "name", None) or getattr(intent, "value", None) or str(intent)
    family = controls.get("reaction_family")
    if family:
        suffix = str(family)
        if controls.get("back_reduction"):
            suffix = f"{suffix}:back_reduction"
        return f"{intent_name}:{suffix}"
    return str(intent_name)
