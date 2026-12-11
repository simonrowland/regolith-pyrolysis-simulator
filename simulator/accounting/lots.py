"""Material lots used by atom ledger transitions."""

from __future__ import annotations

import math
from copy import deepcopy
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from simulator.accounting.exceptions import AccountingError, PoolWithdrawalError
from simulator.accounting.formulas import resolve_species_formula
from simulator.scalar_boundary import is_declared_real_scalar

EMPTY_KG_TOLERANCE = 1e-12
MATERIAL_ORIGINS = frozenset({"feedstock", "reagent"})
ATTRIBUTION_METHODS = frozenset({"tracked", "pool_ratio"})
# Origin-pool allocation has no absolute tolerance: for available pool A
# [mol-atoms], the only permitted overdraw is 5e-14*A, i.e. 5e-12 percent.
# A fixed 1e-18 mol-atoms would exceed that gate for sufficiently small pools.
POOL_WITHDRAWAL_ABSOLUTE_TOLERANCE = 0.0
POOL_WITHDRAWAL_RELATIVE_TOLERANCE = 5.0e-14


def _is_full_stock_kg_request(requested_kg: float, stored_kg: float) -> bool:
    """Recognize a kg identity request within four representable kg steps.

    Premise: identity transfers may round once on the caller's kg projection.
    Algebra: compare the request with canonical stored kg using four ULPs of
    those kg values, without mixing in a mol or atom tolerance. Units are kg.
    Limit: requests farther than four kg ULPs remain partial, regardless of
    the ledger's wider relative conservation gate.
    """
    requested = float(requested_kg)
    stored = float(stored_kg)
    return (
        stored > 0.0
        and abs(requested - stored)
        <= 4.0 * max(math.ulp(requested), math.ulp(stored))
    )


def _close_largest_bucket_residue(
    shares: Mapping[str, float],
    total: float,
    *,
    upper_bounds: Mapping[str, float] | None = None,
    reference_total: float | None = None,
) -> dict[str, float]:
    """Put bounded floating-point closure on available bucket stock.

    Premise: arithmetic shares should sum to the requested mol-atom total.
    Algebra: residue = total - fsum(shares), and the largest bucket absorbs
    it if its own stock bound admits the adjustment; the gate is
    ``5e-14*max(abs(total), abs(reference_total))``. If no bucket can absorb
    the whole residue, split it pro-rata over bucket headroom. Units remain
    mol-atoms; the relative bound is 5e-12 percent with no absolute floor.
    Limits: an empty pool, larger residue, or insufficient total headroom
    refuses, so closure cannot mint atoms.
    """
    target = _pool_number(total, "bucket total")
    if target < 0.0:
        raise PoolWithdrawalError("bucket total must be non-negative")
    reference = abs(target)
    if reference_total is not None:
        reference = max(
            reference,
            abs(_pool_number(reference_total, "bucket reference total")),
        )
    result: dict[str, float] = {}
    for key, raw_amount in shares.items():
        amount = _pool_number(raw_amount, f"bucket share {key}")
        if amount < 0.0:
            raise PoolWithdrawalError(f"negative bucket share {key}")
        if amount > 0.0:
            result[str(key)] = amount
    try:
        residue = target - math.fsum(result.values())
    except OverflowError as exc:
        raise PoolWithdrawalError("bucket total is non-finite") from exc
    if not math.isfinite(residue):
        raise PoolWithdrawalError("bucket residue is non-finite")
    if residue == 0.0:
        return result
    if residue > 0.0 and upper_bounds is not None:
        # A positive share can underflow to zero while its source still has
        # stock; include that stock as headroom for the bounded correction.
        for key, raw_cap in upper_bounds.items():
            name = str(key)
            if name in result:
                continue
            cap = _pool_number(raw_cap, f"bucket upper bound {name}")
            if cap < 0.0:
                raise PoolWithdrawalError("bucket upper bound must be non-negative")
            if cap > 0.0:
                result[name] = 0.0
    tolerance = reference * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
    if not result or abs(residue) > tolerance:
        raise PoolWithdrawalError(
            f"bucket residue {residue:.12g} exceeds relative closure gate"
        )

    capacities: dict[str, float] = {}
    upper: dict[str, float] = {}
    for key, amount in result.items():
        if upper_bounds is None:
            cap = math.inf
        else:
            cap = _pool_number(
                upper_bounds.get(key, 0.0), f"bucket upper bound {key}"
            )
            if cap < 0.0:
                raise PoolWithdrawalError("bucket upper bound must be non-negative")
        upper[key] = cap
        capacities[key] = (
            max(0.0, cap - amount)
            if residue > 0.0
            else amount
        )

    def _can_absorb(key: str, amount: float) -> bool:
        adjusted = result[key] + amount
        return (
            adjusted >= 0.0
            and (upper_bounds is None or adjusted <= upper[key])
        )

    candidates = [
        key
        for key in result
        if capacities[key] >= abs(residue) and _can_absorb(key, residue)
    ]
    if candidates:
        largest = max(candidates, key=lambda key: (result[key], key))
        result[largest] += residue
        return {key: value for key, value in result.items() if value > 0.0}

    total_headroom = math.fsum(capacities.values())
    if total_headroom < abs(residue):
        raise PoolWithdrawalError(
            "bucket residue exceeds total available headroom"
        )
    # No single bounded bucket can absorb the residue. Divide it by each
    # bucket's remaining capacity, putting the final floating residue on the
    # largest-capacity bucket so no share exceeds its source stock.
    last = max(capacities, key=lambda key: (capacities[key], key))
    applied_parts: list[float] = []
    for key in sorted(capacities):
        if key == last or capacities[key] <= 0.0:
            continue
        # Divide first: at subnormal pool scales, ``residue * capacity`` can
        # underflow even though the dimensionless headroom fraction and the
        # final correction are both representable.
        adjustment = residue * (capacities[key] / total_headroom)
        if adjustment == 0.0:
            continue
        if not _can_absorb(key, adjustment):
            raise PoolWithdrawalError("bucket residue exceeded split headroom")
        result[key] += adjustment
        applied_parts.append(adjustment)
    final_adjustment = residue - math.fsum(applied_parts)
    if not _can_absorb(last, final_adjustment):
        raise PoolWithdrawalError("bucket residue exceeded split headroom")
    result[last] += final_adjustment
    return {key: value for key, value in result.items() if value > 0.0}


def _species_moles_from_kg(
    species: str,
    kg: float,
    registry: Mapping[str, Any] | None,
    *,
    amount_basis: Any = None,
    retained_moles: Mapping[str, Any] | None = None,
) -> float:
    formula = resolve_species_formula(species, registry)
    if (
        amount_basis == "mol"
        and isinstance(retained_moles, Mapping)
        and species in retained_moles
    ):
        amount = float(retained_moles[species])
        if not math.isfinite(amount) or amount < 0.0:
            raise AccountingError(
                f"mol-basis amount for species {species!r} must be "
                "finite and non-negative"
            )
        return amount
    return kg / formula.molar_mass_kg_per_mol()


def allocate_pool_withdrawal(
    balances: Mapping[str, float],
    withdrawal: float,
    *,
    absolute_tolerance: float = POOL_WITHDRAWAL_ABSOLUTE_TOLERANCE,
    dust_notes: list | None = None,
) -> dict[str, float]:
    """Allocate one withdrawal over a declared well-mixed pool.

    Withdrawals above available by more than the effective tolerance refuse.
    Within that band the request is clipped to available and, when
    ``dust_notes`` is provided, a typed ``pool_withdrawal_clip`` note is
    appended (Ferry V / V1-S13 — no silent clip without a dust note channel).
    """

    available_by_origin: dict[str, float] = {}
    for origin, raw_amount in balances.items():
        amount = _pool_number(raw_amount, f"pool balance {origin}")
        if amount < 0.0:
            raise PoolWithdrawalError(
                f"invalid pool balance {origin}={raw_amount!r}"
            )
        if amount > 0.0:
            available_by_origin[str(origin)] = amount
    try:
        available = math.fsum(available_by_origin.values())
    except OverflowError as exc:
        raise PoolWithdrawalError("pool available balance is non-finite") from exc
    if not math.isfinite(available):
        raise PoolWithdrawalError("pool available balance is non-finite")
    amount = _pool_number(withdrawal, "pool withdrawal")
    reference_total = max(abs(amount), abs(available))
    absolute = _pool_number(absolute_tolerance, "pool absolute tolerance")
    if absolute < 0.0:
        raise PoolWithdrawalError(
            f"pool absolute tolerance must be non-negative, got {absolute:.12g}"
        )
    tolerance = max(
        absolute,
        available * POOL_WITHDRAWAL_RELATIVE_TOLERANCE,
    )
    if amount < -tolerance:
        raise PoolWithdrawalError(
            f"pool withdrawal must be non-negative, got {amount:.12g}"
        )
    if amount > available and amount - available > tolerance:
        raise PoolWithdrawalError(
            f"pool withdrawal exceeds available balance: "
            f"withdrawal={amount:.12g}, available={available:.12g}"
        )
    clipped_dust = max(0.0, amount - available) if amount > available else 0.0
    amount = min(max(0.0, amount), available)
    if clipped_dust > 0.0 and dust_notes is not None:
        dust_notes.append(
            {
                "kind": "pool_withdrawal_clip",
                "dust": clipped_dust,
                "available": available,
                "tolerance": tolerance,
            }
        )
    if amount <= 0.0 or available <= 0.0:
        return {}
    shares = {
        origin: min(
            available_by_origin[origin],
            max(0.0, amount * (available_by_origin[origin] / available)),
        )
        for origin in sorted(available_by_origin)
    }
    return _close_largest_bucket_residue(
        shares,
        amount,
        upper_bounds=available_by_origin,
        reference_total=reference_total,
    )


def _pool_number(value: Any, label: str) -> float:
    try:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError
        amount = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PoolWithdrawalError(f"invalid {label}") from exc
    if not math.isfinite(amount):
        raise PoolWithdrawalError(f"invalid {label}")
    return amount


class _FrozenMapping(Mapping[Any, Any]):
    def __init__(self, data: Mapping[Any, Any]) -> None:
        self._data = MappingProxyType(dict(data))

    def __getitem__(self, key: Any) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(dict(self._data))

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Mapping):
            return dict(self._data) == dict(other)
        return False

    def _immutable(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("material lot metadata is immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable
    __ior__ = _immutable


def _freeze_meta(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _FrozenMapping(
            {key: _freeze_meta(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_meta(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_meta(item) for item in value)
    return deepcopy(value)


def _thaw_meta(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_meta(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_thaw_meta(item) for item in value)
    if isinstance(value, frozenset):
        return frozenset(_thaw_meta(item) for item in value)
    return value


def _nonzero_mol_basis_species(meta: Mapping[str, Any]) -> frozenset[str]:
    if meta.get("amount_basis") != "mol":
        return frozenset()
    species_mol = meta.get("species_mol", {})
    if not isinstance(species_mol, Mapping):
        return frozenset()
    return frozenset(
        str(species).strip()
        for species, amount in species_mol.items()
        if float(amount) != 0.0
    )


@dataclass(frozen=True)
class MaterialLot:
    """Species masses associated with one account."""

    account: str
    species_kg: Mapping[str, float]
    source: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)
    material_origin: str | None = None
    origin_atom_moles: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    attribution_method_by_element: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        account = str(self.account).strip()
        if not account:
            raise AccountingError("account is required")

        meta = dict(self.meta or {})
        nonzero_mol_species = _nonzero_mol_basis_species(meta)
        normalized: dict[str, float] = {}
        for species, kg in dict(self.species_kg).items():
            name = str(species).strip()
            if not name:
                raise AccountingError("species name is required")
            value = float(kg)
            if not math.isfinite(value):
                raise AccountingError(f"mass for species {name!r} must be finite")
            if value < -EMPTY_KG_TOLERANCE:
                raise AccountingError(f"lot mass for species {name!r} must be non-negative")
            if name in nonzero_mol_species and value < 0.0:
                raise AccountingError(
                    f"mol-basis lot mass for species {name!r} must be non-negative"
                )
            if (
                value <= 0.0
                and abs(value) <= EMPTY_KG_TOLERANCE
                and name not in nonzero_mol_species
            ):
                value = 0.0
            normalized[name] = normalized.get(name, 0.0) + value

        missing_mol_species = {
            species
            for species in nonzero_mol_species
            if normalized.get(species, 0.0) == 0.0
        }
        if missing_mol_species:
            names = ", ".join(sorted(missing_mol_species))
            raise AccountingError(
                "mol-basis lot cannot represent nonzero species mass for "
                f"{names}"
            )

        object.__setattr__(self, "account", account)
        object.__setattr__(self, "species_kg", MappingProxyType(dict(sorted(normalized.items()))))
        object.__setattr__(self, "source", str(self.source or ""))
        object.__setattr__(self, "meta", _freeze_meta(meta))
        origin = None if self.material_origin is None else str(self.material_origin).strip()
        if origin not in MATERIAL_ORIGINS | {None}:
            raise AccountingError(
                f"material_origin must be one of {sorted(MATERIAL_ORIGINS)}, got {origin!r}"
            )
        origin_atoms: dict[str, dict[str, float]] = {}
        for raw_origin, raw_elements in dict(self.origin_atom_moles or {}).items():
            typed_origin = str(raw_origin).strip()
            if typed_origin not in MATERIAL_ORIGINS:
                raise AccountingError(f"unsupported material origin {typed_origin!r}")
            if not isinstance(raw_elements, Mapping):
                raise AccountingError(
                    f"origin atom allocation for {typed_origin!r} must be a mapping"
                )
            elements: dict[str, float] = {}
            for raw_element, raw_amount in raw_elements.items():
                element = str(raw_element).strip()
                amount = float(raw_amount)
                if not element:
                    raise AccountingError("origin atom allocation requires an element")
                if not math.isfinite(amount) or amount < 0.0:
                    raise AccountingError(
                        f"origin atom allocation {typed_origin}.{element} "
                        "must be finite and non-negative"
                    )
                if amount > 0.0:
                    elements[element] = amount
            if elements:
                origin_atoms[typed_origin] = dict(sorted(elements.items()))
        methods: dict[str, str] = {}
        for raw_element, raw_method in dict(
            self.attribution_method_by_element or {}
        ).items():
            element = str(raw_element).strip()
            method = str(raw_method).strip()
            if not element:
                raise AccountingError("origin attribution requires an element")
            if method not in ATTRIBUTION_METHODS:
                raise AccountingError(
                    f"unsupported origin attribution method {method!r}"
                )
            methods[element] = method
        object.__setattr__(self, "material_origin", origin)
        object.__setattr__(self, "origin_atom_moles", _freeze_meta(origin_atoms))
        object.__setattr__(
            self,
            "attribution_method_by_element",
            _freeze_meta(dict(sorted(methods.items()))),
        )

    def without_empty(self, tolerance_kg: float = EMPTY_KG_TOLERANCE) -> "MaterialLot":
        nonzero_mol_species = _nonzero_mol_basis_species(self.meta)
        kept = {
            species: kg
            for species, kg in self.species_kg.items()
            if abs(kg) > tolerance_kg or species in nonzero_mol_species or kg > 0.0
        }
        return MaterialLot(
            self.account,
            kept,
            source=self.source,
            meta=self.meta,
            material_origin=self.material_origin,
            origin_atom_moles=self.origin_atom_moles,
            attribution_method_by_element=self.attribution_method_by_element,
        )

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        """Rebuild immutable views after crossing a pickle boundary."""
        return (
            type(self),
            (
                self.account,
                dict(self.species_kg),
                self.source,
                _thaw_meta(self.meta),
                self.material_origin,
                _thaw_meta(self.origin_atom_moles),
                _thaw_meta(self.attribution_method_by_element),
            ),
        )

    def total_mass_kg(self, registry: Mapping[str, Any] | None = None) -> float:
        if registry is not None:
            for species in self.species_kg:
                resolve_species_formula(species, registry)
        return sum(self.species_kg.values())

    @property
    def kg_total(self) -> float:
        return self.total_mass_kg()

    @property
    def species_moles(self) -> "_SpeciesMolesView":
        return _SpeciesMolesView(self)

    @property
    def atom_moles(self) -> "_AtomMolesView":
        return _AtomMolesView(self)

    def species_moles_for(self, registry: Mapping[str, Any] | None = None) -> dict[str, float]:
        moles: dict[str, float] = {}
        for species, kg in self.species_kg.items():
            moles[species] = _species_moles_from_kg(
                species,
                kg,
                registry,
                amount_basis=self.meta.get("amount_basis"),
                retained_moles=self.meta.get("species_mol"),
            )
        return moles

    def atom_moles_for(self, registry: Mapping[str, Any] | None = None) -> dict[str, float]:
        atoms: defaultdict[str, float] = defaultdict(float)
        for species, moles in self.species_moles_for(registry).items():
            formula = resolve_species_formula(species, registry)
            for element, atom_moles in formula.atom_moles(moles).items():
                atoms[element] += atom_moles
        return dict(sorted(atoms.items()))


class _DerivedMolesView(Mapping[str, float]):
    def __init__(self, lot: MaterialLot) -> None:
        self._lot = lot

    def __call__(self, registry: Mapping[str, Any] | None = None) -> dict[str, float]:
        return self._data(registry)

    def __getitem__(self, key: str) -> float:
        return self._data(None)[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data(None))

    def __len__(self) -> int:
        return len(self._data(None))

    def __repr__(self) -> str:
        return repr(self._data(None))

    def _data(self, registry: Mapping[str, Any] | None) -> dict[str, float]:
        raise NotImplementedError


class _SpeciesMolesView(_DerivedMolesView):
    def _data(self, registry: Mapping[str, Any] | None) -> dict[str, float]:
        return self._lot.species_moles_for(registry)


class _AtomMolesView(_DerivedMolesView):
    def _data(self, registry: Mapping[str, Any] | None) -> dict[str, float]:
        return self._lot.atom_moles_for(registry)
