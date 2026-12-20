"""Referential integrity and conditional-field rules (v2.1).

Order: this validator, then validity gates (``run_validity_gates`` on
each Residual's reference), then identity_equal, then metric/score
policy (chunk 2). A failed gate requires Residual.status=refused, no
numeric, score_eligible=false. A definitional exclusion requires its typed
payload and has neither numeric nor refusal data. Missing required identity
axes become
``unknown`` for archival storage; they never equal another hole.

Ambiguity resolutions:
- ``derived_from`` / ``experiment_id`` / ``work_id`` must resolve inside the
  supplied record set. Ancestry must be acyclic.
- Conditional C() fields: literature requires work_id, locator, source_id,
  read_from; synthetic requires simulated_experiment_id; derived requires
  derived_from + derivation; prediction requires engine + authority;
  fallback notices require from/to; domain notices require band;
  projection notices require dropped; crystal species require polymorph
  (value or unknown, never guessed unspecified).
- Residual: numeric iff match/mismatch/no_band; refusal iff refused; exclusion
  iff excluded; candidate
  required when execution is produced; candidate_request required when no
  candidate; attempted_unavailable requires call_evidence.
  ``score_eligible`` cannot be true when status is refused or excluded,
  admission is not admitted, evidence is not measured_*, identity_equal is not
  equal, or a vapour-equilibrium residual carries a blocking pressure
  qualification (floor_inversion / fallback / pressure_provenance_unknown
  on p_sat, p_partial, or p_reference). A score_eligible row's source
  relation is independent or unknown. Proven same_input, training,
  quoted_overlap, and correlated stay out. catalog_evaluator stays out
  unless the relation resolves independent, because its rows are the
  catalogue compiled from our measured rows. openimcc unknown stays
  ineligible as same-input pending lineage until t-1874. A claimed independent
  relation still requires complete resolved observation/table lineage
  with no overlap; incomplete or unresolvable sources imply unknown,
  never independence; same work alone is not circular. Work/source/file
  aliases expand to registered observation/table inputs and are not
  independence. Direct resolution
  and alias expansion use one corpus asset registry. Reference lineage
  includes TABLE_CSV assets consumed through read_from; any other
  nonempty read_from that is not a registered source asset is
  unresolvable. Diagnostic numeric
  residuals with those notices remain valid at score_eligible=False (M02).
  Live clamps are chunk 2.
- Compilation pairs with legitimate ``not_applicable`` axes are valid
  records. The validator must not refuse them.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Iterable, Iterator, Sequence

from simulator.battery.enums import (
    AdmissionStatus,
    AssetRole,
    Authority,
    EvidenceClass,
    ExecutionState,
    ExperimentKind,
    FORMATION_QUANTITIES,
    FO2Channel,
    IdentityEqualKind,
    MEASURED_EVIDENCE,
    NoticeKind,
    Phase,
    QUANTITY_UNITS,
    QuotedTargetKind,
    Quantity,
    RefusalReason,
    ResidualExclusionKind,
    ResidualStatus,
    SourceRelation,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.identity import (
    Identity,
    bar_to_pa,
    identity_equal,
    profile_for,
    quantity_token,
    validate_quantity_profile,
)
from simulator.battery.source_declarations import SOURCE_DECLARATIONS
from simulator.battery.records import (
    Bench,
    Experiment,
    Located,
    Notice,
    Observation,
    QuotedFrom,
    Reaction,
    Residual,
    Species,
    StandardState,
    SourceMethodUncertainty,
    State,
    SweepGas,
    SweepGasComponent,
    ApproxPressure,
    Value,
    Work,
    _is_source_internally_inconsistent,
    _value_has_numeric_value,
    as_decimal,
    nominal_pressure_pa,
    phase_token,
    union_notices,
)
from simulator.battery.oxygen_balance import (
    has_own_engine_solved_oxygen_balance,
)
from simulator.battery.source_lineage import (
    coefficient_lineage_sources,
)
from simulator.accounting.formulas import (
    atoms_parse_formula_else_janaf,
    parse_formula,
)
from simulator.battery.validity import (
    _partial_pressure_observations_by_experiment,
    run_validity_gates,
)
from simulator.battery.phase_resolution import identity_with_phase_decision
from simulator.reference_data.janaf import formula_composition

_PAREN_GROUP_RE = re.compile(r"\(([A-Za-z0-9]+)\)(\d*)")


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    reason: RefusalReason
    detail: str


@dataclass(frozen=True)
class ValidationNotice:
    """A counted, non-failing validation item attributed to one source."""

    code: str
    source_id: str
    count: int


_ADVISORY_REASONS = frozenset({RefusalReason.IDENTITY_INCOMPLETE})
_DERIVATION_EVIDENCE_CLASSES = frozenset(
    {EvidenceClass.MODEL_DERIVED, EvidenceClass.MEASURED_REDUCED}
)
_OBSERVATION_ISSUE_PATH = re.compile(r"^observation\[(.+?)\](?:\.(.*))?$")

# v2.1 vapour-equilibrium blocking qualifications. Sibling activity is
# not blocked by a pressure-only floor (quantity-scoped affected_quantities).
_VAPOUR_EQUILIBRIUM = frozenset(
    {Quantity.P_SAT, Quantity.P_PARTIAL, Quantity.P_REFERENCE}
)
_PRESSURE_BLOCKING_NOTICES = frozenset(
    {
        NoticeKind.FLOOR_INVERSION,
        NoticeKind.FALLBACK,
        NoticeKind.PRESSURE_PROVENANCE_UNKNOWN,
        NoticeKind.UNVERIFIED_APPARATUS,
    }
)
_CERTIFICATION_DOWNGRADE_NOTICES = frozenset(
    {NoticeKind.OUT_OF_GAMMA_DOMAIN, NoticeKind.OUT_OF_CERTIFIED_BAND}
)


@dataclass(frozen=True)
class ValidationReport:
    issues: tuple[ValidationIssue, ...]
    notices: tuple[ValidationNotice, ...] = ()

    @property
    def ok(self) -> bool:
        return not any(i.reason not in _ADVISORY_REASONS for i in self.issues)

    @property
    def hard_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.reason not in _ADVISORY_REASONS)

    @property
    def hard_issues_by_observation(self) -> Mapping[str, tuple[ValidationIssue, ...]]:
        grouped: dict[str, list[ValidationIssue]] = {}
        for issue in self.hard_issues:
            location = observation_issue_location(issue.path)
            if location is not None:
                grouped.setdefault(location[0], []).append(issue)
        return {
            observation_id: tuple(issues)
            for observation_id, issues in grouped.items()
        }


def observation_issue_location(path: str) -> tuple[str, str] | None:
    """Return an observation ID and field from a validation issue path."""

    match = _OBSERVATION_ISSUE_PATH.match(path)
    if match is None:
        return None
    return match.group(1), match.group(2) or ""


def _unavailable_missing_input_work_items(
    observations: Mapping[str, Observation],
) -> tuple[Observation, ...]:
    """Return derived unavailable observations whose input still needs grounding."""

    return tuple(
        sorted(
            (
                observation
                for observation in observations.values()
                if observation.evidence.class_.is_value
                and observation.evidence.class_.value in _DERIVATION_EVIDENCE_CLASSES
                and observation.value.kind is ValueKind.UNAVAILABLE
                and observation.derivation is None
            ),
            key=lambda observation: observation.observation_id,
        )
    )


def _issue(path: str, reason: RefusalReason, detail: str) -> ValidationIssue:
    return ValidationIssue(path, reason, detail)


def _check_located(
    path: str,
    located: Located[Any],
    issues: list[ValidationIssue],
    *,
    empirical: bool,
) -> None:
    if empirical and located.state.is_value and located.locator is None:
        issues.append(
            _issue(
                path,
                RefusalReason.CONDITIONAL_FIELD,
                "empirical Located value requires a locator",
            )
        )


def _located_decimal_value(located: Located[Any] | None) -> Any:
    if located is None or not located.state.is_value or located.state.value is None:
        return None
    if isinstance(located.state.value, Value):
        if located.state.value.kind is ValueKind.POINT:
            return located.state.value.point
        return located.state.value
    try:
        return as_decimal(located.state.value)
    except TypeError:
        return located.state.value


def _reconcile_identity_axis(
    path: str,
    identity_state: Any,
    experiment_located: Located[Any] | None,
    point_located: Located[Any] | None,
    issues: list[ValidationIssue],
) -> None:
    if identity_state is None or not identity_state.is_value or identity_state.value is None:
        return
    source = point_located if point_located is not None else experiment_located
    source_value = _located_decimal_value(source)
    if source_value is None:
        return
    if isinstance(identity_state.value, ApproxPressure):
        # Reconciliation compares the printed point. The band is not a
        # second number, and as_decimal refuses it.
        ident_value = nominal_pressure_pa(identity_state.value)
    else:
        try:
            ident_value = as_decimal(identity_state.value)
        except TypeError:
            ident_value = identity_state.value
    if isinstance(ident_value, Decimal) and not ident_value.is_finite():
        issues.append(
            _issue(
                path,
                RefusalReason.INVALID_IDENTITY,
                "identity numeric must be finite",
            )
        )
        return
    matches = ident_value == source_value
    if isinstance(source_value, Value):
        if source_value.kind is ValueKind.BOUND:
            if source_value.bound_operator == "<":
                matches = ident_value < source_value.bound_value
            elif source_value.bound_operator in {"<=", "≤"}:
                matches = ident_value <= source_value.bound_value
            elif source_value.bound_operator == ">":
                matches = ident_value > source_value.bound_value
            elif source_value.bound_operator in {">=", "≥"}:
                matches = ident_value >= source_value.bound_value
            else:
                issues.append(
                    _issue(
                        path,
                        RefusalReason.INVALID_IDENTITY,
                        f"unsupported pressure bound operator "
                        f"{source_value.bound_operator!r}",
                    )
                )
                return
        elif source_value.kind is ValueKind.INTERVAL:
            matches = (
                source_value.interval_low
                <= ident_value
                <= source_value.interval_high
            )
        else:
            return
    if not matches:
        issues.append(
            _issue(
                path,
                RefusalReason.INVALID_IDENTITY,
                "identity disagrees with Experiment conditions / point_conditions",
            )
        )


def _walk_located(
    obj: object,
    path: str,
    issues: list[ValidationIssue],
    seen: set[int] | None = None,
    *,
    empirical: bool,
) -> None:
    if obj is None:
        return
    if seen is None:
        seen = set()
    marker = id(obj)
    if marker in seen:
        return
    seen.add(marker)
    if isinstance(obj, Located):
        _check_located(path, obj, issues, empirical=empirical)
        if obj.inference is not None:
            _walk_located(obj.inference, f"{path}.inference", issues, seen, empirical=empirical)
        return
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            _walk_located(value, f"{path}.{key}", issues, seen, empirical=empirical)
        return
    if isinstance(obj, (tuple, list)):
        for i, value in enumerate(obj):
            _walk_located(value, f"{path}[{i}]", issues, seen, empirical=empirical)
        return
    if is_dataclass(obj) and not isinstance(obj, type):
        for field in fields(obj):
            _walk_located(
                getattr(obj, field.name), f"{path}.{field.name}", issues, seen, empirical=empirical
            )


def _is_printed_observation(observation: Observation) -> bool:
    """Engine/candidate rows never supply a printed ΔfG↔logK half."""

    if observation.engine is not None:
        return False
    ev = observation.evidence.class_
    return not (ev.is_value and ev.value is EvidenceClass.ENGINE_PREDICTION)


def _table_identity_matches(left: Identity, right: Identity) -> bool:
    return (
        left.species.formula == right.species.formula
        and left.species.phase == right.species.phase
        and left.temperature_K == right.temperature_K
        and left.reaction == right.reaction
        and left.per == right.per
        and left.formation_elements == right.formation_elements
        and left.standard_pressure_Pa == right.standard_pressure_Pa
    )


def _table_pair_payload(delta_obs: Observation, log_obs: Observation) -> dict | None:
    ident = delta_obs.identity
    if not isinstance(ident, Identity):
        return None
    if delta_obs.value.kind is not ValueKind.POINT or log_obs.value.kind is not ValueKind.POINT:
        return None
    if ident.temperature_K is None or not ident.temperature_K.is_value:
        return None
    return {
        "delta_fG_kJ_mol": delta_obs.value.point,
        "log10_Kf": log_obs.value.point,
        "T_K": ident.temperature_K.value,
        "per": None if ident.per is None or not ident.per.is_value else ident.per.value,
        "standard_pressure_Pa": None
        if ident.standard_pressure_Pa is None or not ident.standard_pressure_Pa.is_value
        else ident.standard_pressure_Pa.value,
        "reaction_id": ident.species.formula,
        "printed_log10_Kf": log_obs.observation_id,
    }


def build_printed_thermo_index(
    observations: Mapping[str, Observation],
) -> dict[tuple[str, Quantity], tuple[Observation, ...]]:
    """Printed ΔfG and log10 Kf points, keyed by experiment and quantity.

    One pass. Series rows stay out: a series is not a point pair, and
    ``_table_pair_payload`` would drop it. Callers that score every cell
    pass this in so each cell does not walk the store.
    """

    buckets: dict[tuple[str, Quantity], list[Observation]] = {}
    for other in observations.values():
        if not _is_printed_observation(other):
            continue
        other_ident = other.identity
        if not isinstance(other_ident, Identity):
            continue
        quantity = quantity_token(other_ident)
        if quantity not in {Quantity.DELTA_FG, Quantity.LOG10_KF}:
            continue
        if other.value.kind is not ValueKind.POINT:
            continue
        buckets.setdefault((other.experiment_id, quantity), []).append(other)
    return {key: tuple(rows) for key, rows in buckets.items()}


def _table_partners(
    reference: Observation,
    observations: Mapping[str, Observation],
    want: Quantity,
    index: Mapping[tuple[str, Quantity], tuple[Observation, ...]] | None,
) -> Iterator[Observation]:
    if index is None:
        for other in observations.values():
            if other.observation_id == reference.observation_id:
                continue
            if other.experiment_id != reference.experiment_id:
                continue
            if not _is_printed_observation(other):
                continue
            yield other
        return
    for other in index.get((reference.experiment_id, want), ()):
        if other.observation_id != reference.observation_id:
            yield other


def _table_payloads(
    reference: Observation,
    observations: Mapping[str, Observation],
    index: Mapping[tuple[str, Quantity], tuple[Observation, ...]] | None = None,
) -> tuple[dict, ...]:
    """Every printed ΔfG / log10_Kf pair at the complete identity point."""

    ident = reference.identity
    if not isinstance(ident, Identity):
        return ()
    ident_q = quantity_token(ident)
    if ident_q not in {Quantity.DELTA_FG, Quantity.LOG10_KF}:
        return ()
    if not _is_printed_observation(reference):
        return ()
    want = Quantity.LOG10_KF if ident_q is Quantity.DELTA_FG else Quantity.DELTA_FG
    payloads: list[dict] = []
    for other in _table_partners(reference, observations, want, index):
        other_ident = other.identity
        if not isinstance(other_ident, Identity) or quantity_token(other_ident) is not want:
            continue
        if not _table_identity_matches(ident, other_ident):
            continue
        delta_obs = reference if ident_q is Quantity.DELTA_FG else other
        log_obs = other if ident_q is Quantity.DELTA_FG else reference
        payload = _table_pair_payload(delta_obs, log_obs)
        if payload is not None:
            payloads.append(payload)
    return tuple(payloads)


def _pressure_blocking_notices(
    *groups: tuple[Notice, ...] | None,
    oxygen_balance_effusion_solved: bool = False,
) -> tuple[Notice, ...]:
    notices = tuple(notice for group in groups if group for notice in group)
    found: list[Notice] = []
    for notice in notices:
        if notice.kind not in _PRESSURE_BLOCKING_NOTICES:
            continue
        if (
            oxygen_balance_effusion_solved
            and notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
            and notice.reason.startswith("fO2_Pa is a DERIVED condition")
        ):
            continue
        if any(q in _VAPOUR_EQUILIBRIUM for q in notice.affected_quantities):
            found.append(notice)
    return tuple(found)


def _expand_parenthetical_groups(formula: str) -> str:
    """Expand (OH)4-style groups so JANAF tokenisation can see the atoms.

    B1544 prints hydrated formulas this way. formula_composition returns None
    for the unexpanded string because the rebuilt token stream cannot match
    the parentheses; that is not an unbalanced reaction.
    """

    text = formula
    while True:
        match = _PAREN_GROUP_RE.search(text)
        if match is None:
            break
        inner = match.group(1)
        count = int(match.group(2) or "1")
        text = text[: match.start()] + inner * count + text[match.end() :]
    return text


def _accounting_composition(formula: str) -> tuple[tuple[str, float], ...] | None:
    """Atom counts from the ledger parser the USGS generators already use.

    JANAF formula_composition treats the `.5` in CuSO4.5H2O as decimal
    oxygen (O4.5 + H2O) because its token stream has no hydrate split.
    The generator built the formation reaction from parse_formula, which
    reads `.5H2O` as five waters. Using that parser here is the balance
    check against the reaction that was stored, not a second chemistry.
    """

    try:
        parsed = parse_formula(formula)
    except Exception:
        return None
    return tuple(
        sorted((element, float(count)) for element, count in parsed.elements.items())
    )


def _term_composition(formula: str) -> tuple[tuple[str, float], ...] | None:
    # Dotted hydrates/mixtures (CuSO4.5H2O, 3Al2O3.2SiO2) and bracket
    # groups are not JANAF tokens. The molar-mass owner tries
    # parse_formula first, so a hydrate is not read as decimal oxygen
    # and a decimal subscript (NaO0.5, Fe0.947O, FeO1.5) still resolves.
    if "." in formula or "[" in formula:
        return atoms_parse_formula_else_janaf(formula)
    parsed = formula_composition(formula)
    if parsed is None:
        expanded = _expand_parenthetical_groups(formula)
        if expanded != formula and "(" not in expanded:
            parsed = formula_composition(expanded)
    if parsed is None:
        parsed = _accounting_composition(formula)
    return parsed


def _reaction_atom_balance(
    reaction: Reaction, *, janaf_decimal_subscripts: bool = False
) -> dict[str, float]:
    """Net element counts using the source's unambiguous formula parser."""

    net: dict[str, float] = {}
    for term in reaction.terms:
        formula = term.species.formula
        parsed = (
            formula_composition(formula)
            if janaf_decimal_subscripts and "." in formula
            else _term_composition(formula)
        )
        if parsed is None:
            net[f"?{term.species.formula}"] = net.get(f"?{term.species.formula}", 0.0) + float(
                term.coefficient
            )
            continue
        coeff = float(term.coefficient)
        for element, count in parsed:
            net[element] = net.get(element, 0.0) + coeff * float(count)
    return {el: n for el, n in net.items() if abs(n) > 1e-12}


def reaction_atom_balance(reaction: Reaction) -> dict[str, float]:
    """Net element counts. Empty dict means balanced (within 1e-12)."""

    return _reaction_atom_balance(reaction)


def _check_species(path: str, species: Species, issues: list[ValidationIssue]) -> None:
    token = phase_token(species)
    if token is Phase.CR:
        if species.polymorph is None:
            issues.append(
                _issue(
                    f"{path}.polymorph",
                    RefusalReason.POLYMORPH_UNRESOLVED,
                    "crystal phase requires a polymorph State (value or unknown); unspecified is invalid",
                )
            )
        elif species.polymorph.is_not_applicable:
            issues.append(
                _issue(
                    f"{path}.polymorph",
                    RefusalReason.POLYMORPH_UNRESOLVED,
                    "crystal polymorph cannot be not_applicable",
                )
            )
    elif token is None:
        pass
    elif species.polymorph is not None and species.polymorph.is_value:
        issues.append(
            _issue(
                f"{path}.polymorph",
                RefusalReason.INAPPLICABLE_AXIS,
                "non-crystal species cannot carry a polymorph value",
            )
        )
    charge = species.charge
    if charge is None:
        issues.append(
            _issue(
                f"{path}.charge",
                RefusalReason.IDENTITY_INCOMPLETE,
                "Species.charge is required; absence is not a measured zero",
            )
        )
    elif isinstance(charge, State) and charge.is_not_applicable:
        issues.append(
            _issue(
                f"{path}.charge",
                RefusalReason.INAPPLICABLE_AXIS,
                "charge is always applicable; not_applicable is invalid",
            )
        )


def _check_identity(
    path: str,
    identity: Identity,
    issues: list[ValidationIssue],
    *,
    source_id: str | None = None,
) -> None:
    q = quantity_token(identity)
    if identity.species is None:
        if q is not Quantity.LOG10_K_REACTION:
            issues.append(
                _issue(
                    f"{path}.species",
                    RefusalReason.IDENTITY_INCOMPLETE,
                    "species anchor is required for this quantity",
                )
            )
    else:
        _check_species(f"{path}.species", identity.species, issues)
    profile_outcome = validate_quantity_profile(identity)
    if profile_outcome.kind is IdentityEqualKind.INVALID_IDENTITY:
        issues.append(
            _issue(
                path,
                RefusalReason.INVALID_IDENTITY,
                profile_outcome.detail or ",".join(profile_outcome.fields),
            )
        )
    profile = profile_for(identity)
    for name in sorted(profile.required, key=str):
        state = getattr(identity, name)
        if state is None:
            # archival: missing required axis is unknown, not a hard refuse of
            # the record. Completeness is reported so equality will be unknown.
            issues.append(
                _issue(
                    f"{path}.{name}",
                    RefusalReason.IDENTITY_INCOMPLETE,
                    f"required axis {name} absent; stored as unknown for archival, never equals another hole",
                )
            )
        elif state.is_unknown:
            issues.append(
                _issue(
                    f"{path}.{name}",
                    RefusalReason.IDENTITY_INCOMPLETE,
                    f"required axis {name} is unknown",
                )
            )
    if identity.reaction is not None and identity.reaction.is_value and identity.reaction.value is not None:
        decimal_subscripts = SOURCE_DECLARATIONS.get(source_id or "", {}).get(
            "reaction_decimal_subscripts"
        )
        residual = _reaction_atom_balance(
            identity.reaction.value,
            janaf_decimal_subscripts=(
                decimal_subscripts is not None and decimal_subscripts.value is True
            ),
        )
        if residual:
            issues.append(
                _issue(
                    f"{path}.reaction",
                    RefusalReason.REACTION_UNBALANCED,
                    f"atom balance residual {residual}",
                )
            )
        for i, term in enumerate(identity.reaction.value.terms):
            _check_species(f"{path}.reaction.terms[{i}].species", term.species, issues)
            if q is not Quantity.LOG10_K_REACTION:
                continue
            term_path = f"{path}.reaction.terms[{i}]"
            if phase_token(term.species) is None:
                issues.append(
                    _issue(
                        f"{term_path}.species.phase",
                        RefusalReason.IDENTITY_INCOMPLETE,
                        "reaction K term phase is unknown",
                    )
                )
            state = term.standard_state
            if state is None or not state.is_value or state.value is None:
                issues.append(
                    _issue(
                        f"{term_path}.standard_state",
                        RefusalReason.IDENTITY_INCOMPLETE,
                        "reaction K term requires a resolved standard state",
                    )
                )
                continue
            standard = state.value
            if not isinstance(standard, StandardState):
                issues.append(
                    _issue(
                        f"{term_path}.standard_state",
                        RefusalReason.INVALID_IDENTITY,
                        "reaction K term standard_state must contain a StandardState",
                    )
                )
                continue
            standard_phase = phase_token(standard.endmember)
            term_phase = phase_token(term.species)
            if standard.endmember.formula != term.species.formula:
                issues.append(
                    _issue(
                        f"{term_path}.standard_state.endmember",
                        RefusalReason.INVALID_IDENTITY,
                        "term standard-state endmember formula must match the reaction species",
                    )
                )
            elif standard_phase is None:
                issues.append(
                    _issue(
                        f"{term_path}.standard_state.endmember.phase",
                        RefusalReason.IDENTITY_INCOMPLETE,
                        "term standard-state endmember phase is unknown",
                    )
                )
            elif term_phase is not None and standard_phase is not term_phase:
                issues.append(
                    _issue(
                        f"{term_path}.standard_state.endmember.phase",
                        RefusalReason.INVALID_IDENTITY,
                        "term standard-state phase must match the reaction species phase",
                    )
                )
            if (
                standard.reference_pressure_bar is not None
                and identity.standard_pressure_Pa is not None
                and identity.standard_pressure_Pa.is_value
                and identity.standard_pressure_Pa.value
                != bar_to_pa(standard.reference_pressure_bar)
            ):
                issues.append(
                    _issue(
                        f"{term_path}.standard_state.reference_pressure_bar",
                        RefusalReason.INVALID_IDENTITY,
                        "term standard-state pressure conflicts with reaction standard_pressure_Pa",
                    )
                )
    if (
        identity.formation_elements is not None
        and identity.formation_elements.is_value
        and identity.formation_elements.value is not None
    ):
        for element, species in identity.formation_elements.value:
            _check_species(f"{path}.formation_elements.{element}", species, issues)
    if (
        identity.formation_elements is not None
        and identity.formation_elements.is_value
        and identity.formation_elements.value is not None
        and not identity.formation_elements.value
    ):
        issues.append(
            _issue(
                f"{path}.formation_elements",
                RefusalReason.INVALID_IDENTITY,
                "formation_elements value cannot be empty",
            )
        )
    if (
        identity.reference_state is not None
        and identity.reference_state.is_value
        and identity.reference_state.value is not None
    ):
        _check_species(
            f"{path}.reference_state.endmember",
            identity.reference_state.value.endmember,
            issues,
        )
    if identity.reservoir is not None and identity.reservoir.is_value and identity.reservoir.value is not None:
        _check_species(f"{path}.reservoir", identity.reservoir.value, issues)
        if quantity_token(identity) is Quantity.P_SAT and identity.species is not None:
            src = identity.reservoir.value
            if src.formula != identity.species.formula:
                issues.append(
                    _issue(
                        f"{path}.reservoir",
                        RefusalReason.RESERVOIR_RULE,
                        "p_sat reservoir formula must match the gas species",
                    )
                )


def _check_notice(path: str, notice: Notice, issues: list[ValidationIssue]) -> None:
    if notice.kind is NoticeKind.REFERENCE_PHASE_BY_CONVENTION:
        if (
            notice.authority is not Authority.CONVENTION
            or not notice.certification
            or notice.reason
            != "JANAF web table prints no phase; ideal-gas reference state per the monograph convention, page not held"
        ):
            issues.append(
                _issue(
                    path,
                    RefusalReason.CONDITIONAL_FIELD,
                    "reference_phase_by_convention requires convention authority, its fixed reason, and certification",
                )
            )
    if notice.kind is NoticeKind.FLOOR_INVERSION:
        if notice.original is None or not notice.band:
            issues.append(
                _issue(
                    path,
                    RefusalReason.CONDITIONAL_FIELD,
                    "floor_inversion requires original and band",
                )
            )
    if notice.kind is NoticeKind.FALLBACK:
        if not notice.source or not notice.destination:
            issues.append(
                _issue(
                    path,
                    RefusalReason.CONDITIONAL_FIELD,
                    "fallback notice requires from/to",
                )
            )
    if notice.kind in {NoticeKind.OUT_OF_CERTIFIED_BAND, NoticeKind.OUT_OF_GAMMA_DOMAIN}:
        if not notice.band:
            issues.append(
                _issue(path, RefusalReason.CONDITIONAL_FIELD, "domain notice requires band")
            )
    if notice.kind is NoticeKind.COMPOSITION_PROJECTED:
        if not notice.dropped:
            issues.append(
                _issue(
                    path,
                    RefusalReason.CONDITIONAL_FIELD,
                    "projection notice requires dropped components",
                )
            )


def validate_work(work: Work, path: str = "work") -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if not work.work_id:
        issues.append(_issue(f"{path}.work_id", RefusalReason.CONDITIONAL_FIELD, "missing work_id"))
    for source_id, uncertainty in (work.source_method_uncertainties or {}).items():
        field = f"{path}.source_method_uncertainties.{source_id}"
        if not isinstance(uncertainty, SourceMethodUncertainty):
            issues.append(
                _issue(field, RefusalReason.CONDITIONAL_FIELD, "requires a SourceMethodUncertainty record")
            )
            continue
        if not uncertainty.value.is_finite() or uncertainty.value <= 0:
            issues.append(
                _issue(f"{field}.value", RefusalReason.CONDITIONAL_FIELD, "requires a finite positive value")
            )
        if uncertainty.meaning not in {"one_sigma", "two_sigma", "range_half_width"}:
            issues.append(
                _issue(f"{field}.meaning", RefusalReason.CONDITIONAL_FIELD, "requires one_sigma, two_sigma, or range_half_width")
            )
        if not uncertainty.quantity_basis.strip():
            issues.append(
                _issue(f"{field}.quantity_basis", RefusalReason.CONDITIONAL_FIELD, "requires the printed quantity basis")
            )
        if not isinstance(uncertainty.quantity, Quantity):
            issues.append(
                _issue(f"{field}.quantity", RefusalReason.CONDITIONAL_FIELD, "requires a Quantity enum value")
            )
        if uncertainty.basis not in {"log10_dex", "absolute", "relative_percent"}:
            issues.append(
                _issue(f"{field}.basis", RefusalReason.CONDITIONAL_FIELD, "requires log10_dex, absolute, or relative_percent")
            )
        locator = uncertainty.locator
        if (
            not (locator.page or locator.published_page)
            or not locator.note
            or not locator.note.strip()
        ):
            issues.append(
                _issue(f"{field}.locator", RefusalReason.CONDITIONAL_FIELD, "requires a page and the quoted sentence in note")
            )
    return issues


def validate_sweep_gas(gas: object, path: str) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    def invalid(field: str, detail: str) -> None:
        issues.append(_issue(field, RefusalReason.CONDITIONAL_FIELD, detail))

    def numeric(state: object, field: str, *, fraction: bool = False) -> None:
        if not isinstance(state, State):
            invalid(field, "requires a numeric State")
        elif state.is_value and (
            not isinstance(state.value, Decimal)
            or not state.value.is_finite()
            or state.value < 0
            or (fraction and state.value > 1)
        ):
            invalid(field, "requires a finite nonnegative Decimal" + (" in [0, 1]" if fraction else ""))

    if not isinstance(gas, SweepGas):
        invalid(path, "sweep gas value requires a SweepGas record")
        return issues
    numeric(gas.flow_sccm, f"{path}.flow_sccm")
    numeric(gas.partial_pressure_Pa, f"{path}.partial_pressure_Pa")
    if sum(v is not None for v in (gas.species, gas.components, gas.alternatives)) != 1:
        invalid(path, "requires exactly one of species, components, alternatives")
    if gas.species is not None:
        if not isinstance(gas.species, str) or not gas.species.strip():
            invalid(f"{path}.species", "requires a nonempty species string")
        if gas.species == "none" and any(
            isinstance(s, State) and s.is_value
            for s in (gas.flow_sccm, gas.partial_pressure_Pa)
        ):
            issues.append(_issue(path, RefusalReason.INAPPLICABLE_AXIS,
                                 "carrier-free sweep cannot carry flow or partial-pressure values"))
    if gas.components is not None:
        if not isinstance(gas.components, tuple) or len(gas.components) < 2:
            invalid(f"{path}.components", "mixture requires at least two components")
        else:
            species: set[str] = set()
            for i, component in enumerate(gas.components):
                field = f"{path}.components[{i}]"
                if not isinstance(component, SweepGasComponent):
                    invalid(field, "requires a SweepGasComponent record")
                    continue
                if not isinstance(component.species, str) or not component.species.strip() or component.species == "none":
                    invalid(f"{field}.species", "requires a nonempty gas species")
                elif component.species in species:
                    invalid(f"{field}.species", "duplicate gas species")
                else:
                    species.add(component.species)
                numeric(component.mole_fraction, f"{field}.mole_fraction", fraction=True)
                numeric(component.flow_sccm, f"{field}.flow_sccm")
                numeric(component.partial_pressure_Pa, f"{field}.partial_pressure_Pa")
    if gas.alternatives is not None:
        if not isinstance(gas.alternatives, tuple) or len(gas.alternatives) < 2:
            invalid(f"{path}.alternatives", "requires at least two gas alternatives")
        else:
            for i, alternative in enumerate(gas.alternatives):
                issues.extend(validate_sweep_gas(alternative, f"{path}.alternatives[{i}]"))
    return issues


def _quoted_source_experiment(
    target: QuotedFrom,
    experiments: Mapping[str, Experiment],
    observations: Mapping[str, Observation] | None,
) -> Experiment | None:
    if target.target_kind is QuotedTargetKind.EXPERIMENT:
        return experiments.get(target.target_id)
    if observations is None:
        return None
    observation = observations.get(target.target_id)
    if observation is None:
        return None
    return experiments.get(observation.experiment_id)


def validate_experiment(
    experiment: Experiment,
    works: Mapping[str, Work],
    experiments: Mapping[str, Experiment],
    path: str = "experiment",
    benches: Mapping[str, Bench] | None = None,
    context_rows: Mapping[str, Any] | None = None,
    observations: Mapping[str, Observation] | None = None,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    source_experiment: Experiment | None = None
    if experiment.kind is ExperimentKind.LITERATURE:
        if not experiment.work_id:
            issues.append(
                _issue(f"{path}.work_id", RefusalReason.CONDITIONAL_FIELD, "literature requires work_id")
            )
        elif experiment.work_id not in works:
            issues.append(
                _issue(
                    f"{path}.work_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"work_id {experiment.work_id!r} does not resolve",
                )
            )
        if experiment.locator is None:
            issues.append(
                _issue(f"{path}.locator", RefusalReason.CONDITIONAL_FIELD, "literature requires locator")
            )
    elif experiment.kind is ExperimentKind.SYNTHETIC:
        if not experiment.simulated_experiment_id:
            issues.append(
                _issue(
                    f"{path}.simulated_experiment_id",
                    RefusalReason.CONDITIONAL_FIELD,
                    "synthetic requires simulated_experiment_id",
                )
            )
        elif experiment.simulated_experiment_id not in experiments:
            issues.append(
                _issue(
                    f"{path}.simulated_experiment_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"simulated_experiment_id {experiment.simulated_experiment_id!r} does not resolve",
                )
            )
    if experiment.quoted_from is not None:
        target = experiment.quoted_from
        if target.target_kind is QuotedTargetKind.EXPERIMENT:
            resolves = target.target_id in experiments
        else:
            resolves = observations is not None and target.target_id in observations
        if not resolves:
            issues.append(
                _issue(
                    f"{path}.quoted_from",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"quoted_from {target.target_kind.value} {target.target_id!r} does not resolve",
                )
            )
        source_experiment = _quoted_source_experiment(
            target, experiments, observations
        )
        if (
            source_experiment is not None
            and source_experiment.experiment_id == experiment.experiment_id
        ):
            issues.append(
                _issue(
                    f"{path}.quoted_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "quoted_from cannot point to the quoting experiment itself",
                )
            )
    if experiment.method_inherited_from:
        if experiment.quoted_from is None:
            issues.append(
                _issue(
                    f"{path}.method_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited method requires quoted_from",
                )
            )
        elif source_experiment is None:
            issues.append(
                _issue(
                    f"{path}.method_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited method requires a resolvable cited experiment",
                )
            )
        elif not experiment.method.is_value:
            issues.append(
                _issue(
                    f"{path}.method_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited method flag requires a method value",
                )
            )
        elif not source_experiment.method.is_value:
            issues.append(
                _issue(
                    f"{path}.method_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "cited experiment has no method value to inherit",
                )
            )
        elif experiment.method.value != source_experiment.method.value:
            issues.append(
                _issue(
                    f"{path}.method_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited method does not match the cited experiment",
                )
            )
    if experiment.sample.initial_composition_inherited_from:
        composition = experiment.sample.initial_composition
        if experiment.quoted_from is None:
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited run composition requires quoted_from",
                )
            )
        elif source_experiment is None:
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited run composition requires a resolvable cited experiment",
                )
            )
        if composition is None or not composition.state.is_value:
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited run composition flag requires an initial composition value",
                )
            )
        elif (
            source_experiment is not None
            and source_experiment.sample.initial_composition is None
        ):
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "cited experiment has no initial composition to inherit",
                )
            )
        elif (
            source_experiment is not None
            and source_experiment.sample.initial_composition is not None
            and not source_experiment.sample.initial_composition.state.is_value
        ):
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "cited experiment has no initial composition value to inherit",
                )
            )
        elif (
            source_experiment is not None
            and source_experiment.sample.initial_composition is not None
            and composition is not None
            and composition.state.is_value
            and composition.state.value
            != source_experiment.sample.initial_composition.state.value
        ):
            issues.append(
                _issue(
                    f"{path}.sample.initial_composition_inherited_from",
                    RefusalReason.CONDITIONAL_FIELD,
                    "inherited initial composition does not match the cited experiment",
                )
            )
    if benches is not None and experiment.bench_id is not None:
        bench = benches.get(experiment.bench_id)
        if bench is None:
            issues.append(
                _issue(
                    f"{path}.bench_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"bench_id {experiment.bench_id!r} does not resolve",
                )
            )
        elif experiment.work_id and bench.work_id != experiment.work_id:
            issues.append(
                _issue(
                    f"{path}.bench_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    (
                        f"bench_id {experiment.bench_id!r} belongs to work "
                        f"{bench.work_id!r}, not {experiment.work_id!r}"
                    ),
                )
            )
    if context_rows is not None and experiment.equipment_context_id is not None:
        row = context_rows.get(experiment.equipment_context_id)
        if row is None:
            issues.append(
                _issue(
                    f"{path}.equipment_context_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"equipment_context_id {experiment.equipment_context_id!r} does not resolve",
                )
            )
        elif (
            isinstance(row, Mapping)
            and row.get("work_id") is not None
            and str(row.get("work_id")) != experiment.work_id
        ):
            issues.append(
                _issue(
                    f"{path}.equipment_context_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    (
                        f"equipment_context_id {experiment.equipment_context_id!r} "
                        f"belongs to work {row.get('work_id')!r}, not {experiment.work_id!r}"
                    ),
                )
            )
    sweep = experiment.pressure_environment.sweep_gas.state
    if sweep.is_value:
        issues.extend(validate_sweep_gas(sweep.value, f"{path}.pressure_environment.sweep_gas"))
    if experiment.fO2_control is not None:
        channel = experiment.fO2_control.channel
        if channel.is_value and channel.value is FO2Channel.BUFFER:
            if experiment.fO2_control.buffer is None:
                issues.append(
                    _issue(
                        f"{path}.fO2_control.buffer",
                        RefusalReason.CONDITIONAL_FIELD,
                        "buffer channel requires buffer",
                    )
                )
    _walk_located(
        experiment,
        path,
        issues,
        empirical=experiment.kind is ExperimentKind.LITERATURE,
    )
    return issues


def _ancestry_cycles(observations: Mapping[str, Observation]) -> list[tuple[str, ...]]:
    cycles: list[tuple[str, ...]] = []
    visiting: set[str] = set()
    seen: set[str] = set()

    def walk(oid: str, stack: tuple[str, ...]) -> None:
        if oid in visiting:
            cycles.append(stack + (oid,))
            return
        if oid in seen:
            return
        visiting.add(oid)
        obs = observations.get(oid)
        if obs is not None and obs.derived_from:
            for parent in obs.derived_from:
                walk(parent, stack + (oid,))
        visiting.remove(oid)
        seen.add(oid)

    for oid in observations:
        walk(oid, ())
    return cycles


def _source_owners(works: Mapping[str, Work] | None) -> dict[str, str]:
    """source_id → work_id. A source listed on two works is omitted."""
    owners: dict[str, str] = {}
    if not works:
        return owners
    ambiguous: set[str] = set()
    for work in works.values():
        for source_id in work.source_ids:
            previous = owners.get(source_id)
            if previous is not None and previous != work.work_id:
                ambiguous.add(source_id)
            else:
                owners[source_id] = work.work_id
    for source_id in ambiguous:
        del owners[source_id]
    return owners


def validate_observation(
    observation: Observation,
    experiments: Mapping[str, Experiment],
    observations: Mapping[str, Observation],
    works: Mapping[str, Work] | None = None,
    path: str = "observation",
    source_owners: Mapping[str, str] | None = None,
) -> list[ValidationIssue]:
    return _validate_observation(
        observation,
        experiments,
        observations,
        works,
        path,
        source_owners,
        context_ids=frozenset(),
    )


def _model_derived_provenance_notice_code(
    observation: Observation,
) -> str | None:
    evidence = observation.evidence.class_
    if not (evidence.is_value and evidence.value is EvidenceClass.MODEL_DERIVED):
        return None
    derivation = observation.derivation
    if observation.value.kind is ValueKind.UNAVAILABLE:
        if not observation.derived_from and (
            derivation is None or derivation.raw_inputs is None
        ):
            return "model_derived_provenance_unrecorded_unavailable"
        return None
    if not _value_has_numeric_value(observation.value):
        return None
    return (
        "model_derived_provenance_unrecorded"
        if derivation is None
        or not derivation.has_located_method
        or not derivation.has_named_references
        else None
    )


def _validate_observation(
    observation: Observation,
    experiments: Mapping[str, Experiment],
    observations: Mapping[str, Observation],
    works: Mapping[str, Work] | None = None,
    path: str = "observation",
    source_owners: Mapping[str, str] | None = None,
    *,
    context_ids: frozenset[str],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    experiment = experiments.get(observation.experiment_id)
    if experiment is None:
        issues.append(
            _issue(
                f"{path}.experiment_id",
                RefusalReason.REFERENTIAL_INTEGRITY,
                f"experiment_id {observation.experiment_id!r} does not resolve",
            )
        )
    else:
        if experiment.kind is ExperimentKind.LITERATURE:
            if not observation.source_id:
                issues.append(
                    _issue(
                        f"{path}.source_id",
                        RefusalReason.CONDITIONAL_FIELD,
                        "literature observation requires source_id",
                    )
                )
            if observation.locator is None:
                issues.append(
                    _issue(
                        f"{path}.locator",
                        RefusalReason.CONDITIONAL_FIELD,
                        "literature observation requires locator",
                    )
                )
            if not observation.read_from:
                issues.append(
                    _issue(
                        f"{path}.read_from",
                        RefusalReason.CONDITIONAL_FIELD,
                        "literature observation requires read_from",
                    )
                )
    owners = _source_owners(works) if source_owners is None else source_owners
    if (
        experiment is not None
        and experiment.work_id
        and observation.source_id
        and owners.get(observation.source_id) not in (None, experiment.work_id)
    ):
        issues.append(
            _issue(
                f"{path}.experiment_id",
                RefusalReason.REFERENTIAL_INTEGRITY,
                (
                    f"experiment_id {observation.experiment_id!r} belongs to work "
                    f"{experiment.work_id!r}, not {owners[observation.source_id]!r}"
                ),
            )
        )
    work = None
    if experiment is not None and experiment.work_id and works:
        work = works.get(experiment.work_id)
    asset_ids: set[str] = set()
    if work is not None:
        asset_ids = {f.asset_id for f in work.source_files.files}
        if observation.read_from and observation.read_from not in asset_ids:
            issues.append(
                _issue(
                    f"{path}.read_from",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"read_from {observation.read_from!r} is not a Work asset",
                )
            )
        if observation.source_id and observation.source_id not in work.source_ids:
            issues.append(
                _issue(
                    f"{path}.source_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"source_id {observation.source_id!r} is not in Work.source_ids",
                )
            )
    identity = observation.identity
    if not isinstance(identity, Identity):
        issues.append(
            _issue(f"{path}.identity", RefusalReason.INVALID_IDENTITY, "identity is not an Identity")
        )
    else:
        _check_identity(
            f"{path}.identity", identity, issues, source_id=observation.source_id
        )
        if experiment is not None:
            pc = observation.point_conditions or {}
            _reconcile_identity_axis(
                f"{path}.identity.temperature_K",
                identity.temperature_K,
                experiment.conditions.get("temperature_K"),
                pc.get("temperature_K"),
                issues,
            )
            _reconcile_identity_axis(
                f"{path}.identity.fO2_Pa",
                identity.fO2_Pa,
                experiment.conditions.get("fO2_Pa"),
                pc.get("fO2_Pa"),
                issues,
            )
            _reconcile_identity_axis(
                f"{path}.identity.total_pressure_Pa",
                identity.total_pressure_Pa,
                experiment.pressure_environment.total_pressure_Pa,
                pc.get("total_pressure_Pa"),
                issues,
            )
    ev = observation.evidence.class_
    derivation = observation.derivation
    raw_inputs = derivation.raw_inputs if derivation is not None else None
    model_derived_backlogged = (
        _model_derived_provenance_notice_code(observation) is not None
    )
    method_located = derivation is not None and derivation.has_located_method
    model_references_declared = (
        derivation is not None and derivation.has_named_references
    )
    has_resolved_lineage = any(
        parent in observations or parent in asset_ids or parent in context_ids
        for parent in observation.derived_from or ()
    )
    declares_printed_unresolved = (
        derivation is not None and derivation.declares_unresolved_printed_inputs
    )
    if declares_printed_unresolved and derivation is not None:
        # The printed text is not stored. The locator is what the record carries.
        # The issue stays after reload, even when derived_from resolves.
        locator = None if raw_inputs is None else raw_inputs.locator
        issues.append(
            _issue(
                f"{path}.derivation",
                RefusalReason.CONDITIONAL_FIELD,
                f"printed derivation inputs do not resolve; locator {locator!r}",
            )
        )
    if raw_inputs is not None and not (
        ev.is_value
        and ev.value
        in {EvidenceClass.MEASURED_REDUCED, EvidenceClass.MODEL_DERIVED}
    ):
        issues.append(
            _issue(
                f"{path}.derivation.raw_inputs",
                RefusalReason.CONDITIONAL_FIELD,
                "raw_inputs declaration is valid only for measured_reduced or "
                "model_derived evidence",
            )
        )
    if raw_inputs is not None and derivation is not None and derivation.inputs:
        issues.append(
            _issue(
                f"{path}.derivation.raw_inputs",
                RefusalReason.CONDITIONAL_FIELD,
                "raw_inputs declaration conflicts with listed derivation inputs",
            )
        )
    if (
        raw_inputs is not None
        and ev.is_value
        and ev.value is EvidenceClass.MODEL_DERIVED
        and not (
            derivation is not None
            and derivation.has_located_unprinted_raw_inputs
            and not derivation.inputs
            and method_located
            and model_references_declared
        )
    ):
        issues.append(
            _issue(
                f"{path}.derivation.raw_inputs",
                RefusalReason.CONDITIONAL_FIELD,
                "raw_inputs declaration is invalid for model_derived without a located not_printed declaration, method, and named references",
            )
        )
    if ev.is_value and ev.value is EvidenceClass.ENGINE_PREDICTION:
        if observation.engine is None:
            issues.append(
                _issue(
                    f"{path}.engine",
                    RefusalReason.CONDITIONAL_FIELD,
                    "prediction requires engine trace",
                )
            )
        if observation.authority is None:
            issues.append(
                _issue(
                    f"{path}.authority",
                    RefusalReason.CONDITIONAL_FIELD,
                    "prediction requires authority",
                )
            )
        elif observation.authority is Authority.CERTIFIED:
            if any(n.kind in _CERTIFICATION_DOWNGRADE_NOTICES for n in observation.notices):
                issues.append(
                    _issue(
                        f"{path}.authority",
                        RefusalReason.CONDITIONAL_FIELD,
                        "out_of_gamma_domain/out_of_certified_band forbids certified; "
                        "authority must be extrapolated",
                    )
                )
    if ev.is_value and ev.value in _DERIVATION_EVIDENCE_CLASSES:
        # A caption-only figure admission with no numeric value is never scored,
        # so there is no derived numeric value whose ancestry needs tracing.
        # The stored store still carries the pre-admtok fallthrough sentence.
        # A fresh migration admits the same caption-only figure rows and names
        # the legacy token. Both are unscored when the value is not numeric.
        figure_only_without_value = (
            not _value_has_numeric_value(observation.value)
            and observation.admission.reason
            in {
                "source admission_status=figure_only is not a closed v2.1 token",
                "admission_from_legacy_token:figure_only",
            }
        )
        declares_unprinted_raw_inputs = (
            derivation is not None and derivation.declares_unprinted_raw_inputs
        )
        if (
            ev.value is EvidenceClass.MODEL_DERIVED
            and _value_has_numeric_value(observation.value)
            and not declares_unprinted_raw_inputs
            and not model_derived_backlogged
        ):
            if not method_located:
                issues.append(
                    _issue(
                        f"{path}.derivation.method",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived requires a nonempty method with a physical page and paragraph/section or equation locator",
                    )
                )
            if not model_references_declared:
                issues.append(
                    _issue(
                        f"{path}.derivation.references",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived requires named references",
                    )
                )
        if raw_inputs is not None:
            if (
                not declares_unprinted_raw_inputs
                and not declares_printed_unresolved
            ):
                issues.append(
                    _issue(
                        f"{path}.derivation.raw_inputs",
                        RefusalReason.CONDITIONAL_FIELD,
                        "raw_inputs declaration must be not_printed",
                    )
                )
            if raw_inputs.locator is None:
                issues.append(
                    _issue(
                        f"{path}.derivation.raw_inputs",
                        RefusalReason.CONDITIONAL_FIELD,
                        (
                            "raw_inputs printed_unresolved declaration requires a locator"
                            if declares_printed_unresolved
                            else "raw_inputs not_printed declaration requires a locator"
                        ),
                    )
                )
        if declares_unprinted_raw_inputs and observation.derived_from:
            issues.append(
                _issue(
                    f"{path}.derivation.raw_inputs",
                    RefusalReason.CONDITIONAL_FIELD,
                    "raw_inputs not_printed declaration contradicts derived_from",
                )
            )
        if (
            ev.value is EvidenceClass.MODEL_DERIVED
            and declares_unprinted_raw_inputs
            and not model_derived_backlogged
        ):
            if derivation is None or derivation.method is None:
                issues.append(
                    _issue(
                        f"{path}.derivation.method",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived raw_inputs not_printed declaration requires a method",
                    )
                )
            elif derivation.method.locator is None:
                issues.append(
                    _issue(
                        f"{path}.derivation.method",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived raw_inputs method requires a locator",
                    )
                )
            elif not derivation.has_located_method:
                issues.append(
                    _issue(
                        f"{path}.derivation.method",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived raw_inputs method requires a nonempty value and a physical page with paragraph/section or equation locator",
                    )
                )
            if derivation is not None and not derivation.has_named_references:
                issues.append(
                    _issue(
                        f"{path}.derivation.references",
                        RefusalReason.CONDITIONAL_FIELD,
                        "model_derived raw_inputs method requires named references",
                    )
                )
        raw_inputs_supply_lineage = (
            derivation is not None
            and derivation.has_located_unprinted_raw_inputs
            and (
                ev.value is EvidenceClass.MEASURED_REDUCED
                or (
                    ev.value is EvidenceClass.MODEL_DERIVED
                    and derivation.has_located_method
                    and model_references_declared
                )
            )
        )
        model_derived_unavailable = (
            ev.value is EvidenceClass.MODEL_DERIVED
            and observation.value.kind is ValueKind.UNAVAILABLE
        )
        model_derived_without_derivation = (
            model_derived_backlogged and derivation is None
        )
        if not figure_only_without_value and not (
            model_derived_without_derivation or model_derived_unavailable
        ):
            # printed_unresolved is not complete lineage. A located
            # not_printed declaration excuses a missing derived_from for
            # measured_reduced, and for model_derived only with a located
            # method and named references.
            if not has_resolved_lineage and not (
                raw_inputs_supply_lineage
            ):
                issues.append(
                    _issue(
                        f"{path}.derived_from",
                        RefusalReason.CONDITIONAL_FIELD,
                        "derived observation requires derived_from",
                    )
                )
            if (
                observation.derivation is None
                and observation.value.kind is not ValueKind.UNAVAILABLE
            ):
                issues.append(
                    _issue(
                        f"{path}.derivation",
                        RefusalReason.CONDITIONAL_FIELD,
                        "derived observation requires derivation",
                    )
                )
    if observation.derived_from:
        for parent in observation.derived_from:
            if (
                parent not in observations
                and parent not in asset_ids
                and parent not in context_ids
            ):
                issues.append(
                    _issue(
                        f"{path}.derived_from",
                        RefusalReason.REFERENTIAL_INTEGRITY,
                        f"derived_from {parent!r} does not resolve",
                    )
                )
    if observation.derivation is not None:
        for inp in observation.derivation.inputs:
            if (
                inp not in observations
                and inp not in asset_ids
                and inp not in context_ids
            ):
                issues.append(
                    _issue(
                        f"{path}.derivation.inputs",
                        RefusalReason.REFERENTIAL_INTEGRITY,
                        f"derivation input {inp!r} does not resolve",
                    )
                )
    if observation.admission.status is AdmissionStatus.SUPERSEDED and not observation.admission.superseded_by:
        issues.append(
            _issue(
                f"{path}.admission.superseded_by",
                RefusalReason.CONDITIONAL_FIELD,
                "superseded admission requires superseded_by",
            )
        )
    if observation.admission.superseded_by and observation.admission.superseded_by not in observations:
        issues.append(
            _issue(
                f"{path}.admission.superseded_by",
                RefusalReason.REFERENTIAL_INTEGRITY,
                f"superseded_by {observation.admission.superseded_by!r} does not resolve",
            )
        )
    for i, notice in enumerate(observation.notices):
        _check_notice(f"{path}.notices[{i}]", notice, issues)
    if observation.evidence.attribution and not (
        ev.is_value and ev.value is EvidenceClass.QUOTED_ATTRIBUTED
    ):
        # attribution is C(quoted); ignore extra attribution on other classes
        pass
    if ev.is_value and ev.value is EvidenceClass.QUOTED_ATTRIBUTED and not observation.evidence.attribution:
        issues.append(
            _issue(
                f"{path}.evidence.attribution",
                RefusalReason.CONDITIONAL_FIELD,
                "quoted_attributed requires attribution",
            )
        )
    if ev.is_value and ev.value is EvidenceClass.MODEL_DERIVED and not observation.evidence.model:
        issues.append(
            _issue(
                f"{path}.evidence.model",
                RefusalReason.CONDITIONAL_FIELD,
                "model_derived requires model",
            )
        )
    if ev.is_value and ev.value is EvidenceClass.AUTHOR_ESTIMATE and not observation.evidence.model:
        issues.append(
            _issue(
                f"{path}.evidence.model",
                RefusalReason.CONDITIONAL_FIELD,
                "author_estimate requires model",
            )
        )
    admission_defaulted = any(
        notice.kind is NoticeKind.ADMISSION_DEFAULTED
        and notice.origin == observation.observation_id
        and notice.reason == observation.admission.reason
        and notice.reason.startswith("admission_defaulted:")
        for notice in observation.notices
    )
    # Same shape as d-056: the legacy-token notice is the decision record.
    # These rows were not a reviewer admission, so decided_by stays empty.
    legacy_token_admission = any(
        notice.kind is NoticeKind.ADMISSION_FROM_LEGACY_TOKEN
        and notice.origin == observation.observation_id
        and notice.reason == observation.admission.reason
        and notice.reason.startswith("admission_from_legacy_token:")
        for notice in observation.notices
    )
    if (
        observation.admission.status is not AdmissionStatus.PENDING
        and observation.admission.decided_by is None
        and not (
            observation.admission.status is AdmissionStatus.ADMITTED
            and (admission_defaulted or legacy_token_admission)
        )
    ):
        issues.append(
            _issue(
                f"{path}.admission.decided_by",
                RefusalReason.CONDITIONAL_FIELD,
                "decided admission requires decided_by",
            )
        )
    empirical = experiment is not None and experiment.kind is ExperimentKind.LITERATURE
    _walk_located(
        observation.point_conditions,
        f"{path}.point_conditions",
        issues,
        empirical=empirical,
    )
    if observation.derivation is not None:
        _walk_located(
            observation.derivation.parameters,
            f"{path}.derivation.parameters",
            issues,
            empirical=empirical,
        )
    if observation.value.kind is ValueKind.POINT and observation.uncertainty.kind is UncertaintyKind.NONE:
        # none uncertainty is valid; never invent a z-score
        pass
    if quantity_token(observation.identity) is Quantity.ACTIVITY_COEFFICIENT_TEMPERATURE_FIT:
        issues.extend(
            _validate_activity_coefficient_temperature_fit(
                observation.value, f"{path}.value"
            )
        )
    return issues


def _validate_activity_coefficient_temperature_fit(
    value: object, path: str
) -> list[ValidationIssue]:
    if not isinstance(value, Value) or value.kind is not ValueKind.EXPRESSION:
        return [
            _issue(
                path,
                RefusalReason.INVALID_SOURCE,
                "activity-coefficient temperature fit requires an expression value",
            )
        ]
    issues: list[ValidationIssue] = []
    if value.expression_text != "log10 γ = A + B/T":
        issues.append(
            _issue(
                f"{path}.expression_text",
                RefusalReason.INVALID_SOURCE,
                "activity-coefficient temperature fit must use log10 γ = A + B/T",
            )
        )
    parameters = value.expression_parameters or ()
    if len(parameters) != 2 or {name for name, _ in parameters} != {"A", "B"}:
        issues.append(
            _issue(
                f"{path}.expression_parameters",
                RefusalReason.INVALID_SOURCE,
                "activity-coefficient temperature fit requires exactly one A and B parameter",
            )
        )
    else:
        for name, coefficient in parameters:
            finite_numeric = False
            if not isinstance(coefficient, bool) and isinstance(
                coefficient, (Decimal, int, float)
            ):
                try:
                    finite_numeric = Decimal(str(coefficient)).is_finite()
                except (InvalidOperation, TypeError, ValueError):
                    pass
            if not finite_numeric:
                issues.append(
                    _issue(
                        f"{path}.expression_parameters.{name}",
                        RefusalReason.INVALID_SOURCE,
                        f"activity-coefficient temperature fit parameter {name} must be numeric and finite",
                    )
                )
    if QUANTITY_UNITS[Quantity.ACTIVITY_COEFFICIENT_TEMPERATURE_FIT] != "dimensionless":
        issues.append(
            _issue(
                f"{path}.unit",
                RefusalReason.INVALID_SOURCE,
                "activity-coefficient temperature fit output must be dimensionless",
            )
        )
    try:
        domain = json.loads(value.expression_domain or "")
    except (TypeError, ValueError):
        domain = None
    if not isinstance(domain, dict) or domain.get("input_unit") != "K":
        issues.append(
            _issue(
                f"{path}.expression_domain",
                RefusalReason.INVALID_SOURCE,
                "activity-coefficient temperature fit domain must name temperature in K",
            )
        )
    else:
        temperature_range = domain.get("validity_range_K")
        if temperature_range is not None:
            valid_range = (
                isinstance(temperature_range, list)
                and len(temperature_range) == 2
                and all(
                    not isinstance(endpoint, bool)
                    and isinstance(endpoint, (Decimal, int, float))
                    for endpoint in temperature_range
                )
            )
            if valid_range:
                try:
                    low, high = (
                        Decimal(str(endpoint)) for endpoint in temperature_range
                    )
                    valid_range = (
                        low.is_finite() and high.is_finite() and low <= high
                    )
                except (InvalidOperation, TypeError, ValueError):
                    valid_range = False
            if not valid_range:
                issues.append(
                    _issue(
                        f"{path}.expression_domain.validity_range_K",
                        RefusalReason.INVALID_SOURCE,
                        "fit validity range must be two ordered finite temperatures",
                    )
                )
        if not isinstance(domain.get("standard_state_as_printed"), str) or not domain[
            "standard_state_as_printed"
        ].strip():
            issues.append(
                _issue(
                    f"{path}.expression_domain.standard_state_as_printed",
                    RefusalReason.INVALID_SOURCE,
                    "fit row must state its printed standard state or that none is stated",
                )
            )
        if not isinstance(domain.get("notes_as_printed"), str):
            issues.append(
                _issue(
                    f"{path}.expression_domain.notes_as_printed",
                    RefusalReason.INVALID_SOURCE,
                    "fit row must preserve its printed note",
                )
            )
    return issues


def _work_file_indexes(
    works: Mapping[str, Work] | None,
) -> tuple[set[str], set[str], dict[str, Work]]:
    table_ids: set[str] = set()
    asset_ids: set[str] = set()
    work_by_alias: dict[str, Work] = {}
    if not works:
        return table_ids, asset_ids, work_by_alias

    # Direct work ids take precedence over source and file aliases.
    work_by_alias.update(works)
    for work in works.values():
        for source_id in work.source_ids:
            work_by_alias.setdefault(source_id, work)
        for asset in work.source_files.files:
            asset_ids.add(asset.asset_id)
            if asset.role is AssetRole.TABLE_CSV:
                table_ids.add(asset.asset_id)
            else:
                work_by_alias.setdefault(asset.asset_id, work)
    return table_ids, asset_ids, work_by_alias


def _table_ids(works: Mapping[str, Work] | None) -> set[str]:
    return _work_file_indexes(works)[0]


def _asset_ids(works: Mapping[str, Work] | None) -> set[str]:
    """Every registered source-file id, including non-table assets."""

    return _work_file_indexes(works)[1]


def _is_registered_non_table(
    token: str, table_ids: set[str], asset_ids: set[str] | None
) -> bool:
    """Registered source file that stays out of the overlap id set."""

    return asset_ids is not None and token in asset_ids and token not in table_ids


class AncestryFailure(Enum):
    """Why an ancestry walk is not a resolved id set."""

    PRINTED_UNRESOLVED = "printed_unresolved"
    UNRESOLVABLE_INPUT = "unresolvable_input"
    CYCLE = "cycle"
    MISSING_EXPERIMENT_MAP = "missing_experiment_map"
    UNKNOWN_ALIAS = "unknown_alias"


@dataclass(frozen=True)
class Ancestry:
    """COMPLETE ids, or INCOMPLETE with one reason. Never an empty success."""

    ids: frozenset[str] | None = None
    failure: AncestryFailure | None = None

    def __post_init__(self) -> None:
        if (self.ids is None) == (self.failure is None):
            raise ValueError("ancestry is complete or incomplete, not both")
        if self.ids is not None and len(self.ids) == 0:
            raise ValueError("complete ancestry cannot be empty")

    @property
    def complete(self) -> bool:
        return self.failure is None

    @staticmethod
    def of(ids: set[str]) -> "Ancestry":
        return Ancestry(ids=frozenset(ids))

    @staticmethod
    def incomplete(failure: AncestryFailure) -> "Ancestry":
        return Ancestry(failure=failure)


@dataclass
class _ValidationIndexes:
    """Indexes and memo tables for one immutable works/experiments/observations snapshot."""

    works: Mapping[str, Work] | None
    observations: Mapping[str, Observation]
    experiments: Mapping[str, Experiment] | None
    table_ids: set[str]
    asset_ids: set[str]
    work_by_alias: Mapping[str, Work]
    printed_thermo_index: Mapping[
        tuple[str, Quantity], tuple[Observation, ...]
    ]
    observation_lineages: dict[str, Ancestry] = field(default_factory=dict)
    coefficient_source_lineages: dict[tuple[str, ...], Ancestry] = field(
        default_factory=dict
    )
    candidate_lineages: dict[
        tuple[str, ...], tuple[bool, Ancestry | None]
    ] = field(default_factory=dict)
    work_inputs: dict[str, Ancestry] | None = None

    def matches(
        self,
        works: Mapping[str, Work] | None,
        observations: Mapping[str, Observation],
        experiments: Mapping[str, Experiment] | None,
    ) -> bool:
        return (
            self.works is works
            and self.observations is observations
            and self.experiments is experiments
        )


def _build_validation_indexes(
    works: Mapping[str, Work] | None,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None = None,
) -> _ValidationIndexes:
    """Build work aliases, asset sets, table partners, and scoped memo tables."""

    table_ids, asset_ids, work_by_alias = _work_file_indexes(works)
    return _ValidationIndexes(
        works=works,
        observations=observations,
        experiments=experiments,
        table_ids=table_ids,
        asset_ids=asset_ids,
        work_by_alias=work_by_alias,
        printed_thermo_index=build_printed_thermo_index(observations),
    )


# A scoring walk resolves the same work once per cell. The bound index is
# that walk's snapshot: its works, experiments, and observations must not be
# edited while it is entered. An unbound call recomputes from its inputs.
_BOUND_WORK_INPUTS: dict[tuple[int, int], _ValidationIndexes] = {}


def _observations_by_work(
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
) -> tuple[dict[str, tuple[Observation, ...]], Ancestry | None]:
    """Group observations once, or return the shared membership failure."""

    if not experiments:
        return {}, Ancestry.incomplete(AncestryFailure.MISSING_EXPERIMENT_MAP)
    grouped: dict[str, list[Observation]] = {}
    for observation in observations.values():
        experiment = experiments.get(observation.experiment_id)
        if experiment is None:
            return {}, Ancestry.incomplete(AncestryFailure.MISSING_EXPERIMENT_MAP)
        grouped.setdefault(experiment.work_id, []).append(observation)
    return {work_id: tuple(rows) for work_id, rows in grouped.items()}, None


def _inputs_for_work(
    work: Work,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
    table_ids: set[str],
    obs_by_work: Mapping[str, tuple[Observation, ...]] | None = None,
    asset_ids: set[str] | None = None,
    lineage_cache: dict[str, Ancestry] | None = None,
) -> Ancestry:
    # A supplied grouping is the validated result built by _index_work_inputs.
    if obs_by_work is None:
        obs_by_work, membership = _observations_by_work(observations, experiments)
        if membership is not None:
            return membership
    assert experiments is not None
    ids: set[str] = set()
    # The corpus registry, when the caller has one. A single-work caller
    # still has only that work's files. Unknown strings are not assets.
    registered = (
        asset_ids
        if asset_ids is not None
        else {asset.asset_id for asset in work.source_files.files}
    )
    for asset in work.source_files.files:
        if asset.role is AssetRole.TABLE_CSV:
            ids.add(asset.asset_id)
    for obs in obs_by_work.get(work.work_id, ()):
        nested = _observation_lineage(
            obs.observation_id,
            observations,
            table_ids,
            experiments=experiments,
            asset_ids=registered,
            _cache=lineage_cache,
        )
        if not nested.complete:
            return nested
        assert nested.ids is not None
        ids |= set(nested.ids)
    if not ids:
        return Ancestry.incomplete(AncestryFailure.UNRESOLVABLE_INPUT)
    return Ancestry.of(ids)


def _index_work_inputs(
    works: Mapping[str, Work],
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
    indexes: _ValidationIndexes,
) -> dict[str, Ancestry]:
    # Build membership and the work grouping in one pass for this store index.
    grouped, membership = _observations_by_work(observations, experiments)
    if membership is not None:
        return {work.work_id: membership for work in works.values()}
    return {
        work.work_id: _inputs_for_work(
            work,
            observations,
            experiments,
            indexes.table_ids,
            grouped,
            indexes.asset_ids,
            indexes.observation_lineages,
        )
        for work in works.values()
    }


@contextmanager
def bound_work_inputs(
    works: Mapping[str, Work],
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
) -> Iterator[None]:
    """One work-input index for a scoring walk. Cleared on exit."""

    with _bound_work_inputs(works, observations, experiments):
        yield


@contextmanager
def _bound_work_inputs(
    works: Mapping[str, Work],
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
    *,
    _indexes: _ValidationIndexes | None = None,
) -> Iterator[None]:
    """One work-input index for a scoring walk. Cleared on exit."""

    key = (id(observations), id(experiments))
    previous = _BOUND_WORK_INPUTS.get(key)
    indexes = _indexes
    if indexes is None or not indexes.matches(works, observations, experiments):
        indexes = _build_validation_indexes(works, observations, experiments)
    if indexes.work_inputs is None:
        indexes.work_inputs = _index_work_inputs(
            works, observations, experiments, indexes
        )
    _BOUND_WORK_INPUTS[key] = indexes
    try:
        yield
    finally:
        if previous is None:
            _BOUND_WORK_INPUTS.pop(key, None)
        else:
            _BOUND_WORK_INPUTS[key] = previous


def _inputs_registered_under_work(
    work: Work,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment] | None,
    table_ids: set[str],
    asset_ids: set[str] | None = None,
    *,
    _indexes: _ValidationIndexes | None = None,
) -> Ancestry:
    indexes = _indexes
    if indexes is None:
        bound = _BOUND_WORK_INPUTS.get((id(observations), id(experiments)))
        if (
            bound is not None
            and bound.observations is observations
            and bound.experiments is experiments
            and bound.works is not None
            and bound.works.get(work.work_id) is work
            and asset_ids is not None
            and bound.table_ids == table_ids
            and bound.asset_ids == asset_ids
        ):
            indexes = bound
    if indexes is not None and indexes.work_inputs is None and indexes.works is not None:
        indexes.work_inputs = _index_work_inputs(
            indexes.works, observations, experiments, indexes
        )
    if (
        indexes is not None
        and indexes.work_inputs is not None
        and indexes.works is not None
        and indexes.works.get(work.work_id) is work
        and indexes.observations is observations
        and indexes.experiments is experiments
        and indexes.table_ids == table_ids
        and asset_ids is not None
        and indexes.asset_ids == asset_ids
    ):
        found_map = indexes.work_inputs
        if work.work_id in found_map:
            return found_map[work.work_id]
    return _inputs_for_work(
        work, observations, experiments, table_ids, asset_ids=asset_ids
    )


def _quoted_source_observation_ids(
    experiment: Experiment,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment],
) -> tuple[str, ...] | None:
    target = experiment.quoted_from
    if target is None:
        return ()
    if target.target_kind is QuotedTargetKind.OBSERVATION:
        return (target.target_id,) if target.target_id in observations else None
    if target.target_id not in experiments:
        return None
    source_ids = tuple(
        sorted(
            observation.observation_id
            for observation in observations.values()
            if observation.experiment_id == target.target_id
        )
    )
    return source_ids or None


def _observation_lineage(
    observation_id: str,
    observations: Mapping[str, Observation],
    table_ids: set[str],
    *,
    experiments: Mapping[str, Experiment] | None = None,
    asset_ids: set[str] | None = None,
    _cache: dict[str, Ancestry] | None = None,
    _stack: set[str] | None = None,
) -> Ancestry:
    """COMPLETE observation/table ids, or INCOMPLETE with one reason.

    A shared ancestor is returned from the cache. An id still on the
    active stack is a cycle. A derivation input that is neither an
    observation, a table, nor a registered source asset is unresolvable
    and is not dropped. Citation links are traversed as scoring ancestry
    without changing ``derived_from``. read_from and a ``derived_from``
    parent that is a registered source asset are work assets, not
    observation edges: a table is an ancestor, a registered non-table
    asset stays out of the id set, and any other nonempty value is
    unresolvable.
    """

    if _cache is None:
        _cache = {}
    if _stack is None:
        _stack = set()
    cached = _cache.get(observation_id)
    if cached is not None:
        return cached
    if observation_id in _stack:
        return Ancestry.incomplete(AncestryFailure.CYCLE)
    if observation_id in table_ids:
        result = Ancestry.of({observation_id})
        _cache[observation_id] = result
        return result
    obs = observations.get(observation_id)
    if obs is None:
        return Ancestry.incomplete(AncestryFailure.UNRESOLVABLE_INPUT)
    _stack.add(observation_id)
    if (
        obs.derivation is not None
        and obs.derivation.declares_unresolved_printed_inputs
    ):
        result = Ancestry.incomplete(AncestryFailure.PRINTED_UNRESOLVED)
    else:
        ids: set[str] = {observation_id}
        unresolved_read_from = False
        if obs.read_from:
            if obs.read_from in table_ids:
                ids.add(obs.read_from)
            elif _is_registered_non_table(obs.read_from, table_ids, asset_ids):
                pass
            else:
                unresolved_read_from = True
        if unresolved_read_from:
            result = Ancestry.incomplete(AncestryFailure.UNRESOLVABLE_INPUT)
        else:
            result = Ancestry.of(ids)
            for parent in obs.derived_from or ():
                # Validation accepts a registered asset as derived_from.
                # A table is an ancestor id. A non-table asset is the same
                # non-edge as read_from: it must not blank the row's lineage.
                if (
                    parent not in observations
                    and parent not in table_ids
                    and _is_registered_non_table(parent, table_ids, asset_ids)
                ):
                    continue
                nested = _observation_lineage(
                    parent,
                    observations,
                    table_ids,
                    experiments=experiments,
                    asset_ids=asset_ids,
                    _cache=_cache,
                    _stack=_stack,
                )
                if not nested.complete:
                    result = nested
                    break
                assert nested.ids is not None and result.ids is not None
                ids |= set(nested.ids)
                result = Ancestry.of(ids)
            else:
                if obs.derivation is not None:
                    for inp in obs.derivation.inputs:
                        if inp not in observations and inp not in table_ids:
                            if _is_registered_non_table(inp, table_ids, asset_ids):
                                continue
                            result = Ancestry.incomplete(
                                AncestryFailure.UNRESOLVABLE_INPUT
                            )
                            break
                        nested = _observation_lineage(
                            inp,
                            observations,
                            table_ids,
                            experiments=experiments,
                            asset_ids=asset_ids,
                            _cache=_cache,
                            _stack=_stack,
                        )
                        if not nested.complete:
                            result = nested
                            break
                        assert nested.ids is not None and result.ids is not None
                        ids |= set(nested.ids)
                        result = Ancestry.of(ids)
            if result.complete and experiments is not None:
                experiment = experiments.get(obs.experiment_id)
                if experiment is not None and experiment.quoted_from is not None:
                    source_ids = _quoted_source_observation_ids(
                        experiment, observations, experiments
                    )
                    if source_ids is None:
                        result = Ancestry.incomplete(
                            AncestryFailure.UNRESOLVABLE_INPUT
                        )
                    else:
                        for source_id in source_ids:
                            nested = _observation_lineage(
                                source_id,
                                observations,
                                table_ids,
                                experiments=experiments,
                                asset_ids=asset_ids,
                                _cache=_cache,
                                _stack=_stack,
                            )
                            if not nested.complete:
                                result = nested
                                break
                            assert nested.ids is not None and result.ids is not None
                            ids |= set(nested.ids)
                            result = Ancestry.of(ids)
    _stack.remove(observation_id)
    _cache[observation_id] = result
    return result


def _resolve_coefficient_sources(
    sources: Sequence[str],
    observations: Mapping[str, Observation],
    works: Mapping[str, Work] | None,
    experiments: Mapping[str, Experiment] | None = None,
    *,
    _indexes: _ValidationIndexes | None = None,
) -> Ancestry:
    """Resolve coefficient_sources to a COMPLETE id set or one failure.

    An unknown string is an unknown alias. A work, source, or PDF alias
    expands through the work's members. The first incomplete member is
    the result; it is not dropped.
    """

    source_key = tuple(sources)
    indexes = _indexes
    if indexes is None or not indexes.matches(works, observations, experiments):
        bound = _BOUND_WORK_INPUTS.get((id(observations), id(experiments)))
        if bound is not None and bound.matches(works, observations, experiments):
            indexes = bound
        else:
            indexes = _build_validation_indexes(works, observations, experiments)
    cached = indexes.coefficient_source_lineages.get(source_key)
    if cached is not None:
        return cached
    if not source_key:
        result = Ancestry.incomplete(AncestryFailure.UNRESOLVABLE_INPUT)
        indexes.coefficient_source_lineages[source_key] = result
        return result

    resolved: set[str] = set()
    for src in source_key:
        if src in observations:
            nested = _observation_lineage(
                src,
                observations,
                indexes.table_ids,
                experiments=experiments,
                asset_ids=indexes.asset_ids,
                _cache=indexes.observation_lineages,
            )
        elif src in indexes.table_ids:
            nested = Ancestry.of({src})
        else:
            work = indexes.work_by_alias.get(src)
            if work is None:
                result = Ancestry.incomplete(AncestryFailure.UNKNOWN_ALIAS)
                indexes.coefficient_source_lineages[source_key] = result
                return result
            nested = _inputs_registered_under_work(
                work,
                observations,
                experiments,
                indexes.table_ids,
                indexes.asset_ids,
                _indexes=indexes,
            )
        if not nested.complete:
            indexes.coefficient_source_lineages[source_key] = nested
            return nested
        assert nested.ids is not None
        resolved |= set(nested.ids)
    if not resolved:
        result = Ancestry.incomplete(AncestryFailure.UNRESOLVABLE_INPUT)
    else:
        result = Ancestry.of(resolved)
    indexes.coefficient_source_lineages[source_key] = result
    return result


def _validate_residual_with_indexes(
    residual: Residual,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment],
    works: Mapping[str, Work] | None = None,
    path: str = "residual",
    *,
    point_observations: Sequence[Observation] | None = None,
    _indexes: _ValidationIndexes | None = None,
) -> list[ValidationIssue]:
    indexes = _indexes
    if indexes is None or not indexes.matches(works, observations, experiments):
        indexes = _build_validation_indexes(works, observations, experiments)
    issues: list[ValidationIssue] = []
    reference = observations.get(residual.reference)
    if reference is None:
        issues.append(
            _issue(
                f"{path}.reference",
                RefusalReason.REFERENTIAL_INTEGRITY,
                f"reference {residual.reference!r} does not resolve",
            )
        )
    candidate = None
    if residual.candidate is not None:
        candidate = observations.get(residual.candidate)
        if candidate is None:
            issues.append(
                _issue(
                    f"{path}.candidate",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"candidate {residual.candidate!r} does not resolve",
                )
            )
    if residual.status in {
        ResidualStatus.MATCH,
        ResidualStatus.MISMATCH,
        ResidualStatus.NO_BAND,
    }:
        if residual.numeric is None:
            issues.append(
                _issue(
                    f"{path}.numeric",
                    RefusalReason.CONDITIONAL_FIELD,
                    (
                        "no_band requires numeric"
                        if residual.status is ResidualStatus.NO_BAND
                        else "match/mismatch requires numeric"
                    ),
                )
            )
        if residual.refusal is not None:
            issues.append(
                _issue(
                    f"{path}.refusal",
                    RefusalReason.CONDITIONAL_FIELD,
                    "numeric branch forbids refusal",
                )
            )
    elif residual.status is ResidualStatus.REFUSED:
        if residual.refusal is None:
            issues.append(
                _issue(
                    f"{path}.refusal",
                    RefusalReason.CONDITIONAL_FIELD,
                    "refused requires refusal",
                )
            )
        if residual.numeric is not None:
            issues.append(
                _issue(
                    f"{path}.numeric",
                    RefusalReason.CONDITIONAL_FIELD,
                    "refused forbids numeric",
                )
            )
    elif residual.status is ResidualStatus.EXCLUDED:
        if residual.exclusion is None:
            issues.append(
                _issue(
                    f"{path}.exclusion",
                    RefusalReason.CONDITIONAL_FIELD,
                    "excluded requires a typed exclusion",
                )
            )
        elif residual.exclusion.kind is not ResidualExclusionKind.DEFINITIONAL_IDENTITY:
            issues.append(
                _issue(
                    f"{path}.exclusion.kind",
                    RefusalReason.CONDITIONAL_FIELD,
                    "only definitional-identity exclusions are supported",
                )
            )
        if residual.numeric is not None or residual.refusal is not None:
            issues.append(
                _issue(
                    path,
                    RefusalReason.CONDITIONAL_FIELD,
                    "excluded forbids numeric and refusal payloads",
                )
            )
        if residual.score_eligible:
            issues.append(
                _issue(
                    f"{path}.score_eligible",
                    RefusalReason.CONDITIONAL_FIELD,
                    "excluded cannot be score eligible",
                )
            )
        if (
            reference is None
            or not isinstance(reference.identity, Identity)
            or quantity_token(reference.identity) not in FORMATION_QUANTITIES
        ):
            issues.append(
                _issue(
                    f"{path}.status",
                    RefusalReason.CONDITIONAL_FIELD,
                    "definitional-identity exclusions require a formation quantity",
                )
            )
    if residual.execution.state is ExecutionState.PRODUCED:
        if residual.candidate is None:
            issues.append(
                _issue(
                    f"{path}.candidate",
                    RefusalReason.CONDITIONAL_FIELD,
                    "produced execution requires candidate Observation",
                )
            )
    else:
        if residual.candidate_request is None:
            issues.append(
                _issue(
                    f"{path}.candidate_request",
                    RefusalReason.CONDITIONAL_FIELD,
                    "no-output residual requires candidate_request",
                )
            )
        if residual.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE and not residual.execution.call_evidence:
            issues.append(
                _issue(
                    f"{path}.execution.call_evidence",
                    RefusalReason.CONDITIONAL_FIELD,
                    "attempted_unavailable requires resolver-call evidence",
                )
            )
    if residual.candidate_request is not None:
        if residual.candidate_request.experiment_id not in experiments:
            issues.append(
                _issue(
                    f"{path}.candidate_request.experiment_id",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    "candidate_request.experiment_id does not resolve",
                )
            )
    if reference is not None:
        experiment = experiments.get(reference.experiment_id)
        if experiment is not None:
            tables = _table_payloads(
                reference, observations, indexes.printed_thermo_index
            )
            gates = run_validity_gates(
                experiment,
                reference,
                tables=tables,
                point_observations=point_observations,
            )
            if not gates.passed:
                gate_reason = gates.reason or RefusalReason.INVALID_SOURCE
                refusal = residual.refusal
                primary_check = gates.primary_check
                apparatus_flagged = any(
                    notice.kind is NoticeKind.UNVERIFIED_APPARATUS
                    for notice in residual.notices
                )
                wrong_shape = (
                    residual.score_eligible
                    or residual.status is not ResidualStatus.REFUSED
                    or residual.numeric is not None
                )
                wrong_evidence = (
                    refusal is None
                    or refusal.reason is not gate_reason
                    or not refusal.check_refs
                    or primary_check is None
                    or refusal.check_refs[0] != primary_check
                )
                if (
                    refusal is not None
                    and refusal.reason is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
                ):
                    wrong_evidence = False
                if apparatus_flagged:
                    wrong_shape = False
                    wrong_evidence = False
                if wrong_shape or wrong_evidence:
                    issues.append(
                        _issue(
                            path,
                            gate_reason,
                            "validity gate failed; residual must be refused with no numeric, "
                            f"score_eligible=false, reason {gate_reason.value} and check "
                            f"evidence ({primary_check})",
                        )
                    )
    if residual.status in {ResidualStatus.MATCH, ResidualStatus.MISMATCH}:
        if (
            reference is not None
            and candidate is not None
            and isinstance(reference.identity, Identity)
            and isinstance(candidate.identity, Identity)
        ):
            comparison_reference = identity_with_phase_decision(
                reference.identity, candidate.identity, candidate.notices
            )
            equal = identity_equal(comparison_reference, candidate.identity)
            if equal.kind is not IdentityEqualKind.EQUAL:
                reason = (
                    RefusalReason.IDENTITY_MISMATCH
                    if equal.kind is IdentityEqualKind.IDENTITY_MISMATCH
                    else RefusalReason.IDENTITY_UNKNOWN
                    if equal.kind is IdentityEqualKind.IDENTITY_UNKNOWN
                    else RefusalReason.INVALID_IDENTITY
                )
                issues.append(
                    _issue(
                        f"{path}.numeric",
                        reason,
                        "numeric residual requires identity_equal equal; "
                        f"got {equal.kind} — unknown identity is a refused attempt, not a diagnostic number",
                    )
                )
    if residual.score_eligible:
        # score imports this module. The predicate stays in score.py, the
        # owner of score_eligible, and is imported only when a residual is
        # checked.
        from simulator.battery.score import (
            ENGINES_REQUIRING_RESOLVED_INDEPENDENT_SOURCE,
            ENGINES_SAME_INPUT_PENDING_LINEAGE,
            source_relation_not_same_input,
        )

        relation_engine = None
        if candidate is not None and candidate.engine is not None:
            relation_engine = candidate.engine.name
        elif residual.candidate_request is not None:
            relation_engine = residual.candidate_request.engine
        if not source_relation_not_same_input(
            residual.source_relation, engine=relation_engine
        ):
            if relation_engine in ENGINES_REQUIRING_RESOLVED_INDEPENDENT_SOURCE:
                relation_detail = (
                    "catalog_evaluator score_eligible requires "
                    "source_relation independent"
                )
            elif relation_engine in ENGINES_SAME_INPUT_PENDING_LINEAGE:
                relation_detail = (
                    "openimcc score_eligible requires source_relation "
                    "independent; unknown is same-input pending lineage"
                )
            else:
                relation_detail = (
                    "score_eligible blocks source_relation same_input, "
                    "training, quoted_overlap, and correlated"
                )
            issues.append(
                _issue(
                    f"{path}.score_eligible",
                    RefusalReason.CONDITIONAL_FIELD,
                    relation_detail,
                )
            )
        if residual.status in {ResidualStatus.REFUSED, ResidualStatus.EXCLUDED}:
            issues.append(
                _issue(
                    f"{path}.score_eligible",
                    RefusalReason.CONDITIONAL_FIELD,
                    "score_eligible cannot be true when status is "
                    f"{residual.status.value}",
                )
            )
        if reference is not None:
            if reference.admission.status is not AdmissionStatus.ADMITTED:
                issues.append(
                    _issue(
                        f"{path}.score_eligible",
                        RefusalReason.ADMISSION_NOT_ADMITTED,
                        "score_eligible requires canonical admitted reference",
                    )
                )
            ev = reference.evidence.class_
            if not (ev.is_value and ev.value in MEASURED_EVIDENCE):
                issues.append(
                    _issue(
                        f"{path}.score_eligible",
                        RefusalReason.CONDITIONAL_FIELD,
                        "score_eligible requires measured_* reference evidence",
                    )
                )
            if candidate is not None:
                cev = candidate.evidence.class_
                if not (cev.is_value and cev.value is EvidenceClass.ENGINE_PREDICTION):
                    issues.append(
                        _issue(
                            f"{path}.score_eligible",
                            RefusalReason.CONDITIONAL_FIELD,
                            "score_eligible requires engine_prediction candidate",
                        )
                    )
                if (
                    residual.source_relation is SourceRelation.INDEPENDENT
                    and candidate.engine is not None
                ):
                    engine = candidate.engine
                    if not engine.lineage_complete:
                        issues.append(
                            _issue(
                                f"{path}.source_relation",
                                RefusalReason.LINEAGE_UNKNOWN,
                                "incomplete coefficient sources imply unknown, never independence",
                            )
                        )
                    else:
                        ref_ids = _observation_lineage(
                            reference.observation_id,
                            observations,
                            indexes.table_ids,
                            experiments=experiments,
                            asset_ids=indexes.asset_ids,
                            _cache=indexes.observation_lineages,
                        )
                        cand_ids = _resolve_coefficient_sources(
                            coefficient_lineage_sources(engine.coefficient_sources),
                            observations,
                            works,
                            experiments,
                            _indexes=indexes,
                        )
                        if not ref_ids.complete or not cand_ids.complete:
                            issues.append(
                                _issue(
                                    f"{path}.source_relation",
                                    RefusalReason.LINEAGE_UNKNOWN,
                                    "unresolvable lineage source implies unknown, never independence",
                                )
                            )
                        elif ref_ids.ids is not None and ref_ids.ids & (cand_ids.ids or frozenset()):
                            issues.append(
                                _issue(
                                    f"{path}.source_relation",
                                    RefusalReason.CONDITIONAL_FIELD,
                                    "independent score_eligible requires coefficient_sources "
                                    "disjoint from the reference observation/table lineage",
                                )
                            )
            quantity = None
            if isinstance(reference.identity, Identity):
                quantity = quantity_token(reference.identity)
            if quantity in _VAPOUR_EQUILIBRIUM:
                oxygen_balance_effusion_solved = has_own_engine_solved_oxygen_balance(
                    None
                    if candidate is None or candidate.engine is None
                    else candidate.engine.name,
                    () if candidate is None else candidate.notices,
                )
                blocking = _pressure_blocking_notices(
                    residual.notices,
                    reference.notices,
                    None if candidate is None else candidate.notices,
                    oxygen_balance_effusion_solved=oxygen_balance_effusion_solved,
                )
                if blocking:
                    issues.append(
                        _issue(
                            f"{path}.score_eligible",
                            RefusalReason.CONDITIONAL_FIELD,
                            "vapour-equilibrium score_eligible cannot be true with "
                            "floor_inversion/fallback/pressure_provenance_unknown; "
                            "diagnostic numeric residuals keep score_eligible=false",
                        )
                    )
            if any(
                notice.kind
                in {
                    NoticeKind.UNVERIFIED_APPARATUS,
                    NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
                }
                or _is_source_internally_inconsistent(notice.kind, notice.reason)
                for notice in residual.notices
            ):
                issues.append(
                    _issue(
                        f"{path}.score_eligible",
                        RefusalReason.CONDITIONAL_FIELD,
                        "flagged stratum residuals are diagnostic only and cannot be score_eligible",
                    )
                )
    endpoint_notices = union_notices(
        None if reference is None else reference.notices,
        None if candidate is None else candidate.notices,
    )
    residual_set = set(residual.notices)
    missing_notices = [n for n in endpoint_notices if n not in residual_set]
    if missing_notices:
        issues.append(
            _issue(
                f"{path}.notices",
                RefusalReason.CONDITIONAL_FIELD,
                "residual notices must include the union of endpoint notices",
            )
        )
    for i, notice in enumerate(residual.notices):
        _check_notice(f"{path}.notices[{i}]", notice, issues)
    return issues


def validate_residual(
    residual: Residual,
    observations: Mapping[str, Observation],
    experiments: Mapping[str, Experiment],
    works: Mapping[str, Work] | None = None,
    path: str = "residual",
    *,
    point_observations: Sequence[Observation] | None = None,
) -> list[ValidationIssue]:
    return _validate_residual_with_indexes(
        residual,
        observations,
        experiments,
        works,
        path,
        point_observations=point_observations,
    )


def _index_unique(
    items: Sequence[Any] | Mapping[str, Any],
    attr: str,
    label: str,
    issues: list[ValidationIssue],
) -> dict[str, Any]:
    if isinstance(items, Mapping):
        return dict(items)
    indexed: dict[str, Any] = {}
    for item in items:
        key = getattr(item, attr)
        if key in indexed:
            issues.append(
                _issue(
                    f"{label}[{key}]",
                    RefusalReason.REFERENTIAL_INTEGRITY,
                    f"duplicate {attr} {key!r}",
                )
            )
        indexed[key] = item
    return indexed


def validate_corpus(
    works: Sequence[Work] | Mapping[str, Work],
    experiments: Sequence[Experiment] | Mapping[str, Experiment],
    observations: Sequence[Observation] | Mapping[str, Observation],
    residuals: Sequence[Residual] | Mapping[str, Residual] | None = None,
    benches: Sequence[Bench] | Mapping[str, Bench] | None = None,
    context_rows: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] | None = None,
) -> ValidationReport:
    issues: list[ValidationIssue] = []
    work_map = _index_unique(works, "work_id", "work", issues)
    exp_map = _index_unique(experiments, "experiment_id", "experiment", issues)
    obs_map = _index_unique(observations, "observation_id", "observation", issues)
    validation_indexes = (
        None
        if residuals is None
        else _build_validation_indexes(work_map, obs_map, exp_map)
    )
    point_observations_by_experiment = _partial_pressure_observations_by_experiment(
        obs_map.values()
    )
    bench_map = None if benches is None else _index_unique(benches, "id", "bench", issues)
    context_map: dict[str, Mapping[str, Any]] | None = None
    if context_rows is not None:
        # Context rows are verbatim extract payloads (mappings), not typed
        # records; key by their context_id the way benches key by id.
        context_map = (
            dict(context_rows)
            if isinstance(context_rows, Mapping)
            else {str(row.get("context_id")): row for row in context_rows}
        )
    res_items: Iterable[Residual]
    if residuals is None:
        res_items = ()
    elif isinstance(residuals, Mapping):
        res_items = residuals.values()
    else:
        res_items = residuals
        seen_keys: set[str] = set()
        for residual in res_items:
            if residual.key in seen_keys:
                issues.append(
                    _issue(
                        f"residual[{residual.key}]",
                        RefusalReason.REFERENTIAL_INTEGRITY,
                        f"duplicate residual key {residual.key!r}",
                    )
                )
            seen_keys.add(residual.key)

    for work in work_map.values():
        issues.extend(validate_work(work, f"work[{work.work_id}]"))
    if bench_map is not None:
        for bench in bench_map.values():
            if bench.work_id not in work_map:
                issues.append(
                    _issue(
                        f"bench[{bench.id}].work_id",
                        RefusalReason.REFERENTIAL_INTEGRITY,
                        f"work_id {bench.work_id!r} does not resolve",
                    )
                )
            _walk_located(bench, f"bench[{bench.id}]", issues, empirical=True)
    for experiment in exp_map.values():
        issues.extend(
            validate_experiment(
                experiment,
                work_map,
                exp_map,
                f"experiment[{experiment.experiment_id}]",
                bench_map,
                context_map,
                observations=obs_map,
            )
        )
    source_owners = _source_owners(work_map)
    context_ids = frozenset(context_map or ())
    provenance_notices_by_code_and_source: Counter[tuple[str, str]] = Counter(
        (code, observation.source_id or "(no source_id)")
        for observation in obs_map.values()
        if (code := _model_derived_provenance_notice_code(observation)) is not None
    )
    for observation in obs_map.values():
        issues.extend(
            _validate_observation(
                observation,
                exp_map,
                obs_map,
                work_map,
                f"observation[{observation.observation_id}]",
                source_owners,
                context_ids=context_ids,
            )
        )
    admitted_transition_points = [
        observation
        for observation in obs_map.values()
        if observation.admission.status is AdmissionStatus.ADMITTED
        and quantity_token(observation.identity) is Quantity.TRANSITION_TEMPERATURE
        and observation.value.kind is ValueKind.POINT
    ]
    for index, left in enumerate(admitted_transition_points):
        for right in admitted_transition_points[index + 1 :]:
            equal = identity_equal(left.identity, right.identity)
            if (
                equal.kind is IdentityEqualKind.EQUAL
                and left.value.point != right.value.point
            ):
                issues.append(
                    _issue(
                        f"observation[{left.observation_id},{right.observation_id}]",
                        RefusalReason.CONDITIONAL_FIELD,
                        "identity-equal admitted transition-temperature observations "
                        f"have different point values: {left.observation_id}="
                        f"{left.value.point} K, {right.observation_id}="
                        f"{right.value.point} K",
                    )
                )
    for cycle in _ancestry_cycles(obs_map):
        issues.append(
            _issue(
                "derived_from",
                RefusalReason.CYCLIC_DERIVATION,
                " → ".join(cycle),
            )
        )
    lineage_scope = (
        nullcontext()
        if validation_indexes is None
        else _bound_work_inputs(
            work_map, obs_map, exp_map, _indexes=validation_indexes
        )
    )
    with lineage_scope:
        for residual in res_items:
            reference = obs_map.get(residual.reference)
            issues.extend(
                _validate_residual_with_indexes(
                    residual,
                    obs_map,
                    exp_map,
                    work_map,
                    f"residual[{residual.key}]",
                    point_observations=(
                        ()
                        if reference is None
                        else point_observations_by_experiment.get(
                            reference.experiment_id, ()
                        )
                    ),
                    _indexes=validation_indexes,
                )
            )
    notices = tuple(
        ValidationNotice(
            code=code,
            source_id=source_id,
            count=count,
        )
        for (code, source_id), count in sorted(
            provenance_notices_by_code_and_source.items()
        )
    )
    return ValidationReport(tuple(issues), notices)
