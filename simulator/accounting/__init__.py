"""Molar atom accounting primitives."""

from simulator.accounting.exceptions import (
    AccountingError,
    MaterialOriginError,
    OriginUnresolvedError,
    AccountCreditPolicyError,
    OverdraftError,
    PoolWithdrawalError,
    UnbalancedTransitionError,
    UnknownSpeciesError,
)
from simulator.accounting.formulas import (
    ATOMIC_WEIGHTS_G_PER_MOL,
    SpeciesFormula,
    coerce_species_formula,
    load_species_formulas,
    parse_formula,
    resolve_species_formula,
)
from simulator.accounting.ledger import (
    AccountPolicy,
    AtomLedger,
    LedgerTransition,
)
from simulator.accounting.lots import (
    ATTRIBUTION_METHODS,
    MATERIAL_ORIGINS,
    MaterialLot,
)

__all__ = [
    "ATOMIC_WEIGHTS_G_PER_MOL",
    "AccountPolicy",
    "AccountingQueries",
    "AccountingError",
    "ATTRIBUTION_METHODS",
    "AtomLedger",
    "LedgerTransition",
    "MaterialLot",
    "MATERIAL_ORIGINS",
    "MaterialOriginError",
    "OriginUnresolvedError",
    "AccountCreditPolicyError",
    "OverdraftError",
    "PoolWithdrawalError",
    "SpeciesFormula",
    "UnbalancedTransitionError",
    "UnknownSpeciesError",
    "coerce_species_formula",
    "condensation_stage_purity_pct",
    "load_species_formulas",
    "parse_formula",
    "resolve_species_formula",
    "stage_purity",
    "wall_deposit_candidate_for_surface_kg",
    "wall_deposit_candidate_kg",
    "wall_deposit_candidates_by_segment_kg",
]


def __getattr__(name: str) -> object:
    # Only the query exports need vapour instrumentation. Loading it for
    # basic formulas would re-enter fe_redox through the melt backends.
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from simulator.accounting import queries

    value = getattr(queries, name)
    globals()[name] = value
    return value
