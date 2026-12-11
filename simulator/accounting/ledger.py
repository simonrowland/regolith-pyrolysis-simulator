"""Atom-conserving ledger primitives."""

from __future__ import annotations

import math
import os
from collections import defaultdict
from collections.abc import Iterable, Mapping
from copy import copy as shallow_copy
from copy import deepcopy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from simulator.accounting.exceptions import (
    AccountCreditPolicyError,
    AccountingError,
    MaterialOriginError,
    OriginUnresolvedError,
    OverdraftError,
    PoolWithdrawalError,
    UnbalancedTransitionError,
)
from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL, resolve_species_formula
from simulator.accounting.lots import (
    ATTRIBUTION_METHODS,
    MATERIAL_ORIGINS,
    POOL_WITHDRAWAL_RELATIVE_TOLERANCE,
    MaterialLot,
    _is_full_stock_kg_request,
    _species_moles_from_kg,
    allocate_pool_withdrawal,
    _close_largest_bucket_residue,
)
from simulator.account_ids import (
    ALKALI_CARTRIDGE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    CONDENSATION_RETAINED_HOLDUP_ACCOUNT,
    OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
    SOLID_CHAR_CARBON_ACCOUNT,
)

# Per-transition mass-closure slack. The element gate below is the binding
# conservation check for known formulas; this mass gate gives unknown-species
# or formula-registry failures a readable first diagnostic. It bounds ONE
# transition only -- cumulative drift across a many-hundred-transition batch
# is guarded separately by
# tests/test_mass_balance.py::test_cumulative_transition_mass_closure_bounded,
# which sums abs(debit-credit) over a full C0->C6 run against a tight bound.
DEFAULT_MASS_TOLERANCE_KG = 2e-2
DEFAULT_ATOM_TOLERANCE_MOL = 1e-6
DEFAULT_RELATIVE_TOLERANCE = 1e-9
DEFAULT_BALANCE_TOLERANCE_KG = 1e-12
DEFAULT_BALANCE_RELATIVE_TOLERANCE = 1e-12
DEFAULT_BALANCE_ABSOLUTE_FLOOR_KG = 1e-15
DEFAULT_SCOPE = "batch"
POLICY_SCOPES = {"batch", "campaign", "external"}
TERMINAL_DEBIT_EXCEPTIONS = {
    (
        "terminal.oxygen_melt_offgas_stored",
        "terminal.oxygen_melt_offgas_vented_to_vacuum",
    ): frozenset({"O2"}),
}
C7_TERMINAL_SLAG_DEBIT_PREFIXES = (
    "ca_aluminothermic_c3a_",
    "ca_aluminothermic_c12a7_",
)
_C7_TERMINAL_SLAG_REWORK_CAPABILITY = object()
TERMINAL_ACCOUNT_ALLOWED_SPECIES = {
    OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT: frozenset({"O2"}),
    "terminal.oxygen_stage0_stored": frozenset({"O2"}),
    "terminal.oxygen_melt_offgas_stored": frozenset({"O2"}),
    "terminal.oxygen_melt_offgas_vented_to_vacuum": frozenset({"O2"}),
    "terminal.oxygen_bubbler_external_vented_to_vacuum": frozenset({"O2"}),
    "terminal.oxygen_melt_offgas_captured": frozenset({"O2"}),
    "terminal.oxygen_mre_anode_stored": frozenset({"O2"}),
    "terminal.chromium_condensed_oxide_stored": frozenset({"Cr2O3"}),
}
KNOWN_LEDGER_ACCOUNTS: frozenset[str] = frozenset({
    "process.cleaned_melt",
    "process.c7_al_credit",
    "process.condensation_train",
    ALKALI_CARTRIDGE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    CONDENSATION_RETAINED_HOLDUP_ACCOUNT,
    "process.metal_phase",
    "process.metal_phase_bottom_pool",
    "process.metal_phase_float_layer",
    "process.overhead_gas",
    "process.raw_feedstock",
    "process.reagent_inventory",
    "process.spent_reductant_residue",
    SOLID_CHAR_CARBON_ACCOUNT,
    "process.stage0_carbonate_feed",
    "process.stage0_foulant",
    "process.stage0_perchlorate_feed",
    "process.stage0_salt_feed",
    "process.stage0_volatile_feed",
    "process.wall_deposit",
    "reservoir.fo2_buffer",
    OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
    "reservoir.stage0_oxidant",
    "reservoir.stage0_process_gas",
    "terminal.slag",
    "terminal.drain_tap_material",
    "terminal.offgas",
    "terminal.chromium_condensed_oxide_stored",
    "terminal.oxygen_stage0_stored",
    "terminal.oxygen_mre_anode_stored",
    "terminal.oxygen_melt_offgas_stored",
    "terminal.oxygen_melt_offgas_captured",
    "terminal.oxygen_melt_offgas_vented_to_vacuum",
    "terminal.oxygen_bubbler_external_vented_to_vacuum",
    "terminal.stage0_chloride_salt_phase",
    "terminal.stage0_residual_carbonate_carbon",
    "terminal.stage0_residual_refractory_carbon",
    "terminal.stage0_salt_phase",
    "terminal.stage0_sulfide_matte",
    "vent",
})
KNOWN_LEDGER_ACCOUNT_PREFIXES: tuple[str, ...] = (
    "process.wall_deposit_segment_",
    "reservoir.reagent.",
)


@dataclass(frozen=True)
class AccountPolicy:
    """Negative-balance policy for one account."""

    account: str
    allow_negative: bool = False
    credit_limit_kg_by_species: Mapping[str, float] = field(default_factory=dict)
    scope: str = DEFAULT_SCOPE
    terminal: bool = False

    def __post_init__(self) -> None:
        account = str(self.account).strip()
        if not account:
            raise AccountingError("account policy requires account")
        scope = str(self.scope).strip() or DEFAULT_SCOPE
        if scope not in POLICY_SCOPES:
            raise AccountingError(f"unsupported account policy scope {scope!r}")

        limits: dict[str, float] = {}
        for species, limit in dict(self.credit_limit_kg_by_species).items():
            name = str(species).strip()
            value = float(limit)
            if not name:
                raise AccountingError("credit limit species is required")
            if not math.isfinite(value) or value < 0.0:
                raise AccountingError(f"credit limit for {name!r} must be finite and non-negative")
            limits[name] = value

        allow_negative = bool(self.allow_negative)
        if allow_negative and not account.startswith("reservoir."):
            raise AccountingError("only reservoir.* accounts may allow negative balances")
        if limits and not allow_negative:
            raise AccountingError("credit limits require allow_negative=True")

        object.__setattr__(self, "account", account)
        object.__setattr__(self, "allow_negative", allow_negative)
        object.__setattr__(self, "credit_limit_kg_by_species", MappingProxyType(dict(sorted(limits.items()))))
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "terminal", bool(self.terminal) or _is_terminal_account(account))

    @classmethod
    def normal(
        cls,
        account: str,
        *,
        scope: str = DEFAULT_SCOPE,
        terminal: bool | None = None,
    ) -> "AccountPolicy":
        return cls(
            account=account,
            allow_negative=False,
            scope=scope,
            terminal=_is_terminal_account(account) if terminal is None else terminal,
        )

    @classmethod
    def reservoir(
        cls,
        account: str,
        credit_limit_kg_by_species: Mapping[str, float] | None = None,
        *,
        scope: str = DEFAULT_SCOPE,
    ) -> "AccountPolicy":
        return cls(
            account=account,
            allow_negative=True,
            credit_limit_kg_by_species=credit_limit_kg_by_species or {},
            scope=scope,
        )

    @property
    def allows_negative(self) -> bool:
        return self.allow_negative


@dataclass(frozen=True)
class LedgerTransition:
    """Balanced debit and credit lots for one ledger event."""

    name: str
    debits: tuple[MaterialLot, ...]
    credits: tuple[MaterialLot, ...]
    reason: str = ""

    def __post_init__(self) -> None:
        name = str(self.name).strip()
        if not name:
            raise AccountingError("transition name is required")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "debits", _coerce_lots(self.debits))
        object.__setattr__(self, "credits", _coerce_lots(self.credits))
        object.__setattr__(self, "reason", str(self.reason or ""))

    @classmethod
    def move(
        cls,
        name: str,
        debit_account: str,
        credit_account: str,
        species_kg: Mapping[str, float],
        *,
        credit_species_kg: Mapping[str, float] | None = None,
        reason: str = "",
        source: str = "",
        material_origin: str | None = None,
    ) -> "LedgerTransition":
        return cls(
            name=name,
            debits=(
                MaterialLot(
                    debit_account,
                    species_kg,
                    source=source,
                    material_origin=material_origin,
                ),
            ),
            credits=(
                MaterialLot(
                    credit_account,
                    species_kg if credit_species_kg is None else credit_species_kg,
                    source=source,
                    material_origin=material_origin,
                ),
            ),
            reason=reason,
        )

    def debit_mass_kg(self, registry: Mapping[str, Any] | None = None) -> float:
        return sum(lot.total_mass_kg(registry) for lot in self.debits)

    def credit_mass_kg(self, registry: Mapping[str, Any] | None = None) -> float:
        return sum(lot.total_mass_kg(registry) for lot in self.credits)

    def debit_atom_moles(self, registry: Mapping[str, Any] | None = None) -> dict[str, float]:
        return _sum_lot_atom_moles(self.debits, registry)

    def credit_atom_moles(self, registry: Mapping[str, Any] | None = None) -> dict[str, float]:
        return _sum_lot_atom_moles(self.credits, registry)

    def validate_conservation(
        self,
        registry: Mapping[str, Any] | None = None,
        *,
        mass_tolerance_kg: float = DEFAULT_MASS_TOLERANCE_KG,
        atom_tolerance_mol: float = DEFAULT_ATOM_TOLERANCE_MOL,
        relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
    ) -> None:
        debit_mass = self.debit_mass_kg(registry)
        credit_mass = self.credit_mass_kg(registry)
        if not _close_enough(debit_mass, credit_mass, mass_tolerance_kg, relative_tolerance):
            raise UnbalancedTransitionError(
                f"transition {self.name!r} does not conserve mass: "
                f"debit={debit_mass:.12g} kg credit={credit_mass:.12g} kg"
            )

        debit_atoms = self.debit_atom_moles(registry)
        credit_atoms = self.credit_atom_moles(registry)
        bad: dict[str, float] = {}
        for element in set(debit_atoms) | set(credit_atoms):
            debit = debit_atoms.get(element, 0.0)
            credit = credit_atoms.get(element, 0.0)
            tolerance_mol = _atom_tolerance_for_element(
                element,
                atom_tolerance_mol,
                mass_tolerance_kg,
            )
            if not _close_enough(debit, credit, tolerance_mol, relative_tolerance):
                bad[element] = credit - debit

        if bad:
            details = ", ".join(f"{element}={diff:.12g} mol" for element, diff in sorted(bad.items()))
            raise UnbalancedTransitionError(
                f"transition {self.name!r} does not conserve atoms: {details}"
            )


class AtomLedger:
    """Mutable account ledger with atom-conserving transitions."""

    def __init__(
        self,
        registry: Mapping[str, Any] | None = None,
        *,
        account_policies: Mapping[str, AccountPolicy | Mapping[str, Any] | str] | Iterable[AccountPolicy] | None = None,
        initial_balances: Mapping[str, Mapping[str, float]] | None = None,
        mass_tolerance_kg: float = DEFAULT_MASS_TOLERANCE_KG,
        atom_tolerance_mol: float = DEFAULT_ATOM_TOLERANCE_MOL,
        relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
        allowed_accounts: frozenset[str] | None = None,
        allowed_account_prefixes: tuple[str, ...] = (),
    ) -> None:
        self.registry = dict(registry or {})
        self.mass_tolerance_kg = _finite_nonnegative_tolerance(
            "mass_tolerance_kg", mass_tolerance_kg
        )
        self.atom_tolerance_mol = _finite_nonnegative_tolerance(
            "atom_tolerance_mol", atom_tolerance_mol
        )
        self.relative_tolerance = _finite_nonnegative_tolerance(
            "relative_tolerance", relative_tolerance
        )
        self.balance_tolerance_kg = DEFAULT_BALANCE_TOLERANCE_KG
        self.balance_relative_tolerance = DEFAULT_BALANCE_RELATIVE_TOLERANCE
        self.balance_absolute_floor_kg = DEFAULT_BALANCE_ABSOLUTE_FLOOR_KG
        # Canonical balances are species mol. Public kg accessors are
        # projections at the simulator boundary.
        self._balances: dict[str, dict[str, float]] = {}
        self._movement_scale_kg: dict[str, dict[str, float]] = {}
        self.last_physical_mol_projection: dict[str, Any] = {}
        self._policies: dict[str, AccountPolicy] = {}
        self._transitions: list[LedgerTransition] = []
        self._terminal_debit_authorized_transition_ids: set[int] = set()
        self._external_loads: list[MaterialLot] = []
        self._origin_atom_moles: dict[str, dict[str, dict[str, float]]] = {}
        self._unresolved_origin_atom_moles: dict[str, dict[str, float]] = {}
        # process.overhead_gas carries oxygen in distinct species (O2, SiO,
        # CrO2, ...). Provenance withdrawals for an O2 debit must use the O2
        # molecule pool, not all oxygen atoms in the account.
        self._overhead_species_o_origin_moles: dict[str, dict[str, float]] = {}
        self._overhead_species_o_unresolved_moles: dict[str, float] = {}
        self._overhead_species_na_origin_moles: dict[str, dict[str, float]] = {}
        self._overhead_species_na_unresolved_moles: dict[str, float] = {}
        self._overhead_species_si_origin_moles: dict[str, dict[str, float]] = {}
        self._overhead_species_si_unresolved_moles: dict[str, float] = {}
        self._retained_holdup_species_origin_moles: dict[
            str, dict[str, dict[str, float]]
        ] = {}
        self._retained_holdup_species_unresolved_moles: dict[
            str, dict[str, float]
        ] = {}
        self._origin_attribution_methods: dict[str, dict[str, str]] = {}
        self._external_origin_atom_moles: dict[str, dict[str, float]] = {
            origin: {} for origin in sorted(MATERIAL_ORIGINS, key=str)
        }
        self._gross_account_flows: dict[str, dict[str, Any]] = {
            direction: {
                "species_mol_by_account": {},
                "material_origin_atom_moles_by_account": {},
                "origin_unattributed_atom_moles_by_account": {},
            }
            for direction in ("inputs", "withdrawals")
        }
        self._gross_account_flow_events: list[dict[str, Any]] = []
        self._origin_unattributed_debt_atom_moles_by_account: dict[
            str,
            dict[str, float],
        ] = {}
        self._cumulative_origin_unattributed_atom_moles: dict[str, float] = {}
        self._amalgamated_pool_elements: set[tuple[str, str]] = set()
        self._allowed_accounts = (
            None
            if allowed_accounts is None
            else frozenset(str(account) for account in allowed_accounts)
        )
        self._allowed_account_prefixes = tuple(str(prefix) for prefix in allowed_account_prefixes)

        self._load_account_policies(account_policies)
        for account, species_kg in dict(initial_balances or {}).items():
            cleaned_kg = _clean_species_kg(species_kg)
            self._balances[str(account)] = _species_kg_to_mol(
                cleaned_kg,
                self.registry,
                tolerance_kg=0.0,
            )
            self._record_movement_scale(
                self._movement_scale_kg,
                str(account),
                cleaned_kg,
            )
        self._initial_balances = _copy_balances(self._balances)
        for account, species_mol in self._balances.items():
            atoms = _element_atom_moles_from_species_mol(
                species_mol,
                self.registry,
            )
            if atoms:
                self._unresolved_origin_atom_moles[str(account)] = atoms
                self._origin_unattributed_debt_atom_moles_by_account[
                    str(account)
                ] = dict(atoms)
                _merge_element_amounts(
                    self._cumulative_origin_unattributed_atom_moles,
                    atoms,
                )
            if account == "process.overhead_gas":
                for species, amount in species_mol.items():
                    oxygen_atoms = self._species_element_moles(
                        str(species), float(amount), "O"
                    )
                    if oxygen_atoms > 0.0:
                        self._overhead_species_o_unresolved_moles[
                            str(species)
                        ] = oxygen_atoms
                    sodium_atoms = self._species_element_moles(
                        str(species), float(amount), "Na"
                    )
                    if sodium_atoms > 0.0:
                        self._overhead_species_na_unresolved_moles[
                            str(species)
                        ] = sodium_atoms
                    silicon_atoms = self._species_element_moles(
                        str(species), float(amount), "Si"
                    )
                    if silicon_atoms > 0.0:
                        self._overhead_species_si_unresolved_moles[
                            str(species)
                        ] = silicon_atoms
            elif account == CONDENSATION_RETAINED_HOLDUP_ACCOUNT:
                for species, amount in species_mol.items():
                    formula = resolve_species_formula(species, self.registry)
                    for element in formula.elements:
                        atoms = self._species_element_moles(
                            str(species), float(amount), str(element)
                        )
                        if atoms > 0.0:
                            self._retained_holdup_species_unresolved_moles.setdefault(
                                str(element), {}
                            )[str(species)] = atoms
        self.assert_balanced()

    @property
    def transitions(self) -> tuple[LedgerTransition, ...]:
        return tuple(self._transitions)

    @property
    def external_loads(self) -> tuple[MaterialLot, ...]:
        return tuple(self._external_loads)

    def external_load_mass_kg_by_origin(self) -> dict[str, float]:
        """Project cumulative external loads by their registered origin."""
        # A registered origin with no loads is a true zero: _external_loads
        # records every external load accepted by this ledger.
        totals = {origin: 0.0 for origin in sorted(MATERIAL_ORIGINS)}
        # Both external-load APIs validate origins before appending each lot.
        for lot in self._external_loads:
            totals[lot.material_origin] += lot.total_mass_kg(self.registry)
        return totals

    def origin_atom_moles_by_account(
        self,
    ) -> dict[str, dict[str, dict[str, float]]]:
        return _copy_origin_balances(self._origin_atom_moles)

    def unresolved_origin_atom_moles_by_account(
        self,
    ) -> dict[str, dict[str, float]]:
        return _copy_balances(self._unresolved_origin_atom_moles)

    def origin_attribution_methods_by_account(
        self,
    ) -> dict[str, dict[str, str]]:
        return {
            account: dict(elements)
            for account, elements in self._origin_attribution_methods.items()
        }

    def external_origin_atom_moles(self) -> dict[str, dict[str, float]]:
        return {
            origin: dict(elements)
            for origin, elements in self._external_origin_atom_moles.items()
        }

    def initial_unattributed_atom_moles(self) -> dict[str, float]:
        result: defaultdict[str, float] = defaultdict(float)
        for species_mol in self._initial_balances.values():
            _merge_element_amounts(
                result,
                _element_atom_moles_from_species_mol(
                    species_mol,
                    self.registry,
                ),
            )
        return dict(result)

    def gross_account_flows(self) -> dict[str, dict[str, Any]]:
        return {
            direction: {
                "species_mol_by_account": _copy_balances(
                    values["species_mol_by_account"]
                ),
                "material_origin_atom_moles_by_account": _copy_origin_balances(
                    values["material_origin_atom_moles_by_account"]
                ),
                "origin_unattributed_atom_moles_by_account": _copy_balances(
                    values["origin_unattributed_atom_moles_by_account"]
                ),
            }
            for direction, values in self._gross_account_flows.items()
        }

    def gross_account_flow_events(self) -> tuple[dict[str, Any], ...]:
        return tuple(deepcopy(self._gross_account_flow_events))

    def cumulative_origin_unattributed_atom_moles(self) -> dict[str, float]:
        return dict(self._cumulative_origin_unattributed_atom_moles)

    def mark_amalgamated_pool(
        self,
        account: str,
        elements: Iterable[str],
    ) -> None:
        account_name = str(account).strip()
        if not account_name:
            raise AccountingError("amalgamated pool account is required")
        for raw_element in elements:
            element = str(raw_element).strip()
            if not element:
                raise AccountingError("amalgamated pool element is required")
            self._amalgamated_pool_elements.add((account_name, element))
            origin_amounts = self._origin_atom_moles.get(account_name, {}).get(
                element,
                {},
            )
            if sum(value > 0.0 for value in origin_amounts.values()) > 1:
                self._origin_attribution_methods.setdefault(
                    account_name,
                    {},
                )[element] = "pool_ratio"

    def debit(
        self,
        account: str,
        species_kg: Mapping[str, float],
        *,
        source: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> MaterialLot:
        return MaterialLot(account, species_kg, source=source, meta=meta or {})

    def credit(
        self,
        account: str,
        species_kg: Mapping[str, float],
        *,
        source: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> MaterialLot:
        return MaterialLot(account, species_kg, source=source, meta=meta or {})

    def debit_mol(
        self,
        account: str,
        species_mol: Mapping[str, float],
        *,
        source: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> MaterialLot:
        payload = _species_mol_to_kg(
            species_mol,
            self.registry,
            tolerance_kg=0.0,
        )
        lot_meta = dict(meta or {})
        lot_meta["amount_basis"] = "mol"
        lot_meta["species_mol"] = dict(_clean_species_mol(
            species_mol,
            self.registry,
            tolerance_kg=0.0,
        ))
        return MaterialLot(account, payload, source=source, meta=lot_meta)

    def credit_mol(
        self,
        account: str,
        species_mol: Mapping[str, float],
        *,
        source: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> MaterialLot:
        payload = _species_mol_to_kg(
            species_mol,
            self.registry,
            tolerance_kg=0.0,
        )
        lot_meta = dict(meta or {})
        lot_meta["amount_basis"] = "mol"
        lot_meta["species_mol"] = dict(_clean_species_mol(
            species_mol,
            self.registry,
            tolerance_kg=0.0,
        ))
        return MaterialLot(account, payload, source=source, meta=lot_meta)

    def load_external(
        self,
        account: str,
        species_kg: Mapping[str, float],
        source: str = "",
        *,
        material_origin: str | None = None,
    ) -> MaterialLot:
        origin = _require_material_origin(material_origin)
        lot = MaterialLot(
            account,
            species_kg,
            source=source,
            material_origin=origin,
        )
        lot.total_mass_kg(self.registry)
        lot = _lot_with_origin_atoms(
            lot,
            {origin: lot.atom_moles_for(self.registry)},
            {
                element: "tracked"
                for element in lot.atom_moles_for(self.registry)
            },
        )
        projected = _copy_balances(self._balances)
        movement_scale = _copy_balances(self._movement_scale_kg)
        _apply_lot(
            projected,
            lot,
            sign=1.0,
            tolerance_kg=self.balance_tolerance_kg,
            registry=self.registry,
        )
        self._record_lot_movement_scale(movement_scale, lot)
        self._validate_account_policies(projected, movement_scale)
        self._balances = projected
        self._movement_scale_kg = movement_scale
        self._external_loads.append(lot)
        self._credit_origin_lot(lot)
        self._record_gross_lot("inputs", lot)
        _merge_element_amounts(
            self._external_origin_atom_moles[origin],
            lot.atom_moles_for(self.registry),
        )
        return lot

    def load_external_mol(
        self,
        account: str,
        species_mol: Mapping[str, float],
        source: str = "",
        *,
        material_origin: str | None = None,
    ) -> MaterialLot:
        origin = _require_material_origin(material_origin)
        lot = self.credit_mol(account, species_mol, source=source)
        atoms = lot.atom_moles_for(self.registry)
        lot = _lot_with_origin_atoms(
            lot,
            {origin: atoms},
            {element: "tracked" for element in atoms},
            material_origin=origin,
        )
        lot.total_mass_kg(self.registry)
        projected = _copy_balances(self._balances)
        movement_scale = _copy_balances(self._movement_scale_kg)
        _apply_lot(
            projected,
            lot,
            sign=1.0,
            tolerance_kg=self.balance_tolerance_kg,
            registry=self.registry,
        )
        self._record_lot_movement_scale(movement_scale, lot)
        self._validate_account_policies(projected, movement_scale)
        self._balances = projected
        self._movement_scale_kg = movement_scale
        self._external_loads.append(lot)
        self._credit_origin_lot(lot)
        self._record_gross_lot("inputs", lot)
        _merge_element_amounts(
            self._external_origin_atom_moles[origin],
            atoms,
        )
        return lot

    def transfer(
        self,
        name: str,
        debits: Iterable[MaterialLot],
        credits: Iterable[MaterialLot],
        reason: str = "",
    ) -> LedgerTransition:
        transition = LedgerTransition(name=name, debits=tuple(debits), credits=tuple(credits), reason=reason)
        return self.apply(transition)

    def apply(
        self,
        transition: LedgerTransition,
        *,
        _terminal_debit_capability: object | None = None,
    ) -> LedgerTransition:
        original_transition = transition
        self._validate_terminal_debits(
            transition,
            terminal_debit_capability=_terminal_debit_capability,
        )
        transition.validate_conservation(
            self.registry,
            mass_tolerance_kg=self.mass_tolerance_kg,
            atom_tolerance_mol=self.atom_tolerance_mol,
            relative_tolerance=self.relative_tolerance,
        )
        movement_scale = _copy_balances(self._movement_scale_kg)
        for lot in (*transition.debits, *transition.credits):
            self._record_lot_movement_scale(movement_scale, lot)
        transition_gross_atom_moles = _transition_gross_atom_moles(
            transition, self.registry
        )
        transition_gross_species_atom_moles = (
            _transition_gross_species_atom_moles(transition, self.registry)
        )
        # Check physical account policy before provenance allocation. An
        # ordinary overdraft is an OverdraftError from the account policy;
        # allowing the origin pool to fail first would wrap it in a secondary
        # PoolWithdrawalError and obscure the production refusal. Origin
        # enrichment changes lot annotations only, so this physical projection
        # is the one committed after provenance succeeds.
        projected = self.project(transition)
        self._validate_account_policies(projected, movement_scale)
        (
            transition,
            projected_origin_atoms,
            projected_unresolved_atoms,
            projected_origin_methods,
            projected_external_origin_atoms,
            projected_overhead_species_o_origins,
            projected_overhead_species_o_unresolved,
            projected_overhead_species_na_origins,
            projected_overhead_species_na_unresolved,
            projected_overhead_species_si_origins,
            projected_overhead_species_si_unresolved,
            projected_retained_holdup_species_origins,
            projected_retained_holdup_species_unresolved,
        ) = self._project_origin_transition(
            transition,
            transition_gross_atom_moles,
            transition_gross_species_atom_moles,
        )
        # Project the same rebuilt lots whose origin shares were just assigned.
        # Premise: each transition's physical and provenance books must use one
        # material snapshot. Algebra: physical species moles and tagged atom
        # moles then differ only by bounded commit rounding. Units are mol
        # species / mol-atoms. Limit: the re-anchor below still refuses a
        # single-commit discrepancy above 5e-14 relative.
        check_origin_invariant = (
            os.environ.get("REGOLITH_ORIGIN_INVARIANT") == "1"
        )
        if check_origin_invariant:
            # Check before generic reconciliation can scale a real basis gap
            # into alignment; the accepted projection is the commit candidate.
            _assert_origin_projection_invariant(
                transition.name,
                projected,
                projected_origin_atoms,
                projected_unresolved_atoms,
                self.registry,
                transition_gross_atom_moles,
            )
        _reconcile_origin_projection(
            projected_origin_atoms,
            projected_unresolved_atoms,
            projected_origin_methods,
            projected,
            self.registry,
            skip_negative_accounts={
                account
                for account, policy in self._policies.items()
                if policy.allow_negative
            },
        )
        (
            projected_unattributed_debt,
            newly_unattributed,
        ) = _project_origin_unattributed_debt(
            transition,
            self._origin_unattributed_debt_atom_moles_by_account,
            self.registry,
        )
        self._reconcile_overhead_species_element_origin_book(
            "process.overhead_gas",
            "O",
            projected_origin_atoms,
            projected_unresolved_atoms,
            projected_overhead_species_o_origins,
            projected_overhead_species_o_unresolved,
            projected.get("process.overhead_gas", {}),
            transition_name=transition.name,
            gross_element_atoms={
                element: transition_gross_atom_moles.get(
                    ("process.overhead_gas", element), 0.0
                )
                for element in ("O",)
            },
            gross_species_element_atoms=transition_gross_species_atom_moles,
        )
        retained_account = CONDENSATION_RETAINED_HOLDUP_ACCOUNT
        retained_species_moles = projected.get(retained_account, {})
        retained_elements = (
            set(projected_retained_holdup_species_origins)
            | set(projected_retained_holdup_species_unresolved)
            | set(_element_atom_moles_from_species_mol(
                retained_species_moles, self.registry
            ))
        )
        for element in sorted(retained_elements):
            self._reconcile_overhead_species_element_origin_book(
                retained_account,
                element,
                projected_origin_atoms,
                projected_unresolved_atoms,
                projected_retained_holdup_species_origins.setdefault(
                    element, {}
                ),
                projected_retained_holdup_species_unresolved.setdefault(
                    element, {}
                ),
                retained_species_moles,
                transition_name=transition.name,
                gross_element_atoms={
                    element: transition_gross_atom_moles.get(
                        (retained_account, element), 0.0
                    )
                },
                gross_species_element_atoms=transition_gross_species_atom_moles,
            )
        self._reconcile_overhead_species_element_origin_book(
            "process.overhead_gas",
            "Na",
            projected_origin_atoms,
            projected_unresolved_atoms,
            projected_overhead_species_na_origins,
            projected_overhead_species_na_unresolved,
            projected.get("process.overhead_gas", {}),
            transition_name=transition.name,
            gross_element_atoms={
                element: transition_gross_atom_moles.get(
                    ("process.overhead_gas", element), 0.0
                )
                for element in ("Na",)
            },
            gross_species_element_atoms=transition_gross_species_atom_moles,
        )
        self._reconcile_overhead_species_element_origin_book(
            "process.overhead_gas",
            "Si",
            projected_origin_atoms,
            projected_unresolved_atoms,
            projected_overhead_species_si_origins,
            projected_overhead_species_si_unresolved,
            projected.get("process.overhead_gas", {}),
            transition_name=transition.name,
            gross_element_atoms={
                "Si": transition_gross_atom_moles.get(
                    ("process.overhead_gas", "Si"), 0.0
                )
            },
            gross_species_element_atoms=transition_gross_species_atom_moles,
        )
        if check_origin_invariant:
            # Assert the fully reconciled projection immediately before it is
            # committed; the earlier check preserves the original failure
            # site, while this one verifies reconciliation's postcondition.
            _assert_origin_projection_invariant(
                transition.name,
                projected,
                projected_origin_atoms,
                projected_unresolved_atoms,
                self.registry,
                transition_gross_atom_moles,
            )
        # Preserve the public commit identity only after every validation has
        # succeeded; failed applies must not mutate the caller's transition.
        object.__setattr__(
            original_transition,
            "debits",
            transition.debits,
        )
        object.__setattr__(
            original_transition,
            "credits",
            transition.credits,
        )
        transition = original_transition
        self._balances = projected
        self._movement_scale_kg = movement_scale
        self._origin_atom_moles = projected_origin_atoms
        self._unresolved_origin_atom_moles = projected_unresolved_atoms
        self._origin_attribution_methods = projected_origin_methods
        self._external_origin_atom_moles = projected_external_origin_atoms
        self._overhead_species_o_origin_moles = (
            projected_overhead_species_o_origins
        )
        self._overhead_species_o_unresolved_moles = (
            projected_overhead_species_o_unresolved
        )
        self._overhead_species_na_origin_moles = (
            projected_overhead_species_na_origins
        )
        self._overhead_species_na_unresolved_moles = (
            projected_overhead_species_na_unresolved
        )
        self._overhead_species_si_origin_moles = (
            projected_overhead_species_si_origins
        )
        self._overhead_species_si_unresolved_moles = (
            projected_overhead_species_si_unresolved
        )
        self._retained_holdup_species_origin_moles = (
            projected_retained_holdup_species_origins
        )
        self._retained_holdup_species_unresolved_moles = (
            projected_retained_holdup_species_unresolved
        )
        self._origin_unattributed_debt_atom_moles_by_account = (
            projected_unattributed_debt
        )
        for lot in transition.debits:
            self._record_gross_lot("withdrawals", lot)
        for lot in transition.credits:
            self._record_gross_lot("inputs", lot)
        _merge_element_amounts(
            self._cumulative_origin_unattributed_atom_moles,
            newly_unattributed,
        )
        self._transitions.append(transition)
        if _terminal_debit_capability is _C7_TERMINAL_SLAG_REWORK_CAPABILITY:
            self._terminal_debit_authorized_transition_ids.add(id(transition))
        return transition

    def _record_gross_lot(self, direction: str, lot: MaterialLot) -> None:
        flows = self._gross_account_flows[direction]
        account = str(lot.account)
        event_species = lot.species_moles_for(self.registry)
        species = flows["species_mol_by_account"].setdefault(account, {})
        for name, amount in event_species.items():
            species[str(name)] = (
                float(species.get(str(name), 0.0)) + float(amount)
            )

        event_origins: dict[str, dict[str, float]] = {}
        account_origins = flows[
            "material_origin_atom_moles_by_account"
        ].setdefault(account, {})
        for origin, elements in lot.origin_atom_moles.items():
            for element, raw_amount in elements.items():
                amount = float(raw_amount)
                if amount <= 0.0:
                    continue
                account_origins.setdefault(str(element), {})[str(origin)] = (
                    float(
                        account_origins.get(str(element), {}).get(
                            str(origin),
                            0.0,
                        )
                    )
                    + amount
                )
                event_origins.setdefault(str(element), {})[str(origin)] = amount

        event_unattributed = _lot_unattributed_atom_moles(lot, self.registry)
        unattributed = flows[
            "origin_unattributed_atom_moles_by_account"
        ].setdefault(account, {})
        for element, amount in event_unattributed.items():
            unattributed[str(element)] = (
                float(unattributed.get(str(element), 0.0)) + amount
            )
        self._gross_account_flow_events.append(
            {
                "direction": direction,
                "account": account,
                "species_mol": dict(event_species),
                "material_origin_atom_moles": event_origins,
                "origin_unattributed_atom_moles": event_unattributed,
            }
        )

    def move(
        self,
        name: str,
        debit_account: str,
        credit_account: str,
        species_kg: Mapping[str, float],
        *,
        credit_species_kg: Mapping[str, float] | None = None,
        reason: str = "",
        source: str = "",
        material_origin: str | None = None,
        amalgamated_pool: bool = False,
    ) -> LedgerTransition:
        transition: LedgerTransition
        canonical_full_stock_mol: dict[str, float] = {}
        if credit_species_kg is None:
            # Premise: an identity move whose requested kg is the stored stock
            # is a full drain; converting that kg back to mol can leave a tiny
            # positive balance. Algebra compares kg against n_stored*M within
            # four kg ULPs, then carries n_stored directly on both lots. Units
            # are kg and mol species. Limit: requests farther from the stock
            # remain ordinary partial moves, and transformations with explicit
            # credits retain their provider-defined stoichiometry.
            species_mol: dict[str, float] = {}
            for species, raw_kg in species_kg.items():
                formula = resolve_species_formula(species, self.registry)
                molar_mass = formula.molar_mass_kg_per_mol()
                requested_kg = float(raw_kg)
                stored_mol = float(
                    self._balances.get(str(debit_account), {}).get(species, 0.0)
                )
                stored_kg = stored_mol * molar_mass
                if _is_full_stock_kg_request(requested_kg, stored_kg):
                    species_mol[str(species)] = stored_mol
                    canonical_full_stock_mol[str(species)] = stored_mol
                else:
                    species_mol[str(species)] = requested_kg / molar_mass
            if canonical_full_stock_mol:
                debit = self.debit_mol(
                    debit_account, species_mol, source=source
                )
                credit = self.credit_mol(
                    credit_account, species_mol, source=source
                )
                if material_origin is not None:
                    debit = MaterialLot(
                        debit.account, debit.species_kg, source=debit.source,
                        meta=debit.meta, material_origin=material_origin,
                    )
                    credit = MaterialLot(
                        credit.account, credit.species_kg, source=credit.source,
                        meta=credit.meta, material_origin=material_origin,
                    )
                transition = LedgerTransition(
                    name, (debit,), (credit,), reason=reason
                )
            else:
                transition = LedgerTransition.move(
                    name,
                    debit_account,
                    credit_account,
                    species_kg,
                    reason=reason,
                    source=source,
                    material_origin=material_origin,
                )
        else:
            transition = LedgerTransition.move(
                name,
                debit_account,
                credit_account,
                species_kg,
                credit_species_kg=credit_species_kg,
                reason=reason,
                source=source,
                material_origin=material_origin,
            )
        applied = self.apply(transition)
        if amalgamated_pool:
            elements = applied.credits[0].atom_moles_for(self.registry)
            self.mark_amalgamated_pool(credit_account, elements)
        return applied

    def _credit_origin_lot(self, lot: MaterialLot) -> None:
        account = str(lot.account)
        physical_atoms = lot.atom_moles_for(self.registry)
        credited_by_element: defaultdict[str, float] = defaultdict(float)
        for origin, elements in lot.origin_atom_moles.items():
            for element, amount in elements.items():
                value = float(amount)
                if value <= 0.0:
                    continue
                self._origin_atom_moles.setdefault(account, {}).setdefault(
                    str(element),
                    {},
                )[str(origin)] = (
                    self._origin_atom_moles.get(account, {})
                    .get(str(element), {})
                    .get(str(origin), 0.0)
                    + value
                )
                credited_by_element[str(element)] += value
        for element, physical in physical_atoms.items():
            unresolved = max(
                0.0,
                float(physical) - credited_by_element.get(str(element), 0.0),
            )
            if unresolved > _origin_atom_tolerance(float(physical)):
                self._unresolved_origin_atom_moles.setdefault(account, {})[
                    str(element)
                ] = (
                    self._unresolved_origin_atom_moles.get(account, {}).get(
                        str(element),
                        0.0,
                    )
                    + unresolved
                )
                continue
            method = lot.attribution_method_by_element.get(str(element))
            if method in ATTRIBUTION_METHODS:
                self._origin_attribution_methods.setdefault(account, {})[
                    str(element)
                ] = str(method)
        if account == "process.overhead_gas":
            self._credit_overhead_species_o_origins(
                lot,
                lot.origin_atom_moles,
                self._species_element_unresolved_from_lot(lot, "O"),
                self._overhead_species_o_origin_moles,
                self._overhead_species_o_unresolved_moles,
            )
            self._credit_overhead_species_na_origins(
                lot,
                lot.origin_atom_moles,
                self._species_element_unresolved_from_lot(lot, "Na"),
                self._overhead_species_na_origin_moles,
                self._overhead_species_na_unresolved_moles,
            )
            # External overhead loads bypass apply(); close their O, Na, and Si
            # species books at the same successful balance update so later
            # transitions do not inherit load-rounding drift.
            self._reconcile_overhead_species_element_origin_book(
                account,
                "O",
                self._origin_atom_moles,
                self._unresolved_origin_atom_moles,
                self._overhead_species_o_origin_moles,
                self._overhead_species_o_unresolved_moles,
                self._balances.get(account, {}),
                transition_name=f"external overhead load: {lot.source}",
                gross_element_atoms={
                    "O": abs(float(physical_atoms.get("O", 0.0)))
                },
                gross_species_element_atoms=(
                    _lot_gross_species_atom_moles(lot, self.registry)
                ),
            )
            self._reconcile_overhead_species_element_origin_book(
                account,
                "Na",
                self._origin_atom_moles,
                self._unresolved_origin_atom_moles,
                self._overhead_species_na_origin_moles,
                self._overhead_species_na_unresolved_moles,
                self._balances.get(account, {}),
                transition_name=f"external overhead load: {lot.source}",
                gross_element_atoms={
                    "Na": abs(float(physical_atoms.get("Na", 0.0)))
                },
                gross_species_element_atoms=(
                    _lot_gross_species_atom_moles(lot, self.registry)
                ),
            )
            self._credit_overhead_species_element_origins(
                lot,
                "Si",
                lot.origin_atom_moles,
                self._species_element_unresolved_from_lot(lot, "Si"),
                self._overhead_species_si_origin_moles,
                self._overhead_species_si_unresolved_moles,
            )
            self._reconcile_overhead_species_element_origin_book(
                account,
                "Si",
                self._origin_atom_moles,
                self._unresolved_origin_atom_moles,
                self._overhead_species_si_origin_moles,
                self._overhead_species_si_unresolved_moles,
                self._balances.get(account, {}),
                transition_name=f"external overhead load: {lot.source}",
                gross_element_atoms={
                    "Si": abs(float(physical_atoms.get("Si", 0.0)))
                },
                gross_species_element_atoms=(
                    _lot_gross_species_atom_moles(lot, self.registry)
                ),
            )
        elif account == CONDENSATION_RETAINED_HOLDUP_ACCOUNT:
            gross_by_species = _lot_gross_species_atom_moles(
                lot, self.registry
            )
            for element in physical_atoms:
                element = str(element)
                element_origins = self._retained_holdup_species_origin_moles.setdefault(
                    element, {}
                )
                element_unresolved = (
                    self._retained_holdup_species_unresolved_moles.setdefault(
                        element, {}
                    )
                )
                self._credit_overhead_species_element_origins(
                    lot,
                    element,
                    lot.origin_atom_moles,
                    self._species_element_unresolved_from_lot(lot, element),
                    element_origins,
                    element_unresolved,
                )
                self._reconcile_overhead_species_element_origin_book(
                    account,
                    element,
                    self._origin_atom_moles,
                    self._unresolved_origin_atom_moles,
                    element_origins,
                    element_unresolved,
                    self._balances.get(account, {}),
                    transition_name=f"external retained-holdup load: {lot.source}",
                    gross_element_atoms={
                        element: abs(float(physical_atoms.get(element, 0.0)))
                    },
                    gross_species_element_atoms=gross_by_species,
                )

    def _species_element_moles(
        self,
        species: str,
        species_mol: float,
        element: str,
    ) -> float:
        # Premise: formula.elements is atoms per molecule. Algebra: n_species
        # [mol] * nu_element [atoms/molecule] gives mol element-atoms.
        formula = resolve_species_formula(species, self.registry)
        return max(
            0.0,
            float(species_mol) * float(formula.elements.get(element, 0.0)),
        )

    def _species_element_unresolved_from_lot(
        self,
        lot: MaterialLot,
        element: str,
    ) -> dict[str, float]:
        physical = math.fsum(
            self._species_element_moles(species, amount, element)
            for species, amount in lot.species_moles_for(self.registry).items()
        )
        attributed = math.fsum(
            float(elements.get(element, 0.0))
            for elements in lot.origin_atom_moles.values()
        )
        unresolved = max(0.0, physical - attributed)
        # Premise: sub-gate rounding dust is not a distinct unresolved source.
        # Algebra: retain max(0, physical-attributed) only above 5e-14 of the
        # physical element total; both values are mol-atoms. Limit: material
        # missing attribution remains explicit for every element, including Na.
        if unresolved <= _origin_atom_tolerance(physical):
            return {}
        return {element: unresolved}

    def _credit_overhead_species_o_origins(
        self,
        lot: MaterialLot,
        origin_atoms: Mapping[str, Mapping[str, float]],
        unresolved_atoms: Mapping[str, float],
        species_origins: dict[str, dict[str, float]],
        species_unresolved: dict[str, float],
        *,
        species_origin_atoms: Mapping[str, Mapping[str, float]] | None = None,
        species_unresolved_atoms: Mapping[str, float] | None = None,
    ) -> None:
        self._credit_overhead_species_element_origins(
            lot,
            "O",
            origin_atoms,
            unresolved_atoms,
            species_origins,
            species_unresolved,
            species_origin_atoms=species_origin_atoms,
            species_unresolved_atoms=species_unresolved_atoms,
        )

    def _credit_overhead_species_na_origins(
        self,
        lot: MaterialLot,
        origin_atoms: Mapping[str, Mapping[str, float]],
        unresolved_atoms: Mapping[str, float],
        species_origins: dict[str, dict[str, float]],
        species_unresolved: dict[str, float],
        *,
        species_origin_atoms: Mapping[str, Mapping[str, float]] | None = None,
        species_unresolved_atoms: Mapping[str, float] | None = None,
    ) -> None:
        self._credit_overhead_species_element_origins(
            lot,
            "Na",
            origin_atoms,
            unresolved_atoms,
            species_origins,
            species_unresolved,
            species_origin_atoms=species_origin_atoms,
            species_unresolved_atoms=species_unresolved_atoms,
        )

    def _credit_overhead_species_element_origins(
        self,
        lot: MaterialLot,
        element: str,
        origin_atoms: Mapping[str, Mapping[str, float]],
        unresolved_atoms: Mapping[str, float],
        species_origins: dict[str, dict[str, float]],
        species_unresolved: dict[str, float],
        *,
        species_origin_atoms: Mapping[str, Mapping[str, float]] | None = None,
        species_unresolved_atoms: Mapping[str, float] | None = None,
    ) -> None:
        """Keep selected element origins attached to their overhead species."""
        if species_origin_atoms is not None:
            for species, origin_amounts in species_origin_atoms.items():
                target = species_origins.setdefault(str(species), {})
                for origin, amount in origin_amounts.items():
                    if float(amount) > 0.0:
                        target[str(origin)] = (
                            math.fsum((
                                float(target.get(str(origin), 0.0)),
                                float(amount),
                            ))
                        )
            for species, amount in (species_unresolved_atoms or {}).items():
                if float(amount) > 0.0:
                    species_unresolved[str(species)] = (
                        math.fsum((
                            float(species_unresolved.get(str(species), 0.0)),
                            float(amount),
                        ))
                    )
            return

        species_atoms = {
            str(species): self._species_element_moles(species, amount, element)
            for species, amount in lot.species_moles_for(self.registry).items()
        }
        total_atoms = math.fsum(species_atoms.values())
        if total_atoms <= 0.0:
            return
        for species, amount in species_atoms.items():
            if amount <= 0.0:
                continue
            fraction = amount / total_atoms
            species_balance = species_origins.setdefault(species, {})
            for origin, elements in origin_atoms.items():
                credited = float(elements.get(element, 0.0)) * fraction
                if credited > 0.0:
                    species_balance[str(origin)] = (
                        float(species_balance.get(str(origin), 0.0)) + credited
                    )
            unresolved = float(unresolved_atoms.get(element, 0.0)) * fraction
            if unresolved > 0.0:
                species_unresolved[species] = (
                    float(species_unresolved.get(species, 0.0)) + unresolved
                )

    def _allocate_species_element_withdrawal(
        self,
        lot: MaterialLot,
        element: str,
        species_origins: dict[str, dict[str, float]],
        species_unresolved: dict[str, float],
        gross_species_element_atoms: Mapping[
            tuple[str, str, str], float
        ],
        prior_debit_species_atoms: Mapping[
            tuple[str, str], Mapping[str, float]
        ],
        transition_name: str,
    ) -> tuple[
        dict[str, float],
        float,
        dict[str, dict[str, float]],
        dict[str, float],
    ]:
        """Allocate an element debit within each booked withdrawn species.

        Premise: only atoms of the same element in a withdrawn species carry
        its origin; oxygen in SiO stays outside the O2 molecule pool. Algebra:
        for each species, debit_i = element_debit * origin_inventory_i /
        sum(origin_inventory_i), then sum species allocations with ``fsum``.
        Units are mol element-atoms. The final origin share absorbs floating
        residue through ``allocate_pool_withdrawal``; its relative clip bound
        is 5e-14 (5e-12 percent), with no absolute floor at small pool sizes.
        Limit: for O2, inlet-only and coproduct-only pools retain their single
        origins and a zero-O2 debit draws nothing; other oxygen-bearing species
        use their own species book.
        """
        origin_parts: defaultdict[str, list[float]] = defaultdict(list)
        unresolved_parts: list[float] = []
        debit_by_species: dict[str, dict[str, float]] = {}
        unresolved_by_species: dict[str, float] = {}
        for species, species_mol in lot.species_moles_for(self.registry).items():
            demand = self._species_element_moles(species, species_mol, element)
            if demand <= 0.0:
                continue
            gross_scale = float(
                gross_species_element_atoms.get(
                    (str(lot.account), str(species), str(element)), 0.0
                )
            )
            available_by_origin = {
                origin: max(
                    0.0,
                    float(species_origins.get(species, {}).get(origin, 0.0)),
                )
                for origin in MATERIAL_ORIGINS
            }
            unresolved = max(0.0, float(species_unresolved.get(species, 0.0)))
            pool = {**available_by_origin, "unresolved": unresolved}
            available = math.fsum(pool.values())
            stored_species_mol = float(
                self._balances.get(str(lot.account), {}).get(species, 0.0)
            )
            element_per_molecule = float(
                resolve_species_formula(species, self.registry)
                .elements.get(element, 0.0)
            )
            prior_debit_moles = (
                float(
                    prior_debit_species_atoms.get(
                        (str(lot.account), str(species)), {}
                    ).get(element, 0.0)
                )
                / element_per_molecule
                if element_per_molecule > 0.0
                else 0.0
            )
            current_species_mol = max(
                0.0, stored_species_mol - prior_debit_moles
            )
            current_species_element = self._species_element_moles(
                species, max(0.0, current_species_mol), element
            )
            if available > 0.0 and current_species_element > 0.0:
                if not _origin_close_enough(
                    available,
                    current_species_element,
                    gross_scale=gross_scale,
                ):
                    raise OriginUnresolvedError(
                        "species origin book is out of sync before "
                        f"debit: transition={transition_name!r}, "
                        f"lot_source={lot.source!r}, species={species!r}, "
                        f"element={element!r}, physical={current_species_element!r}, "
                        f"tracked={available!r}, "
                        f"gross_species_element_atoms={gross_scale!r}"
                    )
                # Re-anchor a cancellation-sized pre-debit difference on the
                # physical species stock before allocation. The gate is
                # relative to this species' gross same-element flow in this
                # commit, not sibling species or the tiny residual; this
                # species book then shares that stock once.
                normalized = {
                    **{
                        origin: float(pool.get(origin, 0.0))
                        * current_species_element / available
                        for origin in MATERIAL_ORIGINS
                    },
                    "unresolved": unresolved * current_species_element / available,
                }
                normalized = _close_largest_bucket_residue(
                    normalized, current_species_element
                )
                species_origins[str(species)] = {
                    origin: float(normalized.get(origin, 0.0))
                    for origin in MATERIAL_ORIGINS
                    if float(normalized.get(origin, 0.0)) > 0.0
                }
                unresolved = float(normalized.get("unresolved", 0.0))
                if unresolved > 0.0:
                    species_unresolved[str(species)] = unresolved
                else:
                    species_unresolved.pop(str(species), None)
                pool = {
                    **{
                        origin: float(species_origins[str(species)].get(origin, 0.0))
                        for origin in MATERIAL_ORIGINS
                    },
                    "unresolved": unresolved,
                }
                available = math.fsum(pool.values())
            # Premise: a full-stock debit can round differently after a
            # kg->mol path. Algebra identifies it from requested versus
            # canonical species element stock, then takes each typed source
            # balance in full; both amounts are mol element-atoms and differ by at most the
            # 5e-14 relative gate. Zero demand never enters; partial debits
            # retain the well-mixed ratio below.
            # The gross operand is this species' same-commit flow; the shared
            # comparison also includes physical and tracked stock magnitudes.
            # Sibling species and prior commits stay outside the reference;
            # all values are mol element-atoms.
            gross_scale = max(abs(demand), gross_scale)
            full_withdrawal = _is_full_origin_withdrawal(
                demand,
                current_species_element,
                gross_scale=gross_scale,
            )
            remaining: dict[str, float] | None = None
            try:
                if full_withdrawal:
                    if available <= 0.0 or not _origin_close_enough(
                        available, current_species_element, gross_scale=gross_scale
                    ):
                        raise PoolWithdrawalError(
                            "full species withdrawal has stale "
                            "provenance stock"
                        )
                    allocated = {
                        bucket: float(amount)
                        for bucket, amount in pool.items()
                        if float(amount) > 0.0
                    }
                elif 0.0 < demand < current_species_element:
                    # Premise: a positive physical remainder is a partial
                    # withdrawal even when the debit is near the stock. The
                    # old subtraction, allocated_i = stock_i - proportional
                    # remainder_i, lost low bits when the stored reservoir was
                    # many orders larger than this debit. Algebra allocates
                    # demand_i = demand * stock_i / stock, then closes that
                    # debit to demand; the remainder is stock_i - demand_i and
                    # closes to stock - demand. Units are mol element-atoms.
                    # Limit: this is a well-mixed per-species reservoir draw;
                    # every debit lot is applied in order, including earlier
                    # same-species lots in this transition.
                    allocated = allocate_pool_withdrawal(
                        pool,
                        demand,
                        absolute_tolerance=(
                            gross_scale
                            * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
                        ),
                    )
                    remaining_species_mol = max(
                        0.0, current_species_mol - float(species_mol)
                    )
                    remaining_total = self._species_element_moles(
                        species, remaining_species_mol, element
                    )
                    remaining = {
                        bucket: max(
                            0.0,
                            float(amount)
                            - float(allocated.get(bucket, 0.0)),
                        )
                        for bucket, amount in pool.items()
                    }
                    # The remainder can be ~1e-9 mol after subtracting
                    # ~0.58 mol terms. Bound its closure at the debit/pool
                    # scale and cap every correction by the source bucket.
                    remaining = _close_largest_bucket_residue(
                        remaining,
                        remaining_total,
                        upper_bounds=pool,
                        reference_total=max(abs(demand), abs(available)),
                    )
                else:
                    allocated = allocate_pool_withdrawal(
                        pool,
                        demand,
                        # This is not a fixed absolute floor: it is the
                        # 5e-14 relative gate expressed in the shared allocator's
                        # per-call tolerance slot, using this commit's gross
                        # same-element flow as the reference scale.
                        absolute_tolerance=(
                            gross_scale
                            * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
                        ),
                    )
            except PoolWithdrawalError as exc:
                raise OriginUnresolvedError(
                    "species element provenance cannot fund debit: "
                    f"transition={transition_name!r}, "
                    f"lot_source={lot.source!r}, account={lot.account!r}, "
                    f"species={species!r}, element={element!r}, "
                    f"debit={demand!r}, available={available!r} mol-atoms"
                ) from exc
            if full_withdrawal:
                remaining = {}
            elif remaining is None:
                remaining_total = max(0.0, current_species_element - demand)
                remaining = {
                    bucket: max(
                        0.0,
                        float(pool.get(bucket, 0.0))
                        - float(allocated.get(bucket, 0.0)),
                    )
                    for bucket in pool
                }
                if remaining_total > 0.0:
                    remaining = _close_largest_bucket_residue(
                        remaining,
                        remaining_total,
                        upper_bounds=pool,
                        reference_total=max(abs(demand), abs(available)),
                    )
            # Premise: physical species stocks and their provenance stocks are
            # both updated by this debit. Algebra stores the pro-rata remainder
            # directly, rather than subtracting a nearly-full debit from each
            # origin and losing the small residual to cancellation. Units are
            # mol element-atoms. Limit: a true full drain clears every bucket;
            # partial withdrawals retain the pre-debit origin proportions.
            remaining_origins = {
                origin: float(remaining.get(origin, 0.0))
                for origin in MATERIAL_ORIGINS
                if float(remaining.get(origin, 0.0)) > 0.0
            }
            if remaining_origins:
                species_origins[str(species)] = remaining_origins
            else:
                species_origins.pop(str(species), None)
            remaining_unresolved = float(remaining.get("unresolved", 0.0))
            if remaining_unresolved > 0.0:
                species_unresolved[str(species)] = remaining_unresolved
            else:
                species_unresolved.pop(str(species), None)
            species_origins_debit = {
                origin: float(allocated.get(origin, 0.0))
                for origin in MATERIAL_ORIGINS
                if float(allocated.get(origin, 0.0)) > 0.0
            }
            debit_by_species[str(species)] = species_origins_debit
            unresolved_debit = float(allocated.get("unresolved", 0.0))
            if unresolved_debit > 0.0:
                unresolved_by_species[str(species)] = unresolved_debit
            for origin, amount in species_origins_debit.items():
                origin_parts[origin].append(amount)
            unresolved_parts.append(unresolved_debit)
        return (
            {
                origin: math.fsum(amounts)
                for origin, amounts in origin_parts.items()
            },
            math.fsum(unresolved_parts),
            debit_by_species,
            unresolved_by_species,
        )

    def _reconcile_overhead_species_element_origin_book(
        self,
        account: str,
        element: str,
        origin_balances: dict[str, dict[str, dict[str, float]]],
        unresolved_balances: dict[str, dict[str, float]],
        species_origins: dict[str, dict[str, float]],
        species_unresolved: dict[str, float],
        physical_species_mol: Mapping[str, float],
        *,
        transition_name: str = "external overhead load",
        gross_element_atoms: Mapping[str, float] | None = None,
        gross_species_element_atoms: Mapping[
            tuple[str, str, str], float
        ] | None = None,
    ) -> None:
        """Keep an account's per-species element-origin books aligned.

        Premise: every committed transition re-anchors the species book to the
        canonical physical species total; per-commit arithmetic contributes at
        most a few ulps. Algebra rescales the existing origin buckets by
        ``physical_atoms / tracked_atoms`` and closes the remaining residue on
        the largest bucket. Units are mol element-atoms. Re-anchoring each
        commit prevents those few-ulp differences from accumulating; the
        correction remains bounded by 5e-14 relative (5e-12 percent), and a
        larger discrepancy in one commit still refuses. A zero physical
        species must have an empty book after a full debit.
        """
        totals: dict[str, list[float]] = {
            origin: [] for origin in MATERIAL_ORIGINS
        }
        unresolved_parts: list[float] = []
        species_names = set(physical_species_mol) | set(species_origins) | set(
            species_unresolved
        )
        for species in sorted(species_names):
            physical_atoms = self._species_element_moles(
                species,
                max(0.0, float(physical_species_mol.get(species, 0.0))),
                element,
            )
            by_origin = species_origins.get(species, {})
            unresolved = max(0.0, float(species_unresolved.get(species, 0.0)))
            # Sum every provenance bucket in one compensated operation. The
            # separate ``origin_fsum + unresolved`` rounded the last addition
            # before applying the 5e-14 relative gate; all terms are mol-atoms.
            tracked = math.fsum((
                *(max(0.0, float(by_origin.get(origin, 0.0)))
                  for origin in MATERIAL_ORIGINS),
                unresolved,
            ))
            if physical_atoms == 0.0:
                if tracked != 0.0:
                    raise OriginUnresolvedError(
                        "empty species retains element provenance: "
                        f"transition={transition_name!r}, account={account!r}, "
                        f"species={species!r}, element={element!r}, "
                        f"tracked={tracked!r} mol-atoms"
                    )
                species_origins.pop(species, None)
                species_unresolved.pop(species, None)
                continue
            gross_scale = float(
                (gross_species_element_atoms or {}).get(
                    (account, species, element), 0.0
                )
            )
            if tracked <= 0.0 or not _origin_close_enough(
                physical_atoms, tracked, gross_scale=gross_scale
            ):
                raise OriginUnresolvedError(
                    "species provenance is out of sync: "
                    f"transition={transition_name!r}, account={account!r}, "
                    f"species={species!r}, element={element!r}, "
                    f"physical={physical_atoms!r}, "
                    f"tracked={tracked!r}, "
                    f"gross_species_element_atoms={gross_scale!r}, "
                    f"difference={physical_atoms - tracked!r} mol-atoms"
                )

            scale = physical_atoms / tracked
            normalized = {
                origin: max(0.0, float(by_origin.get(origin, 0.0))) * scale
                for origin in MATERIAL_ORIGINS
            }
            normalized_unresolved = unresolved * scale
            buckets = {
                origin: amount
                for origin, amount in normalized.items()
                if amount > 0.0
            }
            if normalized_unresolved > 0.0:
                buckets["unresolved"] = normalized_unresolved
            try:
                # Close only a residue within the same 5e-14 relative gate;
                # the shared helper assigns it to the largest bucket, so the
                # physical species total is exact without changing its origin
                # mix by more than 5e-12 percent.
                closed_buckets = _close_largest_bucket_residue(
                    buckets, physical_atoms
                )
            except PoolWithdrawalError as exc:
                raise OriginUnresolvedError(
                    "species provenance reconciliation exceeds relative gate: "
                    f"transition={transition_name!r}, account={account!r}, "
                    f"species={species!r}, element={element!r}"
                ) from exc
            normalized = {
                origin: closed_buckets.get(origin, 0.0)
                for origin in MATERIAL_ORIGINS
            }
            normalized_unresolved = closed_buckets.get("unresolved", 0.0)

            kept_origins = {
                origin: amount
                for origin, amount in normalized.items()
                if amount > 0.0
            }
            if kept_origins:
                species_origins[species] = kept_origins
            else:
                species_origins.pop(species, None)
            if normalized_unresolved > 0.0:
                species_unresolved[species] = normalized_unresolved
            else:
                species_unresolved.pop(species, None)
            for origin, amount in normalized.items():
                if amount > 0.0:
                    totals[origin].append(amount)
            if normalized_unresolved > 0.0:
                unresolved_parts.append(normalized_unresolved)

        account_origins = {
            origin: math.fsum(amounts)
            for origin, amounts in totals.items()
            if amounts
        }
        account_unresolved = math.fsum(unresolved_parts)
        physical_account_element = math.fsum(
            self._species_element_moles(
                species, max(0.0, float(amount)), element
            )
            for species, amount in physical_species_mol.items()
        )
        tracked_account_element = math.fsum(account_origins.values()) + account_unresolved
        if not _origin_close_enough(
            physical_account_element,
            tracked_account_element,
            gross_scale=float((gross_element_atoms or {}).get(element, 0.0)),
        ):
            raise OriginUnresolvedError(
                "account element does not close from species provenance: "
                f"transition={transition_name!r}, account={account!r}, "
                f"element={element!r}, "
                f"physical={physical_account_element!r}, "
                f"tracked={tracked_account_element!r} mol-atoms"
            )
        if account_origins:
            origin_balances.setdefault(account, {})[element] = account_origins
        else:
            origin_balances.get(account, {}).pop(element, None)
        if account_unresolved > 0.0:
            unresolved_balances.setdefault(account, {})[element] = account_unresolved
        else:
            unresolved_balances.get(account, {}).pop(element, None)

    def _project_origin_transition(
        self,
        transition: LedgerTransition,
        gross_atom_moles_by_account_element: Mapping[
            tuple[str, str], float
        ],
        gross_atom_moles_by_account_species_element: Mapping[
            tuple[str, str, str], float
        ],
    ) -> tuple[
        LedgerTransition,
        dict[str, dict[str, dict[str, float]]],
        dict[str, dict[str, float]],
        dict[str, dict[str, str]],
        dict[str, dict[str, float]],
        dict[str, dict[str, float]],
        dict[str, float],
        dict[str, dict[str, float]],
        dict[str, float],
        dict[str, dict[str, float]],
        dict[str, float],
        dict[str, dict[str, dict[str, float]]],
        dict[str, dict[str, float]],
    ]:
        origin_balances = _copy_origin_balances(self._origin_atom_moles)
        unresolved_balances = _copy_balances(self._unresolved_origin_atom_moles)
        origin_methods = {
            account: dict(elements)
            for account, elements in self._origin_attribution_methods.items()
        }
        external_origins = {
            origin: dict(elements)
            for origin, elements in self._external_origin_atom_moles.items()
        }
        overhead_species_o_origins = {
            species: dict(origins)
            for species, origins in self._overhead_species_o_origin_moles.items()
        }
        overhead_species_o_unresolved = dict(
            self._overhead_species_o_unresolved_moles
        )
        overhead_species_na_origins = {
            species: dict(origins)
            for species, origins in self._overhead_species_na_origin_moles.items()
        }
        overhead_species_na_unresolved = dict(
            self._overhead_species_na_unresolved_moles
        )
        overhead_species_si_origins = {
            species: dict(origins)
            for species, origins in self._overhead_species_si_origin_moles.items()
        }
        overhead_species_si_unresolved = dict(
            self._overhead_species_si_unresolved_moles
        )
        retained_holdup_species_origins = {
            element: {
                species: dict(origins)
                for species, origins in by_species.items()
            }
            for element, by_species
            in self._retained_holdup_species_origin_moles.items()
        }
        retained_holdup_species_unresolved = {
            element: dict(by_species)
            for element, by_species
            in self._retained_holdup_species_unresolved_moles.items()
        }
        debit_origin_totals: dict[str, defaultdict[str, float]] = {
            origin: defaultdict(float) for origin in MATERIAL_ORIGINS
        }
        debit_unresolved_totals: defaultdict[str, float] = defaultdict(float)
        debit_species_origin_atoms: dict[
            tuple[str, str], dict[str, dict[str, float]]
        ] = {}
        debit_species_unresolved_atoms: dict[
            tuple[str, str], dict[str, float]
        ] = {}
        debit_species_physical_atoms: dict[
            tuple[str, str], dict[str, float]
        ] = {}
        enriched_debits: list[MaterialLot] = []

        for lot in transition.debits:
            account = str(lot.account)
            physical_atoms = lot.atom_moles_for(self.registry)
            species_atoms_by_element: dict[str, dict[str, float]] = {}
            for source_species, source_mol in lot.species_moles_for(
                self.registry
            ).items():
                for source_element in physical_atoms:
                    source_atoms = self._species_element_moles(
                        source_species, source_mol, str(source_element)
                    )
                    if source_atoms > 0.0:
                        species_atoms_by_element.setdefault(
                            str(source_element), {}
                        )[str(source_species)] = source_atoms
            origin_allocation: dict[str, dict[str, float]] = {
                origin: {} for origin in sorted(MATERIAL_ORIGINS, key=str)
            }
            unresolved_allocation: dict[str, float] = {}
            methods: dict[str, str] = {}
            explicit = bool(lot.origin_atom_moles) or lot.material_origin is not None
            species_element_debit: dict[
                str, tuple[dict[str, dict[str, float]], dict[str, float]]
            ] = {}

            if lot.origin_atom_moles:
                for origin, elements in lot.origin_atom_moles.items():
                    for element, amount in elements.items():
                        origin_allocation[str(origin)][str(element)] = float(amount)
            elif lot.material_origin is not None:
                origin_allocation[str(lot.material_origin)] = {
                    str(element): float(amount)
                    for element, amount in physical_atoms.items()
                }

            if account == "process.overhead_gas":
                species_books = (
                    (
                        "O",
                        overhead_species_o_origins,
                        overhead_species_o_unresolved,
                    ),
                    (
                        "Na",
                        overhead_species_na_origins,
                        overhead_species_na_unresolved,
                    ),
                    (
                        "Si",
                        overhead_species_si_origins,
                        overhead_species_si_unresolved,
                    ),
                )
            elif account == CONDENSATION_RETAINED_HOLDUP_ACCOUNT:
                species_books = tuple(
                    (
                        str(element),
                        retained_holdup_species_origins.setdefault(
                            str(element), {}
                        ),
                        retained_holdup_species_unresolved.setdefault(
                            str(element), {}
                        ),
                    )
                    for element in physical_atoms
                )
            else:
                species_books = ()

            for element, species_origins, species_unresolved in species_books:
                if element not in physical_atoms:
                    continue
                (
                    by_origin,
                    unresolved_amount,
                    origins_by_species,
                    unresolved_by_species,
                ) = self._allocate_species_element_withdrawal(
                    lot,
                    element,
                    species_origins,
                    species_unresolved,
                    gross_species_element_atoms=(
                        gross_atom_moles_by_account_species_element
                    ),
                    prior_debit_species_atoms=debit_species_physical_atoms,
                    transition_name=transition.name,
                )
                origin_allocation["feedstock"][element] = by_origin.get(
                    "feedstock", 0.0
                )
                origin_allocation["reagent"][element] = by_origin.get(
                    "reagent", 0.0
                )
                unresolved_allocation[element] = unresolved_amount
                live_origins = sum(
                    value > 0.0
                    for value in by_origin.values()
                )
                methods[element] = (
                    "pool_ratio"
                    if account == "process.overhead_gas" and live_origins > 1
                    else "tracked"
                )
                if methods[element] == "pool_ratio":
                    # Premise: overhead's account-level method records a
                    # mixed species-book draw. Retained holdup instead keeps
                    # each species book and remains element-wise tracked.
                    origin_methods.setdefault(account, {})[element] = (
                        "pool_ratio"
                    )
                species_element_debit[element] = (
                    origins_by_species, unresolved_by_species
                )

            for element, physical_amount in physical_atoms.items():
                element = str(element)
                amount = float(physical_amount)
                tolerance = _origin_atom_tolerance(amount)
                if element in species_element_debit:
                    origins_by_species, unresolved_by_species = (
                        species_element_debit[element]
                    )
                    for source_species, species_amount in (
                        species_atoms_by_element.get(element, {}).items()
                    ):
                        species_allocated = math.fsum((
                            *(
                                float(value)
                                for value in origins_by_species.get(
                                    source_species, {}
                                ).values()
                            ),
                            float(
                                unresolved_by_species.get(source_species, 0.0)
                            ),
                        ))
                        species_gross = float(
                            gross_atom_moles_by_account_species_element.get(
                                (account, source_species, element), 0.0
                            )
                        )
                        if not _origin_close_enough(
                            species_allocated,
                            float(species_amount),
                            gross_scale=species_gross,
                        ):
                            raise OriginUnresolvedError(
                                "species-origin debit does not cover "
                                f"{account}.{source_species}.{element}: "
                                f"transition={transition.name!r}, "
                                f"origin={species_allocated!r}, "
                                f"physical={float(species_amount)!r}, "
                                f"gross_species_element_atoms={species_gross!r} "
                                "mol-atoms"
                            )
                    allocated = math.fsum(
                        origin_allocation[origin].get(element, 0.0)
                        for origin in MATERIAL_ORIGINS
                    ) + float(unresolved_allocation.get(element, 0.0))
                    if not _origin_close_enough(
                        allocated,
                        amount,
                        gross_scale=float(
                            gross_atom_moles_by_account_element.get(
                                (account, element), 0.0
                            )
                        ),
                    ):
                        raise OriginUnresolvedError(
                            "species-origin debit does not cover "
                            f"{account}.{element}: transition={transition.name!r}, "
                            f"origin={allocated!r}, physical={amount!r}, "
                            f"gross_element_atoms={float(gross_atom_moles_by_account_element.get((account, element), 0.0))!r} mol-atoms"
                        )
                    method = methods.get(element, "tracked")
                elif explicit:
                    allocated = math.fsum(
                        origin_allocation[origin].get(element, 0.0)
                        for origin in MATERIAL_ORIGINS
                    )
                    if not _origin_close_enough(
                        allocated,
                        amount,
                        gross_scale=float(
                            gross_atom_moles_by_account_element.get(
                                (account, element), 0.0
                            )
                        ),
                    ):
                        raise OriginUnresolvedError(
                            f"typed debit origin does not cover "
                            f"{account}.{element}: origin={allocated:.12g}, "
                            f"physical={amount:.12g} mol-atoms"
                        )
                    method = lot.attribution_method_by_element.get(
                        element,
                        methods.get(element, "tracked"),
                    )
                else:
                    account_origins = origin_balances.get(account, {}).get(
                        element,
                        {},
                    )
                    account_unresolved = max(
                        0.0,
                        float(
                            unresolved_balances.get(account, {}).get(
                                element,
                                0.0,
                            )
                        ),
                    )
                    available = math.fsum(account_origins.values()) + account_unresolved
                    account_pool_before: dict[str, float] = {}
                    account_remainder_buckets: dict[str, float] | None = None
                    # Origin availability has its own 5e-14 relative gate.
                    # Physical balance tolerances may be much larger, but
                    # using them here could attribute atoms the pool lacks.
                    live_origins = sum(
                        float(account_origins.get(origin, 0.0)) > 0.0
                        for origin in MATERIAL_ORIGINS
                    )
                    # Premise: d-072 models cleaned_melt as one well-mixed
                    # reservoir; oxygen exchange plus convection mixes it at
                    # the hour scale. Algebra: an unnamed debit W draws
                    # W*I_origin/sum(I) mol-atoms from each origin. Units are
                    # mol-atoms. Limit: local lance-plume zoning is not
                    # modelled; if added, it must be a separate reservoir
                    # account with its own book. Explicit origin allocations
                    # still take precedence. The O2-only buffer is likewise a
                    # well-mixed molecular pool.
                    pool_ratio = live_origins > 1 and (
                        (account, element) in self._amalgamated_pool_elements
                        or account == "process.cleaned_melt"
                        or (
                            account == "reservoir.fo2_buffer"
                            and element == "O"
                        )
                    )
                    if available <= tolerance:
                        unresolved_allocation[element] = amount
                    else:
                        gross_scale = float(
                            gross_atom_moles_by_account_element.get(
                                (account, element), 0.0
                            )
                        )
                        account_physical = _signed_atom_moles_from_species_mol(
                            self._balances.get(account, {}),
                            self.registry,
                        )
                        prior_debits = math.fsum(
                            float(elements.get(element, 0.0))
                            for (source_account, _source_species), elements
                            in debit_species_physical_atoms.items()
                            if source_account == account
                        )
                        physical_before = float(
                            account_physical.get(element, 0.0)
                        ) - prior_debits
                        if physical_before < 0.0:
                            if _origin_close_enough(
                                physical_before, 0.0, gross_scale=gross_scale
                            ):
                                physical_before = 0.0
                            else:
                                raise OverdraftError(
                                    f"account {account!r} overdrawn for {element}: "
                                    f"physical remainder={physical_before:.17g} "
                                    "mol-atoms"
                                )
                        if not _origin_close_enough(
                            available,
                            physical_before,
                            gross_scale=gross_scale,
                        ):
                            raise OriginUnresolvedError(
                                "account origin book is out of sync before debit: "
                                f"transition={transition.name!r}, "
                                f"account={account}, element={element}, "
                                f"physical={physical_before!r}, "
                                f"tracked={available!r}, "
                                f"gross_element_atoms={gross_scale!r}"
                            )
                        # Premise: a valid account-level book can differ from
                        # physical stock by same-commit rounding, even when a
                        # single-origin withdrawal bypasses pool_ratio. Algebra
                        # scales every origin by physical_before / available,
                        # then closes its residue on the largest bucket. Units
                        # are mol-atoms; this prevents a full debit from erasing
                        # provenance while species stock dust remains. Limit:
                        # only the shared 5e-14 account-element gate permits
                        # re-anchoring; larger divergence refuses.
                        if available > 0.0:
                            input_buckets = {
                                **{
                                    origin: float(
                                        account_origins.get(origin, 0.0)
                                    ) * physical_before / available
                                    for origin in MATERIAL_ORIGINS
                                },
                                "unresolved": (
                                    account_unresolved
                                    * physical_before / available
                                ),
                            }
                            input_buckets = _close_largest_bucket_residue(
                                input_buckets, physical_before
                            )
                            account_origins.clear()
                            account_origins.update({
                                origin: float(input_buckets.get(origin, 0.0))
                                for origin in MATERIAL_ORIGINS
                                if float(input_buckets.get(origin, 0.0)) > 0.0
                            })
                            available = physical_before
                            account_unresolved = float(
                                input_buckets.get("unresolved", 0.0)
                            )
                            if account_unresolved > 0.0:
                                unresolved_balances.setdefault(account, {})[
                                    element
                                ] = account_unresolved
                            else:
                                unresolved_balances.get(account, {}).pop(
                                    element, None
                                )
                            account_pool_before = {
                                **{
                                    origin: float(
                                        account_origins.get(origin, 0.0)
                                    )
                                    for origin in MATERIAL_ORIGINS
                                },
                                "unresolved": account_unresolved,
                            }
                        full_withdrawal = _is_full_origin_withdrawal(
                            amount, available, gross_scale=gross_scale
                        )
                        if (
                            full_withdrawal
                            and account_pool_before
                            and not self.account_policy(account).allows_negative
                        ):
                            # Premise: fsum can round a small sibling-species
                            # remainder away, making a full account withdrawal
                            # appear to empty its origin book (for example
                            # 1e6 mol CrO3 plus 5e-11 mol CrO). Algebra subtracts
                            # this and prior debit atoms per stored species,
                            # then restores the positive remainder using the
                            # pre-debit origin shares. Units are mol-atoms.
                            # Limit: only full withdrawals from bounded
                            # accounts need this recovery; partial withdrawals
                            # retain the allocator's already-computed shares.
                            remainder_parts: list[float] = []
                            for stored_species, stored_mol in self._balances.get(
                                account, {}
                            ).items():
                                coefficient = float(
                                    resolve_species_formula(
                                        stored_species, self.registry
                                    ).elements.get(element, 0.0)
                                )
                                if coefficient <= 0.0:
                                    continue
                                prior_species_debit = float(
                                    debit_species_physical_atoms.get(
                                        (account, stored_species), {}
                                    ).get(element, 0.0)
                                )
                                current_species_debit = float(
                                    species_atoms_by_element.get(
                                        element, {}
                                    ).get(stored_species, 0.0)
                                )
                                removed_mol = (
                                    prior_species_debit + current_species_debit
                                ) / coefficient
                                remaining_mol = max(
                                    0.0, float(stored_mol) - removed_mol
                                )
                                if remaining_mol > 0.0:
                                    remainder_parts.append(
                                        remaining_mol * coefficient
                                    )
                            physical_remainder = math.fsum(remainder_parts)
                            if physical_remainder > 0.0 and available > 0.0:
                                if live_origins > 1 and not pool_ratio:
                                    raise OriginUnresolvedError(
                                        "partial withdrawal from mixed-origin "
                                        f"{account}.{element} requires an "
                                        "explicitly amalgamated pool"
                                    )
                                account_remainder_buckets = (
                                    _close_largest_bucket_residue(
                                        {
                                            bucket: pool_amount
                                            * physical_remainder / available
                                            for bucket, pool_amount
                                            in account_pool_before.items()
                                        },
                                        physical_remainder,
                                        upper_bounds=account_pool_before,
                                        reference_total=max(
                                            abs(amount), abs(available)
                                        ),
                                    )
                                )
                                full_withdrawal = False
                        if live_origins > 1 and not pool_ratio and not full_withdrawal:
                            raise OriginUnresolvedError(
                                f"partial withdrawal from mixed-origin "
                                f"{account}.{element} requires an explicitly "
                                f"amalgamated pool"
                            )
                        if full_withdrawal:
                            # Premise: a full species debit converted kg->mol
                            # can differ by a few ulps from its origin sum.
                            # Algebra accepts only an overdraw bounded by
                            # 5e-14*max(debit, available, same-commit gross
                            # account-element flow); units are mol-atoms. This
                            # keeps the book-scoped gate without an absolute
                            # floor. Limit: partial draws use the pro-rata
                            # allocator, and larger overdraws refuse.
                            pool_withdrawal = {
                                origin: float(account_origins.get(origin, 0.0))
                                for origin in MATERIAL_ORIGINS
                                if float(account_origins.get(origin, 0.0)) > 0.0
                            }
                            if account_unresolved > 0.0:
                                pool_withdrawal["unresolved"] = account_unresolved
                        else:
                            # Premise: subtracting a proportional remainder
                            # from a large origin bucket loses low bits of a
                            # small real debit (e.g. 5000 mol stock versus a
                            # 7.7e-7 mol withdrawal). Algebra allocates
                            # debit_i = W*I_i/sum(I) directly, then closes the
                            # debit shares to W within 5e-14 of this commit's
                            # account-element flow. Units are mol-atoms. Limit:
                            # this applies to an unnamed draw from the
                            # well-mixed cleaned melt / O2 buffer; explicitly
                            # attributed withdrawals keep their named origin.
                            try:
                                pool_withdrawal = allocate_pool_withdrawal(
                                    {
                                        **{
                                            origin: account_origins.get(origin, 0.0)
                                            for origin in MATERIAL_ORIGINS
                                        },
                                        "unresolved": account_unresolved,
                                    },
                                    amount,
                                    absolute_tolerance=(
                                        gross_scale
                                        * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
                                    ),
                                )
                            except PoolWithdrawalError as exc:
                                raise OverdraftError(
                                    f"account {account!r} overdrawn for {element}: "
                                    f"debit={amount:.17g}, "
                                    f"available={available:.17g} mol-atoms"
                                ) from exc
                        for origin in sorted(MATERIAL_ORIGINS, key=str):
                            origin_amount = float(pool_withdrawal.get(origin, 0.0))
                            if origin_amount > 0.0:
                                origin_allocation[origin][element] = origin_amount
                        unresolved_allocation[element] = float(
                            pool_withdrawal.get("unresolved", 0.0)
                        )
                        # Partial allocation refuses beyond the relative
                        # provenance tolerance and cannot mint unresolved dust.
                    method = (
                        "pool_ratio"
                        if pool_ratio
                        else origin_methods.get(account, {}).get(
                            element,
                            "tracked",
                        )
                    )

                methods[element] = str(method)
                if method == "pool_ratio":
                    # Premise: a partial debit from a mixed, well-mixed
                    # reservoir used the pool law for this remaining stock.
                    # Algebra carries the same method label with the residual
                    # origin buckets after W is drawn; units are mol-atoms.
                    # Limit: a full drain clears the method with the buckets.
                    origin_methods.setdefault(account, {})[element] = (
                        "pool_ratio"
                    )
                for origin in sorted(MATERIAL_ORIGINS, key=str):
                    debited = max(
                        0.0,
                        float(origin_allocation[origin].get(element, 0.0)),
                    )
                    if debited <= 0.0:
                        continue
                    available_origin = max(
                        0.0,
                        float(
                            origin_balances.get(account, {})
                            .get(element, {})
                            .get(origin, 0.0)
                        ),
                    )
                    deficit = max(0.0, debited - available_origin)
                    if deficit > 0.0 and _origin_close_enough(
                        debited,
                        available_origin,
                        gross_scale=float(
                            gross_atom_moles_by_account_element.get(
                                (account, element), 0.0
                            )
                        ),
                    ):
                        # Premise: a full-origin debit can exceed its source
                        # by representational residue after kg/mole roundtrip.
                        # Algebra clamps W to I when the excess is within
                        # 5e-14*max(W, I, same-commit account-element gross);
                        # all are mol-atoms. The bounded residue is dropped
                        # from debit attribution, never minted as origin.
                        debited = available_origin
                        origin_allocation[origin][element] = debited
                    elif deficit > 0.0:
                        if not explicit or not self.account_policy(account).allows_negative:
                            raise OriginUnresolvedError(
                                f"typed debit origin unavailable for "
                                f"{account}.{element}: origin={origin}, "
                                f"debit={debited:.12g}, "
                                f"available={available_origin:.12g} mol-atoms"
                            )
                        external_origins.setdefault(origin, {})[element] = (
                            external_origins.get(origin, {}).get(element, 0.0)
                            + deficit
                        )
                    remaining = max(0.0, available_origin - debited)
                    _set_origin_balance(
                        origin_balances,
                        account,
                        element,
                        origin,
                        remaining,
                        0.0,
                    )
                    debit_origin_totals[origin][element] += debited

                unresolved_debit = max(
                    0.0,
                    float(unresolved_allocation.get(element, 0.0)),
                )
                if unresolved_debit > 0.0:
                    available_unresolved = max(
                        0.0,
                        float(
                            unresolved_balances.get(account, {}).get(
                                element,
                                0.0,
                            )
                        ),
                    )
                    remaining_unresolved = max(
                        0.0,
                        available_unresolved - unresolved_debit,
                    )
                    _set_element_balance(
                        unresolved_balances,
                        account,
                        element,
                        remaining_unresolved,
                        0.0,
                    )
                    debit_unresolved_totals[element] += unresolved_debit
                if account_remainder_buckets is not None:
                    for origin in MATERIAL_ORIGINS:
                        _set_origin_balance(
                            origin_balances,
                            account,
                            element,
                            origin,
                            float(account_remainder_buckets.get(origin, 0.0)),
                            0.0,
                        )
                    _set_element_balance(
                        unresolved_balances,
                        account,
                        element,
                        float(account_remainder_buckets.get("unresolved", 0.0)),
                        0.0,
                    )
                _clean_origin_method_if_empty(
                    origin_methods,
                    origin_balances,
                    unresolved_balances,
                    account,
                    element,
                    0.0,
                )

            compact_allocation = {
                origin: elements
                for origin, elements in origin_allocation.items()
                if elements
            }
            for element, amount in physical_atoms.items():
                element = str(element)
                source_species = species_atoms_by_element.get(element, {})
                if not source_species:
                    continue
                if element in species_element_debit:
                    origins_by_species, unresolved_by_species = (
                        species_element_debit[element]
                    )
                    for species, origins in origins_by_species.items():
                        key = (account, species)
                        debit_species_origin_atoms.setdefault(key, {}).setdefault(
                            element, {}
                        )
                        for origin, origin_amount in origins.items():
                            debit_species_origin_atoms[key][element][origin] = (
                                debit_species_origin_atoms[key][element].get(
                                    origin, 0.0
                                )
                                + float(origin_amount)
                            )
                    for species, unresolved_amount in unresolved_by_species.items():
                        key = (account, species)
                        debit_species_unresolved_atoms.setdefault(key, {})[
                            element
                        ] = (
                            debit_species_unresolved_atoms.get(key, {}).get(
                                element, 0.0
                            )
                            + float(unresolved_amount)
                        )
                    for species, species_amount in source_species.items():
                        key = (account, species)
                        debit_species_physical_atoms.setdefault(key, {})[
                            element
                        ] = (
                            debit_species_physical_atoms.get(key, {}).get(
                                element, 0.0
                            )
                            + float(species_amount)
                        )
                    continue

                live_origins = {
                    origin: float(origin_allocation[origin].get(element, 0.0))
                    for origin in MATERIAL_ORIGINS
                    if float(origin_allocation[origin].get(element, 0.0)) > 0.0
                }
                if len(source_species) > 1 and len(live_origins) > 1:
                    raise OriginUnresolvedError(
                        "debit species origins are ambiguous for mixed-origin "
                        f"{account}.{element}; species-level tracking is required"
                    )
                source_total = math.fsum(source_species.values())
                ordered_species = sorted(source_species)
                # Premise: this debit has pool-level origins but multiple
                # source species. Algebra weights each species by its share of
                # same-element atoms; the common largest-bucket helper puts
                # only <=5e-14 relative residue on the largest species. Units
                # remain mol-atoms; mixed-origin donor pools refuse above.
                for origin in sorted(live_origins):
                    origin_amount = live_origins[origin]
                    origin_shares = _close_largest_bucket_residue(
                        {
                            species: origin_amount
                            * (source_species[species] / source_total)
                            for species in ordered_species
                        },
                        origin_amount,
                    )
                    for species, share in origin_shares.items():
                        key = (account, species)
                        per_element = debit_species_origin_atoms.setdefault(
                            key, {}
                        ).setdefault(element, {})
                        per_element[origin] = (
                            float(per_element.get(origin, 0.0)) + share
                        )
                unresolved_amount = float(unresolved_allocation.get(element, 0.0))
                if unresolved_amount > 0.0:
                    unresolved_shares = _close_largest_bucket_residue(
                        {
                            species: unresolved_amount
                            * (source_species[species] / source_total)
                            for species in ordered_species
                        },
                        unresolved_amount,
                    )
                    for species, share in unresolved_shares.items():
                        key = (account, species)
                        debit_species_unresolved_atoms.setdefault(key, {})[
                            element
                        ] = (
                            debit_species_unresolved_atoms.get(key, {}).get(
                                element, 0.0
                            )
                            + share
                        )
                for species, species_amount in source_species.items():
                    key = (account, species)
                    debit_species_physical_atoms.setdefault(key, {})[element] = (
                        debit_species_physical_atoms.get(key, {}).get(element, 0.0)
                        + float(species_amount)
                    )
            enriched_debits.append(
                _lot_with_origin_atoms(
                    lot,
                    compact_allocation,
                    {
                        element: method
                        for element, method in methods.items()
                        if unresolved_allocation.get(element, 0.0)
                        <= _origin_atom_tolerance(
                            float(physical_atoms.get(element, 0.0))
                        )
                    },
                    material_origin=_uniform_material_origin(
                        physical_atoms,
                        compact_allocation,
                        unresolved_allocation,
                    ),
                )
            )

        mapped_source_atoms: defaultdict[tuple[str, str, str], float] = defaultdict(float)
        mapped_source_origin_atoms: defaultdict[
            tuple[str, str, str, str], float
        ] = defaultdict(float)
        enriched_credits: list[MaterialLot] = []
        for lot in transition.credits:
            physical_atoms = lot.atom_moles_for(self.registry)
            account = str(lot.account)
            allocation: dict[str, dict[str, float]] = {
                origin: {} for origin in sorted(MATERIAL_ORIGINS, key=str)
            }
            unresolved_allocation: dict[str, float] = {}
            methods: dict[str, str] = {}
            species_origin_atoms: dict[str, dict[str, float]] = {}
            species_unresolved_atoms: dict[str, float] = {}
            species_na_origin_atoms: dict[str, dict[str, float]] = {}
            species_na_unresolved_atoms: dict[str, float] = {}
            species_element_origin_atoms: dict[
                str, dict[str, dict[str, float]]
            ] = {}
            species_element_unresolved_atoms: dict[
                str, dict[str, float]
            ] = {}
            source_by_species = lot.meta.get("origin_credit_sources", {})
            account_mapping = (
                source_by_species.get(account, {})
                if isinstance(source_by_species, Mapping)
                else {}
            )
            for species, species_mol in lot.species_moles_for(self.registry).items():
                species_atoms = {
                    str(element): self._species_element_moles(
                        species, species_mol, str(element)
                    )
                    for element in physical_atoms
                }
                raw_species_map = (
                    account_mapping.get(species, {})
                    if isinstance(account_mapping, Mapping)
                    else {}
                )
                for element, amount in species_atoms.items():
                    if amount <= 0.0:
                        continue
                    raw_sources = (
                        raw_species_map.get(element)
                        if isinstance(raw_species_map, Mapping)
                        else None
                    )
                    if raw_sources is None:
                        # An unchanged species with one matching debit has a
                        # unique atom source; all chemical products require a
                        # transition-supplied map. This inline identity case
                        # avoids a second origin-mapping helper and refuses
                        # ambiguous/mixed donors below.
                        matching = [
                            (
                                source_account,
                                source_species,
                                float(elements.get(element, 0.0)),
                            )
                            for (source_account, source_species), elements
                            in debit_species_physical_atoms.items()
                            if source_species == species
                            and float(elements.get(element, 0.0)) > 0.0
                        ]
                        if (
                            len(matching) == 1
                            and (
                                amount <= matching[0][2]
                                or _origin_close_enough(
                                    amount,
                                    matching[0][2],
                                    gross_scale=float(
                                        gross_atom_moles_by_account_species_element.get(
                                            (
                                                matching[0][0],
                                                matching[0][1],
                                                element,
                                            ),
                                            0.0,
                                        )
                                    ),
                                )
                            )
                        ):
                            # The relative gate preserves the old identity-map
                            # behavior for kg-to-mol roundoff only; it cannot
                            # make a material source beyond 5e-14 relative.
                            source_account, source_species, _available = matching[
                                0
                            ]
                            raw_sources = [{
                                "account": source_account,
                                "species": source_species,
                                "mol_atoms": amount,
                            }]
                    if raw_sources is not None:
                        source_total = 0.0
                        origin_amounts: defaultdict[str, float] = defaultdict(float)
                        unresolved_amount = 0.0
                        if not isinstance(raw_sources, (list, tuple)) or not raw_sources:
                            raise OriginUnresolvedError(
                                "origin credit source mapping must be a non-empty list"
                            )
                        for source in raw_sources:
                            if not isinstance(source, Mapping):
                                raise OriginUnresolvedError(
                                    "origin credit source row must be a mapping"
                                )
                            source_account = str(source.get("account") or "")
                            source_species = str(source.get("species") or "")
                            source_key = (source_account, source_species)
                            source_key_with_element = (
                                source_account, source_species, element
                            )
                            try:
                                source_atoms = float(source.get("mol_atoms"))
                            except (TypeError, ValueError, OverflowError) as exc:
                                raise OriginUnresolvedError(
                                    "invalid origin credit source amount"
                                ) from exc
                            if not math.isfinite(source_atoms) or source_atoms <= 0.0:
                                raise OriginUnresolvedError(
                                    "origin credit source amount must be positive"
                                )
                            source_physical = float(
                                debit_species_physical_atoms.get(source_key, {}).get(
                                    element, 0.0
                                )
                            )
                            if source_physical <= 0.0:
                                raise OriginUnresolvedError(
                                    "origin credit source was not debited: "
                                    f"{source_account}.{source_species}.{element}"
                                )
                            mapped_source_atoms[source_key_with_element] += source_atoms
                            source_gross_scale = float(
                                gross_atom_moles_by_account_species_element.get(
                                    (source_account, source_species, element), 0.0
                                )
                            )
                            if not _origin_close_enough(
                                mapped_source_atoms[source_key_with_element],
                                source_physical,
                                gross_scale=source_gross_scale,
                            ) and mapped_source_atoms[source_key_with_element] > source_physical:
                                raise OriginUnresolvedError(
                                    "origin credit mapping overuses source atoms: "
                                    f"transition={transition.name!r}, "
                                    f"credit={account}.{species}.{element}, "
                                    f"source={source_account}.{source_species}.{element}, "
                                    f"mapped={mapped_source_atoms[source_key_with_element]!r}, "
                                    f"available={source_physical!r}, "
                                    f"gross_species_element_atoms={source_gross_scale!r} mol-atoms"
                                )
                            source_total += source_atoms
                            explicit_origin = source.get("origin")
                            if explicit_origin is not None:
                                origin = str(explicit_origin)
                                if origin not in MATERIAL_ORIGINS:
                                    raise OriginUnresolvedError(
                                        "origin credit source has invalid origin "
                                        f"{origin!r}"
                                    )
                                origin_physical = float(
                                    debit_species_origin_atoms.get(source_key, {})
                                    .get(element, {}).get(origin, 0.0)
                                )
                                mapped_key = (
                                    source_account,
                                    source_species,
                                    element,
                                    origin,
                                )
                                mapped_source_origin_atoms[mapped_key] += source_atoms
                                if (
                                    mapped_source_origin_atoms[mapped_key]
                                    > origin_physical
                                    and not _origin_close_enough(
                                        mapped_source_origin_atoms[mapped_key],
                                        origin_physical,
                                        gross_scale=source_gross_scale,
                                    )
                                ):
                                    raise OriginUnresolvedError(
                                        "origin credit mapping overuses source "
                                        "origin atoms: "
                                        f"transition={transition.name!r}, "
                                        f"credit={account}.{species}.{element}, "
                                        f"source={source_account}.{source_species}."
                                        f"{element}.{origin}, "
                                        f"mapped={mapped_source_origin_atoms[mapped_key]!r}, "
                                        f"available={origin_physical!r}, "
                                        f"gross_species_element_atoms={source_gross_scale!r} "
                                        "mol-atoms"
                                    )
                                origin_amounts[origin] += source_atoms
                            else:
                                # A source row without an origin selector is a
                                # well-mixed molecular draw. Algebra: draw
                                # atoms times each source-origin fraction;
                                # dimensions remain mol-atoms. Limits: bleed
                                # credits that separate inlet from evolved O2
                                # carry an explicit origin selector.
                                source_origins = debit_species_origin_atoms.get(
                                    source_key, {}
                                ).get(element, {})
                                for origin, source_origin_amount in source_origins.items():
                                    # Premise: molecules within this source
                                    # species are well mixed. Algebra:
                                    # draw * origin-atoms/source-atoms; the
                                    # ratio is dimensionless and the result is
                                    # mol-atoms from this species alone.
                                    origin_amount = (
                                        source_atoms
                                        * float(source_origin_amount)
                                        / source_physical
                                    )
                                    origin_amounts[origin] += origin_amount
                                    mapped_key = (
                                        source_account,
                                        source_species,
                                        element,
                                        str(origin),
                                    )
                                    mapped_source_origin_atoms[mapped_key] += (
                                        origin_amount
                                    )
                                    origin_physical = float(
                                        debit_species_origin_atoms.get(source_key, {})
                                        .get(element, {}).get(str(origin), 0.0)
                                    )
                                    if (
                                        mapped_source_origin_atoms[mapped_key]
                                        > origin_physical
                                        and not _origin_close_enough(
                                            mapped_source_origin_atoms[mapped_key],
                                            origin_physical,
                                            gross_scale=source_gross_scale,
                                        )
                                    ):
                                        raise OriginUnresolvedError(
                                            "origin credit mapping overuses source "
                                            "origin atoms: "
                                            f"transition={transition.name!r}, "
                                            f"credit={account}.{species}.{element}, "
                                            f"source={source_account}.{source_species}."
                                            f"{element}.{origin}, "
                                            f"mapped={mapped_source_origin_atoms[mapped_key]!r}, "
                                            f"available={origin_physical!r}, "
                                            f"gross_species_element_atoms={source_gross_scale!r} "
                                            "mol-atoms"
                                        )
                                source_unresolved = float(
                                    debit_species_unresolved_atoms.get(
                                        source_key, {}
                                    ).get(element, 0.0)
                                )
                                unresolved_share = (
                                    source_atoms * source_unresolved / source_physical
                                )
                                unresolved_amount += unresolved_share
                        target_gross_scale = float(
                            gross_atom_moles_by_account_species_element.get(
                                (account, str(species), element), 0.0
                            )
                        )
                        if not _origin_close_enough(
                            source_total,
                            amount,
                            gross_scale=target_gross_scale,
                        ):
                            raise OriginUnresolvedError(
                                "origin credit mapping does not cover credit atoms: "
                                f"{account}.{species}.{element}: "
                                f"mapped={source_total:.12g}, credit={amount:.12g} mol-atoms"
                            )
                    else:
                        origin_amounts = defaultdict(float)
                        unresolved_amount = 0.0
                        live_origins = {
                            origin: float(debit_origin_totals[origin].get(element, 0.0))
                            for origin in MATERIAL_ORIGINS
                            if float(debit_origin_totals[origin].get(element, 0.0)) > 0.0
                        }
                        unresolved_source = float(
                            debit_unresolved_totals.get(element, 0.0)
                        )
                        if len(live_origins) > 1 or (
                            live_origins and unresolved_source > 0.0
                        ):
                            raise OriginUnresolvedError(
                                "mixed-origin credit has no explicit source mapping: "
                                f"{account}.{species}.{element}"
                            )
                        if live_origins:
                            origin_amounts[next(iter(live_origins))] = amount
                        elif unresolved_source > 0.0:
                            unresolved_amount = amount
                    for origin, origin_amount in origin_amounts.items():
                        if origin_amount > 0.0:
                            allocation[origin][element] = (
                                allocation[origin].get(element, 0.0)
                                + float(origin_amount)
                            )
                    if unresolved_amount > 0.0:
                        unresolved_allocation[element] = (
                            unresolved_allocation.get(element, 0.0)
                            + float(unresolved_amount)
                        )
                    if origin_amounts:
                        species_element_origin_atoms.setdefault(
                            str(element), {}
                        )[str(species)] = {
                            str(origin): float(origin_amount)
                            for origin, origin_amount in origin_amounts.items()
                            if float(origin_amount) > 0.0
                        }
                    if unresolved_amount > 0.0:
                        species_element_unresolved_atoms.setdefault(
                            str(element), {}
                        )[str(species)] = float(unresolved_amount)
                    if element == "O":
                        species_origin_atoms.setdefault(species, {}).update(
                            {
                                str(origin): float(origin_amount)
                                for origin, origin_amount in origin_amounts.items()
                                if origin_amount > 0.0
                            }
                        )
                        if unresolved_amount > 0.0:
                            species_unresolved_atoms[species] = unresolved_amount
                    elif element == "Na":
                        species_na_origin_atoms.setdefault(species, {}).update(
                            {
                                str(origin): float(origin_amount)
                                for origin, origin_amount in origin_amounts.items()
                                if origin_amount > 0.0
                            }
                        )
                        if unresolved_amount > 0.0:
                            species_na_unresolved_atoms[species] = (
                                unresolved_amount
                            )

            for element, amount in physical_atoms.items():
                element = str(element)
                allocated = math.fsum(
                    float(allocation[origin].get(element, 0.0))
                    for origin in MATERIAL_ORIGINS
                ) + float(unresolved_allocation.get(element, 0.0))
                if not _origin_close_enough(
                    allocated,
                    float(amount),
                    gross_scale=float(
                        gross_atom_moles_by_account_element.get(
                            (account, str(element)), 0.0
                        )
                    ),
                ):
                    raise OriginUnresolvedError(
                        "origin credit does not close: "
                        f"{account}.{element}: origin={allocated!r}, "
                        f"physical={float(amount)!r} mol-atoms"
                    )
                if unresolved_allocation.get(element, 0.0) <= _origin_atom_tolerance(
                    float(amount)
                ):
                    method = (
                        "pool_ratio"
                        if sum(
                            float(allocation[origin].get(element, 0.0)) > 0.0
                            for origin in MATERIAL_ORIGINS
                        ) > 1
                        else "tracked"
                    )
                    methods[element] = method
                    prior_method = origin_methods.setdefault(account, {}).get(element)
                    origin_methods[account][element] = (
                        "pool_ratio"
                        if method == "pool_ratio" or prior_method == "pool_ratio"
                        else "tracked"
                    )
                for origin in MATERIAL_ORIGINS:
                    origin_amount = float(allocation[origin].get(element, 0.0))
                    if origin_amount > 0.0:
                        current = (
                            origin_balances.setdefault(account, {})
                            .setdefault(element, {})
                            .get(origin, 0.0)
                        )
                        origin_balances[account][element][origin] = (
                            current + origin_amount
                        )
                if unresolved_allocation.get(element, 0.0) > 0.0:
                    unresolved_balances.setdefault(account, {})[element] = (
                        unresolved_balances.get(account, {}).get(element, 0.0)
                        + float(unresolved_allocation[element])
                    )
            compact_allocation = {
                origin: elements
                for origin, elements in allocation.items()
                if elements
            }
            enriched_credits.append(
                _lot_with_origin_atoms(
                    lot,
                    compact_allocation,
                    methods,
                    material_origin=_uniform_material_origin(
                        physical_atoms,
                        compact_allocation,
                        unresolved_allocation,
                    ),
                )
            )
            if account == "process.overhead_gas":
                if "O" in physical_atoms:
                    self._credit_overhead_species_o_origins(
                        lot,
                        allocation,
                        unresolved_allocation,
                        overhead_species_o_origins,
                        overhead_species_o_unresolved,
                        species_origin_atoms=species_origin_atoms,
                        species_unresolved_atoms=species_unresolved_atoms,
                    )
                if "Na" in physical_atoms:
                    self._credit_overhead_species_na_origins(
                        lot,
                        allocation,
                        unresolved_allocation,
                        overhead_species_na_origins,
                        overhead_species_na_unresolved,
                        species_origin_atoms=species_na_origin_atoms,
                        species_unresolved_atoms=species_na_unresolved_atoms,
                    )
                if "Si" in physical_atoms:
                    self._credit_overhead_species_element_origins(
                        lot,
                        "Si",
                        allocation,
                        unresolved_allocation,
                        overhead_species_si_origins,
                        overhead_species_si_unresolved,
                        species_origin_atoms=species_element_origin_atoms.get(
                            "Si"
                        ),
                        species_unresolved_atoms=species_element_unresolved_atoms.get(
                            "Si"
                        ),
                    )
            elif account == CONDENSATION_RETAINED_HOLDUP_ACCOUNT:
                for element in physical_atoms:
                    element = str(element)
                    self._credit_overhead_species_element_origins(
                        lot,
                        element,
                        allocation,
                        unresolved_allocation,
                        retained_holdup_species_origins.setdefault(
                            element, {}
                        ),
                        retained_holdup_species_unresolved.setdefault(
                            element, {}
                        ),
                        species_origin_atoms=(
                            species_element_origin_atoms.get(element)
                        ),
                        species_unresolved_atoms=(
                            species_element_unresolved_atoms.get(element)
                        ),
                    )

        enriched = LedgerTransition(
            name=transition.name,
            debits=tuple(enriched_debits),
            credits=tuple(enriched_credits),
            reason=transition.reason,
        )
        return (
            enriched,
            origin_balances,
            unresolved_balances,
            origin_methods,
            external_origins,
            overhead_species_o_origins,
            overhead_species_o_unresolved,
            overhead_species_na_origins,
            overhead_species_na_unresolved,
            overhead_species_si_origins,
            overhead_species_si_unresolved,
            retained_holdup_species_origins,
            retained_holdup_species_unresolved,
        )

    def record(
        self,
        name: str,
        *,
        debits: Iterable[MaterialLot],
        credits: Iterable[MaterialLot],
        reason: str = "",
    ) -> LedgerTransition:
        return self.transfer(name, debits, credits, reason=reason)

    def project(self, transition: LedgerTransition) -> dict[str, dict[str, float]]:
        self._assert_balances_finite()
        balances = _copy_balances(self._balances)
        for lot in transition.debits:
            _apply_lot(
                balances,
                lot,
                sign=-1.0,
                tolerance_kg=self.balance_tolerance_kg,
                registry=self.registry,
            )
        for lot in transition.credits:
            _apply_lot(
                balances,
                lot,
                sign=1.0,
                tolerance_kg=self.balance_tolerance_kg,
                registry=self.registry,
            )
        self._assert_balances_finite(balances)
        return balances

    def set_account_policy(
        self,
        account: str,
        policy: AccountPolicy | Mapping[str, Any] | str | None = None,
    ) -> None:
        name = str(account)
        self._validate_account_known(name)
        replacement = _coerce_account_policy(name, policy)
        previous = self._policies.get(name)
        had_previous = name in self._policies
        self._policies[name] = replacement
        try:
            self.assert_balanced()
        except Exception:
            if had_previous:
                self._policies[name] = previous
            else:
                self._policies.pop(name, None)
            raise

    def account_policy(self, account: str) -> AccountPolicy:
        name = str(account)
        return self._policies.get(name, AccountPolicy.normal(name))

    def kg_by_account(self, account: str | None = None) -> dict[str, dict[str, float]] | dict[str, float]:
        """Return the exact signed kg projection of canonical mol balances."""
        self._assert_balances_finite()
        if account is not None:
            return _species_mol_to_kg(
                self._balances.get(str(account), {}),
                self.registry,
                tolerance_kg=0.0,
            )
        return {
            name: _species_mol_to_kg(
                species,
                self.registry,
                tolerance_kg=0.0,
            )
            for name, species in sorted(self._balances.items())
        }

    def project_account_kg(
        self,
        account: str,
        *,
        dust_clamped_kg: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Project one account for reports, products, and terminal summaries.

        Negative dust within projection tolerance is omitted from the outward
        map (display clamp). When ``dust_clamped_kg`` is provided, forgiven
        dust is recorded there so auditors can see it (Ferry V / V1-S13 P3).
        Canonical signed mol/kg balances remain untouched.
        """
        name = str(account)
        species_kg = self.kg_by_account(name)
        if self.account_policy(name).allow_negative:
            return species_kg
        projected: dict[str, float] = {}
        for species, kg in species_kg.items():
            value = float(kg)
            tolerance_kg = self._projection_tolerance_kg(name, species)
            if value < -tolerance_kg:
                # This is not display dust: a normal account below policy
                # tolerance is corrupt state and must refuse, not be clamped.
                raise AccountingError(
                    "negative outward mass from normal account: "
                    f"account={name!r} species={species!r} kg={value:.12g}"
                )
            if value < 0.0:
                # Display-only clamp. Canonical signed mol/kg remains untouched,
                # preserving exact ledger closure for audit and validation.
                if dust_clamped_kg is not None:
                    dust_clamped_kg[str(species)] = float(value)
                continue
            if value != 0.0:
                projected[species] = value
        return projected

    def project_account_mol(self, account: str) -> dict[str, float]:
        """Project one account to outward-policy mol without changing closure.

        Premise: ``project_account_kg`` already omits admissible negative
        dust and refuses a material deficit. Dividing that kg by molar
        mass is not an identity. Algebra:
        ``roundtrip = (canonical_mol * M) / M``, and IEEE-754 can give
        ``roundtrip = canonical_mol + 1 ulp``. Unit check: both sides are
        mol. Limiting case: a provider that moves the whole outward
        balance (metal-pool restore) must debit exactly ``canonical_mol``
        and land on 0, not ``-1 ulp``. Reservoirs stay on the kg
        conversion because their signed balances are the outward policy.
        """
        name = str(account)
        projected_kg = self.project_account_kg(name)
        if self.account_policy(name).allow_negative:
            return _species_kg_to_mol(
                projected_kg,
                self.registry,
                tolerance_kg=0.0,
            )
        canonical = self._balances.get(name, {})
        return dict(sorted(
            (species, float(canonical[species]))
            for species in projected_kg
            if float(canonical.get(species, 0.0)) > 0.0
        ))

    def _projection_tolerance_kg(
        self,
        account: str,
        species: str,
        movement_scale_kg: Mapping[str, Mapping[str, float]] | None = None,
    ) -> float:
        scales = (
            self._movement_scale_kg
            if movement_scale_kg is None
            else movement_scale_kg
        )
        scale_kg = abs(float(scales.get(account, {}).get(species, 0.0)))
        # Subtraction/conversion roundoff scales with the largest movement for
        # this account/species, so the relative term preserves ~1e-12 kg dust
        # at a 1 kg scale without granting that absolute band to tiny accounts.
        # The 1e-15 kg floor covers near-zero representation noise only.
        return max(
            self.balance_absolute_floor_kg,
            self.balance_relative_tolerance * scale_kg,
        )

    @staticmethod
    def _record_movement_scale(
        movement_scale_kg: dict[str, dict[str, float]],
        account: str,
        species_kg: Mapping[str, float],
    ) -> None:
        account_scale = movement_scale_kg.setdefault(str(account), {})
        for species, kg in species_kg.items():
            value = abs(float(kg))
            account_scale[str(species)] = max(
                value,
                account_scale.get(str(species), 0.0),
            )

    def _record_lot_movement_scale(
        self,
        movement_scale_kg: dict[str, dict[str, float]],
        lot: MaterialLot,
    ) -> None:
        self._record_movement_scale(
            movement_scale_kg,
            lot.account,
            lot.species_kg,
        )

    def projected_total_kg_by_account(self, account: str) -> float:
        return sum(self.project_account_kg(account).values())

    def mol_by_account(self, account: str | None = None) -> dict[str, dict[str, float]] | dict[str, float]:
        self._assert_balances_finite()
        if account is not None:
            return dict(self._balances.get(str(account), {}))
        return _copy_balances(self._balances)

    def physical_mol_by_account(self, account: str) -> dict[str, float]:
        """Return physical supply, preserving signed balances for closure."""
        name = str(account)
        projected: dict[str, float] = {}
        roundoff: dict[str, dict[str, float]] = {}
        diagnostic = {'account': name, 'roundoff_projected_mol': roundoff}
        self.last_physical_mol_projection = diagnostic
        for species, value in self.mol_by_account(name).items():
            # Use the same account/species roundoff scale accepted by
            # _validate_account_policies, not a gate epsilon:
            # tol[kg] / M[kg/mol] = tol[mol]. Canonical balances are untouched,
            # so projection cannot change the batch mass/atom closure.
            # Its absolute floor covers zero-scale subtraction noise; the
            # movement-relative term follows accumulated conversion scale.
            # Both signs within tol are nonphysical; zero stays zero,
            # v > tol is bit-identical, and v < -tol must still refuse.
            molar_mass = resolve_species_formula(
                species, self.registry).molar_mass_kg_per_mol()
            tolerance = self._projection_tolerance_kg(name, species) / molar_mass
            if value < -tolerance:
                raise AccountingError(
                    'negative physical supply from account: '
                    f'account={name!r} species={species!r} mol={value:.12g}')
            if abs(value) <= tolerance:
                projected[species] = 0.0
                if value != 0.0:
                    roundoff[species] = {
                        'signed_mol': value, 'physical_mol': 0.0,
                        'tolerance_mol': tolerance}
            else:
                projected[species] = value
        return projected

    def total_kg_by_account(self, account: str | None = None) -> dict[str, float] | float:
        if account is not None:
            return sum(self.kg_by_account(str(account)).values())
        return {
            name: sum(species_kg.values())
            for name, species_kg in self.kg_by_account().items()
        }

    def total_mol_by_account(self, account: str | None = None) -> dict[str, float] | float:
        self._assert_balances_finite()
        if account is not None:
            return sum(self._balances.get(str(account), {}).values())
        return {name: sum(species.values()) for name, species in sorted(self._balances.items())}

    def kg_by_species(self, account: str | None = None) -> dict[str, float]:
        if account is not None:
            return self.project_account_kg(str(account))
        totals: defaultdict[str, float] = defaultdict(float)
        for name in sorted(self._balances):
            species_kg = self.project_account_kg(name)
            for species, kg in species_kg.items():
                totals[species] += kg
        return dict(sorted((species, kg) for species, kg in totals.items() if kg != 0.0))

    def mol_by_species(self, account: str | None = None) -> dict[str, float]:
        self._assert_balances_finite()
        if account is not None:
            return dict(self._balances.get(str(account), {}))
        totals: defaultdict[str, float] = defaultdict(float)
        for species_mol in self._balances.values():
            for species, mol in species_mol.items():
                totals[species] += mol
        return dict(sorted((species, mol) for species, mol in totals.items() if mol != 0.0))

    def atom_moles_by_account(self, account: str) -> dict[str, float]:
        self._assert_balances_finite()
        return _signed_atom_moles_from_species_mol(
            self._balances.get(str(account), {}), self.registry)

    def element_atom_drift_report(self) -> dict[str, Any]:
        """Return report-only cumulative element residuals in mol-atoms."""
        transition_terms: defaultdict[str, list[float]] = defaultdict(list)
        for transition in self._transitions:
            debits = transition.debit_atom_moles(self.registry)
            credits = transition.credit_atom_moles(self.registry)
            # Sorted for the same reason as _reconcile_origin_projection
            # (b-302): this builds a dict whose key order would otherwise be
            # hash-dependent. Not serialised into run artifacts today, so this
            # is hygiene rather than a fix -- but it is the same latent shape.
            for element in sorted(set(debits) | set(credits)):
                transition_terms[element].append(
                    credits.get(element, 0.0) - debits.get(element, 0.0)
                )

        input_terms: defaultdict[str, list[float]] = defaultdict(list)
        for species_mol in self._initial_balances.values():
            for element, mol_atoms in _signed_atom_moles_from_species_mol(
                species_mol, self.registry
            ).items():
                input_terms[element].append(mol_atoms)
        for element, mol_atoms in _sum_lot_atom_moles(
            self._external_loads, self.registry
        ).items():
            input_terms[element].append(mol_atoms)

        final_terms: defaultdict[str, list[float]] = defaultdict(list)
        for species_mol in self._balances.values():
            for element, mol_atoms in _signed_atom_moles_from_species_mol(
                species_mol, self.registry
            ).items():
                final_terms[element].append(mol_atoms)

        elements = sorted(
            set(transition_terms) | set(input_terms) | set(final_terms)
        )
        return {
            "unit": "mol-atoms",
            "sign_convention": "final_minus_input",
            "accepted_transition_residual_mol_atoms": {
                element: math.fsum(transition_terms[element])
                for element in elements
            },
            "whole_run_boundary_residual_mol_atoms": {
                element: math.fsum(
                    [
                        *final_terms[element],
                        *(-value for value in input_terms[element]),
                    ]
                )
                for element in elements
            },
        }

    def reservoir_balances(self) -> dict[str, dict[str, Any]]:
        self._assert_balances_finite()
        reservoir_accounts = set(self._policies) | set(self._balances)
        report: dict[str, dict[str, Any]] = {}
        for account in sorted(name for name in reservoir_accounts if name.startswith("reservoir.")):
            policy = self.account_policy(account)
            species_mol = dict(self._balances.get(account, {}))
            species_kg = self.project_account_kg(account)
            remaining = {
                species: limit + species_kg.get(species, 0.0)
                for species, limit in policy.credit_limit_kg_by_species.items()
            }
            report[account] = {
                "allow_negative": policy.allow_negative,
                "scope": policy.scope,
                "kg_by_species": species_kg,
                "mol_by_species": species_mol,
                "credit_limit_kg_by_species": dict(policy.credit_limit_kg_by_species),
                "credit_remaining_kg_by_species": remaining,
                "total_kg": sum(species_kg.values()),
            }
            for species, kg in species_kg.items():
                report[account][species] = kg
        return report

    def close_report(self) -> dict[str, Any]:
        self.assert_balanced()
        kg_by_account = {
            account: self.project_account_kg(account)
            for account in sorted(self._balances)
        }
        mol_by_account = {
            account: self.project_account_mol(account)
            for account in sorted(self._balances)
        }
        total_kg_by_account = {
            account: sum(species_kg.values())
            for account, species_kg in kg_by_account.items()
        }
        kg_by_species = self.kg_by_species()
        account_species = {account: self.kg_by_species(account) for account in sorted(self._balances)}
        terminal_accounts = {
            account: self.kg_by_species(account)
            for account in sorted(self._balances)
            if self.account_policy(account).terminal
        }
        atom_moles_by_account = {
            account: self.atom_moles_by_account(account) for account in sorted(self._balances)
        }
        return {
            "balanced": True,
            "transition_count": len(self._transitions),
            "external_load_count": len(self._external_loads),
            "kg_by_account": kg_by_account,
            "mol_by_account": mol_by_account,
            "total_kg_by_account": total_kg_by_account,
            "kg_by_species": kg_by_species,
            "account_species_kg": account_species,
            "atom_moles_by_account": atom_moles_by_account,
            "element_atom_drift": self.element_atom_drift_report(),
            "reservoir_balances": self.reservoir_balances(),
            "terminal_accounts": terminal_accounts,
            "external_loads": [
                {"account": lot.account, "species_kg": dict(lot.species_kg), "source": lot.source}
                for lot in self._external_loads
            ],
            "transitions": [
                {
                    "name": transition.name,
                    "reason": transition.reason,
                    "debits": [_lot_report(lot) for lot in transition.debits],
                    "credits": [_lot_report(lot) for lot in transition.credits],
                }
                for transition in self._transitions
            ],
        }

    def assert_balanced(self) -> bool:
        self._assert_balances_finite()
        for transition in self._transitions:
            capability = (
                _C7_TERMINAL_SLAG_REWORK_CAPABILITY
                if id(transition) in self._terminal_debit_authorized_transition_ids
                else None
            )
            self._validate_terminal_debits(
                transition,
                terminal_debit_capability=capability,
            )
            transition.validate_conservation(
                self.registry,
                mass_tolerance_kg=self.mass_tolerance_kg,
                atom_tolerance_mol=self.atom_tolerance_mol,
                relative_tolerance=self.relative_tolerance,
            )
        self._validate_account_policies()
        return True

    def account_species_kg(self, account: str | None = None) -> dict[str, dict[str, float]] | dict[str, float]:
        if account is not None:
            return self.kg_by_species(account)
        return {
            name: self.project_account_kg(name)
            for name in sorted(self._balances)
        }

    def account_species_mol(self, account: str | None = None) -> dict[str, dict[str, float]] | dict[str, float]:
        if account is not None:
            return self.mol_by_species(account)
        return self.mol_by_account()

    def account_kg(self, account: str | None = None) -> dict[str, float] | float:
        if account is not None:
            return self.projected_total_kg_by_account(str(account))
        return {
            name: self.projected_total_kg_by_account(name)
            for name in sorted(self._balances)
        }

    def account_atom_moles(self, account: str) -> dict[str, float]:
        return self.atom_moles_by_account(account)

    def _load_account_policies(
        self,
        account_policies: Mapping[str, AccountPolicy | Mapping[str, Any] | str] | Iterable[AccountPolicy] | None,
    ) -> None:
        if account_policies is None:
            return
        if isinstance(account_policies, Mapping):
            for account, policy in account_policies.items():
                name = str(account)
                self._validate_account_known(name)
                self._policies[name] = _coerce_account_policy(name, policy)
            return
        for policy in account_policies:
            if not isinstance(policy, AccountPolicy):
                raise AccountingError("account policy iterables must contain AccountPolicy objects")
            self._validate_account_known(policy.account)
            self._policies[policy.account] = policy

    def _assert_balances_finite(
        self,
        balances: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        checked = self._balances if balances is None else balances
        for account, species_mol in checked.items():
            for species, mol in species_mol.items():
                try:
                    value = float(mol)
                except (TypeError, ValueError) as exc:
                    raise AccountingError(
                        "ledger_balance_nonfinite: "
                        f"account={account!r} species={species!r} mol={mol!r}"
                    ) from exc
                if not math.isfinite(value):
                    raise AccountingError(
                        "ledger_balance_nonfinite: "
                        f"account={account!r} species={species!r} mol={mol!r}"
                    )

    def _validate_account_policies(
        self,
        balances: Mapping[str, Mapping[str, float]] | None = None,
        movement_scale_kg: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        checked = balances if balances is not None else self._balances
        self._assert_balances_finite(checked)
        for account, species_mol in checked.items():
            self._validate_account_known(account)
            policy = self.account_policy(account)
            species_kg = _species_mol_to_kg(
                species_mol,
                self.registry,
                # Policy applies the movement-scaled tolerance below; do not
                # erase a small signed balance before that comparison.
                tolerance_kg=0.0,
            )
            allowed_species = TERMINAL_ACCOUNT_ALLOWED_SPECIES.get(account)
            for species, kg in species_kg.items():
                resolve_species_formula(species, self.registry)
                if allowed_species is not None and species not in allowed_species:
                    allowed = ", ".join(sorted(allowed_species))
                    raise AccountingError(
                        f"account {account!r} only accepts species: {allowed}; "
                        f"got {species!r}"
                    )
                tolerance_kg = self._projection_tolerance_kg(
                    account,
                    species,
                    movement_scale_kg,
                )
                if kg >= -tolerance_kg:
                    continue
                if not policy.allow_negative:
                    raise OverdraftError(
                        f"insufficient available {species!r} in normal account {account!r}: "
                        f"balance would be {kg:.12g} kg"
                    )
                limit = policy.credit_limit_kg_by_species.get(species)
                if limit is None:
                    # b-284: NOT an overdraw. The two OverdraftErrors either side
                    # of this one describe a draw that exceeded a KNOWN bound;
                    # this one says no bound was ever configured, so there is
                    # nothing to exceed. Raising it in the overdraw family made
                    # the optimizer classify a configuration gap as
                    # inventory_overdraw and prune the candidate as physically
                    # infeasible -- hiding the gap instead of reporting it.
                    #
                    # Reachable by default, not a corner: AccountPolicy.reservoir()
                    # defaults credit_limit_kg_by_species to {}, so ANY reservoir
                    # built without explicit per-species limits lands here on its
                    # first negative draw.
                    raise AccountCreditPolicyError(
                        f"reservoir account {account!r} has no credit limit "
                        f"for {species!r}; configure a credit limit for this "
                        f"species or use a normal account"
                    )
                if kg < -limit - tolerance_kg:
                    raise OverdraftError(
                        f"reservoir account {account!r} exceeded {species!r} credit: "
                        f"balance={kg:.12g} kg limit={limit:.12g} kg"
                    )

    def _validate_account_known(self, account: str) -> None:
        """Reject any account outside the allowlist when strict (opt-in).

        Scope: this guards every PUBLIC balance-writer (apply / transfer /
        move / load_external[_mol] / set_account_policy / __init__ seeding),
        all of which route through it. Direct mutation of the private
        ``self._balances`` dict bypasses it by construction; no production
        path does that (test fakes only). ``allowed_accounts is None`` =
        permissive (default), preserving legacy behaviour for ad-hoc tests.
        """
        if self._allowed_accounts is None:
            return
        name = str(account)
        if name in self._allowed_accounts:
            return
        if any(name.startswith(prefix) for prefix in self._allowed_account_prefixes):
            return
        raise AccountingError(
            f"unknown ledger account {name!r}: not in the production allowlist "
            "(typo? add to KNOWN_LEDGER_ACCOUNTS)"
        )

    def _validate_terminal_debits(
        self,
        transition: LedgerTransition,
        *,
        terminal_debit_capability: object | None = None,
    ) -> None:
        credit_accounts = {lot.account for lot in transition.credits}
        for lot in transition.debits:
            if not self.account_policy(lot.account).terminal:
                continue
            if (
                terminal_debit_capability is _C7_TERMINAL_SLAG_REWORK_CAPABILITY
                and _is_c7_terminal_slag_rework(transition, lot)
            ):
                continue
            allowed_accounts = {
                credit
                for debit, credit in TERMINAL_DEBIT_EXCEPTIONS
                if debit == lot.account
            }
            if credit_accounts and credit_accounts <= allowed_accounts:
                allowed_species = set()
                for credit_account in credit_accounts:
                    allowed_species.update(
                        TERMINAL_DEBIT_EXCEPTIONS.get(
                            (lot.account, credit_account), frozenset()
                        )
                    )
                disallowed_species = set(lot.species_kg) - allowed_species
                if disallowed_species:
                    allowed = ", ".join(sorted(allowed_species)) or "no species"
                    got = ", ".join(sorted(disallowed_species))
                    raise AccountingError(
                        f"terminal account {lot.account!r} cannot debit "
                        f"{got} in transition {transition.name!r}; "
                        f"allowed species: {allowed}"
                    )
                continue
            allowed = ", ".join(sorted(allowed_accounts)) or "no accounts"
            raise AccountingError(
                f"terminal account {lot.account!r} cannot be debited by "
                f"transition {transition.name!r}; allowed destination: {allowed}"
            )


def snapshot_atom_ledger(ledger: Any) -> Any:
    """Return an independently owned copy of every mutable ledger container."""

    snapshot = shallow_copy(ledger)
    snapshot.__dict__ = _clone_owned_ledger_state(ledger.__dict__, {})
    return snapshot


_LEDGER_IMMUTABLE_STATE_TYPES = frozenset({
    type(None), bool, int, float, complex, str, bytes,
})


def _clone_owned_ledger_state(value: Any, memo: dict[int, Any]) -> Any:
    # The snapshot owns mutable containers; immutable scalar leaves are shared
    # unchanged, so they do not need a memo lookup or entry.
    if type(value) in _LEDGER_IMMUTABLE_STATE_TYPES:
        return value
    identity = id(value)
    if identity in memo:
        return memo[identity]
    if isinstance(value, dict):
        cloned_dict: dict[Any, Any] = {}
        memo[identity] = cloned_dict
        for key, item in value.items():
            cloned_dict[key] = _clone_owned_ledger_state(item, memo)
        return cloned_dict
    if isinstance(value, list):
        cloned_list: list[Any] = []
        memo[identity] = cloned_list
        cloned_list.extend(_clone_owned_ledger_state(item, memo) for item in value)
        return cloned_list
    if isinstance(value, set):
        cloned_set: set[Any] = set()
        memo[identity] = cloned_set
        cloned_set.update(value)
        return cloned_set
    if isinstance(value, tuple):
        cloned_tuple = tuple(
            _clone_owned_ledger_state(item, memo) for item in value
        )
        memo[identity] = cloned_tuple
        return cloned_tuple
    return value


def _coerce_lots(lots: Iterable[MaterialLot]) -> tuple[MaterialLot, ...]:
    coerced: list[MaterialLot] = []
    for lot in lots:
        if not isinstance(lot, MaterialLot):
            raise AccountingError("transition lots must be MaterialLot instances")
        cleaned = lot.without_empty()
        if cleaned.species_kg:
            coerced.append(cleaned)
    return tuple(coerced)


def _coerce_account_policy(
    account: str,
    policy: AccountPolicy | Mapping[str, Any] | str | None,
) -> AccountPolicy:
    if policy is None:
        return AccountPolicy.normal(account)
    if isinstance(policy, AccountPolicy):
        if policy.account != str(account):
            raise AccountingError(
                f"policy account {policy.account!r} does not match key {str(account)!r}"
            )
        return policy
    if isinstance(policy, str):
        if policy.lower() == "normal":
            return AccountPolicy.normal(account)
        if policy.lower() == "reservoir":
            return AccountPolicy.reservoir(account)
        raise AccountingError(f"unknown account policy {policy!r}")
    if isinstance(policy, Mapping):
        data = dict(policy)
        expected_account = str(account).strip()
        embedded_account = str(data.get("account", expected_account)).strip()
        if embedded_account != expected_account:
            raise AccountingError(
                f"policy account {embedded_account!r} does not match key "
                f"{expected_account!r}"
            )
        data["account"] = expected_account
        return AccountPolicy(**data)
    raise AccountingError("account policy must be AccountPolicy, mapping, string, or None")


def _sum_lot_atom_moles(
    lots: Iterable[MaterialLot], registry: Mapping[str, Any] | None
) -> dict[str, float]:
    atoms: defaultdict[str, float] = defaultdict(float)
    for lot in lots:
        for element, moles in lot.atom_moles(registry).items():
            atoms[element] += moles
    return dict(sorted(atoms.items()))


def _signed_atom_moles_from_species_mol(
    species_mol: Mapping[str, float], registry: Mapping[str, Any] | None
) -> dict[str, float]:
    atoms: defaultdict[str, float] = defaultdict(float)
    for species, mol in species_mol.items():
        formula = resolve_species_formula(species, registry)
        for element, count in formula.elements.items():
            atoms[element] += float(mol) * count
    return dict(sorted((element, value) for element, value in atoms.items() if value != 0.0))


_KEEP_MATERIAL_ORIGIN = object()


def _require_material_origin(value: str | None) -> str:
    if value is None or not str(value).strip():
        raise MaterialOriginError(
            "external material load requires material_origin='feedstock' or 'reagent'"
        )
    origin = str(value).strip()
    if origin not in MATERIAL_ORIGINS:
        raise MaterialOriginError(
            f"external material origin must be one of {sorted(MATERIAL_ORIGINS)}, "
            f"got {origin!r}"
        )
    return origin


def _lot_with_origin_atoms(
    lot: MaterialLot,
    origin_atom_moles: Mapping[str, Mapping[str, float]],
    attribution_methods: Mapping[str, str],
    *,
    material_origin: str | None | object = _KEEP_MATERIAL_ORIGIN,
) -> MaterialLot:
    return MaterialLot(
        account=lot.account,
        species_kg=lot.species_kg,
        source=lot.source,
        meta=lot.meta,
        material_origin=(
            lot.material_origin
            if material_origin is _KEEP_MATERIAL_ORIGIN
            else material_origin
        ),
        origin_atom_moles=origin_atom_moles,
        attribution_method_by_element=attribution_methods,
    )


def _uniform_material_origin(
    physical_atoms: Mapping[str, float],
    origin_atom_moles: Mapping[str, Mapping[str, float]],
    unresolved_atoms: Mapping[str, float],
) -> str | None:
    candidate: str | None = None
    for element, physical in physical_atoms.items():
        if float(unresolved_atoms.get(str(element), 0.0)) > 0.0:
            return None
        carriers = [
            origin
            for origin, elements in origin_atom_moles.items()
            if float(elements.get(str(element), 0.0)) > 0.0
        ]
        if len(carriers) != 1:
            return None
        origin = carriers[0]
        if not math.isclose(
            float(origin_atom_moles[origin].get(str(element), 0.0)),
            float(physical),
            rel_tol=1.0e-9,
            abs_tol=1.0e-12,
        ):
            return None
        if candidate is None:
            candidate = origin
        elif candidate != origin:
            return None
    return candidate


def _copy_origin_balances(
    balances: Mapping[str, Mapping[str, Mapping[str, float]]],
) -> dict[str, dict[str, dict[str, float]]]:
    return {
        str(account): {
            str(element): {
                str(origin): float(amount)
                for origin, amount in origins.items()
            }
            for element, origins in elements.items()
        }
        for account, elements in balances.items()
    }


def _element_atom_moles_from_species_mol(
    species_mol: Mapping[str, float],
    registry: Mapping[str, Any],
) -> dict[str, float]:
    atoms: defaultdict[str, float] = defaultdict(float)
    for species, amount in species_mol.items():
        formula = resolve_species_formula(str(species), registry)
        for element, atom_moles in formula.atom_moles(float(amount)).items():
            atoms[str(element)] += float(atom_moles)
    return dict(atoms)


def _lot_unattributed_atom_moles(
    lot: MaterialLot,
    registry: Mapping[str, Any],
) -> dict[str, float]:
    known_by_element: defaultdict[str, float] = defaultdict(float)
    for elements in lot.origin_atom_moles.values():
        _merge_element_amounts(known_by_element, elements)
    return {
        str(element): amount
        for element, physical in lot.atom_moles_for(registry).items()
        if (
            amount := max(
                0.0,
                float(physical) - known_by_element.get(str(element), 0.0),
            )
        )
        > 0.0
    }


def _project_origin_unattributed_debt(
    transition: LedgerTransition,
    current: Mapping[str, Mapping[str, float]],
    registry: Mapping[str, Any],
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    projected = _copy_balances(current)
    transition_debt: defaultdict[str, float] = defaultdict(float)
    newly_unattributed: defaultdict[str, float] = defaultdict(float)
    for lot in transition.debits:
        account = str(lot.account)
        for element, amount in _lot_unattributed_atom_moles(
            lot,
            registry,
        ).items():
            available = float(projected.get(account, {}).get(element, 0.0))
            backed = min(amount, available)
            remaining = available - backed
            if remaining > 0.0:
                projected.setdefault(account, {})[element] = remaining
            else:
                projected.get(account, {}).pop(element, None)
                if not projected.get(account, {}):
                    projected.pop(account, None)
            newly_unattributed[element] += amount - backed
            transition_debt[element] += amount

    for lot in transition.credits:
        account = str(lot.account)
        for element, amount in _lot_unattributed_atom_moles(
            lot,
            registry,
        ).items():
            transferred = min(amount, transition_debt.get(element, 0.0))
            transition_debt[element] -= transferred
            newly_unattributed[element] += amount - transferred
            projected.setdefault(account, {})[element] = (
                float(projected.get(account, {}).get(element, 0.0))
                + amount
            )

    return (
        projected,
        {
            str(element): amount
            for element, amount in newly_unattributed.items()
            if amount > 0.0
        },
    )


def _merge_element_amounts(
    destination: dict[str, float] | defaultdict[str, float],
    source: Mapping[str, float],
) -> None:
    for element, amount in source.items():
        destination[str(element)] = (
            float(destination.get(str(element), 0.0)) + float(amount)
        )


def _set_origin_balance(
    balances: dict[str, dict[str, dict[str, float]]],
    account: str,
    element: str,
    origin: str,
    amount: float,
    tolerance: float,
) -> None:
    if amount <= tolerance:
        origins = balances.get(account, {}).get(element, {})
        origins.pop(origin, None)
        if not origins:
            balances.get(account, {}).pop(element, None)
        if not balances.get(account, {}):
            balances.pop(account, None)
        return
    balances.setdefault(account, {}).setdefault(element, {})[origin] = amount


def _set_element_balance(
    balances: dict[str, dict[str, float]],
    account: str,
    element: str,
    amount: float,
    tolerance: float,
) -> None:
    if amount <= tolerance:
        balances.get(account, {}).pop(element, None)
        if not balances.get(account, {}):
            balances.pop(account, None)
        return
    balances.setdefault(account, {})[element] = amount


def _clean_origin_method_if_empty(
    methods: dict[str, dict[str, str]],
    origins: Mapping[str, Mapping[str, Mapping[str, float]]],
    unresolved: Mapping[str, Mapping[str, float]],
    account: str,
    element: str,
    tolerance: float,
) -> None:
    known = math.fsum(origins.get(account, {}).get(element, {}).values())
    unknown = float(unresolved.get(account, {}).get(element, 0.0))
    if known > tolerance or unknown > tolerance:
        return
    methods.get(account, {}).pop(element, None)
    if not methods.get(account, {}):
        methods.pop(account, None)


def _reconcile_origin_projection(
    origins: dict[str, dict[str, dict[str, float]]],
    unresolved: dict[str, dict[str, float]],
    methods: dict[str, dict[str, str]],
    physical_species_mol: Mapping[str, Mapping[str, float]],
    registry: Mapping[str, Any],
    *,
    skip_negative_accounts: set[str] | frozenset[str] = frozenset(),
) -> None:
    # ★ SORTED, and the sort is load-bearing rather than cosmetic (b-302).
    # This function mutates the projection dicts IN PLACE before they are
    # committed, and it writes through _set_element_balance /
    # _set_origin_balance, which pop dead keys and setdefault-append new ones
    # in whatever order this loop yields. A bare set of element/account
    # STRINGS iterates in hash order: stable within a process, variable
    # across processes. Every other insertion path into these dicts is
    # already sorted (MaterialLot.atom_moles_for does dict(sorted(...))), so
    # this was the single unordered writer, and it made the serialised
    # yield_disposition non-reproducible run to run -- two elements in one
    # account admit two orderings, which is exactly the bistable digest
    # observed.
    #
    # VALUES WERE NEVER AT RISK: each element's reconcile math is an fsum
    # over its own origins with a per-element scale, independent of iteration
    # order, which is why two captured documents were value-identical across
    # both orderings. This fixes SERIALISATION determinism, not arithmetic.
    #
    # Sorting here rather than passing sort_keys=True at the one test that
    # digests the artifact is deliberate: it makes every present and future
    # consumer deterministic -- artifact diffs, run stores, precompute
    # comparisons -- instead of greening a single assertion.
    accounts = sorted(set(physical_species_mol) | set(origins) | set(unresolved))
    for account in accounts:
        physical_atoms = _signed_atom_moles_from_species_mol(
            physical_species_mol.get(account, {}),
            registry,
        )
        if account in skip_negative_accounts and any(
            amount < 0.0 for amount in physical_atoms.values()
        ):
            continue
        elements = sorted(
            set(physical_atoms)
            | set(origins.get(account, {}))
            | set(unresolved.get(account, {}))
        )
        for element in elements:
            # Ferry V / V1-S13 R2: compare signed physical to tracked before
            # flooring. Do not invent unresolved origin when tracked is empty,
            # and do not silently floor large negative physical away.
            physical_raw = float(physical_atoms.get(element, 0.0))
            origin_amounts = origins.get(account, {}).get(element, {})
            unknown = max(
                0.0,
                float(unresolved.get(account, {}).get(element, 0.0)),
            )
            tracked_total = math.fsum(origin_amounts.values()) + unknown
            # Compare signed physical to tracked before any floor. Absolute
            # dust band matches DEFAULT_ATOM_TOLERANCE_MOL so within-tolerance
            # species overdraft residue does not look like a real negative
            # inventory; larger negatives still refuse.
            drift_tol = max(
                _origin_atom_tolerance(max(abs(physical_raw), abs(tracked_total))),
                DEFAULT_ATOM_TOLERANCE_MOL,
            )
            if physical_raw < -drift_tol:
                raise OriginUnresolvedError(
                    f"origin projection refuse negative physical for "
                    f"{account}.{element}: physical={physical_raw:.12g} "
                    f"tracked={tracked_total:.12g} mol-atoms"
                )
            physical = max(0.0, physical_raw)
            if tracked_total <= 0.0:
                if physical > drift_tol:
                    raise OriginUnresolvedError(
                        f"origin projection invent refused for "
                        f"{account}.{element}: physical={physical:.12g} "
                        f"with no tracked origin (refuse minting unresolved)"
                    )
                _set_element_balance(
                    unresolved,
                    account,
                    element,
                    0.0,
                    0.0,
                )
                continue
            # Numerical reconciliation scales typed buckets together; it never
            # invents one origin as the complement of another. Invent-from-
            # empty is refused above; scale redistributes already-tracked mass
            # onto the physical total. Independent bucket multiplications can
            # leave one floating-point residue, so close it on the largest
            # existing bucket. Units are mol-atoms; the shared closer refuses
            # residue larger than 5e-14 of this total.
            scale = physical / tracked_total
            scaled_buckets = {
                str(origin): max(0.0, float(amount) * scale)
                for origin, amount in origin_amounts.items()
            }
            scaled_buckets["unresolved"] = unknown * scale
            scaled_buckets = _close_largest_bucket_residue(
                scaled_buckets, physical
            )
            for origin in tuple(origin_amounts):
                _set_origin_balance(
                    origins,
                    account,
                    element,
                    origin,
                    float(scaled_buckets.get(origin, 0.0)),
                    0.0,
                )
            _set_element_balance(
                unresolved,
                account,
                element,
                float(scaled_buckets.get("unresolved", 0.0)),
                0.0,
            )
            _clean_origin_method_if_empty(
                methods,
                origins,
                unresolved,
                account,
                element,
                0.0,
            )


def _assert_origin_projection_invariant(
    transition_name: str,
    physical_species_mol: Mapping[str, Mapping[str, float]],
    origins: Mapping[str, Mapping[str, Mapping[str, float]]],
    unresolved: Mapping[str, Mapping[str, float]],
    registry: Mapping[str, Any],
    gross_atom_moles_by_account_element: Mapping[tuple[str, str], float],
) -> None:
    """Refuse a raw transition projection whose origin book misses stock."""
    accounts = sorted(
        set(physical_species_mol) | set(origins) | set(unresolved)
    )
    for account in accounts:
        physical = _signed_atom_moles_from_species_mol(
            physical_species_mol.get(account, {}), registry
        )
        account_origins = origins.get(account, {})
        account_unresolved = unresolved.get(account, {})
        elements = sorted(
            set(physical) | set(account_origins) | set(account_unresolved)
        )
        for element in elements:
            physical_total = float(physical.get(element, 0.0))
            tracked_total = math.fsum((
                *(
                    float(amount)
                    for amount in account_origins.get(element, {}).values()
                ),
                float(account_unresolved.get(element, 0.0)),
            ))
            # This invariant checks the aggregate account+element book, so
            # its same-commit scale includes every species feeding that pool.
            # Species books are reconciled above against their own species
            # gross flow, so sibling species cannot widen those checks.
            gross_scale = float(
                gross_atom_moles_by_account_element.get(
                    (account, element), 0.0
                )
            )
            if not _origin_close_enough(
                physical_total, tracked_total, gross_scale=gross_scale
            ):
                raise OriginUnresolvedError(
                    "origin invariant failed after transition "
                    f"{transition_name!r}: account={account}, "
                    f"element={element}, physical={physical_total:.17g}, "
                    f"tracked={tracked_total:.17g}, "
                    "gross_element_atoms="
                    f"{float(gross_atom_moles_by_account_element.get((account, element), 0.0)):.17g}, "
                    f"difference={physical_total - tracked_total:.17g} mol-atoms"
                )


def _transition_gross_atom_moles(
    transition: LedgerTransition,
    registry: Mapping[str, Any] | None,
) -> dict[tuple[str, str], float]:
    """Sum absolute same-commit atom flow per account and element."""
    terms: defaultdict[tuple[str, str], list[float]] = defaultdict(list)
    for lot in (*transition.debits, *transition.credits):
        account = str(lot.account)
        for element, amount in lot.atom_moles_for(registry).items():
            if float(amount) != 0.0:
                terms[(account, str(element))].append(abs(float(amount)))
    return {key: math.fsum(values) for key, values in terms.items()}


def _lot_gross_species_atom_moles(
    lot: MaterialLot,
    registry: Mapping[str, Any] | None,
) -> dict[tuple[str, str, str], float]:
    """Return one lot's absolute element flow per account and species."""
    result: dict[tuple[str, str, str], float] = {}
    account = str(lot.account)
    for species, species_mol in lot.species_moles_for(registry).items():
        formula = resolve_species_formula(species, registry)
        for element, coefficient in formula.elements.items():
            amount = abs(float(species_mol) * float(coefficient))
            if amount > 0.0:
                result[(account, str(species), str(element))] = amount
    return result


def _transition_gross_species_atom_moles(
    transition: LedgerTransition,
    registry: Mapping[str, Any] | None,
) -> dict[tuple[str, str, str], float]:
    """Sum absolute same-commit flow per account, species, and element.

    Premise: a species-book check is produced only by that species' lots in
    this commit. Algebra sums abs(n_species * nu_element) over its debit and
    credit lots; units are mol element-atoms. Limit: sibling species and past
    commits cannot enlarge this reference scale.
    """
    terms: defaultdict[tuple[str, str, str], list[float]] = defaultdict(list)
    for lot in (*transition.debits, *transition.credits):
        for key, amount in _lot_gross_species_atom_moles(lot, registry).items():
            terms[key].append(amount)
    return {key: math.fsum(values) for key, values in terms.items()}


def _copy_balances(balances: Mapping[str, Mapping[str, float]]) -> dict[str, dict[str, float]]:
    return {account: dict(species) for account, species in balances.items()}


def _apply_lot(
    balances: dict[str, dict[str, float]],
    lot: MaterialLot,
    *,
    sign: float,
    tolerance_kg: float,
    registry: Mapping[str, Any] | None,
) -> None:
    account_balances = balances.setdefault(lot.account, {})
    for species, mol in lot.species_moles_for(registry).items():
        current = account_balances.get(species, 0.0)
        value = current + sign * mol
        account_balances[species] = value
    # Premise: every signed balance change has its counterpart transition lot.
    # Algebra: retaining value=current+sign*mol preserves that closure exactly;
    # dropping even a relative-tolerance residue would remove mol with no
    # counterpart and accumulate across hours. Units are mol species. Limit:
    # only an exact zero is pruned below; overdrafts remain signed and visible.
    balances[lot.account] = {
        species: mol
        for species, mol in sorted(account_balances.items())
        if mol != 0.0
    }


def _clean_species_kg(species_kg: Mapping[str, float]) -> dict[str, float]:
    lot = MaterialLot("initial_balances", species_kg)
    return dict(lot.without_empty().species_kg)


def _clean_species_mol(
    species_mol: Mapping[str, float],
    registry: Mapping[str, Any] | None,
    *,
    tolerance_kg: float,
) -> dict[str, float]:
    cleaned: dict[str, float] = {}
    for species, mol in species_mol.items():
        name = str(species)
        value = float(mol)
        if not math.isfinite(value):
            raise AccountingError(f"balance for species {name!r} must be finite")
        if _species_mol_abs_kg(name, value, registry) > tolerance_kg:
            cleaned[name] = value
    return dict(sorted(cleaned.items()))


def _species_kg_to_mol(
    species_kg: Mapping[str, float],
    registry: Mapping[str, Any] | None,
    *,
    tolerance_kg: float,
) -> dict[str, float]:
    converted: dict[str, float] = {}
    for species, kg in species_kg.items():
        name = str(species)
        value = float(kg)
        if not math.isfinite(value):
            raise AccountingError(f"balance for species {name!r} must be finite")
        if abs(value) <= tolerance_kg:
            continue
        converted[name] = _species_moles_from_kg(name, value, registry)
    return dict(sorted(converted.items()))


def _species_mol_to_kg(
    species_mol: Mapping[str, float],
    registry: Mapping[str, Any] | None,
    *,
    tolerance_kg: float = 0.0,
) -> dict[str, float]:
    converted: dict[str, float] = {}
    for species, mol in species_mol.items():
        name = str(species)
        value = float(mol)
        if not math.isfinite(value):
            raise AccountingError(f"balance for species {name!r} must be finite")
        kg = _species_mol_to_kg_value(name, value, registry)
        if abs(kg) > tolerance_kg:
            converted[name] = kg
    return dict(sorted(converted.items()))


def _species_mol_abs_kg(
    species: str, species_mol: float, registry: Mapping[str, Any] | None
) -> float:
    return abs(_species_mol_to_kg_value(species, species_mol, registry))


def _species_mol_to_kg_value(
    species: str, species_mol: float, registry: Mapping[str, Any] | None
) -> float:
    formula = resolve_species_formula(str(species), registry)
    amount = float(species_mol)
    kg = amount * formula.molar_mass_kg_per_mol()
    if amount != 0.0 and kg == 0.0:
        raise AccountingError(
            f"nonzero amount for species {species!r} underflows during mol-to-kg conversion"
        )
    return kg


def _lot_report(lot: MaterialLot) -> dict[str, Any]:
    return {
        "account": lot.account,
        "species_kg": dict(lot.species_kg),
        "species_mol": _thaw_report_value(lot.meta.get("species_mol", {})),
        "source": lot.source,
        "meta": _thaw_report_value(lot.meta),
        "material_origin": lot.material_origin,
        "origin_atom_moles": _thaw_report_value(lot.origin_atom_moles),
        "attribution_method_by_element": _thaw_report_value(
            lot.attribution_method_by_element
        ),
    }


def _thaw_report_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_report_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_report_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_thaw_report_value(item) for item in sorted(value, key=repr)]
    return value


def _is_terminal_account(account: str) -> bool:
    return str(account).startswith("terminal.") or str(account) == "vent"


def _finite_nonnegative_tolerance(name: str, value: float) -> float:
    tolerance = float(value)
    if not math.isfinite(tolerance) or tolerance < 0.0:
        raise AccountingError(f"{name} must be finite and non-negative")
    return tolerance


def _is_c7_terminal_slag_rework(
    transition: LedgerTransition,
    debit_lot: MaterialLot,
) -> bool:
    if debit_lot.account != "terminal.slag":
        return False
    if not transition.name.startswith(C7_TERMINAL_SLAG_DEBIT_PREFIXES):
        return False
    if set(debit_lot.species_kg) != {"CaO"}:
        return False

    debit_accounts = {lot.account for lot in transition.debits}
    if not debit_accounts <= {
        "process.cleaned_melt",
        "process.metal_phase",
        "process.c7_al_credit",
        "terminal.slag",
    }:
        return False

    credit_species: defaultdict[str, set[str]] = defaultdict(set)
    for lot in transition.credits:
        credit_species[lot.account].update(lot.species_kg)
    expected_slag_species = (
        {"Ca3Al2O6"}
        if transition.name.startswith("ca_aluminothermic_c3a_")
        else {"Ca12Al14O33"}
    )
    # C7 reworks CaO already classified as slag: Ca leaves through overhead
    # while the residual Al-Ca-O product returns to the same terminal bucket.
    return dict(credit_species) == {
        "process.overhead_gas": {"Ca"},
        "terminal.slag": expected_slag_species,
    }


def _origin_close_enough(
    left: float,
    right: float,
    *,
    gross_scale: float = 0.0,
) -> bool:
    # Premise: a book mismatch can be bounded by either the represented stock
    # or arithmetic performed in this commit. Algebra uses 5e-14 times
    # max(|physical|, |tracked|, G), where G is the caller's book-scoped gross
    # flow (account+element for a pool, account+species+element for a species
    # book). Units are mol-atoms. Limit: prior transitions, sibling species,
    # and an absolute floor do not widen the gate.
    # Receipt sanity: condense_AlO debited 2.5908587621974084e-8 kg AlO,
    # which is 6.02798115755904e-7 mol Al; the 4.49415309969838e-12 mol
    # residue therefore has a >=1.34e5:1 gross/residual ratio. Its 1.25e-24 mol
    # origin gap is below the minimum 3.01e-20 mol bound from this unchanged gate.
    scale = max(
        abs(float(left)),
        abs(float(right)),
        abs(float(gross_scale)),
    )
    return abs(float(left) - float(right)) <= (
        scale * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
    )


def _is_full_origin_withdrawal(
    requested: float,
    available: float,
    *,
    gross_scale: float = 0.0,
) -> bool:
    """Treat only exact or slight overdraws as full provenance withdrawals."""
    # Premise: a small underdraw leaves real canonical inventory. Algebra:
    # request < available therefore uses the pro-rata allocator even when
    # |available-request| is small; request >= available may absorb only an
    # overdraw within 5e-14*max(request, available, gross). Units are
    # mol-atoms, and gross remains scoped to this book and commit.
    # Limit: overdraws
    # beyond the existing relative gate still refuse, and positive remainders
    # retain every pre-debit origin share.
    return requested >= available and _origin_close_enough(
        requested, available, gross_scale=gross_scale
    )


def _close_enough(left: float, right: float, absolute: float, relative: float) -> bool:
    # Premise: physical checks already provide an absolute tolerance where
    # instrument/solver uncertainty is allowed. Algebra uses relative scaling
    # by the compared values; units are inherited from left/right. Limits:
    # removing max(..., 1) prevents a 1e-9 relative tolerance from becoming an
    # unintended 1e-9 mol absolute allowance for sub-mol balances.
    return abs(left - right) <= max(
        float(absolute),
        float(relative) * max(abs(left), abs(right)),
    )


def _atom_tolerance_for_element(
    element: str, configured_mol: float, mass_tolerance_kg: float
) -> float:
    configured = max(0.0, float(configured_mol))
    atomic_weight_g_mol = ATOMIC_WEIGHTS_G_PER_MOL.get(str(element))
    if atomic_weight_g_mol is None or atomic_weight_g_mol <= 0.0:
        return configured
    mass_limited_mol = float(mass_tolerance_kg) / (atomic_weight_g_mol / 1000.0)
    return min(configured, mass_limited_mol)


def _origin_atom_tolerance(amount: float) -> float:
    return abs(float(amount)) * 5.0e-14
