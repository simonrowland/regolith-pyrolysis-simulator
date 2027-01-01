"""Atom-conserving ledger primitives."""

from __future__ import annotations

import math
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
    UnbalancedTransitionError,
)
from simulator.accounting.allocation import (
    scale_weighted_parts,
)
from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL, resolve_species_formula
from simulator.accounting.lots import (
    MATERIAL_ORIGINS,
    POOL_WITHDRAWAL_RELATIVE_TOLERANCE,
    MaterialLot,
    _is_full_stock_kg_request,
    _species_moles_from_kg,
)
from simulator.account_ids import (
    ALKALI_CARTRIDGE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    CROWN_ACCOUNT,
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
_ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS = frozenset({
    "process.cleaned_melt",
    "reservoir.fo2_buffer",
})
_CONDENSATION_ACCOUNT = "process.condensation_train"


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
    CROWN_ACCOUNT,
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

    # Tests switch this on to check every share vector after each commit.
    _check_origin_invariant = False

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
        # Well-mixed pool composition is the state; atom amounts are always
        # projected from the physical stock. Shape is account -> element ->
        # origin for melt/buffer and account -> element -> species -> origin
        # for every other account. Condensation vectors use (origin, campaign)
        # cells so both readouts come from one joint composition.
        self._origin_shares: dict[str, dict[str, dict[str, float]]] = {}
        self._species_origin_shares: dict[
            str, dict[str, dict[str, dict[Any, float]]]
        ] = {}
        self._initial_cleaned_melt_non_reagent_element_moles: dict[
            str, float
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
            account_name = str(account)
            ordinary_species = {
                str(species): float(amount)
                for species, amount in species_mol.items()
                if not self._is_authorized_reagent_credit(
                    account_name, str(species)
                )
            }
            ordinary_atoms = _element_atom_moles_from_species_mol(
                ordinary_species,
                self.registry,
            )
            if account_name == "process.cleaned_melt":
                self._initial_cleaned_melt_non_reagent_element_moles.update(
                    ordinary_atoms
                )
            for species, amount in species_mol.items():
                species_name = str(species)
                if not self._is_authorized_reagent_credit(
                    account_name, species_name
                ):
                    continue
                formula = resolve_species_formula(species_name, self.registry)
                for element in formula.elements:
                    if self._species_element_moles(
                        species_name, float(amount), str(element)
                    ) != 0.0:
                        self._origin_attribution_methods.setdefault(
                            account_name, {}
                        )[str(element)] = "tracked"
            if account_name in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                self._origin_shares[account_name] = {
                    element: {"unresolved": 1.0}
                    for element in ordinary_atoms
                }
            else:
                for species, amount in ordinary_species.items():
                    formula = resolve_species_formula(species, self.registry)
                    for element in formula.elements:
                        species_atoms = self._species_element_moles(
                            str(species), float(amount), str(element)
                        )
                        if species_atoms != 0.0:
                            self._species_origin_shares.setdefault(
                                account_name, {}
                            ).setdefault(str(element), {})[str(species)] = {
                                (
                                    ("unresolved", "main_sequence")
                                    if account_name == _CONDENSATION_ACCOUNT
                                    else "unresolved"
                                ): 1.0
                            }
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

    def _species_origin_share_marginal(
        self,
        account: str,
        element: str,
        species: str,
        *,
        share_book: Mapping[
            str, Mapping[str, Mapping[str, Mapping[Any, float]]]
        ] | None = None,
    ) -> dict[str, float]:
        book = self._species_origin_shares if share_book is None else share_book
        stored = (
            book.get(str(account), {})
            .get(str(element), {})
            .get(str(species), {})
        )
        if str(account) != _CONDENSATION_ACCOUNT:
            return {str(origin): float(share) for origin, share in stored.items()}
        marginal: defaultdict[str, float] = defaultdict(float)
        for cell, share in stored.items():
            if not isinstance(cell, tuple) or len(cell) != 2:
                raise OriginUnresolvedError(
                    "condensation share vector is missing its origin/campaign cell: "
                    f"{account}.{species}.{element}"
                )
            origin, _campaign = cell
            marginal[str(origin)] += float(share)
        return dict(marginal)

    def origin_atom_moles_by_account(
        self,
        account: str | None = None,
    ) -> dict[str, dict[str, dict[str, float]]]:
        """Tracked origin atoms, for one account when it is named."""
        only = account
        origins: dict[str, dict[str, dict[str, float]]] = {}
        species_origins: dict[
            str, dict[str, dict[str, dict[str, float]]]
        ] = {}
        for account, elements in _account_rows(self._species_origin_shares, only):
            for element, species_shares in elements.items():
                for species, shares in species_shares.items():
                    stock = self._species_element_moles(
                        species,
                        float(self._balances.get(account, {}).get(species, 0.0)),
                        element,
                    )
                    shares = self._species_origin_share_marginal(
                        account, element, species
                    )
                    origins_ordered = sorted(shares)
                    amounts = scale_weighted_parts(
                        stock,
                        [float(shares[origin]) for origin in origins_ordered],
                    )
                    for origin, amount in zip(origins_ordered, amounts):
                        if amount <= 0.0:
                            continue
                        if origin != "unresolved":
                            species_origins.setdefault(account, {}).setdefault(
                                element, {}
                            ).setdefault(species, {})[origin] = amount
        for account, elements in _account_rows(self._origin_shares, only):
            physical = _signed_atom_moles_from_species_mol(
                self._balances.get(account, {}), self.registry
            )
            for element, shares in elements.items():
                stock = max(0.0, float(physical.get(element, 0.0)))
                origins_ordered = sorted(shares)
                amounts = scale_weighted_parts(
                    stock,
                    [float(shares[origin]) for origin in origins_ordered],
                )
                for origin, amount in zip(origins_ordered, amounts):
                    if amount <= 0.0:
                        continue
                    if origin != "unresolved":
                        origins.setdefault(account, {}).setdefault(element, {})[
                            origin
                        ] = amount
        for account, species_mol in _account_rows(self._balances, only):
            for species, amount in species_mol.items():
                if not self._is_authorized_reagent_credit(
                    str(account), str(species)
                ):
                    continue
                formula = resolve_species_formula(str(species), self.registry)
                for element, coefficient in formula.elements.items():
                    reagent_atoms = float(amount) * float(coefficient)
                    if reagent_atoms != 0.0:
                        target = origins.setdefault(str(account), {}).setdefault(
                            str(element), {}
                        )
                        target["reagent"] = target.get("reagent", 0.0) + reagent_atoms
        for account, elements in species_origins.items():
            for element, by_species in elements.items():
                target = origins.setdefault(account, {}).setdefault(element, {})
                for by_origin in by_species.values():
                    for origin, amount in by_origin.items():
                        target[origin] = target.get(origin, 0.0) + amount
        return origins

    def unresolved_origin_atom_moles_by_account(
        self,
        account: str | None = None,
    ) -> dict[str, dict[str, float]]:
        """Atoms of unresolved origin, for one account when it is named."""
        only = account
        result: dict[str, dict[str, float]] = {}
        for account, elements in _account_rows(self._species_origin_shares, only):
            for element, species_shares in elements.items():
                unresolved_parts: list[float] = []
                for species in species_shares:
                    stock = self._species_element_moles(
                        species,
                        float(self._balances.get(account, {}).get(species, 0.0)),
                        element,
                    )
                    shares = self._species_origin_share_marginal(
                        account, element, species
                    )
                    origins_ordered = sorted(shares)
                    amounts = scale_weighted_parts(
                        stock,
                        [float(shares[origin]) for origin in origins_ordered],
                    )
                    unresolved_parts.append(
                        amounts[origins_ordered.index("unresolved")]
                        if "unresolved" in origins_ordered else 0.0
                    )
                unresolved = math.fsum(unresolved_parts)
                if unresolved > 0.0:
                    result.setdefault(account, {})[element] = unresolved
        for account, elements in _account_rows(self._origin_shares, only):
            physical = _signed_atom_moles_from_species_mol(
                self._balances.get(account, {}), self.registry
            )
            for element, shares in elements.items():
                origins_ordered = sorted(shares)
                amounts = scale_weighted_parts(
                    max(0.0, float(physical.get(element, 0.0))),
                    [float(shares[origin]) for origin in origins_ordered],
                )
                unresolved = (
                    amounts[origins_ordered.index("unresolved")]
                    if "unresolved" in origins_ordered else 0.0
                )
                if unresolved > 0.0:
                    result.setdefault(account, {})[element] = unresolved
        return result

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
        for account, species_mol in self._initial_balances.items():
            ordinary_species = {
                species: amount
                for species, amount in species_mol.items()
                if not self._is_authorized_reagent_credit(account, species)
            }
            _merge_element_amounts(
                result,
                _element_atom_moles_from_species_mol(
                    ordinary_species,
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
        totals: defaultdict[str, float] = defaultdict(float)
        for elements in self.unresolved_origin_atom_moles_by_account().values():
            _merge_element_amounts(totals, elements)
        return dict(totals)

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
        self._validate_reagent_credit_load(
            str(account), lot.species_moles_for(self.registry), origin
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
        balances_before = self._balances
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
        self._credit_origin_lot(lot, balances_before=balances_before)
        self._record_initial_cleaned_melt_load(lot)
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
        self._validate_reagent_credit_load(str(account), species_mol, origin)
        atoms = lot.atom_moles_for(self.registry)
        lot = _lot_with_origin_atoms(
            lot,
            {origin: atoms},
            {element: "tracked" for element in atoms},
            material_origin=origin,
        )
        lot.total_mass_kg(self.registry)
        projected = _copy_balances(self._balances)
        balances_before = self._balances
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
        self._credit_origin_lot(lot, balances_before=balances_before)
        self._record_initial_cleaned_melt_load(lot)
        self._record_gross_lot("inputs", lot)
        _merge_element_amounts(
            self._external_origin_atom_moles[origin],
            atoms,
        )
        return lot

    def _record_initial_cleaned_melt_load(self, lot: MaterialLot) -> None:
        if (
            str(lot.account) != "process.cleaned_melt"
            or self._transitions
        ):
            return
        atoms = lot.atom_moles_for(self.registry)
        for element, amount in atoms.items():
            self._initial_cleaned_melt_non_reagent_element_moles.setdefault(
                str(element), 0.0
            )
            if str(lot.material_origin) != "reagent":
                self._initial_cleaned_melt_non_reagent_element_moles[
                    str(element)
                ] += float(amount)

    def _record_initial_cleaned_melt_denominator(self) -> None:
        """Capture non-reagent cleaned-melt atoms after the initial Stage 0."""
        account = "process.cleaned_melt"
        physical = _element_atom_moles_from_species_mol(
            self._balances.get(account, {}),
            self.registry,
        )
        for reagent_account, species_mol in self._balances.items():
            for species, amount in species_mol.items():
                if not self._is_authorized_reagent_credit(
                    str(reagent_account), str(species)
                ):
                    continue
                for element in resolve_species_formula(
                    str(species), self.registry
                ).elements:
                    physical.setdefault(str(element), 0.0)
        typed = self.origin_atom_moles_by_account(account).get(account, {})
        unresolved = self.unresolved_origin_atom_moles_by_account(account).get(
            account, {}
        )
        self._initial_cleaned_melt_non_reagent_element_moles = {
            element: math.fsum((
                float(typed.get(element, {}).get("feedstock", 0.0)),
                float(unresolved.get(element, 0.0)),
            ))
            for element in physical
        }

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
        transition = self._canonicalize_full_stock_identity(transition)
        transition = self._snap_rounded_full_stock_debits(transition)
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
        # Check physical account policy before provenance allocation. An
        # ordinary overdraft is an OverdraftError from the account policy;
        # origin enrichment only annotates lots, so this physical projection
        # is committed after share attribution succeeds.
        projected = self.project(transition)
        self._validate_account_policies(projected, movement_scale)
        (
            transition,
            projected_origin_methods,
            projected_external_origin_atoms,
            projected_origin_shares,
            projected_species_origin_shares,
        ) = self._project_origin_transition(transition)
        _prune_zero_origin_share_vectors(
            projected,
            projected_origin_shares,
            projected_species_origin_shares,
            self.registry,
        )
        if self._check_origin_invariant:
            _assert_origin_share_invariant(
                transition.name,
                projected,
                projected_origin_shares,
                projected_species_origin_shares,
                self.registry,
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
        self._origin_attribution_methods = projected_origin_methods
        self._external_origin_atom_moles = projected_external_origin_atoms
        self._origin_shares = projected_origin_shares
        self._species_origin_shares = projected_species_origin_shares
        for lot in transition.debits:
            self._record_gross_lot("withdrawals", lot)
        for lot in transition.credits:
            self._record_gross_lot("inputs", lot)
        self._transitions.append(transition)
        if _terminal_debit_capability is _C7_TERMINAL_SLAG_REWORK_CAPABILITY:
            self._terminal_debit_authorized_transition_ids.add(id(transition))
        return transition

    def _snap_rounded_full_stock_debits(
        self,
        transition: LedgerTransition,
    ) -> LedgerTransition:
        """Let a reaction use up a stock that rounding overdraws.

        Premise: a full conversion such as 2 NaCl -> Na2Cl2 converts its
        stock kg -> mol -> kg, and a few of these roundings can ask for more
        than is stored: 26.287038277970645 of 26.287038277970638 mol, 2.7e-16
        relative. Algebra: within 5e-14 of the stock the debit becomes the
        stock itself; the credits stay. Units: mol. The atoms gained are at
        most 5e-14 of this stock, the limit for pool withdrawals, far below
        the 5e-12 % closure gate of a batch. Anything larger is an overdraft.
        """
        requested: dict[tuple[str, str], list[tuple[int, float]]] = {}
        for index, lot in enumerate(transition.debits):
            for species, mol in lot.species_moles_for(self.registry).items():
                requested.setdefault((str(lot.account), str(species)), []).append(
                    (index, float(mol))
                )
        snapped: dict[int, dict[str, float]] = {}
        for (account, species), parts in requested.items():
            stored = float(self._balances.get(account, {}).get(species, 0.0))
            excess = math.fsum(mol for _index, mol in parts) - stored
            if (
                stored <= 0.0
                or not 0.0 < excess <= POOL_WITHDRAWAL_RELATIVE_TOLERANCE * stored
                or self.account_policy(account).allow_negative
            ):
                continue
            amounts = scale_weighted_parts(stored, [mol for _index, mol in parts])
            # project() subtracts fsum(parts); the parts may sum 1 ulp high.
            largest = max(range(len(amounts)), key=amounts.__getitem__)
            while math.fsum(amounts) > stored:
                amounts[largest] = math.nextafter(amounts[largest], 0.0)
            for (index, _mol), amount in zip(parts, amounts):
                snapped.setdefault(index, {})[species] = amount
        if not snapped:
            return transition
        debits = []
        for index, lot in enumerate(transition.debits):
            if index in snapped:
                species_mol = {
                    **lot.species_moles_for(self.registry), **snapped[index],
                }
                species_kg = dict(lot.species_kg)
                for species, mol in snapped[index].items():
                    species_kg[species] = mol * resolve_species_formula(
                        species, self.registry
                    ).molar_mass_kg_per_mol()
                lot = MaterialLot(
                    account=lot.account,
                    species_kg=species_kg,
                    source=lot.source,
                    meta={**lot.meta, "amount_basis": "mol", "species_mol": species_mol},
                    material_origin=lot.material_origin,
                    origin_atom_moles=lot.origin_atom_moles,
                    attribution_method_by_element=lot.attribution_method_by_element,
                )
            debits.append(lot)
        return LedgerTransition(
            name=transition.name,
            debits=tuple(debits),
            credits=transition.credits,
            reason=transition.reason,
        )

    def _canonicalize_full_stock_identity(
        self,
        transition: LedgerTransition,
    ) -> LedgerTransition:
        """Carry stored mol through a tolerance-sized identity full drain."""
        if not transition.debits or not transition.credits:
            return transition
        debit_lot_mol = [
            lot.species_moles_for(self.registry)
            for lot in transition.debits
        ]
        debit_species = {
            species
            for species_mol in debit_lot_mol
            for species in species_mol
        }
        debit_totals = {
            species: math.fsum(
                float(species_mol.get(species, 0.0))
                for species_mol in debit_lot_mol
            )
            for species in debit_species
        }
        credit_lot_mol = [
            lot.species_moles_for(self.registry) for lot in transition.credits
        ]
        credit_totals = {
            species: math.fsum(
                float(species_mol.get(species, 0.0))
                for species_mol in credit_lot_mol
            )
            for species in debit_species
        }
        if debit_species != {
            species
            for species_mol in credit_lot_mol
            for species in species_mol
        } or any(
            not _origin_close_enough(debit_totals[species], credit_totals[species])
            for species in debit_species
        ):
            return transition

        canonical_debits = [dict(species_mol) for species_mol in debit_lot_mol]
        canonicalized: set[str] = set()
        debit_indices_by_account_species: dict[tuple[str, str], list[int]] = {}
        for index, (lot, species_mol) in enumerate(
            zip(transition.debits, debit_lot_mol)
        ):
            for species in species_mol:
                debit_indices_by_account_species.setdefault(
                    (str(lot.account), species), []
                ).append(index)

        for (account, species), debit_indices in (
            debit_indices_by_account_species.items()
        ):
            molar_mass = resolve_species_formula(
                species, self.registry
            ).molar_mass_kg_per_mol()
            requested_kg = math.fsum(
                float(transition.debits[index].species_kg[species])
                for index in debit_indices
            )
            stored_mol = float(self._balances.get(account, {}).get(species, 0.0))
            stored_kg = stored_mol * molar_mass
            excess_kg = requested_kg - stored_kg
            relative_tolerance = self.balance_relative_tolerance * max(
                abs(requested_kg), abs(stored_kg)
            )
            unauthorized_full_stock = (
                not self._is_authorized_reagent_credit(account, species)
                and stored_mol > 0.0
                and 0.0 < excess_kg <= relative_tolerance
            )
            if (
                _is_full_stock_kg_request(requested_kg, stored_kg)
                or unauthorized_full_stock
            ):
                debit_parts = scale_weighted_parts(
                    stored_mol,
                    [
                        float(debit_lot_mol[index][species])
                        for index in debit_indices
                    ],
                )
                for index, amount in zip(debit_indices, debit_parts):
                    canonical_debits[index][species] = amount
                canonicalized.add(species)
        if not canonicalized:
            return transition

        canonical = {
            species: math.fsum(
                float(species_mol.get(species, 0.0))
                for species_mol in canonical_debits
            )
            for species in canonicalized
        }
        canonical_credits = [dict(species_mol) for species_mol in credit_lot_mol]
        for species in canonicalized:
            present_lots = [
                index
                for index, species_mol in enumerate(credit_lot_mol)
                if float(species_mol.get(species, 0.0)) > 0.0
            ]
            amounts = scale_weighted_parts(
                canonical[species],
                [float(credit_lot_mol[index][species]) for index in present_lots],
            )
            for index, amount in zip(present_lots, amounts):
                canonical_credits[index][species] = amount

        def replace_lot_moles(
            lot: MaterialLot,
            species_mol: Mapping[str, float],
        ) -> MaterialLot:
            species_kg = dict(lot.species_kg)
            for species in canonicalized:
                if species not in species_mol:
                    continue
                species_kg[species] = (
                    float(species_mol[species])
                    * resolve_species_formula(
                        species, self.registry
                    ).molar_mass_kg_per_mol()
                )
            meta = dict(lot.meta)
            meta["amount_basis"] = "mol"
            meta["species_mol"] = dict(species_mol)
            return MaterialLot(
                account=lot.account,
                species_kg=species_kg,
                source=lot.source,
                meta=meta,
                material_origin=lot.material_origin,
                origin_atom_moles=lot.origin_atom_moles,
                attribution_method_by_element=lot.attribution_method_by_element,
            )

        return LedgerTransition(
            name=transition.name,
            debits=tuple(
                replace_lot_moles(lot, species_mol)
                for lot, species_mol in zip(
                    transition.debits, canonical_debits
                )
            ),
            credits=tuple(
                replace_lot_moles(lot, species_mol)
                for lot, species_mol in zip(transition.credits, canonical_credits)
            ),
            reason=transition.reason,
        )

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
        if amalgamated_pool and credit_account not in {
            "process.cleaned_melt",
            "reservoir.fo2_buffer",
        }:
            # The caller may only opt an explicitly well-mixed reservoir into
            # the pool-ratio rule. Check before applying so a rejected request
            # cannot leave a committed transition behind.
            raise AccountingError(
                f"account {credit_account!r} does not use pool-ratio provenance"
            )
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
                # An unauthorised species cannot carry signed debt, even when
                # its reservoir account allows negative balances for other
                # species. Treat only a sub-gate excess over stored stock as
                # conversion roundoff; the relative comparison has no
                # absolute floor.
                identity_excess = requested_kg - stored_kg
                identity_tolerance = self.balance_relative_tolerance * max(
                    abs(requested_kg), abs(stored_kg)
                )
                unauthorized_full_stock = (
                    not self._is_authorized_reagent_credit(
                        str(debit_account), str(species)
                    )
                    and stored_mol > 0.0
                    and 0.0 < identity_excess <= identity_tolerance
                )
                if (
                    _is_full_stock_kg_request(requested_kg, stored_kg)
                    or unauthorized_full_stock
                ):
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
        return applied

    def _credit_origin_lot(
        self,
        lot: MaterialLot,
        *,
        balances_before: Mapping[str, Mapping[str, float]],
    ) -> None:
        account = str(lot.account)
        physical_atoms = lot.atom_moles_for(self.registry)
        typed_origin = str(lot.material_origin)
        if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
            current = _signed_atom_moles_from_species_mol(
                balances_before.get(account, {}), self.registry
            )
            shares_by_element = self._origin_shares.setdefault(account, {})
            for element, credit_stock in physical_atoms.items():
                element = str(element)
                credit = {
                    origin: (
                        float(credit_stock) if origin == typed_origin else 0.0
                    )
                    for origin in sorted(MATERIAL_ORIGINS)
                }
                # External loads are explicitly typed as feedstock or reagent,
                # so their unresolved share is zero.
                credit["unresolved"] = 0.0
                prior_stock = max(0.0, float(current.get(element, 0.0)))
                shares_by_element[element] = _merge_origin_share_vector(
                    shares_by_element.get(element, {}),
                    prior_stock,
                    credit,
                    float(credit_stock),
                )
                self._origin_attribution_methods.setdefault(account, {})[
                    element
                ] = "tracked"
            return
        current = balances_before.get(account, {})
        if account == _CONDENSATION_ACCOUNT:
            campaign = str(lot.meta.get("campaign") or "main_sequence")
            for species, amount in lot.species_moles_for(self.registry).items():
                for element in physical_atoms:
                    atom_amount = self._species_element_moles(
                        str(species), float(amount), str(element)
                    )
                    if atom_amount <= 0.0:
                        continue
                    prior_stock = max(
                        0.0,
                        self._species_element_moles(
                            str(species),
                            float(current.get(species, 0.0)),
                            str(element),
                        ),
                    )
                    shares_by_species = (
                        self._species_origin_shares
                        .setdefault(account, {})
                        .setdefault(str(element), {})
                    )
                    shares_by_species[str(species)] = _merge_origin_share_vector(
                        shares_by_species.get(str(species), {}),
                        prior_stock,
                        {(typed_origin, campaign): atom_amount},
                        atom_amount,
                    )
            for element in physical_atoms:
                self._origin_attribution_methods.setdefault(account, {})[
                    str(element)
                ] = "tracked"
            return
        for species, amount in lot.species_moles_for(self.registry).items():
            if self._is_authorized_reagent_credit(account, species):
                # The policy authorizes this species as a reagent line; its
                # readout is computed directly from physical stock, including
                # negative balances, so no share vector is stored.
                continue
            for element in physical_atoms:
                atom_amount = self._species_element_moles(
                    species, amount, str(element)
                )
                if atom_amount <= 0.0:
                    continue
                credit_stock = float(atom_amount)
                credit = {
                    origin: (
                        credit_stock if origin == typed_origin else 0.0
                    )
                    for origin in sorted(MATERIAL_ORIGINS)
                }
                credit["unresolved"] = 0.0
                prior_stock = max(
                    0.0,
                    self._species_element_moles(
                        str(species),
                        float(current.get(species, 0.0)),
                        str(element),
                    ),
                )
                shares_by_species = (
                    self._species_origin_shares
                    .setdefault(account, {})
                    .setdefault(str(element), {})
                )
                shares_by_species[str(species)] = _merge_origin_share_vector(
                    shares_by_species.get(str(species), {}),
                    prior_stock,
                    credit,
                    float(credit_stock),
                )
        for element in physical_atoms:
            self._origin_attribution_methods.setdefault(account, {})[
                str(element)
            ] = "tracked"
        return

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

    def _allocate_species_element_withdrawal(
        self,
        lot: MaterialLot,
        element: str,
        species_shares: dict[str, dict[str, float]],
    ) -> tuple[
        dict[str, float],
        float,
        dict[str, dict[str, float]],
    ]:
        """Read a debit's origin amounts from each species share vector.

        Premise: molecules of each species in the tracked reservoir are well
        mixed. Algebra: for species s, origin debit is
        ``element_debit_s * share[s, origin]``; summing those products gives
        each origin's debit without changing any stored share. Units are mol
        element-atoms. The share vector is normalised on construction/credit,
        so summation differs from the physical debit by at most rounding.
        """
        origin_parts: defaultdict[str, list[float]] = defaultdict(list)
        unresolved_parts: list[float] = []
        debit_by_species: dict[str, dict[str, float]] = {}
        for species, species_mol in lot.species_moles_for(self.registry).items():
            demand = self._species_element_moles(species, species_mol, element)
            if demand <= 0.0:
                continue
            shares = species_shares.get(str(species))
            if not shares:
                raise OriginUnresolvedError(
                    "tracked species has no origin share vector: "
                    f"account={lot.account!r}, species={species!r}, "
                    f"element={element!r}"
                )
            origins = sorted(MATERIAL_ORIGINS) + ["unresolved"]
            origin_amounts = scale_weighted_parts(
                demand,
                [float(shares.get(origin, 0.0)) for origin in origins],
            )
            species_debit = {
                origin: amount
                for origin, amount in zip(origins, origin_amounts)
                if origin != "unresolved" and amount > 0.0
            }
            unresolved = origin_amounts[-1]
            debit_by_species[str(species)] = species_debit
            for origin, amount in species_debit.items():
                origin_parts[origin].append(amount)
            unresolved_parts.append(unresolved)
        return (
            {origin: math.fsum(parts) for origin, parts in origin_parts.items()},
            math.fsum(unresolved_parts),
            debit_by_species,
        )

    def _project_origin_transition(
        self,
        transition: LedgerTransition,
    ) -> tuple[
        LedgerTransition,
        dict[str, dict[str, str]],
        dict[str, dict[str, float]],
        dict[str, dict[str, dict[str, float]]],
        dict[str, dict[str, dict[str, dict[Any, float]]]],
    ]:
        """Project this transition through the ledger's origin share books."""
        source_origin_shares = self._origin_shares
        source_species_origin_shares = self._species_origin_shares
        origin_shares = deepcopy(self._origin_shares)
        species_origin_shares = deepcopy(self._species_origin_shares)
        origin_methods = {
            account: dict(elements)
            for account, elements in self._origin_attribution_methods.items()
        }
        external_origins = {
            origin: dict(elements)
            for origin, elements in self._external_origin_atom_moles.items()
        }
        physical_before_credits = _copy_balances(self._balances)
        for lot in transition.debits:
            _apply_lot(
                physical_before_credits,
                lot,
                sign=-1.0,
                tolerance_kg=self.balance_tolerance_kg,
                registry=self.registry,
            )
        # Merge weights come from the canonical physical balances after the
        # debit projection, before any credit is added. This keeps a small
        # surviving species stock when a sibling account element is enormous.
        species_share_stock: dict[tuple[str, str, str], float] = {}
        account_share_stock: dict[tuple[str, str], float] = {}
        for account, account_balances in physical_before_credits.items():
            if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                for element, amount in _signed_atom_moles_from_species_mol(
                    account_balances, self.registry
                ).items():
                    account_share_stock[(account, element)] = max(
                        0.0, float(amount)
                    )
                continue
            for species, amount in account_balances.items():
                for element in resolve_species_formula(
                    species, self.registry
                ).elements:
                    species_share_stock[(account, species, str(element))] = (
                        self._species_element_moles(
                            species, float(amount), str(element)
                        )
                    )
        debit_origin_totals: dict[str, defaultdict[str, float]] = {
            origin: defaultdict(float) for origin in sorted(MATERIAL_ORIGINS)
        }
        debit_unresolved_totals: defaultdict[str, float] = defaultdict(float)
        debit_species_origin_atoms: dict[
            tuple[str, str], dict[str, dict[str, float]]
        ] = {}
        debit_species_physical_atoms: dict[
            tuple[str, str], dict[str, float]
        ] = {}
        enriched_debits: list[MaterialLot] = []

        def record_species_debit(
            account: str,
            species_atoms: Mapping[str, Mapping[str, float]],
            origin_atoms: Mapping[str, Mapping[str, float]],
        ) -> None:
            for element, by_species in species_atoms.items():
                total = math.fsum(float(value) for value in by_species.values())
                if total <= 0.0:
                    continue
                for species, physical in by_species.items():
                    key = (account, species)
                    debit_species_physical_atoms.setdefault(key, {}).setdefault(
                        element, 0.0
                    )
                    debit_species_physical_atoms[key][element] += float(physical)
                # Account pools are mixed by element; distribute each origin
                # debit over the species physically in this debit lot.
                for origin, by_element in origin_atoms.items():
                    amount = float(by_element.get(element, 0.0))
                    species_names = list(by_species)
                    source_amounts = scale_weighted_parts(
                        amount,
                        [float(by_species[species]) for species in species_names],
                    )
                    for species, source_amount in zip(
                        species_names, source_amounts
                    ):
                        if source_amount > 0.0:
                            key = (account, species)
                            per_element = debit_species_origin_atoms.setdefault(
                                key, {}
                            ).setdefault(element, {})
                            per_element[origin] = (
                                float(per_element.get(origin, 0.0)) + source_amount
                            )

        for lot in transition.debits:
            account = str(lot.account)
            physical_atoms = lot.atom_moles_for(self.registry)
            species_atoms_by_element: dict[str, dict[str, float]] = {}
            for species, species_mol in lot.species_moles_for(self.registry).items():
                for element in physical_atoms:
                    atom_amount = self._species_element_moles(
                        species, species_mol, str(element)
                    )
                    if atom_amount > 0.0:
                        species_atoms_by_element.setdefault(str(element), {})[
                            str(species)
                        ] = atom_amount

            origin_allocation: dict[str, dict[str, float]] = {
                origin: {} for origin in sorted(MATERIAL_ORIGINS)
            }
            unresolved_allocation: dict[str, float] = {}
            methods: dict[str, str] = {}
            lot_species_mol = lot.species_moles_for(self.registry)
            positive_species = {
                species for species, value in lot_species_mol.items()
                if float(value) > 0.0
            }
            authorized_species = {
                species for species in positive_species
                if self._is_authorized_reagent_credit(account, species)
            }
            if authorized_species and authorized_species == positive_species:
                # Rule 11: an authorised reagent credit line is single-origin
                # by definition, including a negative balance. Every drawn
                # atom is reagent; no share book is needed for this account.
                for raw_element, amount in physical_atoms.items():
                    element = str(raw_element)
                    origin_allocation["reagent"][element] = float(amount)
                    debit_origin_totals["reagent"][element] += float(amount)
                    methods[element] = "tracked"
                record_species_debit(
                    account,
                    species_atoms_by_element,
                    {"reagent": {
                        element: float(amount)
                        for element, amount in physical_atoms.items()
                    }},
                )
            elif authorized_species:
                # A transition may combine an authorized reagent species with
                # ordinary species in the same account. The authorized part
                # is reagent by policy; all other parts retain their own
                # species-book shares.
                for raw_element, amount in physical_atoms.items():
                    element = str(raw_element)
                    by_species = species_atoms_by_element.get(element, {})
                    authorized_atoms = math.fsum(
                        value for species, value in by_species.items()
                        if species in authorized_species
                    )
                    if authorized_atoms > 0.0:
                        origin_allocation["reagent"][element] = authorized_atoms
                        debit_origin_totals["reagent"][element] += authorized_atoms
                        for species, species_atoms in by_species.items():
                            if species not in authorized_species:
                                continue
                            key = (account, species)
                            debit_species_physical_atoms.setdefault(key, {})[
                                element
                            ] = species_atoms
                            debit_species_origin_atoms.setdefault(key, {}).setdefault(
                                element, {}
                            )["reagent"] = species_atoms
                    for species, demand in by_species.items():
                        if species in authorized_species:
                            continue
                        shares = (
                            species_origin_shares.get(account, {})
                            .get(element, {})
                            .get(species)
                        )
                        if not shares:
                            raise OriginUnresolvedError(
                                "tracked species has no origin share vector: "
                                f"transition={transition.name!r}, account={account!r}, "
                                f"species={species!r}, element={element!r}"
                            )
                        key = (account, species)
                        debit_species_physical_atoms.setdefault(key, {})[
                            element
                        ] = demand
                        origins = sorted(MATERIAL_ORIGINS) + ["unresolved"]
                        origin_amounts = scale_weighted_parts(
                            demand,
                            [
                                float(shares.get(origin, 0.0))
                                for origin in origins
                            ],
                        )
                        for origin, origin_amount in zip(
                            origins, origin_amounts
                        ):
                            if origin == "unresolved" or origin_amount <= 0.0:
                                continue
                            origin_allocation[origin][element] = (
                                float(origin_allocation[origin].get(element, 0.0))
                                + origin_amount
                            )
                            debit_origin_totals[origin][element] += origin_amount
                            debit_species_origin_atoms.setdefault(key, {}).setdefault(
                                element, {}
                            )[origin] = origin_amount
                        unresolved_amount = origin_amounts[-1]
                        if unresolved_amount > 0.0:
                            unresolved_allocation[element] = (
                                float(unresolved_allocation.get(element, 0.0))
                                + unresolved_amount
                            )
                            debit_unresolved_totals[element] += unresolved_amount
                    methods[element] = "tracked"
                    origin_methods.setdefault(account, {})[element] = "tracked"
            elif account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                for raw_element, amount in physical_atoms.items():
                    element = str(raw_element)
                    shares = origin_shares.get(account, {}).get(element)
                    if not shares:
                        raise OriginUnresolvedError(
                            "tracked account has no origin share vector: "
                            f"transition={transition.name!r}, "
                            f"account={account!r}, element={element!r}"
                        )
                    if lot.origin_atom_moles or lot.material_origin is not None:
                        for origin in sorted(MATERIAL_ORIGINS):
                            origin_allocation[origin][element] = float(
                                lot.origin_atom_moles.get(origin, {}).get(element, 0.0)
                            )
                        if lot.material_origin is not None:
                            origin_allocation[str(lot.material_origin)][element] = float(
                                amount
                            )
                        allocated = math.fsum(
                            origin_allocation[origin].get(element, 0.0)
                            for origin in sorted(MATERIAL_ORIGINS)
                        )
                        if not _origin_close_enough(allocated, float(amount)):
                            raise OriginUnresolvedError(
                                "typed debit origin does not cover "
                                f"{account}.{element}: origin={allocated!r}, "
                                f"physical={float(amount)!r} mol-atoms"
                            )
                        unresolved_allocation[element] = 0.0
                    else:
                        origins = sorted(MATERIAL_ORIGINS) + ["unresolved"]
                        origin_amounts = scale_weighted_parts(
                            float(amount),
                            [
                                float(shares.get(origin, 0.0))
                                for origin in origins
                            ],
                        )
                        for origin, origin_amount in zip(
                            origins, origin_amounts
                        ):
                            if origin == "unresolved":
                                unresolved_allocation[element] = origin_amount
                            else:
                                origin_allocation[origin][element] = origin_amount
                    methods[element] = "tracked"
                    origin_methods.setdefault(account, {})[element] = methods[element]
                record_species_debit(
                    account,
                    species_atoms_by_element,
                    {
                        origin: {
                            element: float(amount)
                            for element, amount in elements.items()
                        }
                        for origin, elements in origin_allocation.items()
                    },
                )
            else:
                for raw_element in physical_atoms:
                    element = str(raw_element)
                    if account == _CONDENSATION_ACCOUNT:
                        element_species_shares = {
                            species: self._species_origin_share_marginal(
                                account,
                                element,
                                species,
                                share_book=species_origin_shares,
                            )
                            for species in species_atoms_by_element.get(element, {})
                        }
                    else:
                        element_species_shares = (
                            species_origin_shares.setdefault(account, {})
                            .setdefault(element, {})
                        )
                    by_origin, unresolved, origins_by_species = (
                        self._allocate_species_element_withdrawal(
                            lot, element, element_species_shares
                        )
                    )
                    for origin, amount in by_origin.items():
                        origin_allocation[origin][element] = float(amount)
                        debit_origin_totals[origin][element] += float(amount)
                    unresolved_allocation[element] = float(unresolved)
                    debit_unresolved_totals[element] += float(unresolved)
                    methods[element] = "tracked"
                    for species, amounts in origins_by_species.items():
                        key = (account, species)
                        debit_species_origin_atoms.setdefault(key, {}).setdefault(
                            element, {}
                        )
                        for origin, amount in amounts.items():
                            debit_species_origin_atoms[key][element][origin] = (
                                float(
                                    debit_species_origin_atoms[key][element].get(
                                        origin, 0.0
                                    )
                                ) + float(amount)
                            )
                    for species, amount in species_atoms_by_element.get(
                        element, {}
                    ).items():
                        key = (account, species)
                        debit_species_physical_atoms.setdefault(key, {})[
                            element
                        ] = (
                            float(
                                debit_species_physical_atoms.get(key, {}).get(
                                    element, 0.0
                                )
                            ) + float(amount)
                        )
                for raw_element, amount in physical_atoms.items():
                    element = str(raw_element)
                    origin_methods.setdefault(account, {})[element] = "tracked"

            compact_allocation = {
                origin: elements
                for origin, elements in origin_allocation.items()
                if elements
            }
            for element in physical_atoms:
                element = str(element)
                for origin in sorted(MATERIAL_ORIGINS):
                    debit_origin_totals[origin][element] += float(
                        origin_allocation[origin].get(element, 0.0)
                    ) if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS else 0.0
                if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                    debit_unresolved_totals[element] += float(
                        unresolved_allocation.get(element, 0.0)
                    )
            enriched_debits.append(
                _lot_with_origin_atoms(
                    lot,
                    compact_allocation,
                    methods,
                    origin_unattributed_atom_moles=unresolved_allocation,
                    material_origin=_uniform_material_origin(
                        physical_atoms, compact_allocation, unresolved_allocation
                    ),
                )
            )

        mapped_source_atoms: defaultdict[tuple[str, str, str], float] = defaultdict(float)
        mapped_source_origin_atoms: defaultdict[
            tuple[str, str, str, str], float
        ] = defaultdict(float)
        enriched_credits: list[MaterialLot] = []
        for lot in transition.credits:
            account = str(lot.account)
            physical_atoms = lot.atom_moles_for(self.registry)
            allocation: dict[str, dict[str, float]] = {
                origin: {} for origin in sorted(MATERIAL_ORIGINS)
            }
            unresolved_allocation: dict[str, float] = {}
            target_species_origins: dict[str, dict[str, dict[str, float]]] = {}
            target_species_unresolved: dict[str, dict[str, float]] = {}
            target_species_origin_shares: dict[
                str, dict[str, dict[str, float]]
            ] = {}
            target_species_physical: dict[str, dict[str, float]] = {}
            source_by_species = lot.meta.get("origin_credit_sources", {})
            account_mapping = (
                source_by_species.get(account, {})
                if isinstance(source_by_species, Mapping)
                else {}
            )

            for species, species_mol in lot.species_moles_for(self.registry).items():
                species = str(species)
                raw_species_map = (
                    account_mapping.get(species, {})
                    if isinstance(account_mapping, Mapping)
                    else {}
                )
                for raw_element in physical_atoms:
                    element = str(raw_element)
                    amount = self._species_element_moles(
                        species, species_mol, element
                    )
                    if amount <= 0.0:
                        continue
                    target_species_physical.setdefault(element, {})[species] = amount
                    raw_sources = (
                        raw_species_map.get(element)
                        if isinstance(raw_species_map, Mapping)
                        else None
                    )
                    if raw_sources is None:
                        identity_matching = [
                            (source_account, source_species, float(elements[element]))
                            for (source_account, source_species), elements
                            in debit_species_physical_atoms.items()
                            if source_species == species
                            and float(elements.get(element, 0.0)) > 0.0
                        ]
                        if identity_matching:
                            identity_source_total = math.fsum(
                                source[2] for source in identity_matching
                            )
                            if amount > identity_source_total and not _origin_close_enough(
                                amount, identity_source_total
                            ):
                                raise OriginUnresolvedError(
                                    "identity credit exceeds same-species debits: "
                                    f"{account}.{species}.{element}"
                                )
                            raw_sources = []
                            source_amounts = scale_weighted_parts(
                                amount,
                                [source[2] for source in identity_matching],
                            )
                            for (
                                source_account,
                                source_species,
                                _source_stock,
                            ), source_atoms in zip(
                                identity_matching,
                                source_amounts,
                            ):
                                if source_atoms > 0.0:
                                    raw_sources.append({
                                        "account": source_account,
                                        "species": source_species,
                                        "mol_atoms": source_atoms,
                                    })
                        else:
                            matching = [
                                (source_account, source_species, float(elements[element]))
                                for (source_account, source_species), elements
                                in debit_species_physical_atoms.items()
                                if float(elements.get(element, 0.0)) > 0.0
                            ]
                            if len(matching) == 1 and (
                                amount <= matching[0][2]
                                or _origin_close_enough(amount, matching[0][2])
                            ):
                                # A product species may differ from its sole
                                # same-element reactant (for example SiO -> SiO2
                                # or SO3 + C -> CO). Identity credits above keep
                                # their same-species source; these transformed
                                # products inherit a sole source pool's shares.
                                source_account, source_species, _ = matching[0]
                                raw_sources = [{
                                    "account": source_account,
                                    "species": source_species,
                                    "mol_atoms": amount,
                                }]

                    origin_amounts: defaultdict[str, float] = defaultdict(float)
                    unresolved_amount = 0.0
                    credit_share_numerators: defaultdict[str, list[float]] = defaultdict(list)
                    if raw_sources is not None:
                        if not isinstance(raw_sources, (list, tuple)) or not raw_sources:
                            raise OriginUnresolvedError(
                                "origin credit source mapping must be a non-empty list"
                            )
                        mapped_total = 0.0
                        for source in raw_sources:
                            if not isinstance(source, Mapping):
                                raise OriginUnresolvedError(
                                    "origin credit source row must be a mapping"
                                )
                            source_account = str(source.get("account") or "")
                            source_species = str(source.get("species") or "")
                            source_key = (source_account, source_species)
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
                            source_key_element = (
                                source_account, source_species, element
                            )
                            mapped_source_atoms[source_key_element] += source_atoms
                            if (
                                mapped_source_atoms[source_key_element] > source_physical
                                and not _origin_close_enough(
                                    mapped_source_atoms[source_key_element],
                                    source_physical,
                                )
                            ):
                                raise OriginUnresolvedError(
                                    "origin credit mapping overuses source atoms: "
                                    f"transition={transition.name!r}, "
                                    f"credit={account}.{species}.{element}, "
                                    f"source={source_account}.{source_species}.{element}, "
                                    f"mapped={mapped_source_atoms[source_key_element]!r}, "
                                    f"available={source_physical!r}"
                                )
                            mapped_total += source_atoms
                            explicit_origin = source.get("origin")
                            source_origins = debit_species_origin_atoms.get(
                                source_key, {}
                            ).get(element, {})
                            if source_account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                                source_share_vector = source_origin_shares.get(
                                    source_account, {}
                                ).get(element)
                            elif self._is_authorized_reagent_credit(
                                source_account, source_species
                            ):
                                source_share_vector = {"reagent": 1.0}
                            else:
                                source_share_vector = (
                                    self._species_origin_share_marginal(
                                        source_account,
                                        element,
                                        source_species,
                                        share_book=source_species_origin_shares,
                                    )
                                )
                            if not source_share_vector:
                                raise OriginUnresolvedError(
                                    "origin credit source has no stored share vector: "
                                    f"{source_account}.{source_species}.{element}"
                                )
                            if explicit_origin is not None:
                                explicit_origin = str(explicit_origin)
                                if explicit_origin not in MATERIAL_ORIGINS:
                                    raise OriginUnresolvedError(
                                        "origin credit source has invalid origin "
                                        f"{explicit_origin!r}"
                                    )
                                origins = sorted(
                                    set(source_share_vector) | {explicit_origin}
                                )
                                forced_index = origins.index(explicit_origin)
                                origin_parts = scale_weighted_parts(
                                    source_atoms,
                                    [
                                        float(source_share_vector.get(origin, 0.0))
                                        for origin in origins
                                    ],
                                    forced_index=forced_index,
                                )
                                for origin, origin_amount in zip(
                                    origins, origin_parts
                                ):
                                    if origin_amount <= 0.0:
                                        continue
                                    credit_share_numerators[origin].append(
                                        origin_amount
                                    )
                                    if origin == "unresolved":
                                        unresolved_amount += origin_amount
                                        continue
                                    origin_amounts[origin] += origin_amount
                                    if origin == explicit_origin:
                                        source_origin_stock = float(
                                            source_origins.get(origin, 0.0)
                                        )
                                        mapped_key = (
                                            source_account,
                                            source_species,
                                            element,
                                            origin,
                                        )
                                        mapped_source_origin_atoms[mapped_key] += (
                                            origin_amount
                                        )
                                        if (
                                            mapped_source_origin_atoms[mapped_key]
                                            > source_origin_stock
                                            and not _origin_close_enough(
                                                mapped_source_origin_atoms[mapped_key],
                                                source_origin_stock,
                                            )
                                        ):
                                            raise OriginUnresolvedError(
                                                "origin credit mapping overuses "
                                                "source origin atoms: "
                                                f"transition={transition.name!r}, "
                                                f"credit={account}.{species}.{element}, "
                                                f"source={source_account}.{source_species}.{element}"
                                                f".{origin}, "
                                                f"mapped={mapped_source_origin_atoms[mapped_key]!r}, "
                                                f"available={source_origin_stock!r}"
                                            )
                            else:
                                # Carry the source's stored composition into
                                # this credit; do not reconstruct shares from
                                # rounded origin amounts and physical stock.
                                origins = sorted(source_share_vector)
                                origin_parts = scale_weighted_parts(
                                    source_atoms,
                                    [
                                        float(source_share_vector[origin])
                                        for origin in origins
                                    ],
                                )
                                for origin, origin_amount in zip(
                                    origins, origin_parts
                                ):
                                    credit_share_numerators[origin].append(
                                        origin_amount
                                    )
                                    if origin == "unresolved":
                                        unresolved_amount += origin_amount
                                        continue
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
                        if not _origin_close_enough(mapped_total, amount):
                            raise OriginUnresolvedError(
                                "origin credit mapping does not cover credit atoms: "
                                f"{account}.{species}.{element}: "
                                f"mapped={mapped_total!r}, credit={amount!r} mol-atoms"
                            )
                        target_species_origin_shares.setdefault(element, {})[
                            species
                        ] = _merge_origin_share_vector(
                            {},
                            0.0,
                            {
                                origin: math.fsum(values)
                                for origin, values in credit_share_numerators.items()
                            },
                            mapped_total,
                        )
                    else:
                        live = {
                            origin: math.fsum(
                                float(values.get(element, 0.0))
                                for values in debit_origin_totals.values()
                            )
                            for origin in sorted(MATERIAL_ORIGINS)
                        }
                        live = {origin: value for origin, value in live.items() if value > 0.0}
                        unresolved_source = float(debit_unresolved_totals.get(element, 0.0))
                        if len(live) > 1 or (live and unresolved_source > 0.0):
                            raise OriginUnresolvedError(
                                "mixed-origin credit has no explicit source mapping: "
                                f"{account}.{species}.{element}"
                            )
                        if live:
                            origin = next(iter(live))
                            origin_amounts[origin] = amount
                            target_species_origin_shares.setdefault(element, {})[
                                species
                            ] = {origin: 1.0}
                        elif unresolved_source > 0.0:
                            unresolved_amount = amount
                            target_species_origin_shares.setdefault(element, {})[
                                species
                            ] = {"unresolved": 1.0}
                        else:
                            raise OriginUnresolvedError(
                                "credit has no tracked source atoms: "
                                f"transition={transition.name!r}, "
                                f"{account}.{species}.{element}"
                            )

                    if self._is_authorized_reagent_credit(account, species):
                        nonreagent = math.fsum(
                            value for origin, value in origin_amounts.items()
                            if origin != "reagent"
                        ) + unresolved_amount
                        if (
                            nonreagent > 0.0
                            or not _origin_close_enough(
                                float(origin_amounts.get("reagent", 0.0)), amount
                            )
                        ):
                            raise MaterialOriginError(
                                "authorized reagent credit line cannot receive "
                                "non-reagent material: "
                                f"transition={transition.name!r}, "
                                f"account={account!r}, species={species!r}, "
                                f"reagent={origin_amounts.get('reagent', 0.0)!r}, "
                                f"nonreagent={nonreagent!r}, credit={amount!r}"
                            )

                    for origin, origin_amount in origin_amounts.items():
                        if origin_amount > 0.0:
                            allocation[origin][element] = (
                                float(allocation[origin].get(element, 0.0))
                                + float(origin_amount)
                            )
                    if unresolved_amount > 0.0:
                        unresolved_allocation[element] = (
                            float(unresolved_allocation.get(element, 0.0))
                            + float(unresolved_amount)
                        )
                    target_species_origins.setdefault(element, {})[species] = dict(
                        origin_amounts
                    )
                    target_species_unresolved.setdefault(element, {})[species] = (
                        float(unresolved_amount)
                    )

            methods = {str(element): "tracked" for element in physical_atoms}
            for element, amount in physical_atoms.items():
                element = str(element)
                allocated = math.fsum(
                    float(allocation[origin].get(element, 0.0))
                    for origin in sorted(MATERIAL_ORIGINS)
                ) + float(unresolved_allocation.get(element, 0.0))
                if not _origin_close_enough(allocated, float(amount)):
                    raise OriginUnresolvedError(
                        "origin credit does not close: "
                        f"{account}.{element}: origin={allocated!r}, "
                        f"physical={float(amount)!r} mol-atoms"
                    )
                origin_methods.setdefault(account, {})[element] = "tracked"

            enriched_credits.append(
                _lot_with_origin_atoms(
                    lot,
                    {origin: elements for origin, elements in allocation.items() if elements},
                    methods,
                    origin_unattributed_atom_moles=unresolved_allocation,
                    material_origin=_uniform_material_origin(
                        physical_atoms,
                        {origin: elements for origin, elements in allocation.items() if elements},
                        unresolved_allocation,
                    ),
                )
            )

            if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
                for element, credit_stock in physical_atoms.items():
                    element = str(element)
                    credit_vector = {
                        origin: float(allocation[origin].get(element, 0.0))
                        for origin in sorted(MATERIAL_ORIGINS)
                    }
                    credit_vector["unresolved"] = float(
                        unresolved_allocation.get(element, 0.0)
                    )
                    key = (account, element)
                    prior_stock = float(account_share_stock.get(key, 0.0))
                    origin_shares.setdefault(account, {})[element] = (
                        _merge_origin_share_vector(
                            origin_shares.get(account, {}).get(element, {}),
                            prior_stock,
                            credit_vector,
                            float(credit_stock),
                        )
                    )
                    account_share_stock[key] = prior_stock + float(credit_stock)
            else:
                shares_by_element = species_origin_shares.setdefault(account, {})
                for element, by_species in target_species_physical.items():
                    target_by_species = shares_by_element.setdefault(element, {})
                    for species, credit_stock in by_species.items():
                        if self._is_authorized_reagent_credit(account, species):
                            origin_methods.setdefault(account, {})[
                                str(element)
                            ] = "tracked"
                            continue
                        if account == _CONDENSATION_ACCOUNT:
                            campaign = str(
                                lot.meta.get("campaign") or "main_sequence"
                            )
                            credit_origin_shares = target_species_origin_shares.get(
                                element, {}
                            ).get(species, {})
                            origins_ordered = sorted(credit_origin_shares)
                            origin_amounts = scale_weighted_parts(
                                float(credit_stock),
                                [
                                    float(credit_origin_shares[origin])
                                    for origin in origins_ordered
                                ],
                            )
                            credit_vector = {
                                (origin, campaign): amount
                                for origin, amount in zip(
                                    origins_ordered, origin_amounts
                                )
                                if amount > 0.0
                            }
                        else:
                            credit_vector = dict(
                                target_species_origins.get(element, {}).get(species, {})
                            )
                            credit_vector["unresolved"] = float(
                                target_species_unresolved.get(element, {}).get(species, 0.0)
                            )
                        key = (account, species, element)
                        prior_stock = float(species_share_stock.get(key, 0.0))
                        target_by_species[species] = _merge_origin_share_vector(
                            target_by_species.get(species, {}),
                            prior_stock,
                            credit_vector,
                            float(credit_stock),
                        )
                        species_share_stock[key] = prior_stock + float(credit_stock)

        enriched = LedgerTransition(
            name=transition.name,
            debits=tuple(enriched_debits),
            credits=tuple(enriched_credits),
            reason=transition.reason,
        )
        return (
            enriched,
            origin_methods,
            external_origins,
            origin_shares,
            species_origin_shares,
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
        # A transition's same-account/same-species debit lots are one atomic
        # withdrawal. fsum preserves the helper's largest-part closure instead
        # of making the result depend on lot order at sub-ULP balances.
        debit_parts: dict[tuple[str, str], list[float]] = {}
        for lot in transition.debits:
            for species, mol in lot.species_moles_for(self.registry).items():
                debit_parts.setdefault((lot.account, species), []).append(mol)
        for (account, species), parts in debit_parts.items():
            account_balances = balances.setdefault(account, {})
            account_balances[species] = (
                account_balances.get(species, 0.0) - math.fsum(parts)
            )
        for account, account_balances in balances.items():
            balances[account] = {
                species: mol
                for species, mol in sorted(account_balances.items())
                if mol != 0.0
            }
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

    def _is_authorized_reagent_credit(self, account: str, species: str) -> bool:
        # Authorization comes from the configured credit limit, not an account
        # name. The FO2 buffer is the ruled exception: its credit limit is an
        # operational bound, while its O2 origin remains element-share-booked.
        if str(account) in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
            return False
        policy = self._policies.get(str(account))
        return (
            policy is not None
            and str(species) in policy.credit_limit_kg_by_species
        )

    def _validate_reagent_credit_load(
        self, account: str, species_mol: Mapping[str, float], origin: str
    ) -> None:
        if origin == "reagent":
            return
        for species, amount in species_mol.items():
            if float(amount) > 0.0 and self._is_authorized_reagent_credit(
                account, str(species)
            ):
                raise MaterialOriginError(
                    "authorized reagent credit line cannot load non-reagent "
                    f"material: account={account!r}, species={str(species)!r}, "
                    f"origin={origin!r}"
                )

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
            # Sorting keeps report construction deterministic across runs.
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
                if kg >= 0.0:
                    continue
                if not policy.allow_negative:
                    raise OverdraftError(
                        f"insufficient available {species!r} in normal account {account!r}: "
                        f"balance would be {kg:.12g} kg"
                    )
                limit = policy.credit_limit_kg_by_species.get(species)
                if limit is None:
                    # This is a missing configuration bound, not an
                    # overdraft against a configured limit. Keep the error
                    # distinct so optimizer callers do not classify the
                    # configuration gap as physical infeasibility.
                    raise AccountCreditPolicyError(
                        f"reservoir account {account!r} has no credit limit "
                        f"for {species!r}; configure a credit limit for this "
                        f"species or use a normal account"
                    )
                if kg >= -tolerance_kg:
                    continue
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

    return _snapshot_ledger_state(ledger, defer_committed_events=False)


def _snapshot_ledger_state(ledger: Any, *, defer_committed_events: bool) -> Any:
    memo: dict[int, Any] = {}
    if defer_committed_events and isinstance(ledger, AtomLedger):
        # _record_gross_lot only appends fresh records. Readers get detached
        # copies. Keep the entry list independent and copy the records only
        # when a terminal refusal publishes this ledger as live state.
        events = ledger._gross_account_flow_events
        memo[id(events)] = list(events)
    snapshot = shallow_copy(ledger)
    snapshot.__dict__ = _clone_owned_ledger_state(ledger.__dict__, memo)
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
    origin_unattributed_atom_moles: Mapping[str, float] | None = None,
    material_origin: str | None | object = _KEEP_MATERIAL_ORIGIN,
) -> MaterialLot:
    meta = dict(lot.meta)
    if origin_unattributed_atom_moles is not None:
        meta["origin_unattributed_atom_moles"] = {
            str(element): float(amount)
            for element, amount in origin_unattributed_atom_moles.items()
            if float(amount) > 0.0
        }
    return MaterialLot(
        account=lot.account,
        species_kg=lot.species_kg,
        source=lot.source,
        meta=meta,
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
    _registry: Mapping[str, Any],
) -> dict[str, float]:
    return {
        str(element): float(amount)
        for element, amount in lot.meta.get(
            "origin_unattributed_atom_moles", {}
        ).items()
        if float(amount) > 0.0
    }


def _merge_element_amounts(
    destination: dict[str, float] | defaultdict[str, float],
    source: Mapping[str, float],
) -> None:
    for element, amount in source.items():
        destination[str(element)] = (
            float(destination.get(str(element), 0.0)) + float(amount)
        )


def _merge_origin_share_vector(
    existing: Mapping[Any, float],
    existing_stock: float,
    credit: Mapping[Any, float],
    credit_stock: float,
) -> dict[Any, float]:
    """Merge a credit into a pool's stored composition, not its stock.

    Premise: `existing` labels the physical stock immediately before a credit.
    Algebra: each new share is
    `(old_stock * old_share + credit_origin_atoms) / (old_stock + credit_stock)`;
    the final normalization corrects only floating-point sum error. Units are
    mol-atoms in the numerator and denominator, yielding dimensionless shares.
    Limit: callers provide post-debit/pre-credit physical stock, so no prior
    transaction residue or post-credit subtraction can enter the weighting.
    """
    old = max(0.0, float(existing_stock))
    added = max(0.0, float(credit_stock))
    total = old + added
    if total <= 0.0:
        return {}
    merged = {
        origin: (
            old * float(existing.get(origin, 0.0))
            + max(0.0, float(credit.get(origin, 0.0)))
        ) / total
        for origin in sorted(set(existing) | set(credit))
    }
    share_total = math.fsum(merged.values())
    if share_total <= 0.0:
        return {"unresolved": 1.0}
    return {
        origin: value / share_total
        for origin, value in merged.items()
        if value > 0.0
    }


def _prune_zero_origin_share_vectors(
    balances: Mapping[str, Mapping[str, float]],
    account_shares: dict[str, dict[str, dict[str, float]]],
    species_shares: dict[str, dict[str, dict[str, dict[Any, float]]]],
    registry: Mapping[str, Any],
) -> None:
    for account in tuple(account_shares):
        physical = _signed_atom_moles_from_species_mol(
            balances.get(account, {}), registry
        )
        for element in tuple(account_shares[account]):
            if float(physical.get(element, 0.0)) == 0.0:
                del account_shares[account][element]
        if not account_shares[account]:
            del account_shares[account]
    for account in tuple(species_shares):
        for element in tuple(species_shares[account]):
            by_species = species_shares[account][element]
            for species in tuple(by_species):
                stock = _element_atom_moles_from_species_mol(
                    {species: float(balances.get(account, {}).get(species, 0.0))},
                    registry,
                ).get(element, 0.0)
                if stock == 0.0:
                    del by_species[species]
            if not by_species:
                del species_shares[account][element]
        if not species_shares[account]:
            del species_shares[account]


def _assert_origin_share_invariant(
    transition_name: str,
    balances: Mapping[str, Mapping[str, float]],
    account_shares: Mapping[str, Mapping[str, Mapping[str, float]]],
    species_shares: Mapping[
        str, Mapping[str, Mapping[str, Mapping[Any, float]]]
    ],
    registry: Mapping[str, Any],
) -> None:
    vectors: list[tuple[str, str, str, Mapping[str, float]]] = []
    for account, account_balances in balances.items():
        if account in _ACCOUNT_ORIGIN_SHARE_BOOK_ACCOUNTS:
            physical = _signed_atom_moles_from_species_mol(
                account_balances, registry
            )
            for element, amount in physical.items():
                if amount > 0.0:
                    shares = account_shares.get(account, {}).get(element)
                    if shares is None:
                        raise OriginUnresolvedError(
                            f"missing origin shares: transition={transition_name!r}, "
                            f"account={account!r}, element={element!r}"
                        )
                    vectors.append((account, "*", element, shares))
            continue
        for species, amount in account_balances.items():
            for element in resolve_species_formula(species, registry).elements:
                if float(amount) <= 0.0:
                    continue
                shares = species_shares.get(account, {}).get(element, {}).get(
                    species
                )
                if shares is None:
                    raise OriginUnresolvedError(
                        f"missing origin shares: transition={transition_name!r}, "
                        f"account={account!r}, species={species!r}, "
                        f"element={element!r}"
                    )
                vectors.append((account, species, str(element), shares))
    tolerance = 4.0 * math.ulp(1.0)
    for account, species, element, shares in vectors:
        total = math.fsum(float(value) for value in shares.values())
        if (
            any(not math.isfinite(float(value)) or float(value) < 0.0 for value in shares.values())
            or abs(total - 1.0) > tolerance
        ):
            raise OriginUnresolvedError(
                f"invalid origin shares: transition={transition_name!r}, "
                f"account={account!r}, species={species!r}, element={element!r}, "
                f"sum={total!r}"
            )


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


def _account_rows(
    book: Mapping[str, Any],
    account: str | None,
) -> Iterable[tuple[str, Any]]:
    """Every account of a book, or only the named one if it is there."""
    if account is None:
        return book.items()
    return ((account, book[account]),) if account in book else ()


def _origin_close_enough(
    left: float,
    right: float,
) -> bool:
    """Compare two amounts using only the physical stock in this book."""
    # Share vectors do not accumulate absolute rounding residues: they are
    # projected from the current physical stock on each query. Thus only the
    # current amounts set the tolerance scale; sibling flows and history do not.
    scale = max(abs(float(left)), abs(float(right)))
    return abs(float(left) - float(right)) <= (
        scale * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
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
