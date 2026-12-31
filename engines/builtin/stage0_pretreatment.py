"""Builtin STAGE0_PRETREATMENT provider (volatile / salt / sulfide / halide cleanup).

Kernel-registered provider that owns the ``STAGE0_PRETREATMENT`` intent
per binding spec §2 ("Volatile/salt/sulfide/halide cleanup, separation
into BatchInventory buckets") and §3 (Builtin authoritative). Mirrors
the Stage 0 cleanup stoichiometry in
:meth:`PyrolysisSimulator._record_stage0_oxidation_transitions`,
:meth:`PyrolysisSimulator._record_stage0_carbon_cleanup_transitions`,
and :meth:`PyrolysisSimulator._record_stage0_perchlorate_cleanup_transitions`
line-for-line -- this is a refactor of where the
:class:`LedgerTransitionProposal` is built, not a re-derivation of the
Stage 0 cleanup physics.  The spec-driven product / oxidant tables are
already built by the legacy
``_apply_stage0_carbon_reductant_reactions`` /
``_apply_stage0_perchlorate_reactions`` /
``_stage0_oxidation_transition_specs`` helpers (operator-explicit,
feedstock-local per binding spec); the provider receives the
already-computed ``products_kg`` / ``oxidant_kg`` / ``salt_products_kg``
/ ``oxygen_products_kg`` payloads via ``control_inputs`` and projects
them onto atom-balanced mol-native debit / credit dicts.

Per binding spec §2 the intent is a single ``STAGE0_PRETREATMENT`` that
covers several reaction families.  The provider receives a
``reaction_family`` discriminator in ``control_inputs`` -- valid values:

* ``'complete_oxidation'`` -- C/H/N-bearing volatile combusted with
  controlled O2; the legacy
  ``_record_stage0_oxidation_transitions`` records one transition per
  feedstock-declared volatile species (CH4, NH3, organic_macromolecule,
  etc.) with the ``_oxidized_stage0_products`` projection
  (CO2 / H2O / N2 + O2 oxidant or coproduct). Each provider dispatch
  handles ONE species (the caller loops over the legacy specs).
* ``'sulfate_carbon'`` -- ``SO3 + C -> SO2 + CO`` (sulfate-carbon
  reductive cleanup; the legacy
  ``_apply_stage0_sulfate_carbon_reaction`` builds the spec with
  ``products_kg = {'SO2': extent*M_SO2, 'CO': extent*M_CO}`` and
  ``debits = (('process.stage0_salt_feed', {'SO3': so3_consumed_kg}),
              ('process.reagent_inventory', {'C': c_consumed_kg}))``).
* ``'boudouard'`` -- ``C + CO2 -> 2 CO`` (Boudouard back-reduction; the
  legacy ``_apply_stage0_boudouard_reaction`` builds the spec with
  ``products_kg = {'CO': 2*extent*M_CO}`` and
  ``debits = (('process.reagent_inventory', {'C': c_consumed_kg}),
              ('reservoir.stage0_process_gas', {'CO2': co2_input_kg}))``).
* ``'perchlorate'`` -- ``ClO4 -> Cl + 2 O2`` (Mars perchlorate thermal
  decomposition; the legacy
  ``_apply_stage0_perchlorate_reactions`` builds the spec with
  ``salt_products_kg = {'Cl': extent*M_Cl}`` and
  ``oxygen_products_kg = {'O2': 2*extent*M_O2}`` and
  ``debits = (('process.stage0_perchlorate_feed', {'ClO4': clo4_kg}),)``).

The provider:

- reads its declared Stage 0 accounts via the filtered
  :class:`ProviderAccountView`, although for Stage 0 the view is largely
  empty at dispatch time -- the source accounts (feed buckets) are
  loaded via ``atom_ledger.load_external`` by the caller IMMEDIATELY
  before dispatch (the load is the legacy ``feedstock seeding``
  semantics, not a transition).  Atom-balance is computed entirely from
  the provider's debit/credit dicts.
- reads the spec from ``request.control_inputs``:

  * ``reaction_family`` -- discriminator (see above).
  * ``species`` (complete_oxidation only) -- the volatile species feed
    name (e.g. ``CH4``, ``NH3``, ``organic_macromolecule``); the
    provider expects matching ``feed_kg``, ``products_kg``,
    ``oxidant_kg`` from the legacy
    ``_stage0_oxidation_transition_specs`` projection.
  * ``feed_kg`` (complete_oxidation only) -- kg of feed species
    debited from ``process.stage0_volatile_feed``.
  * ``products_kg`` -- dict of credit species (CO2, H2O, N2 for
    complete_oxidation; SO2, CO for sulfate_carbon; CO for boudouard)
    in kg.  The provider translates kg to mol using the
    ``species_formula_registry`` from the request's account view.
  * ``oxidant_kg`` (complete_oxidation only, optional) -- kg of O2
    consumed from ``reservoir.stage0_oxidant`` when the feed is
    O2-deficient.
  * ``debits`` (sulfate_carbon / boudouard / perchlorate) -- the
    legacy ``spec['debits']`` tuple of
    ``(account, {species: kg})`` entries.  Used verbatim.
  * ``salt_products_kg`` (perchlorate only) -- credit to
    ``terminal.stage0_chloride_salt_phase``.
  * ``oxygen_products_kg`` (perchlorate only) -- credit to
    ``terminal.oxygen_stage0_stored``.

Returns an :class:`IntentResult` with ``transition`` populated by a
single :class:`LedgerTransitionProposal` and a ``diagnostic`` dict
carrying ``reaction_family`` + per-species kg / mol totals.

Out-of-domain handling: if the spec is empty (e.g. a feedstock whose
Stage 0 profile does not match the requested reaction_family -- a
lunar feedstock requested under ``boudouard``), the provider returns
``status='out_of_domain'`` with a warning instead of fabricating a
proposal.  Status ``'ok'`` with ``transition=None`` covers benign
no-op skips (zero-mass spec from the legacy projection).

Authority: authoritative for ``STAGE0_PRETREATMENT`` per binding spec
§3.  This is the FIFTH (and final builtin) authoritative ledger-
mutating intent in the migration (after EVAPORATION_TRANSITION,
CONDENSATION_ROUTE, ELECTROLYSIS_STEP, METALLOTHERMIC_STEP) --
:meth:`ChemistryKernel.commit_batch` engages atom-balance validation
at dispatch time AND again at commit time.

Account declaration (exhaustive, re-grepped against
``simulator/core.py`` Stage 0 legacy paths immediately before this
write):

* ``process.stage0_volatile_feed`` -- debit; loaded from the feedstock
  volatile inventory via ``atom_ledger.load_external`` before dispatch
  in :meth:`_record_stage0_oxidation_transitions`.
* ``process.stage0_salt_feed`` -- debit; loaded from
  ``inventory.salt_phase_kg['SO3']`` slice before dispatch.
* ``process.reagent_inventory`` -- debit; C reductant drawn from
  ``reservoir.reagent.C`` before dispatch.
* ``process.stage0_perchlorate_feed`` -- debit; loaded from
  ``inventory.salt_phase_kg['ClO4']`` slice before dispatch.
* ``reservoir.stage0_oxidant`` -- debit; loaded with the computed O2
  oxidant kg before dispatch.
* ``reservoir.stage0_process_gas`` -- debit; loaded with the Boudouard
  CO2 atmospheric source kg before dispatch.
* ``terminal.offgas`` -- credit; carbonaceous CO2/H2O/N2 + sulfate
  SO2/CO + Boudouard CO go here.
* ``terminal.stage0_chloride_salt_phase`` -- credit; perchlorate Cl-
  product lands here (separated chloride salt at fouling risk).
* ``terminal.oxygen_stage0_stored`` -- credit; perchlorate O2 product
  AND the carbonaceous-degas O2 coproduct (when feed is oxygen-rich)
  land here.

The hardened kernel account-filter (since commit ``a259f80``) will
raise :class:`AccountFilterViolation` if a future refactor adds a
tenth account; the declared set is the first-line gate.  Every legacy
``_record_stage0_*_transitions`` call lands inside this set.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any

import yaml

from engines.builtin._common import (
    build_atom_balance_proof,
    diagnostic_control_audit,
    dispatch_reaction_family,
    _iron_reduction_sources,
    ferric_first_metal_suppressed_notice,
    reject_wrong_intent,
    unpack_controls,
)
from simulator.chemistry.kernel.capabilities import (
    CapabilityProfile,
    ChemistryIntent,
)
from simulator.chemistry.kernel.dto import (
    IntentRequest,
    IntentResult,
    LedgerTransitionProposal,
)
from simulator.chemistry.kernel.provider import ChemistryProvider
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.account_ids import SOLID_CHAR_CARBON_ACCOUNT
from simulator.accounting.exceptions import OriginUnresolvedError

from engines.yaml_loader import YAML12SafeLoader


# Reaction-family discriminators (string-literal contract with the
# caller). The provider switches on these inside dispatch; any other
# value is rejected as unsupported.  These match the legacy reaction-id
# vocabulary in simulator/core.py / data/feedstocks.yaml verbatim:
#   - complete_oxidation: maps to _stage0_oxidation_transition_specs
#     entries (one dispatch per species).
#   - sulfate_carbon: maps to feedstock 'sulfate_so3_to_so2_co'.
#   - boudouard: maps to feedstock 'co2_boudouard_to_co'.
#   - perchlorate: maps to feedstock 'perchlorate_to_chloride_o2'.
#   - char_lance_oxidation / char_feo_reduction: t-325 committed char.
REACTION_FAMILY_COMPLETE_OXIDATION = "complete_oxidation"
REACTION_FAMILY_SULFATE_CARBON = "sulfate_carbon"
REACTION_FAMILY_CATION_SULFATE_CARBON = "cation_sulfate_carbon"
REACTION_FAMILY_CARBONATE_DECOMPOSITION = "carbonate_decomposition"
REACTION_FAMILY_BOUDOUARD = "boudouard"
REACTION_FAMILY_PERCHLORATE = "perchlorate"
REACTION_FAMILY_VOLATILIZATION = "volatilization"
REACTION_FAMILY_SULFATE_DECOMP = "sulfate_decomp"
REACTION_FAMILY_SILICATE_DISPLACEMENT = "silicate_displacement"
REACTION_FAMILY_PARTITION_CARBON = "partition_carbon"
REACTION_FAMILY_INERT_TO_RUMP = "inert_to_rump"
REACTION_FAMILY_CHAR_LANCE_OXIDATION = "char_lance_oxidation"
REACTION_FAMILY_CHAR_FEO_REDUCTION = "char_feo_reduction"
REACTION_FAMILY_ORGANIC_SOURCE_TERM = "organic_source_term"
REACTION_FAMILY_SUBSOLIDUS_BAKEOUT = "subsolidus_bakeout"
REACTION_FAMILY_SUBSOLIDUS_HANDOFF = "subsolidus_handoff"
VALID_REACTION_FAMILIES = frozenset({
    REACTION_FAMILY_COMPLETE_OXIDATION,
    REACTION_FAMILY_SULFATE_CARBON,
    REACTION_FAMILY_CATION_SULFATE_CARBON,
    REACTION_FAMILY_CARBONATE_DECOMPOSITION,
    REACTION_FAMILY_BOUDOUARD,
    REACTION_FAMILY_PERCHLORATE,
    REACTION_FAMILY_VOLATILIZATION,
    REACTION_FAMILY_SULFATE_DECOMP,
    REACTION_FAMILY_SILICATE_DISPLACEMENT,
    REACTION_FAMILY_PARTITION_CARBON,
    REACTION_FAMILY_INERT_TO_RUMP,
    REACTION_FAMILY_CHAR_LANCE_OXIDATION,
    REACTION_FAMILY_CHAR_FEO_REDUCTION,
    REACTION_FAMILY_ORGANIC_SOURCE_TERM,
    REACTION_FAMILY_SUBSOLIDUS_BAKEOUT,
    REACTION_FAMILY_SUBSOLIDUS_HANDOFF,
})

OXYGEN_SPECIES = "O2"
CHAR_SPECIES = "C"
OXYGEN_STAGE0_ACCOUNT = "terminal.oxygen_stage0_stored"
FO2_BUFFER_ACCOUNT = "reservoir.fo2_buffer"
CLEANED_MELT_ACCOUNT = "process.cleaned_melt"
METAL_PHASE_ACCOUNT = "process.metal_phase"
OFFGAS_ACCOUNT = "terminal.offgas"
STAGE0_FOULANT_ACCOUNT = "process.stage0_foulant"

# Association carriers consume the landed monomer salt reservoir.  The tuple is
# (source species, source stoichiometry, vapor stoichiometry); every other
# volatilization carrier is a 1:1 phase transfer of its own formula.
_VOLATILIZATION_SOURCE_REACTIONS = {
    "K2Cl2": ("KCl", 2.0, 1.0),
    "Na2Cl2": ("NaCl", 2.0, 1.0),
}


class BuiltinStage0PretreatmentProvider(ChemistryProvider):
    """Authoritative ``STAGE0_PRETREATMENT`` provider.

    See module docstring.  Stateless -- per-call inputs (reaction_family,
    species, feed_kg / products_kg / oxidant_kg / debits /
    salt_products_kg / oxygen_products_kg) arrive through
    :class:`IntentRequest`; the same instance serves every Stage 0 spec
    on every batch load without holding simulator references.
    """

    name = "builtin-stage0-pretreatment"

    # The nine accounts the legacy
    # _record_stage0_oxidation_transitions /
    # _record_stage0_carbon_cleanup_transitions /
    # _record_stage0_perchlorate_cleanup_transitions paths collectively
    # touch on debit or credit side. The kernel's account-filter gate
    # will reject any proposal that names a tenth account here.
    #
    # Process feed buckets (debited; loaded from feedstock inventory via
    # atom_ledger.load_external by the caller immediately before each
    # dispatch -- the load is the legacy seeding semantics, not a
    # transition the provider needs to author):
    #   process.stage0_volatile_feed  (carbonaceous organics feed)
    #   process.stage0_salt_feed       (sulfate-bearing salt feed)
    #   process.reagent_inventory (C reductant from reservoir.reagent.C)
    #   process.stage0_perchlorate_feed (perchlorate-bearing salt feed)
    # Reservoir feed buckets (debited; same load_external seeding):
    #   reservoir.stage0_oxidant       (controlled O2 oxidant)
    #   reservoir.stage0_process_gas   (atmospheric CO2 carrier gas)
    # Terminal sinks (credited; canonical commit path supports terminal
    # credits per AtomLedger._validate_terminal_debits):
    #   terminal.offgas                (CO2/H2O/N2/SO2/CO offgas)
    #   terminal.stage0_chloride_salt_phase (perchlorate Cl- product;
    #       separated chloride salt at re-condensation/fouling risk)
    #   terminal.oxygen_stage0_stored  (perchlorate + carbonaceous O2)
    DECLARED_ACCOUNTS = frozenset({
        "process.stage0_volatile_feed",
        "process.stage0_salt_feed",
        "process.stage0_carbonate_feed",
        "process.reagent_inventory",
        "process.stage0_perchlorate_feed",
        STAGE0_FOULANT_ACCOUNT,
        "process.cleaned_melt",
        SOLID_CHAR_CARBON_ACCOUNT,
        "process.overhead_gas",
        "process.wall_deposit",
        "process.metal_phase",
        "reservoir.stage0_oxidant",
        "reservoir.stage0_process_gas",
        FO2_BUFFER_ACCOUNT,
        "terminal.offgas",
        "terminal.stage0_salt_phase",
        "terminal.stage0_chloride_salt_phase",
        "terminal.stage0_sulfide_matte",
        "terminal.oxygen_stage0_stored",
        "terminal.stage0_residual_refractory_carbon",
        "terminal.stage0_residual_carbonate_carbon",
    })

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id="builtin-stage0-pretreatment",
            intents=frozenset({ChemistryIntent.STAGE0_PRETREATMENT}),
            is_authoritative_for=frozenset(
                {ChemistryIntent.STAGE0_PRETREATMENT}
            ),
            declared_accounts=self.DECLARED_ACCOUNTS,
            consumes_fO2=False,
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        # Lazy imports: simulator.accounting.formulas pulls in
        # simulator/__init__ which re-enters this module during package
        # init -- see engines/builtin/__init__.py for the cycle
        # description.
        from simulator.accounting.formulas import resolve_species_formula

        wrong_intent = reject_wrong_intent(
            request, ChemistryIntent.STAGE0_PRETREATMENT
        )
        if wrong_intent is not None:
            return wrong_intent

        controls = unpack_controls(request)

        # Reaction-family early-exit shared with metallothermic_step.
        # Stage 0 cleanup is stoich-only -- the legacy
        # _record_stage0_oxidation_transitions / _record_stage0_carbon_*
        # / _record_stage0_perchlorate_* paths do not consult fO2 either.
        family_reject = dispatch_reaction_family(
            ChemistryIntent.STAGE0_PRETREATMENT,
            controls,
            VALID_REACTION_FAMILIES,
        )
        if family_reject is not None:
            return family_reject
        reaction_family = str(controls["reaction_family"])
        control_audit = diagnostic_control_audit(request, include_fO2=False)

        for field_name in (
            "offgas_products_kg",
            "oxide_products_kg",
            "oxygen_products_kg",
            "products_kg",
            "salt_products_kg",
            "sulfide_products_kg",
        ):
            values = controls.get(field_name)
            if isinstance(values, Mapping) and any(
                not is_declared_real_scalar(value, allow_numeric_str=True)
                for value in values.values()
            ):
                return self._out_of_domain(
                    f"{field_name} numeric input is missing",
                    control_audit=control_audit,
                )
        phase_specs = controls.get("phase_specs")
        if isinstance(phase_specs, (list, tuple)):
            for row in phase_specs:
                if not isinstance(row, Mapping):
                    continue
                for field_name in ("T_C", "pO2_bar"):
                    value = row.get(field_name)
                    if value is not None and not is_declared_real_scalar(
                        value,
                        allow_numeric_str=True,
                    ):
                        return self._out_of_domain(
                            f"phase_specs.{field_name} numeric input is missing",
                            control_audit=control_audit,
                        )

        registry = request.account_view.species_formula_registry

        if reaction_family == REACTION_FAMILY_COMPLETE_OXIDATION:
            return self._dispatch_complete_oxidation(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_SULFATE_CARBON:
            return self._dispatch_sulfate_carbon(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_CATION_SULFATE_CARBON:
            return self._dispatch_cation_sulfate_carbon(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_CARBONATE_DECOMPOSITION:
            if controls.get("diagnostic_only"):
                return self._dispatch_carbonate_decomposition_diagnostic(
                    controls, registry, resolve_species_formula, control_audit,
                )
            return self._dispatch_carbonate_decomposition(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_VOLATILIZATION:
            return self._dispatch_volatilization_diagnostic(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_SULFATE_DECOMP:
            return self._dispatch_sulfate_decomp_diagnostic(
                controls, control_audit,
            )
        if reaction_family == REACTION_FAMILY_SILICATE_DISPLACEMENT:
            return self._dispatch_silicate_displacement_diagnostic(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_PARTITION_CARBON:
            return self._dispatch_partition_carbon_diagnostic(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_INERT_TO_RUMP:
            return self._dispatch_inert_to_rump_diagnostic(
                controls, control_audit,
            )
        if reaction_family == REACTION_FAMILY_CHAR_LANCE_OXIDATION:
            return self._dispatch_char_lance_oxidation(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_CHAR_FEO_REDUCTION:
            return self._dispatch_char_feo_reduction(
                controls,
                dict(request.account_view.accounts.get(CLEANED_MELT_ACCOUNT, {}) or {}),
                registry,
                resolve_species_formula,
                control_audit,
            )
        if reaction_family == REACTION_FAMILY_ORGANIC_SOURCE_TERM:
            return self._dispatch_organic_source_term(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family == REACTION_FAMILY_BOUDOUARD:
            return self._dispatch_boudouard(
                controls, registry, resolve_species_formula, control_audit,
            )
        if reaction_family in (
            REACTION_FAMILY_SUBSOLIDUS_BAKEOUT,
            REACTION_FAMILY_SUBSOLIDUS_HANDOFF,
        ):
            return self._dispatch_subsolidus_mol_transfer(
                reaction_family,
                controls,
                registry,
                resolve_species_formula,
                control_audit,
            )
        # reaction_family == REACTION_FAMILY_PERCHLORATE
        return self._dispatch_perchlorate(
            controls, registry, resolve_species_formula, control_audit,
        )

    # ------------------------------------------------------------------
    # complete_oxidation: one dispatch per carbonaceous-degas feed
    # species (CH4, NH3, organic_macromolecule, ...).  Mirrors
    # _record_stage0_oxidation_transitions line-for-line per legacy
    # spec entry: debit feed (and oxidant when O2-deficient) + credit
    # terminal.offgas (CO2/H2O/N2) + credit
    # terminal.oxygen_stage0_stored (O2 coproduct when feed is
    # O2-surplus).
    # ------------------------------------------------------------------

    def _dispatch_complete_oxidation(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        species = str(controls.get("species") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        products_kg = dict(controls.get("products_kg") or {})
        oxidant_kg = float(controls.get("oxidant_kg") or 0.0)
        solid_char_c_kg = float(controls.get("solid_char_c_kg") or 0.0)

        if not species:
            return self._out_of_domain(
                "complete_oxidation requires a species name",
                control_audit=control_audit,
            )
        if feed_kg <= 1e-12 and not products_kg and solid_char_c_kg <= 1e-12:
            # Legacy ``_stage0_oxidation_transition_specs`` filters out
            # entries with feed_kg <= 1e-12, so an empty payload here
            # means the caller is asking the provider to handle a
            # species that has no Stage 0 oxidation profile -- a
            # mismatched lunar/Mars dispatch.
            return self._out_of_domain(
                f"complete_oxidation has no spec for species {species!r}",
                control_audit=control_audit,
            )

        # Convert kg payloads to mol via the same registry the kernel
        # uses for validation (resolve_species_formula).  Legacy uses
        # kg-native MaterialLot; the proposal layer is mol-native and
        # the kernel re-projects mol -> kg via the same registry, so
        # the worst-case parity delta is bounded by IEEE-754 round-off
        # on the same operand sequence.
        feed_formula = resolve_species_formula(species, registry)
        mol_feed = feed_kg / feed_formula.molar_mass_kg_per_mol()
        if mol_feed <= 0.0:
            return self._out_of_domain(
                f"complete_oxidation feed_kg {feed_kg!r} non-positive",
                control_audit=control_audit,
            )

        # Separate O2 from the products: the legacy
        # _record_stage0_oxidation_transitions credits O2 to
        # terminal.oxygen_stage0_stored and the remaining products
        # (CO2/H2O/N2) to terminal.offgas.
        o2_credit_kg = max(0.0, float(products_kg.pop(OXYGEN_SPECIES, 0.0)))

        debits: dict[str, dict[str, float]] = {
            "process.stage0_volatile_feed": {species: mol_feed},
        }
        if oxidant_kg > 1e-12:
            o2_formula = resolve_species_formula(OXYGEN_SPECIES, registry)
            mol_oxidant = oxidant_kg / o2_formula.molar_mass_kg_per_mol()
            if mol_oxidant > 0.0:
                debits["reservoir.stage0_oxidant"] = {
                    OXYGEN_SPECIES: mol_oxidant,
                }

        credits: dict[str, dict[str, float]] = {}
        offgas_mol: dict[str, float] = {}
        for product_species, product_kg in products_kg.items():
            kg_val = float(product_kg)
            if kg_val <= 1e-12:
                continue
            product_formula = resolve_species_formula(
                str(product_species), registry,
            )
            offgas_mol[str(product_species)] = (
                kg_val / product_formula.molar_mass_kg_per_mol()
            )
        if offgas_mol:
            credits[OFFGAS_ACCOUNT] = offgas_mol

        if o2_credit_kg > 1e-12:
            o2_formula = resolve_species_formula(OXYGEN_SPECIES, registry)
            mol_o2 = o2_credit_kg / o2_formula.molar_mass_kg_per_mol()
            if mol_o2 > 0.0:
                credits[OXYGEN_STAGE0_ACCOUNT] = {OXYGEN_SPECIES: mol_o2}

        # Refractory organic C withheld from CO2 (t-325): elemental solid
        # char in the debitable melt inventory account.
        if solid_char_c_kg > 1e-12:
            c_formula = resolve_species_formula(CHAR_SPECIES, registry)
            mol_char = solid_char_c_kg / c_formula.molar_mass_kg_per_mol()
            if mol_char > 0.0:
                credits[SOLID_CHAR_CARBON_ACCOUNT] = {CHAR_SPECIES: mol_char}

        if not credits:
            return self._empty_result(
                f"complete_oxidation skipped: no positive products for "
                f"{species!r}",
                control_audit=control_audit,
            )

        # Well-mixed oxygen: every product gets the same feed fraction,
        # n_feed * O_per_feed / (n_feed * O_per_feed + 2 * n_O2).
        sources = {}
        feed_o = mol_feed * feed_formula.elements.get("O", 0)
        if feed_o and "reservoir.stage0_oxidant" in debits:
            feed_share = feed_o / (feed_o + 2 * mol_oxidant)
            for account, products in credits.items():
                for product, mol in products.items():
                    formula = resolve_species_formula(product, registry)
                    atoms = mol * formula.elements.get("O", 0)
                    if atoms:
                        sources.setdefault(account, {})[product] = {"O": [
                            {"account": "process.stage0_volatile_feed", "species": species,
                             "mol_atoms": atoms * feed_share},
                            {"account": "reservoir.stage0_oxidant", "species": OXYGEN_SPECIES,
                             "mol_atoms": atoms * (1 - feed_share)},
                        ]}

        atom_proof = build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason=f"stage0_complete_oxidation_{species}",
            atom_balance_proof=atom_proof,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                **({"_origin_credit_sources": sources} if sources else {}),
                "reaction_family": REACTION_FAMILY_COMPLETE_OXIDATION,
                "species": species,
                "feed_kg": feed_kg,
                "oxidant_kg": oxidant_kg,
                "offgas_kg": dict(products_kg),  # post-O2-pop
                "oxygen_stage0_kg": o2_credit_kg,
                "solid_char_c_kg": solid_char_c_kg,
            },
        )

    # ------------------------------------------------------------------
    # sulfate_carbon: SO3 + C -> SO2 + CO  (sulfate reductive
    # cleanup).  Mirrors the legacy spec built by
    # _apply_stage0_sulfate_carbon_reaction line-for-line.
    # ------------------------------------------------------------------

    def _dispatch_sulfate_carbon(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        return self._dispatch_offgas_reaction(
            controls,
            registry,
            resolve_species_formula,
            control_audit,
            family=REACTION_FAMILY_SULFATE_CARBON,
            reason="stage0_sulfate_carbon_cleanup",
        )

    def _dispatch_cation_sulfate_carbon(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        debits_payload = controls.get("debits") or ()
        products_kg = dict(controls.get("products_kg") or {})
        oxide_products_kg = dict(controls.get("oxide_products_kg") or {})
        sulfide_products_kg = dict(controls.get("sulfide_products_kg") or {})

        if not debits_payload or not products_kg:
            return self._out_of_domain(
                "cation_sulfate_carbon has no spec (empty debits or products)",
                control_audit=control_audit,
            )
        if not oxide_products_kg and not sulfide_products_kg:
            return self._out_of_domain(
                "cation_sulfate_carbon requires oxide or sulfide products",
                control_audit=control_audit,
            )

        debits_mol, debits_kg = self._kg_payload_to_mol_accounts(
            debits_payload, registry, resolve_species_formula,
        )
        if not debits_mol:
            return self._empty_result(
                "cation_sulfate_carbon skipped: all debits zero after threshold",
                control_audit=control_audit,
            )

        credits_mol: dict[str, dict[str, float]] = {}
        offgas_mol = self._kg_dict_to_mol(products_kg, registry, resolve_species_formula)
        if offgas_mol:
            credits_mol["terminal.offgas"] = offgas_mol

        melt_mol = self._kg_dict_to_mol(
            oxide_products_kg, registry, resolve_species_formula,
        )
        if melt_mol:
            credits_mol["process.cleaned_melt"] = melt_mol

        sulfide_mol = self._kg_dict_to_mol(
            sulfide_products_kg, registry, resolve_species_formula,
        )
        if sulfide_mol:
            credits_mol["terminal.stage0_sulfide_matte"] = sulfide_mol

        # Premise: cation-sulfate carbon cleanup sends carbon only to CO from
        # the reagent C debit; every other product element comes from the one
        # debited sulfate species. Algebra maps each product atom to that
        # unique reactant carrying its element, preserving the reactant's
        # share vector. Units are mol element-atoms. Limit: if a future
        # cation-sulfate reaction has two reactant species carrying the same
        # element, its chemistry must provide a more specific per-product map.
        source_species_by_element: dict[str, list[tuple[str, str]]] = {}
        for source_account, species_moles in debits_mol.items():
            for source_species in species_moles:
                formula = resolve_species_formula(source_species, registry)
                for element, coefficient in formula.elements.items():
                    if float(coefficient) > 0.0:
                        source_species_by_element.setdefault(
                            str(element), []
                        ).append((str(source_account), str(source_species)))
        origin_credit_sources: dict[
            str, dict[str, dict[str, list[dict[str, Any]]]]
        ] = {}
        for credit_account, species_moles in credits_mol.items():
            for product_species, product_mol in species_moles.items():
                product_formula = resolve_species_formula(
                    product_species, registry
                )
                product_map: dict[str, list[dict[str, Any]]] = {}
                for element, coefficient in product_formula.elements.items():
                    element = str(element)
                    candidates = source_species_by_element.get(element, [])
                    if len(candidates) != 1:
                        raise OriginUnresolvedError(
                            "cation-sulfate product element lacks a unique "
                            f"reactant source: {product_species}.{element} "
                            f"candidates={candidates!r}"
                        )
                    source_account, source_species = candidates[0]
                    product_map[element] = [{
                        "account": source_account,
                        "species": source_species,
                        "mol_atoms": float(product_mol) * float(coefficient),
                    }]
                origin_credit_sources.setdefault(credit_account, {})[
                    str(product_species)
                ] = product_map

        if not credits_mol:
            return self._empty_result(
                "cation_sulfate_carbon skipped: no positive products",
                control_audit=control_audit,
            )

        atom_proof = build_atom_balance_proof(
            debits_mol, credits_mol, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits_mol,
            credits=credits_mol,
            reason="stage0_cation_sulfate_carbon_cleanup",
            atom_balance_proof=atom_proof,
        )
        reagent_consumed_kg = float(
            (debits_kg.get("process.reagent_inventory") or {}).get("C", 0.0)
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_CATION_SULFATE_CARBON,
                "debits_kg": debits_kg,
                "products_kg": dict(products_kg),
                "oxide_products_kg": dict(oxide_products_kg),
                "sulfide_products_kg": dict(sulfide_products_kg),
                "reagent_consumed_kg": reagent_consumed_kg,
                "_origin_credit_sources": origin_credit_sources,
            },
        )

    def _dispatch_carbonate_decomposition(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        species = str(controls.get("species") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        oxide_products_kg = dict(controls.get("oxide_products_kg") or {})
        offgas_products_kg = dict(controls.get("offgas_products_kg") or {})

        if not species or feed_kg <= 1e-12:
            return self._out_of_domain(
                "carbonate_decomposition requires species and positive feed_kg",
                control_audit=control_audit,
            )
        if not oxide_products_kg and not offgas_products_kg:
            return self._out_of_domain(
                "carbonate_decomposition requires oxide and/or offgas products",
                control_audit=control_audit,
            )

        feed_formula = resolve_species_formula(species, registry)
        mol_feed = feed_kg / feed_formula.molar_mass_kg_per_mol()
        if mol_feed <= 0.0:
            return self._out_of_domain(
                f"carbonate_decomposition feed_kg {feed_kg!r} non-positive",
                control_audit=control_audit,
            )

        debits = {
            "process.stage0_carbonate_feed": {species: mol_feed},
        }
        credits: dict[str, dict[str, float]] = {}
        offgas_mol = self._kg_dict_to_mol(
            offgas_products_kg, registry, resolve_species_formula,
        )
        if offgas_mol:
            credits["terminal.offgas"] = offgas_mol
        melt_mol = self._kg_dict_to_mol(
            oxide_products_kg, registry, resolve_species_formula,
        )
        if melt_mol:
            credits["process.cleaned_melt"] = melt_mol
        if not credits:
            return self._empty_result(
                "carbonate_decomposition skipped: no positive products",
                control_audit=control_audit,
            )

        atom_proof = build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason=f"stage0_carbonate_decomposition_{species}",
            atom_balance_proof=atom_proof,
        )
        retained_oxide_kg = sum(float(value) for value in oxide_products_kg.values())
        escaped_co2_kg = float(offgas_products_kg.get("CO2", 0.0) or 0.0)
        decomposed_carbonate_kg = retained_oxide_kg + sum(
            float(value) for value in offgas_products_kg.values()
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_CARBONATE_DECOMPOSITION,
                "species": species,
                "feed_kg": feed_kg,
                "oxide_products_kg": dict(oxide_products_kg),
                "offgas_products_kg": dict(offgas_products_kg),
                "decomposed_carbonate_kg": decomposed_carbonate_kg,
                "retained_oxide_kg": retained_oxide_kg,
                "escaped_CO2_kg": escaped_co2_kg,
                "undecomposed_carbonate_kg": max(
                    0.0,
                    feed_kg - decomposed_carbonate_kg,
                ),
            },
        )

    # ------------------------------------------------------------------
    # boudouard: C + CO2 -> 2 CO  (carbon-CO2 cleanup).  Mirrors the
    # legacy spec built by _apply_stage0_boudouard_reaction.
    # ------------------------------------------------------------------

    def _dispatch_boudouard(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        return self._dispatch_offgas_reaction(
            controls,
            registry,
            resolve_species_formula,
            control_audit,
            family=REACTION_FAMILY_BOUDOUARD,
            reason="stage0_boudouard_carbon_cleanup",
        )

    @staticmethod
    def _kg_dict_to_mol(
        products_kg: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
    ) -> dict[str, float]:
        mol_by_species: dict[str, float] = {}
        for species, kg in products_kg.items():
            kg_val = float(kg)
            if kg_val <= 1e-12:
                continue
            formula = resolve_species_formula(str(species), registry)
            mol_by_species[str(species)] = (
                kg_val / formula.molar_mass_kg_per_mol()
                )
        return mol_by_species

    @staticmethod
    def _carbonate_extent_mass_diagnostic(
        species: str,
        feed_kg: float,
        extent: float,
        registry: Mapping[str, Any],
        resolve_species_formula,
    ) -> dict[str, float]:
        feed_formula = resolve_species_formula(species, registry)
        co2_formula = resolve_species_formula("CO2", registry)
        feed_mol = feed_kg / feed_formula.molar_mass_kg_per_mol()
        carbon_mol = feed_formula.atom_moles(feed_mol).get("C", 0.0)
        decomposed_carbonate_kg = feed_kg * extent
        escaped_co2_kg = (
            carbon_mol
            * extent
            * co2_formula.molar_mass_kg_per_mol()
        )
        return {
            "decomposed_carbonate_kg": decomposed_carbonate_kg,
            "retained_oxide_kg": max(
                0.0,
                decomposed_carbonate_kg - escaped_co2_kg,
            ),
            "escaped_CO2_kg": escaped_co2_kg,
            "undecomposed_carbonate_kg": max(
                0.0,
                feed_kg - decomposed_carbonate_kg,
            ),
        }

    @staticmethod
    def _kg_payload_to_mol_accounts(
        debits_payload,
        registry: Mapping[str, Any],
        resolve_species_formula,
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
        debits_mol: dict[str, dict[str, float]] = {}
        debits_kg: dict[str, dict[str, float]] = {}
        for entry in debits_payload:
            account, species_kg = entry
            account = str(account)
            mol_for_account: dict[str, float] = {}
            kg_for_account: dict[str, float] = {}
            for species, kg in dict(species_kg or {}).items():
                kg_val = float(kg)
                if kg_val <= 1e-12:
                    continue
                formula = resolve_species_formula(str(species), registry)
                mol_for_account[str(species)] = (
                    kg_val / formula.molar_mass_kg_per_mol()
                )
                kg_for_account[str(species)] = kg_val
            if mol_for_account:
                debits_mol[account] = mol_for_account
                debits_kg[account] = kg_for_account
        return debits_mol, debits_kg

    def _dispatch_offgas_reaction(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
        *,
        family: str,
        reason: str,
    ) -> IntentResult:
        """Shared body for sulfate_carbon + boudouard.

        Both families share the legacy
        ``_record_stage0_carbon_cleanup_transitions`` shape: a list of
        (account, {species: kg}) debits + a single credit to
        ``terminal.offgas`` carrying ``products_kg`` (SO2+CO for
        sulfate_carbon; CO for boudouard).  The control payload is the
        legacy ``spec`` dict (``debits`` tuple + ``products_kg``).
        """
        debits_payload = controls.get("debits") or ()
        products_kg = dict(controls.get("products_kg") or {})

        if not debits_payload or not products_kg:
            return self._out_of_domain(
                f"{family} has no spec (empty debits or products)",
                control_audit=control_audit,
            )

        debits_mol: dict[str, dict[str, float]] = {}
        debits_kg: dict[str, dict[str, float]] = {}
        for entry in debits_payload:
            try:
                account, species_kg = entry
            except (TypeError, ValueError):
                return self._out_of_domain(
                    f"{family} debit entry malformed: {entry!r}",
                    control_audit=control_audit,
                )
            account = str(account)
            mol_for_account: dict[str, float] = {}
            kg_for_account: dict[str, float] = {}
            for species, kg in dict(species_kg or {}).items():
                kg_val = float(kg)
                if kg_val <= 1e-12:
                    continue
                formula = resolve_species_formula(str(species), registry)
                mol_for_account[str(species)] = (
                    kg_val / formula.molar_mass_kg_per_mol()
                )
                kg_for_account[str(species)] = kg_val
            if mol_for_account:
                debits_mol[account] = mol_for_account
                debits_kg[account] = kg_for_account

        if not debits_mol:
            return self._empty_result(
                f"{family} skipped: all debits zero after threshold",
                control_audit=control_audit,
            )

        credits_mol: dict[str, dict[str, float]] = {}
        offgas_mol: dict[str, float] = {}
        for species, kg in products_kg.items():
            kg_val = float(kg)
            if kg_val <= 1e-12:
                continue
            formula = resolve_species_formula(str(species), registry)
            offgas_mol[str(species)] = (
                kg_val / formula.molar_mass_kg_per_mol()
            )
        if offgas_mol:
            credits_mol["terminal.offgas"] = offgas_mol

        # Premise: these two named reactions have fixed reactant-to-product
        # stoichiometry. Algebra maps each product atom to that reaction's
        # actual source atoms (Boudouard CO carbon is half from C and half from
        # CO2); amounts are mol-atoms. Limit: a new family or product formula
        # needs an explicit row here rather than an aggregate origin blend.
        origin_credit_sources: dict[
            str, dict[str, dict[str, list[dict[str, Any]]]]
        ] = {"terminal.offgas": {}}
        for product, product_mol in offgas_mol.items():
            if family == REACTION_FAMILY_SULFATE_CARBON:
                if product == "SO2":
                    product_sources = {
                        "S": [{
                            "account": "process.stage0_salt_feed",
                            "species": "SO3",
                            "mol_atoms": product_mol,
                        }],
                        "O": [{
                            "account": "process.stage0_salt_feed",
                            "species": "SO3",
                            "mol_atoms": 2.0 * product_mol,
                        }],
                    }
                elif product == "CO":
                    product_sources = {
                        "C": [{
                            "account": "process.reagent_inventory",
                            "species": "C",
                            "mol_atoms": product_mol,
                        }],
                        "O": [{
                            "account": "process.stage0_salt_feed",
                            "species": "SO3",
                            "mol_atoms": product_mol,
                        }],
                    }
                else:
                    raise OriginUnresolvedError(
                        "stage0 sulfate-carbon product has no source map: "
                        f"{product!r}"
                    )
            elif family == REACTION_FAMILY_BOUDOUARD and product == "CO":
                product_sources = {
                    "C": [
                        {
                            "account": "process.reagent_inventory",
                            "species": "C",
                            "mol_atoms": 0.5 * product_mol,
                        },
                        {
                            "account": "reservoir.stage0_process_gas",
                            "species": "CO2",
                            "mol_atoms": 0.5 * product_mol,
                        },
                    ],
                    "O": [{
                        "account": "reservoir.stage0_process_gas",
                        "species": "CO2",
                        "mol_atoms": product_mol,
                    }],
                }
            else:
                raise OriginUnresolvedError(
                    "stage0 offgas product has no reaction source map: "
                    f"family={family!r}, product={product!r}"
                )
            origin_credit_sources["terminal.offgas"][str(product)] = (
                product_sources
            )

        if not credits_mol:
            return self._empty_result(
                f"{family} skipped: no positive offgas products",
                control_audit=control_audit,
            )

        atom_proof = build_atom_balance_proof(
            debits_mol, credits_mol, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits_mol,
            credits=credits_mol,
            reason=reason,
            atom_balance_proof=atom_proof,
        )
        reagent_consumed_kg = float(
            (debits_kg.get("process.reagent_inventory") or {}).get("C", 0.0)
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": family,
                "debits_kg": debits_kg,
                "products_kg": dict(products_kg),
                "reagent_consumed_kg": reagent_consumed_kg,
                "_origin_credit_sources": origin_credit_sources,
            },
        )

    # ------------------------------------------------------------------
    # perchlorate: ClO4 -> Cl + 2 O2.  Mirrors the legacy spec built by
    # _apply_stage0_perchlorate_reactions: debit
    # process.stage0_perchlorate_feed (ClO4) + credit
    # terminal.stage0_chloride_salt_phase (Cl) + credit
    # terminal.oxygen_stage0_stored (O2).
    # ------------------------------------------------------------------

    def _dispatch_perchlorate(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        debits_payload = controls.get("debits") or ()
        salt_products_kg = dict(controls.get("salt_products_kg") or {})
        oxygen_products_kg = dict(controls.get("oxygen_products_kg") or {})

        if not debits_payload or (not salt_products_kg and not oxygen_products_kg):
            return self._out_of_domain(
                "perchlorate has no spec (empty debits or products)",
                control_audit=control_audit,
            )

        debits_mol: dict[str, dict[str, float]] = {}
        debits_kg: dict[str, dict[str, float]] = {}
        for entry in debits_payload:
            try:
                account, species_kg = entry
            except (TypeError, ValueError):
                return self._out_of_domain(
                    f"perchlorate debit entry malformed: {entry!r}",
                    control_audit=control_audit,
                )
            account = str(account)
            mol_for_account: dict[str, float] = {}
            kg_for_account: dict[str, float] = {}
            for species, kg in dict(species_kg or {}).items():
                kg_val = float(kg)
                if kg_val <= 1e-12:
                    continue
                formula = resolve_species_formula(str(species), registry)
                mol_for_account[str(species)] = (
                    kg_val / formula.molar_mass_kg_per_mol()
                )
                kg_for_account[str(species)] = kg_val
            if mol_for_account:
                debits_mol[account] = mol_for_account
                debits_kg[account] = kg_for_account

        if not debits_mol:
            return self._empty_result(
                "perchlorate skipped: all debits zero after threshold",
                control_audit=control_audit,
            )

        credits_mol: dict[str, dict[str, float]] = {}
        salt_mol: dict[str, float] = {}
        for species, kg in salt_products_kg.items():
            kg_val = float(kg)
            if kg_val <= 1e-12:
                continue
            formula = resolve_species_formula(str(species), registry)
            salt_mol[str(species)] = kg_val / formula.molar_mass_kg_per_mol()
        if salt_mol:
            credits_mol["terminal.stage0_chloride_salt_phase"] = salt_mol

        oxygen_mol: dict[str, float] = {}
        for species, kg in oxygen_products_kg.items():
            kg_val = float(kg)
            if kg_val <= 1e-12:
                continue
            formula = resolve_species_formula(str(species), registry)
            oxygen_mol[str(species)] = (
                kg_val / formula.molar_mass_kg_per_mol()
            )
        if oxygen_mol:
            credits_mol[OXYGEN_STAGE0_ACCOUNT] = oxygen_mol

        if not credits_mol:
            return self._empty_result(
                "perchlorate skipped: no positive products",
                control_audit=control_audit,
            )

        atom_proof = build_atom_balance_proof(
            debits_mol, credits_mol, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits_mol,
            credits=credits_mol,
            reason="stage0_perchlorate_cleanup",
            atom_balance_proof=atom_proof,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_PERCHLORATE,
                "debits_kg": debits_kg,
                "salt_products_kg": dict(salt_products_kg),
                "oxygen_products_kg": dict(oxygen_products_kg),
            },
        )

    # ------------------------------------------------------------------
    # Foulant disposition arms (DIAGNOSTIC-first — transition=None).
    # ------------------------------------------------------------------

    def _dispatch_volatilization_diagnostic(
        self,
        controls: Mapping[str, Any],
        formula_registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        from engines.builtin.foulant_disposition import (
            FoulantRegistry,
            chi_escape_salt,
            load_foulant_registry,
        )

        carrier = str(controls.get("carrier") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        phase_specs = list(controls.get("phase_specs") or ())
        registry_payload = controls.get("foulant_registry")
        if not carrier or feed_kg <= 1e-12:
            return self._out_of_domain(
                "volatilization requires carrier and positive feed_kg",
                control_audit=control_audit,
            )
        if not phase_specs:
            return self._out_of_domain(
                "volatilization requires phase_specs",
                control_audit=control_audit,
            )

        if isinstance(registry_payload, FoulantRegistry):
            registry = registry_payload
        else:
            path = controls.get("foulant_thermo_path")
            if path is None:
                return self._out_of_domain(
                    "volatilization requires foulant_registry or foulant_thermo_path",
                    control_audit=control_audit,
                )
            registry = load_foulant_registry(path)

        entry = registry.carriers.get(
            registry.alias_to_carrier.get(carrier, carrier)
        )
        interval_required = bool(
            entry and entry.warning_flags.get("interval_required")
        )

        phase_splits: list[dict[str, Any]] = []
        warnings: list[str] = []
        retained_after_phases = 1.0
        for phase_row in phase_specs:
            t_c = float(phase_row["T_C"])
            p_bar = float(phase_row["p_overhead_bar"])
            phase_id = phase_row.get("phase", len(phase_splits) + 1)
            result = chi_escape_salt(carrier, t_c, p_bar, registry)
            escaped = result.escaped_frac
            confidence = result.confidence
            retained = 1.0 - escaped
            retained_after_phases *= retained
            phase_split = {
                "phase": phase_id,
                "T_C": t_c,
                "p_overhead_bar": p_bar,
                "escaped_frac": escaped,
                "retained_frac": retained,
                "confidence": confidence,
            }
            if result.status != "ok":
                phase_split["status"] = result.status
            if result.warning:
                phase_split["warning"] = result.warning
                if result.warning not in warnings:
                    warnings.append(result.warning)
            phase_splits.append(phase_split)

        cumulative_escaped = 1.0 - retained_after_phases
        source_species, source_nu, carrier_nu = _VOLATILIZATION_SOURCE_REACTIONS.get(
            carrier,
            (carrier, 1.0, 1.0),
        )
        source_species = str(controls.get("source_species") or source_species)
        source_nu = float(controls.get("source_stoichiometry") or source_nu)
        carrier_nu = float(controls.get("carrier_stoichiometry") or carrier_nu)
        if source_nu <= 0.0 or carrier_nu <= 0.0:
            return self._out_of_domain(
                "volatilization stoichiometry must be positive",
                control_audit=control_audit,
            )

        model_escaped_source_kg = feed_kg * cumulative_escaped
        escaped_override = controls.get("escaped_source_kg_override")
        escaped_source_kg = (
            model_escaped_source_kg
            if escaped_override is None
            else float(escaped_override)
        )
        if (
            not 0.0 <= escaped_source_kg <= feed_kg + 1.0e-12
            or not math.isfinite(escaped_source_kg)
        ):
            return self._out_of_domain(
                "volatilization escaped-source override must be finite and "
                "within [0, feed_kg]",
                control_audit=control_audit,
            )
        source_account = str(
            controls.get("source_account") or STAGE0_FOULANT_ACCOUNT
        )
        if source_account not in {
            STAGE0_FOULANT_ACCOUNT,
            "process.stage0_volatile_feed",
        }:
            return self._out_of_domain(
                f"volatilization source account {source_account!r} is not allowed",
                control_audit=control_audit,
            )
        source_formula = resolve_species_formula(source_species, formula_registry)
        source_mol = escaped_source_kg / source_formula.molar_mass_kg_per_mol()
        extent_mol = source_mol / source_nu
        transition = None
        if extent_mol > 0.0:
            debits = {
                source_account: {
                    source_species: extent_mol * source_nu,
                },
            }
            credits = {
                OFFGAS_ACCOUNT: {
                    carrier: extent_mol * carrier_nu,
                },
            }
            atom_proof = build_atom_balance_proof(
                debits,
                credits,
                formula_registry,
                resolve_species_formula,
            )
            transition = LedgerTransitionProposal(
                debits=debits,
                credits=credits,
                reason="stage0_foulant_volatilization",
                atom_balance_proof=atom_proof,
            )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=transition,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_VOLATILIZATION,
                "carrier": carrier,
                "feed_kg": feed_kg,
                "phase_splits": phase_splits,
                "cumulative_escaped_frac": cumulative_escaped,
                "cumulative_retained_frac": retained_after_phases,
                "wall_deposit_frac": cumulative_escaped,
                "model_escaped_source_kg": model_escaped_source_kg,
                "source_species": source_species,
                "source_account": source_account,
                "source_stoichiometry": source_nu,
                "carrier_stoichiometry": carrier_nu,
                "escaped_source_kg": escaped_source_kg,
                # Committed carrier mol (extent x carrier stoichiometry); for
                # the 1:1 monomers this equals the debited source mol, and for
                # association carriers (K2Cl2/Na2Cl2) it is the offgas-credit
                # mol.  Exposed so callers can reconcile the transition legs.
                "escaped_carrier_mol": extent_mol * carrier_nu,
                "interval_required": interval_required,
                "behavior_change_gate": "kernel_commit_required",
                "warnings": tuple(warnings),
            },
            warnings=tuple(warnings),
        )

    @staticmethod
    def _chi_escape_interval(
        carrier: str,
        t_c: float,
        p_overhead_bar: float,
    ) -> dict[str, Any]:
        """Interval-only vapor escape warning path; no coefficients are used."""
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        vapor_path = repo_root / "data" / "vapor_pressures.yaml"
        with vapor_path.open(encoding="utf-8") as handle:
            payload = yaml.load(handle.read(), Loader=YAML12SafeLoader) or {}
        from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

        payload = vapor_pressure_legacy_view(payload)
        entry = (payload.get("foulant_vapor") or {}).get(carrier)
        if entry is None:
            raise KeyError(f"foulant_vapor row missing for carrier {carrier!r}")
        if not entry.get("interval_required"):
            raise ValueError(
                f"interval escape path refused for certified row {carrier!r}"
            )
        del t_c, p_overhead_bar
        warning = f"{carrier} foulant volatilization uncertified - not modeled"
        return {
            "escaped_frac": 0.0,
            "retained_frac": 1.0,
            "confidence": "interval_only",
            "status": "uncertified",
            "warning": warning,
        }

    def _dispatch_sulfate_decomp_diagnostic(
        self,
        controls: Mapping[str, Any],
        control_audit,
    ) -> IntentResult:
        from engines.builtin.foulant_disposition import (
            FoulantRegistry,
            _MissingFoulantThermochemistry,
            chi_decomp,
            load_foulant_registry,
        )

        carrier = str(controls.get("carrier") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        t_c = float(controls.get("T_C") or 0.0)
        p_o2_bar = float(controls.get("pO2_bar") or 0.0)
        registry_payload = controls.get("foulant_registry")
        if not carrier or feed_kg <= 1e-12:
            return self._out_of_domain(
                "sulfate_decomp requires carrier and positive feed_kg",
                control_audit=control_audit,
            )
        if isinstance(registry_payload, FoulantRegistry):
            registry = registry_payload
        else:
            path = controls.get("foulant_thermo_path")
            if path is None:
                return self._out_of_domain(
                    "sulfate_decomp requires foulant_registry or foulant_thermo_path",
                    control_audit=control_audit,
                )
            registry = load_foulant_registry(path)

        try:
            extent = chi_decomp(carrier, t_c, p_o2_bar, 0.0, registry)
        except _MissingFoulantThermochemistry as exc:
            return self._out_of_domain(str(exc), control_audit=control_audit)
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_SULFATE_DECOMP,
                "carrier": carrier,
                "feed_kg": feed_kg,
                "T_C": t_c,
                "pO2_bar": p_o2_bar,
                "extent": extent.extent,
                "fiat_extent": 1.0,
                "onset_K": extent.onset_K,
                "path": extent.path,
                "confidence": extent.confidence,
                "behavior_change_gate": "instrument_first",
            },
        )

    def _dispatch_silicate_displacement_diagnostic(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        from engines.builtin.foulant_disposition import (
            FoulantRegistry,
            chi_decomp,
            load_foulant_registry,
        )

        carrier = str(controls.get("carrier") or "Na2CO3")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        t_c = float(controls.get("T_C") or 0.0)
        melt_sio2_kg = float(controls.get("melt_sio2_kg") or 0.0)
        registry_payload = controls.get("foulant_registry")
        if feed_kg <= 1e-12:
            return self._out_of_domain(
                "silicate_displacement requires positive feed_kg",
                control_audit=control_audit,
            )
        if isinstance(registry_payload, FoulantRegistry):
            foulant_registry = registry_payload
        else:
            path = controls.get("foulant_thermo_path")
            if path is None:
                return self._out_of_domain(
                    "silicate_displacement requires foulant_registry",
                    control_audit=control_audit,
                )
            foulant_registry = load_foulant_registry(path)

        thermal_extent = chi_decomp(carrier, t_c, 0.0, 0.0, foulant_registry)
        feed_formula = resolve_species_formula(carrier, registry)
        feed_mol = feed_kg / feed_formula.molar_mass_kg_per_mol()
        sio2_formula = resolve_species_formula("SiO2", registry)
        sio2_mol_available = melt_sio2_kg / sio2_formula.molar_mass_kg_per_mol()
        sio2_gate = min(1.0, sio2_mol_available / feed_mol) if feed_mol > 0.0 else 0.0
        extent = thermal_extent.extent * sio2_gate
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_SILICATE_DISPLACEMENT,
                "carrier": carrier,
                "feed_kg": feed_kg,
                "T_C": t_c,
                "extent": extent,
                "thermal_extent": thermal_extent.extent,
                "melt_sio2_gate": sio2_gate,
                "melt_sio2_kg": melt_sio2_kg,
                "product_melt_species": "Na2SiO3",
                "offgas_species": "CO2",
                "fiat_extent": 1.0,
                "confidence": thermal_extent.confidence,
                "behavior_change_gate": "instrument_first",
            },
        )

    def _dispatch_carbonate_decomposition_diagnostic(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        from engines.builtin.foulant_disposition import (
            FoulantRegistry,
            chi_decomp,
            load_foulant_registry,
        )

        species = str(controls.get("species") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        t_c = float(controls.get("T_C") or 0.0)
        registry_payload = controls.get("foulant_registry")
        if not species or feed_kg <= 1e-12:
            return self._out_of_domain(
                "carbonate_decomposition diagnostic requires species and feed_kg",
                control_audit=control_audit,
            )
        if isinstance(registry_payload, FoulantRegistry):
            foulant_registry = registry_payload
        else:
            path = controls.get("foulant_thermo_path")
            if path is None:
                return self._out_of_domain(
                    "carbonate_decomposition diagnostic requires foulant_registry",
                    control_audit=control_audit,
                )
            foulant_registry = load_foulant_registry(path)

        extent = chi_decomp(species, t_c, 0.0, 0.0, foulant_registry)
        mass_diagnostic = self._carbonate_extent_mass_diagnostic(
            species,
            feed_kg,
            extent.extent,
            registry,
            resolve_species_formula,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_CARBONATE_DECOMPOSITION,
                "species": species,
                "feed_kg": feed_kg,
                "T_C": t_c,
                "extent": extent.extent,
                "fiat_extent": 1.0,
                "onset_K": extent.onset_K,
                "confidence": extent.confidence,
                "behavior_change_gate": "instrument_first",
                **mass_diagnostic,
            },
        )

    def _dispatch_partition_carbon_diagnostic(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        from engines.builtin.foulant_disposition import (
            NOT_SPECIFIED,
            chi_refractory,
            partition_carbon,
        )

        carrier = str(controls.get("carrier") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        source_row = dict(controls.get("carbon_partition_row") or {})
        phase_specs = list(controls.get("phase_specs") or ())
        if not carrier or feed_kg <= 1e-12 or not source_row:
            return self._out_of_domain(
                "partition_carbon requires carrier, feed_kg, carbon_partition_row",
                control_audit=control_audit,
            )

        feed_formula = resolve_species_formula(carrier, registry)
        species_mol = feed_kg / feed_formula.molar_mass_kg_per_mol()
        declared_c_mol = feed_formula.atom_moles(species_mol).get("C", 0.0)
        if declared_c_mol <= 0.0:
            return self._out_of_domain(
                f"partition_carbon carrier {carrier!r} has no declared C",
                control_audit=control_audit,
            )

        split = partition_carbon(carrier, declared_c_mol, source_row)
        refractory_interval = chi_refractory(
            [(float(row.get("T_C", 0.0)), 1.0) for row in phase_specs],
            float(phase_specs[0].get("pO2_bar", 0.2)) if phase_specs else 0.2,
            None,
        )
        labile_extent = 1.0 if phase_specs else 0.0
        refractory_mol = split.refractory_mol
        labile_mol = split.labile_mol
        if refractory_mol != NOT_SPECIFIED and isinstance(refractory_mol, float):
            refractory_burned = refractory_mol * (
                1.0 - refractory_interval.high
            )
            refractory_residual = refractory_mol - refractory_burned
        else:
            refractory_burned = NOT_SPECIFIED
            refractory_residual = NOT_SPECIFIED

        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_PARTITION_CARBON,
                "carrier": carrier,
                "feed_kg": feed_kg,
                "declared_c_mol": declared_c_mol,
                "labile_mol": labile_mol,
                "refractory_mol": refractory_mol,
                "carbonate_mol": split.carbonate_mol,
                "process_reductant_mol": split.process_reductant_mol,
                "not_speciated": list(split.not_speciated),
                "labile_extent": labile_extent,
                "refractory_interval": {
                    "low": refractory_interval.low,
                    "high": refractory_interval.high,
                    "reason": refractory_interval.reason,
                },
                "refractory_residual_mol": refractory_residual,
                "residual_account": "terminal.stage0_residual_refractory_carbon",
                "carbonate_residual_account": (
                    "terminal.stage0_residual_carbonate_carbon"
                ),
                "behavior_change_gate": "instrument_first",
            },
        )

    def _dispatch_inert_to_rump_diagnostic(
        self,
        controls: Mapping[str, Any],
        control_audit,
    ) -> IntentResult:
        carrier = str(controls.get("carrier") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        if not carrier or feed_kg <= 1e-12:
            return self._out_of_domain(
                "inert_to_rump requires carrier and positive feed_kg",
                control_audit=control_audit,
            )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_INERT_TO_RUMP,
                "carrier": carrier,
                "feed_kg": feed_kg,
                "escaped_frac": 0.0,
                "retained_frac": 1.0,
                "rump_frac": 1.0,
                "fate": "terminal_slag",
                "behavior_change_gate": "instrument_first",
            },
        )

    def _dispatch_char_lance_oxidation(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        """O2-lance solid char: C + O2 -> CO2 or C + 1/2 O2 -> CO.

        Premise: absorbed bubbler O2 oxidizes residual solid char before
        Fe-redox absorption (t-325). Algebra: extent = min(C_mol,
        O2_mol / nu) with nu = 1 (CO2) or 0.5 (CO). Unit check: mol
        species cancel. Sanity: 1 kmol char needs 32 kg O2 (CO2 basis).
        """
        char_mol = max(0.0, float(controls.get("char_c_mol") or 0.0))
        o2_mol = max(0.0, float(controls.get("o2_mol") or 0.0))
        o2_per_c = float(controls.get("o2_per_c_mol") or 1.0)
        product = str(controls.get("product_species") or "CO2")
        if char_mol <= 1e-12 or o2_mol <= 1e-12 or o2_per_c <= 0.0:
            return self._empty_result(
                "char_lance_oxidation skipped: no char or O2",
                control_audit=control_audit,
            )
        if product not in {"CO2", "CO"}:
            return self._out_of_domain(
                f"char_lance_oxidation unsupported product {product!r}",
                control_audit=control_audit,
            )
        extent = min(char_mol, o2_mol / o2_per_c)
        if extent <= 1e-12:
            return self._empty_result(
                "char_lance_oxidation skipped: zero extent",
                control_audit=control_audit,
            )
        o2_consumed = extent * o2_per_c
        # CO2: C + O2 -> CO2 (1 product mol / C). CO: C + 1/2 O2 -> CO.
        product_mol = extent
        debits = {
            SOLID_CHAR_CARBON_ACCOUNT: {CHAR_SPECIES: extent},
            FO2_BUFFER_ACCOUNT: {OXYGEN_SPECIES: o2_consumed},
        }
        credits = {OFFGAS_ACCOUNT: {product: product_mol}}
        atom_proof = build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason="char_lance_oxidation",
            atom_balance_proof=atom_proof,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_CHAR_LANCE_OXIDATION,
                "char_c_mol": char_mol,
                "o2_mol": o2_mol,
                "o2_per_c_mol": o2_per_c,
                "extent_mol": extent,
                "o2_consumed_mol": o2_consumed,
                "product_species": product,
                "product_mol": product_mol,
            },
        )

    def _dispatch_char_feo_reduction(
        self,
        controls: Mapping[str, Any],
        cleaned_melt_mol: Mapping[str, float],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        """Ferric-first C reduction, followed by FeO + C -> Fe + CO.

        Premise: above ~700 C the C/CO Ellingham line is below Fe/FeO
        (REF-020 NIST-JANAF/Chase 1998), so the reaction is spontaneous
        when both reactants are present. Ferric iron consumes carbon first:
        Fe2O3 + C -> 2 FeO + CO; remaining carbon then follows
        FeO + C -> Fe + CO. For f = min(C, Fe2O3), the latter extent is
        m = min(C - f, FeO + 2f). Net the intermediate FeO in this one
        transition: debit max(0, m - 2f) initial FeO and credit max(0, 2f - m).
        The process-equilibrium-limited extent remains an instantaneous
        one-hour assumption, not a resolved kinetic law. Unit check: each
        extent is mol; mol Fe × 0.055845 kg/mol = kg Fe. Sanity: Fe2O3 = 0
        gives f = 0 and m = min(C, FeO), today's result exactly.
        """
        char_mol = max(0.0, float(controls.get("char_c_mol") or 0.0))
        feo_mol = max(0.0, float(controls.get("feo_mol") or 0.0))
        fe2o3_mol = max(
            0.0,
            float(cleaned_melt_mol.get("Fe2O3", 0.0) or 0.0),
        )
        if char_mol <= 1e-12 or (feo_mol <= 1e-12 and fe2o3_mol <= 1e-12):
            return self._empty_result(
                "char_feo_reduction skipped: no char or reducible iron oxide",
                control_audit=control_audit,
            )
        ferric_extent = min(char_mol, fe2o3_mol)
        metal_extent = min(
            char_mol - ferric_extent,
            feo_mol + 2.0 * ferric_extent,
        )
        char_used = ferric_extent + metal_extent
        feo_net_debit = max(0.0, metal_extent - 2.0 * ferric_extent)
        feo_net_credit = max(0.0, 2.0 * ferric_extent - metal_extent)
        debits: dict[str, dict[str, float]] = {
            SOLID_CHAR_CARBON_ACCOUNT: {CHAR_SPECIES: char_used},
        }
        cleaned_melt_debits: dict[str, float] = {}
        if ferric_extent > 0.0:
            cleaned_melt_debits["Fe2O3"] = ferric_extent
        if feo_net_debit > 0.0:
            cleaned_melt_debits["FeO"] = feo_net_debit
        if cleaned_melt_debits:
            debits[CLEANED_MELT_ACCOUNT] = cleaned_melt_debits
        credits: dict[str, dict[str, float]] = {}
        if metal_extent > 0.0:
            credits[METAL_PHASE_ACCOUNT] = {"Fe": metal_extent}
        credits[OFFGAS_ACCOUNT] = {"CO": char_used}
        if feo_net_credit > 0.0:
            credits[CLEANED_MELT_ACCOUNT] = {"FeO": feo_net_credit}
        atom_proof = build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason="char_feo_reduction",
            atom_balance_proof=atom_proof,
        )
        diagnostic = {
            "reaction_family": REACTION_FAMILY_CHAR_FEO_REDUCTION,
            "char_c_mol": char_mol,
            "feo_mol": feo_mol,
            "extent_mol": metal_extent,
            "fe_product_mol": metal_extent,
            "co_product_mol": char_used,
            "kinetics": "equilibrium_limited_min_reactants",
            "kinetics_justification": (
                "instantaneous process-equilibrium assumption at the "
                "one-hour timestep; no sourced kinetic law or free "
                "rate constant"
            ),
        }
        remaining_fe2o3_mol = max(0.0, fe2o3_mol - ferric_extent)
        if ferric_extent > 0.0:
            diagnostic.update({
                "fe2o3_mol": fe2o3_mol,
                "ferric_extent_mol": ferric_extent,
                "ferrous_oxide_released_mol": 2.0 * ferric_extent,
                "remaining_fe2o3_mol": remaining_fe2o3_mol,
            })
        if ferric_extent > 0.0 and feo_net_debit > 0.0:
            # Two oxide debits supply both Fe and O. The ledger infers
            # single-source credits (including char C) without a mapping.
            oxygen, iron = _iron_reduction_sources(
                ferric_extent, metal_extent, feo_net_debit,
            )
            diagnostic["_origin_credit_sources"] = {
                OFFGAS_ACCOUNT: {"CO": {"O": oxygen}},
                METAL_PHASE_ACCOUNT: {"Fe": {"Fe": iron}},
            }
        legacy_fe_mol = min(char_mol, feo_mol)
        if remaining_fe2o3_mol > 1e-12 and legacy_fe_mol > 0.0:
            diagnostic["notices"] = [
                ferric_first_metal_suppressed_notice(
                    step="char_feo_reduction",
                    remaining_fe2o3_mol=remaining_fe2o3_mol,
                    would_have_produced_fe_mol=legacy_fe_mol,
                )
            ]
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic=diagnostic,
        )

    def _dispatch_organic_source_term(
        self,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        """Bulk organic -> gas + tar + char. Combined three-stage commit.

        CO in products_kg is char-fate output, never a primary product.
        Tar credits ``process.overhead_gas`` so the existing condensation
        wall split can see it. Optional wall_tar_kg credits the existing
        ``process.wall_deposit`` account (no parallel fouling path).
        """
        species = str(controls.get("species") or "")
        feed_kg = float(controls.get("feed_kg") or 0.0)
        products_kg = dict(controls.get("products_kg") or {})
        solid_char_c_kg = float(controls.get("solid_char_c_kg") or 0.0)
        tar_kg = float(controls.get("tar_kg") or 0.0)
        wall_tar_kg = float(controls.get("wall_tar_kg") or 0.0)
        if not species or feed_kg <= 1e-12:
            return self._out_of_domain(
                "organic_source_term requires species and positive feed_kg",
                control_audit=control_audit,
            )
        feed_formula = resolve_species_formula(species, registry)
        mol_feed = feed_kg / feed_formula.molar_mass_kg_per_mol()
        if mol_feed <= 0.0:
            return self._out_of_domain(
                f"organic_source_term feed_kg {feed_kg!r} non-positive",
                control_audit=control_audit,
            )
        debits: dict[str, dict[str, float]] = {
            "process.stage0_volatile_feed": {species: mol_feed},
        }
        credits: dict[str, dict[str, float]] = {}
        offgas_mol: dict[str, float] = {}
        for product_species, product_kg in products_kg.items():
            kg_val = float(product_kg)
            if kg_val <= 1e-12:
                continue
            product_formula = resolve_species_formula(
                str(product_species), registry,
            )
            offgas_mol[str(product_species)] = (
                kg_val / product_formula.molar_mass_kg_per_mol()
            )
        if offgas_mol:
            credits[OFFGAS_ACCOUNT] = offgas_mol
        if solid_char_c_kg > 1e-12:
            c_formula = resolve_species_formula(CHAR_SPECIES, registry)
            mol_char = solid_char_c_kg / c_formula.molar_mass_kg_per_mol()
            if mol_char > 0.0:
                credits[SOLID_CHAR_CARBON_ACCOUNT] = {CHAR_SPECIES: mol_char}
        if tar_kg > 1e-12:
            tar_formula = resolve_species_formula("organic_tar", registry)
            mol_tar = tar_kg / tar_formula.molar_mass_kg_per_mol()
            if mol_tar > 0.0:
                credits["process.overhead_gas"] = {"organic_tar": mol_tar}
        if wall_tar_kg > 1e-12:
            tar_formula = resolve_species_formula("organic_tar", registry)
            mol_wall = wall_tar_kg / tar_formula.molar_mass_kg_per_mol()
            if mol_wall > 0.0:
                credits.setdefault("process.wall_deposit", {})
                credits["process.wall_deposit"]["organic_tar"] = mol_wall
        if not credits:
            return self._empty_result(
                f"organic_source_term skipped: no positive products for "
                f"{species!r}",
                control_audit=control_audit,
            )
        atom_proof = build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason=f"stage0_organic_source_term_{species}",
            atom_balance_proof=atom_proof,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": REACTION_FAMILY_ORGANIC_SOURCE_TERM,
                "species": species,
                "feed_kg": feed_kg,
                "offgas_kg": dict(products_kg),
                "solid_char_c_kg": solid_char_c_kg,
                "tar_kg": tar_kg,
                "wall_tar_kg": wall_tar_kg,
                "output_status": "status_bearing_non_authoritative",
            },
        )

    # ------------------------------------------------------------------
    # Helpers shared with the other authoritative providers.
    # ------------------------------------------------------------------

    def _dispatch_subsolidus_mol_transfer(
        self,
        reaction_family: str,
        controls: Mapping[str, Any],
        registry: Mapping[str, Any],
        resolve_species_formula,
        control_audit,
    ) -> IntentResult:
        """Commit caller-built mol maps for a bakeout extent or a handoff.

        The bakeout module chooses the stoichiometry and the accounts.
        This provider only checks the declared-account gate, drops
        non-positive moles, and attaches the shared atom-balance proof.
        """
        debits, debit_error = self._clean_subsolidus_mol_map(
            controls.get("mol_debits"),
            "mol_debits",
            control_audit,
        )
        if debit_error is not None:
            return debit_error
        credits, credit_error = self._clean_subsolidus_mol_map(
            controls.get("mol_credits"),
            "mol_credits",
            control_audit,
        )
        if credit_error is not None:
            return credit_error
        assert debits is not None and credits is not None
        if not debits and not credits:
            return self._empty_result(
                f"{reaction_family} skipped: no positive moles",
                control_audit=control_audit,
            )
        proof = self._build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula,
        )
        proposal = LedgerTransitionProposal(
            debits=debits,
            credits=credits,
            reason=f"stage0_{reaction_family}",
            atom_balance_proof=proof,
        )
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
            control_audit=control_audit,
            diagnostic={
                "reaction_family": reaction_family,
                "mol_debits": debits,
                "mol_credits": credits,
            },
        )

    def _clean_subsolidus_mol_map(
        self,
        raw: Any,
        label: str,
        control_audit,
    ) -> tuple[dict[str, dict[str, float]] | None, IntentResult | None]:
        if raw is None:
            return {}, None
        if not isinstance(raw, Mapping):
            return None, self._out_of_domain(
                f"{label} must be a mapping",
                control_audit=control_audit,
            )
        cleaned: dict[str, dict[str, float]] = {}
        for account, species_map in raw.items():
            account_name = str(account)
            if account_name not in self.DECLARED_ACCOUNTS:
                return None, self._out_of_domain(
                    f"{label} account {account_name} is not declared",
                    control_audit=control_audit,
                )
            if not isinstance(species_map, Mapping):
                return None, self._out_of_domain(
                    f"{label} entry for {account_name} must be a mapping",
                    control_audit=control_audit,
                )
            bucket: dict[str, float] = {}
            for species, mol in species_map.items():
                if not is_declared_real_scalar(mol):
                    return None, self._out_of_domain(
                        f"{label} mole for {species} is missing",
                        control_audit=control_audit,
                    )
                number = float(mol)
                if not math.isfinite(number) or number < 0.0:
                    return None, self._out_of_domain(
                        f"{label} mole for {species} must be finite and non-negative",
                        control_audit=control_audit,
                    )
                if number == 0.0:
                    continue
                species_name = str(species)
                bucket[species_name] = bucket.get(species_name, 0.0) + number
            if bucket:
                cleaned[account_name] = bucket
        return cleaned, None

    @staticmethod
    def _empty_result(reason: str, *, control_audit=None) -> IntentResult:
        """Benign no-op skip (zero-mass spec from legacy projection)."""
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic={"reason_skipped": reason},
        )

    @staticmethod
    def _out_of_domain(reason: str, *, control_audit=None) -> IntentResult:
        """Feedstock has no Stage 0 profile for the requested family.

        Distinct from a benign skip: the spec is structurally absent
        (missing species, missing debits, mismatched feedstock).  The
        caller is expected to log the warning and not commit anything.
        """
        return IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="out_of_domain",
            transition=None,
            control_audit=control_audit,
            diagnostic={"reason_out_of_domain": reason},
            warnings=(reason,),
        )

    @staticmethod
    def _build_atom_balance_proof(
        debits: Mapping[str, Mapping[str, float]],
        credits: Mapping[str, Mapping[str, float]],
        registry: Mapping[str, Any],
        resolve_species_formula,
    ) -> dict[str, float]:
        """Delegate to the shared :func:`build_atom_balance_proof` helper.

        Atom balance for the Stage 0 reaction families (independent
        re-derivation per binding spec):

        * ``complete_oxidation`` (CH4 example: ``CH4 + 2 O2 ->
          CO2 + 2 H2O``) -- C: -1 + 1 = 0; H: -4 + 4 = 0;
          O: -4 + 4 = 0.  Other organics (NH3 -> N2/H2O, etc.) close
          by the same elemental accounting.
        * ``sulfate_carbon`` (``SO3 + C -> SO2 + CO``) -- S:
          -1 + 1 = 0; C: -1 + 1 = 0; O: -3 + 3 = 0.
        * ``boudouard`` (``C + CO2 -> 2 CO``) -- C: -2 + 2 = 0;
          O: -2 + 2 = 0.
        * ``perchlorate`` (``ClO4 -> Cl + 2 O2``) -- Cl:
          -1 + 1 = 0; O: -4 + 4 = 0.

        Net per element: 0 for every reaction.
        """

        return build_atom_balance_proof(
            debits, credits, registry, resolve_species_formula
        )
