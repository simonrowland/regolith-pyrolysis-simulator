"""Shared helpers for the builtin chemistry providers.

These helpers live OUTSIDE ``simulator/chemistry/kernel/`` on purpose:
they encode builtin-provider conventions (oxide-weight projection of
``process.cleaned_melt``, control-input idioms) that other engines
(AlphaMELTS, MAGEMin) must not be silently coerced into.

``simulator.accounting.formulas`` and ``simulator.state`` are imported
lazily inside the function bodies that need them. The package-init
cycle that prevents top-level imports is documented in
``engines/builtin/__init__.py``.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from simulator.chemistry.kernel.capabilities import ChemistryIntent
from simulator.chemistry.kernel.dto import (
    ControlAudit,
    IntentRequest,
    IntentResult,
    ProviderAccountView,
)
from simulator.environment import (
    DEFAULT_VACUUM_FLOOR_BAR,
    oxygen_numerical_floor_bar_for_body,
)
from simulator.scalar_boundary import is_declared_real_scalar


def reject_wrong_intent(
    request: IntentRequest, served_intent: ChemistryIntent
) -> IntentResult | None:
    """Defence-in-depth gate against an out-of-band intent.

    The kernel registry is meant to route only the served intent to a
    given provider; if a future caller bypasses that filter, returning
    an ``unsupported`` :class:`IntentResult` surfaces the mismatch at
    the planner layer instead of producing a silent mis-answer.

    Returns ``None`` when the request matches the provider's served
    intent, otherwise an ``unsupported`` :class:`IntentResult` ready to
    be returned from ``dispatch``.
    """

    if request.intent is served_intent:
        return None
    return IntentResult(
        intent=request.intent,
        status="unsupported",
        diagnostic={
            "reason": f"provider only serves {served_intent.value!r}",
        },
    )


def unpack_controls(request: IntentRequest) -> dict[str, Any]:
    """Return ``request.control_inputs`` as a mutable dict.

    Centralises the ``request.control_inputs or {}`` unpack idiom shared
    by every builtin provider so a future change (e.g. tightening
    None-vs-empty semantics) lands in one place.
    """

    return dict(request.control_inputs or {})


FERRIC_FIRST_METAL_SUPPRESSED_CODE = (
    "fe0_suppressed_by_remaining_ferric_iron"
)


def _iron_reduction_sources(
    ferric_mol: float, metal_mol: float, feo_net_debit_mol: float,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Return oxygen and metal sources in mol-atoms for a netted reduction.

    Each Fe2O3 releases one O and makes two intermediate FeO. Every
    intermediate reduced to metal supplies another O and Fe from Fe2O3.
    Residual FeO, if credited, has Fe2O3 as its sole iron and oxygen source.
    """
    intermediate = min(2.0 * ferric_mol, metal_mol)
    oxygen = []
    iron = []
    for species, o_mol, fe_mol in (
        ("Fe2O3", ferric_mol + intermediate, intermediate),
        ("FeO", feo_net_debit_mol, feo_net_debit_mol),
    ):
        source = {"account": "process.cleaned_melt", "species": species}
        if o_mol > 0.0:
            oxygen.append({**source, "mol_atoms": o_mol})
        if fe_mol > 0.0:
            iron.append({**source, "mol_atoms": fe_mol})
    return oxygen, iron


def ferric_first_metal_suppressed_notice(
    *,
    step: str,
    remaining_fe2o3_mol: float,
    would_have_produced_fe_mol: float,
) -> dict[str, Any]:
    """Build a typed predict-and-flag notice for Fe0 blocked by ferric iron."""

    return {
        "kind": "ferric_first_metal_suppression",
        "type": "typed_notice",
        "code": FERRIC_FIRST_METAL_SUPPRESSED_CODE,
        "flag": FERRIC_FIRST_METAL_SUPPRESSED_CODE,
        "authority": "diagnostic",
        "evidence_tier": "PREDICT_AND_FLAG",
        "step": step,
        "remaining_fe2o3_mol": float(remaining_fe2o3_mol),
        "closed_redox_fe0_mol": 0.0,
        "would_have_produced_fe_mol": float(would_have_produced_fe_mol),
        "message": (
            "Ferric iron remains after ferric-first reduction; the closed "
            "iron balance predicts no Fe0 for this transition. Fe + Fe2O3 "
            "comproportionates to 3 FeO."
        ),
    }


_CONTROL_DEFAULT_MISSING = object()


def control_float(
    controls: Mapping[str, Any],
    name: str,
    default: Any = _CONTROL_DEFAULT_MISSING,
) -> float:
    """Coerce one declared numeric control without admitting booleans.

    Providers use ``default`` only where an omitted/non-scalar control already
    means missing input.  Without a default, the provider keeps the hard
    ``ValueError`` contract used by its existing numeric coercion boundary.
    """

    value = controls.get(name)
    if not is_declared_real_scalar(value, allow_numeric_str=True):
        if default is _CONTROL_DEFAULT_MISSING:
            raise ValueError(f"{name} must be numeric, got {value!r}")
        return float(default)
    return float(value)


def composition_wt_pct_from_account_view(
    view: ProviderAccountView,
    account: str,
    *,
    registry: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Convert a cleaned-melt mol view into weight-percent oxides.

    Mirrors :meth:`MeltState.composition_wt_pct` so the activity proxy
    (``a_oxide = wt fraction``) matches the legacy
    :meth:`EquilibriumMixin._internal_analytical_equilibrium` exactly.

    Fail-closed on unregistered species: if any species in the account
    cannot resolve a formula, raises :class:`AccountingError` to match
    :meth:`PyrolysisSimulator._load_ledger_account`. The legacy provider
    used to ``continue`` past unresolved species, which silently biased
    the activity proxy by dropping mass from ``total_kg``. Fail-open is
    inconsistent with the rest of the simulator, where Stage 0 already
    rejects unregistered species; aligning the provider here keeps the
    invariant uniform.

    ``registry`` defaults to ``view.species_formula_registry`` when not
    explicitly supplied -- the kwarg exists so a future caller can pass
    a wider registry (e.g. for diagnostic projections that include
    species the provider's filtered view does not).
    """

    # Lazy imports to break the package-init cycle documented in
    # engines/builtin/__init__.py.
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.state import OXIDE_SPECIES

    species_mol = dict(view.accounts.get(account, {}) or {})
    species_registry = (
        view.species_formula_registry if registry is None else registry
    )
    kg_by_species: dict[str, float] = {}
    total_kg = 0.0
    for species, mol in species_mol.items():
        # Raise -- not continue. Matches _load_ledger_account's
        # AccountingError surface so an unregistered species in
        # process.cleaned_melt is a loud failure here too.
        formula = resolve_species_formula(species, species_registry)
        mass_kg = float(mol) * formula.molar_mass_kg_per_mol()
        if mass_kg <= 0.0:
            continue
        kg_by_species[species] = kg_by_species.get(species, 0.0) + mass_kg
        total_kg += mass_kg

    comp_wt: dict[str, float] = {sp: 0.0 for sp in OXIDE_SPECIES}
    if total_kg <= 0.0:
        return comp_wt
    for species, kg in kg_by_species.items():
        # Only OXIDE_SPECIES end up in composition_wt_pct(). Other
        # ledger material in cleaned_melt (rare) contributes to total_kg
        # but not to the per-oxide activity column.
        if species in OXIDE_SPECIES:
            comp_wt[species] = (kg / total_kg) * 100.0
    return comp_wt


def composition_kg_from_account_view(
    view: ProviderAccountView,
    account: str,
    *,
    registry: Mapping[str, Any] | None = None,
) -> tuple[dict[str, float], float]:
    """Project a mol account view onto ``(kg_by_species, total_kg)``.

    Mirrors :meth:`MeltState.composition_kg`: the per-species kg dict and
    the running total used by every provider whose math needs both a kg
    projection AND a total mass (e.g. the C3/C6 metallothermic solubility
    limits in ``metallothermic_step.py``).

    Fail-closed on unregistered species (raises :class:`AccountingError`
    via :func:`resolve_species_formula`); zero or negative entries are
    skipped silently, matching the legacy
    :meth:`MeltState.composition_kg` projection. Pair with
    :func:`composition_wt_pct_from_account_view` when a provider needs
    both views (the wt-percent helper above re-derives the kg view; the
    factoring of the kg view through this function lets a caller that
    needs ``total_kg`` directly skip the wt% pass).
    """

    # Lazy import: mirrors composition_wt_pct_from_account_view.
    from simulator.accounting.formulas import resolve_species_formula

    species_mol = dict(view.accounts.get(account, {}) or {})
    species_registry = (
        view.species_formula_registry if registry is None else registry
    )
    composition_kg: dict[str, float] = {}
    total_kg = 0.0
    for species, mol in species_mol.items():
        mol_val = float(mol)
        if mol_val <= 0.0:
            continue
        formula = resolve_species_formula(str(species), species_registry)
        mass_kg = mol_val * formula.molar_mass_kg_per_mol()
        if mass_kg <= 0.0:
            continue
        composition_kg[str(species)] = (
            composition_kg.get(str(species), 0.0) + mass_kg
        )
        total_kg += mass_kg
    return composition_kg, total_kg


def build_atom_balance_proof(
    debits: Mapping[str, Mapping[str, float]],
    credits: Mapping[str, Mapping[str, float]],
    registry: Mapping[str, Any],
    resolve_species_formula,
) -> dict[str, float]:
    """Element-by-element ``credit - debit`` atom moles for a proposal.

    Single canonical source-of-truth for the per-provider proof: every
    authoritative provider (EVAPORATION_TRANSITION, CONDENSATION_ROUTE,
    ELECTROLYSIS_STEP, METALLOTHERMIC_STEP, STAGE0_PRETREATMENT)
    delegates to this helper so the proof shape stays uniform and
    cross-checks reliably against the kernel's
    :func:`validate_atom_balance` (which re-computes the same sum from
    its kg-native :class:`LedgerTransition` projection inside
    :data:`PROOF_CROSSCHECK_TOLERANCE_MOL`).

    The function takes ``resolve_species_formula`` as a parameter (not
    an import) to preserve the lazy-import discipline the providers
    follow -- the package-init cycle that motivates lazy imports is
    described in ``engines/builtin/__init__.py``. Callers pass in the
    same callable they already import inside their ``dispatch`` body.

    The returned dict only contains elements whose mol-native net is
    measurably non-zero relative to the kernel's
    :data:`PROOF_CROSSCHECK_TOLERANCE_MOL` floor.  Mol-native arithmetic
    can produce an exact ``0.0`` for elements that genuinely cancel
    (typical: a species's stoichiometric atoms on the debit side
    perfectly offsetting the same species on the credit side); these
    entries carry no information the kernel's broader
    :data:`DEFAULT_ATOM_TOLERANCE_MOL` conservation gate doesn't
    already enforce, and including them as ``claimed=0`` invites a
    false :class:`AtomBalanceError` when the kernel's kg-projected
    re-derivation lands at ULP precision for a large enough flux (the
    canonical example is SiO disproportionation under VapoRock's
    larger diagnostic SiO output -- goal #10
    ``VAPOROCK-AUTHORITY-PROMOTION`` is a historical name only).
    Filtering at the helper layer keeps the proof's contract honest
    ("entries the provider made a deliberate non-trivial claim
    about") and matches the docstring's "should be ~0 within atom
    tolerance" intent.
    """

    # Floor for the "trivially zero by construction" filter: 1e-15 mol
    # is two orders below :data:`PROOF_CROSSCHECK_TOLERANCE_MOL` (1e-12)
    # so genuinely-cancelled entries are dropped, while any
    # provider-introduced imbalance large enough to break the cross-
    # check stays in the proof.  Setting the floor at the proof's own
    # tolerance would mask provider bugs that exactly hit the limit;
    # two orders of slack lets the kernel raise on a real imbalance
    # while filtering out IEEE-754-noise sums.
    _TRIVIAL_ZERO_MOL = 1e-15

    net: dict[str, float] = defaultdict(float)
    for side, sign in ((debits, -1.0), (credits, +1.0)):
        for _account, species_mol in dict(side or {}).items():
            for sp, mol in dict(species_mol or {}).items():
                if mol <= 0.0:
                    continue
                formula = resolve_species_formula(str(sp), registry)
                for element, atoms in formula.atom_moles(
                    float(mol)
                ).items():
                    net[str(element)] += sign * float(atoms)
    return {
        element: value
        for element, value in dict(net).items()
        if abs(value) > _TRIVIAL_ZERO_MOL
    }


def dispatch_reaction_family(
    intent: ChemistryIntent,
    controls: Mapping[str, Any],
    valid_families: Iterable[str],
) -> IntentResult | None:
    """Early-exit guard for providers that branch on a ``reaction_family``.

    Returns ``None`` when the ``controls['reaction_family']`` value is in
    ``valid_families``; otherwise returns an ``unsupported``
    :class:`IntentResult` ready to be returned from ``dispatch``.

    Centralises the boilerplate shared by ``metallothermic_step.py`` and
    ``stage0_pretreatment.py`` so adding a new reaction family touches
    one place and stays a string-literal contract with the caller.
    """

    family = str(controls.get("reaction_family") or "")
    valid_set = frozenset(valid_families)
    if family in valid_set:
        return None
    return IntentResult(
        intent=intent,
        status="unsupported",
        diagnostic={
            "reason": (
                f"reaction_family {family!r} not in {sorted(valid_set)}"
            ),
        },
    )


def diagnostic_control_audit(
    request: IntentRequest,
    *,
    include_fO2: bool = True,
    note: str = (
        "diagnostic only -- engine has no independent T/P/fO2 feedback"
    ),
) -> ControlAudit:
    """Build a :class:`ControlAudit` whose ``applied`` mirrors ``requested``.

    For providers that run pure math against the request's T/P/fO2 with
    no independent control loop (every builtin provider except
    ELECTROLYSIS_STEP, which has its own anode-oxygen activity), the
    applied controls exactly equal the requested controls. The note
    documents that the audit is informational, not feedback.

    Setting ``include_fO2=False`` is appropriate for providers that have
    no fO2 dependency at all (e.g. the metallothermic shuttles read
    solubility limits + reagent mass; they ignore fO2 entirely). In that
    case ``fO2_log`` is omitted from the audit dicts.
    """

    requested: dict[str, Any] = {
        "temperature_C": float(request.temperature_C),
        "pressure_bar": float(request.pressure_bar),
    }
    if include_fO2:
        requested["fO2_log"] = (
            float(request.fO2_log)
            if request.fO2_log is not None
            else None
        )
    oxygen_notice = (
        transport_pO2_extrapolation_notice(request)
        if request.intent == ChemistryIntent.VAPOR_PRESSURE else None
    )
    return ControlAudit(
        requested=requested,
        applied=dict(requested),
        notes=(note,) + ((oxygen_notice,) if oxygen_notice else ()),
    )


def resolve_transport_pO2_bar(
    request: IntentRequest,
    *,
    floor_bar: float = DEFAULT_VACUUM_FLOOR_BAR,
) -> float:
    """Resolve finite positive transport oxygen without clamping to a guard.

    ``pO2_admission='observation'`` admits only finite positive oxygen, as
    measured/commanded. It does not change intrinsic/source pressure controls
    or an engine's calibration notices.
    """

    controls = request.control_inputs or {}
    observation = controls.get('pO2_admission') == 'observation'
    floor_bar = (
        0.0 if observation
        else resolve_request_vacuum_floor_bar(request, floor_bar=floor_bar)
    )
    if "pO2_bar" in controls and controls.get("pO2_bar") is not None:
        raw_pO2 = controls.get("pO2_bar")
        try:
            pO2_bar = control_float(controls, "pO2_bar")
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"pO2_bar must be numeric, got {raw_pO2!r}"
            ) from exc
        if not math.isfinite(pO2_bar) or pO2_bar <= 0.0:
            raise ValueError(
                f"pO2_bar must be finite and > 0, got {raw_pO2!r}"
            )
        return pO2_bar

    if request.fO2_log is not None:
        try:
            if not is_declared_real_scalar(
                request.fO2_log,
                allow_numeric_str=True,
            ):
                raise TypeError
            fO2_log = float(request.fO2_log)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"fO2_log must be numeric, got {request.fO2_log!r}"
            ) from exc
        try:
            pO2_bar = 10.0 ** fO2_log
        except OverflowError as exc:
            raise ValueError(
                f"fO2_log={fO2_log:g} resolves outside finite pO2_bar range"
            ) from exc
        if not math.isfinite(pO2_bar) or pO2_bar <= 0.0:
            raise ValueError(
                f"fO2_log resolved to invalid pO2_bar={pO2_bar!r}"
            )
        return pO2_bar

    if observation:
        raise ValueError('observation oxygen requires pO2_bar or fO2_log')
    return floor_bar


def transport_pO2_extrapolation_notice(request: IntentRequest) -> str | None:
    controls = request.control_inputs or {}
    if controls.get("pO2_admission") == "observation":
        return None
    floor = resolve_request_vacuum_floor_bar(request)
    oxygen = resolve_transport_pO2_bar(request)
    if oxygen >= floor:
        return None
    original_reason = (
        f"explicit pO2_bar={oxygen:g}"
        if controls.get("pO2_bar") is not None
        else f"fO2_log={float(request.fO2_log):g} resolves to pO2_bar={oxygen:g}"
    )
    return (
        f"reason={original_reason} below transport model floor {floor:g}; "
        "authority_level=extrapolated; certified_band=none (numerical guard, "
        "not a measured oxygen boundary); actual pO2 retained"
    )


def resolve_request_vacuum_floor_bar(
    request: IntentRequest,
    *,
    floor_bar: float = DEFAULT_VACUUM_FLOOR_BAR,
) -> float:
    """Resolve the oxygen numerical guard from controls or caller default.

    This legacy control name is consumed by oxygen/vapour calculations, never
    by vessel total-pressure feasibility. Ambient CO2 cannot set this guard.
    """

    controls = request.control_inputs or {}
    explicit_floor = controls.get("vacuum_floor_bar")
    if explicit_floor is not None:
        try:
            resolved_floor = control_float(controls, "vacuum_floor_bar")
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"vacuum_floor_bar must be numeric, got {explicit_floor!r}"
            ) from exc
        if not math.isfinite(resolved_floor) or resolved_floor <= 0.0:
            raise ValueError(
                "vacuum_floor_bar must be finite and > 0, "
                f"got {explicit_floor!r}"
            )
        return resolved_floor

    body = controls.get("body")
    ambient_pressure_bar = controls.get("ambient_pressure_bar")
    if body is not None or ambient_pressure_bar is not None:
        return oxygen_numerical_floor_bar_for_body(body)

    try:
        if not is_declared_real_scalar(floor_bar, allow_numeric_str=True):
            raise TypeError
        resolved_floor = float(floor_bar)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"floor_bar must be numeric, got {floor_bar!r}") from exc
    if not math.isfinite(resolved_floor) or resolved_floor <= 0.0:
        raise ValueError(f"floor_bar must be finite and > 0, got {floor_bar!r}")
    return resolved_floor
