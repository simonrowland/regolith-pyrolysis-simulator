"""t-571 Phase 1: channel map with O2 as first citizen.

Covers:
- stoichiometric exponent derivation (hand values from design §6)
- O2 channel bit-identity vs legacy scalar path (all O2-dependent catalog rows)
- typed refusals for unowned channels (BaF end-to-end)
- coverage-ledger consumption of typed NEEDS-CHANNEL reasons
"""

from __future__ import annotations

import dataclasses
import math
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest
import yaml

from simulator.physical_constants import (
    GAS_CONSTANT,
    MELT_DISSOCIATION_PO2_MAX_BAR,
    MELT_DISSOCIATION_PO2_MIN_BAR,
)
from simulator.vapour_rail.batch import (
    FLUX_ACTIVATION_EPOCH_RG_MANIFEST,
    FluxActivationContext,
)
from simulator.vapour_rail.catalog import (
    compile_vapour_rail_catalog,
)
from simulator.vapour_rail.channels import (
    CHANNEL_Cl2,
    CHANNEL_F2,
    CHANNEL_H2,
    CHANNEL_O2,
    CHANNEL_REGISTRY,
    CHANNEL_S2,
    ChannelCompositionRefusal,
    ChannelConstructionError,
    ChannelEvaluationError,
    ChannelVerdictKind,
    CompiledReactionTerm,
    GasChannelPotential,
    REACTION_PLANE_MELT_INTERFACE,
    REACTION_PLANE_TRANSPORT_HEADSPACE,
    REFUSAL_CHANNEL_PLANE_UNSUPPORTED,
    REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING,
    ReactionTermRole,
    ReactionThermoInputs,
    attempt_channel_composition,
    channel_linear_mass_action_factor,
    channel_log10_contribution,
    compile_channel_term_from_binding,
    compile_o2_channel_term,
    count_o2_dependent_compiled_evaluators,
    derived_exponent,
    load_typed_needs_channel_reasons,
    o2_potential_from_pO2_bar,
    parse_needs_channel_entry,
    reconstruct_878_pathway_cohort,
    resolve_channel_potential,
)
from simulator.vapour_rail.request import (
    RequestRule,
    VapourResolveState,
    chemical_potential_channel_refusal,
    refusal_closure,
    resolve_vapour_batch,
)
from simulator.vapour_rail.u0_manifest import load_u0_manifest


DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture(scope="module")
def production_catalog():
    payload = yaml.safe_load(
        (DATA / "vapor_pressures.yaml").read_text(encoding="utf-8")
    )
    return compile_vapour_rail_catalog(payload, u0_manifest=load_u0_manifest())


# ---------------------------------------------------------------------------
# §6 exponent derivation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "signed_nu,target_nu,expected",
    [
        # BaO + 1/2 Cl2 -> BaCl + 1/2 O2  (design §6 table)
        (-1.0, 1.0, 1.0),  # BaO reactant
        (-0.5, 1.0, 0.5),  # Cl2 reactant
        (0.5, 1.0, -0.5),  # O2 product
        # BaCl2(l) -> BaCl(g) + 1/2 Cl2
        (-1.0, 1.0, 1.0),  # BaCl2
        (0.5, 1.0, -0.5),  # Cl2 product
        # Target stoichiometry other than one: 2 A -> 2 V + O2
        (-2.0, 2.0, 1.0),
        (1.0, 2.0, -0.5),
        # Positive common-factor scale invariance
        (-1.0, 1.0, 1.0),
        (-2.0, 2.0, 1.0),
        (-0.5, 0.5, 1.0),
    ],
)
def test_derived_exponent_hand_values(signed_nu, target_nu, expected):
    assert derived_exponent(signed_nu, target_nu) == pytest.approx(
        expected, abs=0.0, rel=0.0
    )


def test_o2_term_matches_scalar_pO2_exponent():
    # e = -nu_O2 / nu_g  with nu_O2 = +0.5 product → e = -0.5
    term = compile_o2_channel_term(
        signed_nu_o2=0.5,
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
    )
    assert term.input_id == CHANNEL_O2
    assert term.derived_exponent == -0.5
    assert term.derived_exponent == derived_exponent(0.5, 1.0)


# ---------------------------------------------------------------------------
# O2 adapter + bit-identity of channel contribution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pO2_bar,p_ref,exponent",
    [
        (1.0e-6, 1.0, -0.5),
        (1.0e-9, 1.0e-9, -0.5),
        (1.0e-12, 1.0e-9, -0.5),
        (50.0, 1.0, 1.0),
        (1.0e-35, 1.0, -0.25),  # below evaluator band
        (1.0e6, 1.0, -0.5),  # above evaluator band
    ],
)
def test_o2_channel_contribution_bit_identical_to_legacy(pO2_bar, p_ref, exponent):
    term = compile_o2_channel_term(
        signed_nu_o2=-exponent,  # e = -nu → nu = -e
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    assert term.derived_exponent == pytest.approx(exponent, abs=1e-15)
    pot = o2_potential_from_pO2_bar(
        pO2_bar=pO2_bar,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        pO2_reference_bar=p_ref,
    )
    assert pot.verdict is ChannelVerdictKind.POINT
    assert pot.source_kind == "legacy_scalar_adapter"
    contrib = channel_log10_contribution(
        term, pot, legacy_pO2_reference_bar=p_ref
    )
    oxygen = float(pO2_bar)
    legacy = exponent * math.log10(oxygen / p_ref)
    assert contrib == legacy  # bit-identical


# ---------------------------------------------------------------------------
# Catalog-wide bit-identity differential (all O2-dependent rows × T × pO2)
# ---------------------------------------------------------------------------

_T_GRID_K = (1400.0, 1600.0, 1800.0, 2000.0, 2200.0)
# Include both sides of the stated evaluator band: typed and scalar paths
# must use the same actual oxygen, including out-of-domain predictions.
_PO2_GRID_BAR = (1.0e-35, 1.0e-12, 1.0e-9, 1.0e-6, 1.0e-3, 1.0e-1, 1.0, 1.0e3)


def test_b984_oxygen_evaluation_consolidation_pin(production_catalog):
    """Keep the in-band numeric pin unchanged after removing substitution."""

    evaluator = production_catalog.evaluator_for("SiO")
    assert tuple(
        evaluator.evaluate(1873.15, source_activity=1.0, pO2_bar=oxygen).pressure_pa.hex()
        for oxygen in (1e-30, 1e-29, 100.0)
    ) == (
        "0x1.4b3935311084ep+36",
        "0x1.a2f7dddea5af0p+34",
        "0x1.2a56ee89ef987p-17",
    )


@pytest.mark.parametrize(
    "oxygen,reference,expected_log10",
    [(1e308, 1e-9, -158.5), (1e-310, 1e30, 170.0)],
)
def test_o2_ratio_remains_finite_when_division_overflows(oxygen, reference, expected_log10):
    term = compile_o2_channel_term(
        signed_nu_o2=0.5, target_nu=1.0,
        reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
    )
    potential = o2_potential_from_pO2_bar(
        pO2_bar=oxygen, pO2_reference_bar=reference,
        temperature_K=1873.15, reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
    )
    # The -1/2 reaction exponent gives -317/2=-158.5 and -(-340)/2=170
    # decades, respectively. bar/bar is dimensionless; both factors fit float64
    # even though the unpowered quotients do not.
    assert channel_log10_contribution(term, potential) == pytest.approx(expected_log10)
    assert channel_linear_mass_action_factor(term, potential) == pytest.approx(
        10.0 ** expected_log10, rel=1e-12, abs=0.0
    )


def test_catalog_o2_channel_bit_identity_differential(production_catalog):
    """Every O2-dependent compiled evaluator: legacy kwargs == typed inputs."""

    o2_species = []
    for species_id, species in production_catalog.species.items():
        ev = species.evaluator
        if ev is None:
            continue
        if abs(float(ev.pO2_exponent or 0.0)) == 0.0 and ev.o2_channel_term is None:
            continue
        o2_species.append((species_id, ev))

    assert len(o2_species) > 0, "expected O2-dependent catalog evaluators"
    mismatches: list[str] = []
    n_checks = 0
    n_skips = 0
    for species_id, ev in o2_species:
        # O2 channel term must be present and agree with scalar exponent.
        term = ev.o2_channel_term
        assert term is not None, f"{species_id}: missing O2 reaction term"
        assert math.isclose(
            term.derived_exponent,
            float(ev.pO2_exponent),
            rel_tol=0.0,
            abs_tol=1.0e-9,
        ), (
            f"{species_id}: term.e={term.derived_exponent} "
            f"vs pO2_exponent={ev.pO2_exponent}"
        )

        low, high = ev.valid_temperature_K
        temps = [t for t in _T_GRID_K if low <= t <= high]
        if not temps:
            # Probe the midpoint of the declared domain.
            temps = [0.5 * (low + high)]
        for T in temps:
            for pO2 in _PO2_GRID_BAR:
                activity = 1.0 if abs(ev.activity_exponent) > 0.0 else None
                # If activity is required, supply 1.0; else omit.
                kwargs_legacy = {"pO2_bar": pO2}
                if abs(ev.activity_exponent) > 0.0:
                    kwargs_legacy["source_activity"] = 1.0
                try:
                    legacy = ev.evaluate(T, **kwargs_legacy)
                except Exception as exc:  # domain / thermo holes
                    # P3 fold (skip/762 gating): skips are counted and gated
                    # at zero below — a skipped point is unproven surface, and
                    # the 762/762 claim must not hide silent exclusions.
                    n_skips += 1
                    continue

                plane = (
                    REACTION_PLANE_MELT_INTERFACE
                    if ev.oxygen_fugacity_channel == "intrinsic_melt"
                    else REACTION_PLANE_TRANSPORT_HEADSPACE
                )
                pot = o2_potential_from_pO2_bar(
                    pO2_bar=pO2,
                    temperature_K=T,
                    reaction_plane=plane,
                    pO2_reference_bar=ev.pO2_reference_bar,
                )
                typed_inputs = ReactionThermoInputs(
                    reaction_id=None,
                    state_fingerprint=None,
                    activities=MappingProxyType({}),
                    channels=MappingProxyType({CHANNEL_O2: pot}),
                )
                kwargs_typed = {"reaction_inputs": typed_inputs}
                if abs(ev.activity_exponent) > 0.0:
                    kwargs_typed["source_activity"] = 1.0
                typed = ev.evaluate(T, **kwargs_typed)
                n_checks += 1
                if typed.pressure_pa != legacy.pressure_pa:
                    mismatches.append(
                        f"{species_id} T={T} pO2={pO2}: "
                        f"legacy={legacy.pressure_pa!r} typed={typed.pressure_pa!r}"
                    )
                if typed.out_of_range != legacy.out_of_range:
                    mismatches.append(
                        f"{species_id} T={T} pO2={pO2}: out_of_range "
                        f"legacy={legacy.out_of_range} typed={typed.out_of_range}"
                    )

    assert n_checks > 100, f"too few differential checks: {n_checks}"
    assert n_skips == 0, (
        f"{n_skips} grid points skipped (reference surface could not "
        "evaluate); the bit-identity claim must cover the full grid"
    )
    assert not mismatches, (
        f"{len(mismatches)} bit-identity mismatches (showing up to 10):\n"
        + "\n".join(mismatches[:10])
    )


def test_o2_dependent_evaluator_count_reproducible(production_catalog):
    """P3 fold: 1e-9-ref count is compiled evaluators, not YAML declaration sites."""

    counts = count_o2_dependent_compiled_evaluators(production_catalog)
    assert counts["o2_dependent_evaluators"] > 0
    # Design-corrected figure: 4 O2-dependent compiled evaluators at 1e-9
    # (Si, SiO, Si2, Si3).  SiO2_gas also declares pO2_reference_bar=1e-9 in
    # YAML but has pO2_exponent=0, so it is not an O2-channel consumer.
    assert counts["pO2_reference_1e9_evaluators"] == 4, counts
    assert set(counts["species_ids_1e9"]) == {"Si", "SiO", "Si2", "Si3"}


# ---------------------------------------------------------------------------
# Typed refusals — BaF end-to-end + halogen/sulfur/H2
# ---------------------------------------------------------------------------


def test_baf_composition_refuses_with_f2_and_halide_owner():
    result = attempt_channel_composition(
        carrier="BaF",
        element="Ba",
        pathway="parent_oxide_x_halogen_exchange",
        missing_text=(
            "NEEDS-CHANNEL: runtime lacks non-O2 chemical-potential channel; "
            "pathway=parent_oxide_x_halogen_exchange"
        ),
    )
    assert isinstance(result, ChannelCompositionRefusal)
    assert result.disposition == REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING
    assert CHANNEL_F2 in result.missing_channels
    assert "halide_reservoir_owner_missing" in result.missing_melt_owners
    # No numeric potential may leak.
    assert result.as_mapping()["missing_channels"] == [CHANNEL_F2]


def test_request_chemical_potential_channel_refusal_baf():
    code_detail = chemical_potential_channel_refusal(
        carrier="BaF",
        element="Ba",
        pathway="parent_oxide_x_halogen_exchange",
    )
    assert code_detail is not None
    code, detail = code_detail
    assert code == REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING
    assert CHANNEL_F2 in detail
    assert "halide_reservoir_owner_missing" in detail


@pytest.mark.parametrize(
    "channel_id,expected_code_substr",
    [
        (CHANNEL_F2, "halide_reservoir_owner_missing"),
        (CHANNEL_Cl2, "halide_reservoir_owner_missing"),
        (CHANNEL_S2, "sulfur_reservoir_owner_missing"),
        (CHANNEL_H2, "runtime_owner"),
    ],
)
def test_unowned_channel_resolver_typed_refusal(channel_id, expected_code_substr):
    pot = resolve_channel_potential(
        channel_id,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    assert pot.verdict is ChannelVerdictKind.REFUSAL
    assert pot.reduced_potential_ln is None
    assert pot.delta_mu_J_per_mol is None
    assert pot.refusal_code is not None
    assert expected_code_substr in (pot.refusal_code + " " + (pot.detail or ""))


def test_o2_resolver_owned():
    pot = resolve_channel_potential(
        CHANNEL_O2,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
        pO2_bar=1.0e-6,
        pO2_reference_bar=1.0,
    )
    assert pot.verdict is ChannelVerdictKind.POINT
    assert pot.channel_id == CHANNEL_O2
    assert pot.reduced_potential_ln is not None


def test_channel_registry_vocabulary_complete():
    expected = {
        CHANNEL_O2,
        CHANNEL_H2,
        CHANNEL_F2,
        CHANNEL_Cl2,
        "gas.Br2.ideal_1bar.v1",
        "gas.I2.ideal_1bar.v1",
        CHANNEL_S2,
        "gas.N2.ideal_1bar.v1",
    }
    assert set(CHANNEL_REGISTRY) == expected
    # Only O2 has a runtime owner in Phase 1.
    owned = [e for e in CHANNEL_REGISTRY.values() if e.runtime_owner is not None]
    assert len(owned) == 1
    assert owned[0].channel_id == CHANNEL_O2


# ---------------------------------------------------------------------------
# Coverage-ledger typed reasons
# ---------------------------------------------------------------------------


def test_parse_needs_channel_baf_entry():
    entry = {
        "element": "Ba",
        "carrier": "BaF",
        "verdict": "NEEDS-CHANNEL",
        "pathway": "parent_oxide_x_halogen_exchange",
        "required_channels": [CHANNEL_F2],
        "refusal_code": REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING,
        "missing": (
            "NEEDS-CHANNEL: runtime lacks non-O2 chemical-potential channel; "
            "pathway=parent_oxide_x_halogen_exchange; CEA parent oxide BaO_cr"
        ),
    }
    typed = parse_needs_channel_entry(entry)
    assert typed is not None
    assert typed.carrier == "BaF"
    assert CHANNEL_F2 in typed.required_channels
    assert "halide_reservoir_owner_missing" in typed.missing_melt_owners
    assert typed.disposition == REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING


def test_coverage_ledger_typed_reasons_consume_needs_channel():
    reasons = load_typed_needs_channel_reasons(DATA / "vapour_rail_coverage_gaps.yaml")
    assert len(reasons) > 0
    # BaF must be present with F2 + halide owner.
    baf = [r for r in reasons if r.carrier == "BaF" and r.element == "Ba"]
    assert baf, "BaF NEEDS-CHANNEL rows missing from ledger projection"
    assert all(CHANNEL_F2 in r.required_channels for r in baf)
    assert all(
        "halide_reservoir_owner_missing" in r.missing_melt_owners for r in baf
    )
    # Every typed reason has a disposition the ledger can consume.
    dispositions = {r.disposition for r in reasons}
    assert all(d.startswith("refused_") for d in dispositions)


def test_reconstruct_878_pathway_cohort_from_ledger():
    """Design §2.2 878 figure must be reproducible from typed ledger fields."""

    result = reconstruct_878_pathway_cohort(gaps_path=DATA / "vapour_rail_coverage_gaps.yaml")
    by = dict(result["by_pathway"])
    total = int(result["total"])
    assert total == 878
    assert by == {
        "parent_oxide_x_halogen_exchange": 303,
        "element_condensed_x_halogen_exchange": 215,
        "catalog_base_x_halogen_exchange": 146,
        "base_x_hydrogen_exchange": 87,
        "halide_condensed_family": 107,
        "related_binary_condensed": 20,
    }
    assert result["halide_ratio_mismatch_rows"] == 107
    assert result["reproducible"] is True


def test_reconstruct_878_pathway_cohort_ignores_missing_prose():
    entry = {
        "verdict": "NEEDS-CHANNEL",
        "pathway": "halide_condensed_family",
        "missing": "ratio mismatch described here",
    }
    original = reconstruct_878_pathway_cohort(entries=[entry])
    edited = reconstruct_878_pathway_cohort(
        entries=[{**entry, "missing": "description edited"}]
    )

    assert dict(original["by_pathway"]) == dict(edited["by_pathway"])
    assert original["total"] == edited["total"] == 1
    assert original["halide_ratio_mismatch_rows"] == edited[
        "halide_ratio_mismatch_rows"
    ] == 1



# ---------------------------------------------------------------------------
# Owner gate (P1 fix): GasChannelPotential construction is owner-gated
# ---------------------------------------------------------------------------


def _o2_point_kwargs() -> dict:
    """Valid finite-center field set for an O2 potential (no grant)."""

    reduced = math.log(1.0e-6)
    return {
        "channel_id": CHANNEL_O2,
        "gas_formula": "O2",
        "gas_standard_state_id": "gas.ideal.O2.1bar.v1",
        "reaction_plane": REACTION_PLANE_MELT_INTERFACE,
        "temperature_K": 1800.0,
        "verdict": ChannelVerdictKind.POINT,
        "reduced_potential_ln": reduced,
        "delta_mu_J_per_mol": GAS_CONSTANT * 1800.0 * reduced,
        "source_kind": "legacy_scalar_adapter",
    }


def test_direct_construction_without_owner_grant_is_closed():
    """The free-floating-fugacity hole: bare construction must fail.

    P2: the unbound default is deleted — the grant is a required
    keyword-only field, so omitting it fails at the signature (TypeError),
    before any field validation runs.
    """

    with pytest.raises(TypeError, match="_owner_grant"):
        GasChannelPotential(**_o2_point_kwargs())


def test_explicit_none_or_forged_grant_is_closed():
    with pytest.raises(ChannelConstructionError):
        GasChannelPotential(**_o2_point_kwargs(), _owner_grant=None)
    with pytest.raises(ChannelConstructionError):
        GasChannelPotential(**_o2_point_kwargs(), _owner_grant=object())


# ---------------------------------------------------------------------------
# Owner-grant forgery attempts (P2): the grant must be unforgeable from
# outside the owning module — each attempt below must FAIL.
# ---------------------------------------------------------------------------


def test_owner_grant_class_constructor_is_sealed():
    """P2 forgery attempt 1: instantiate the grant class directly.

    Name privacy is only a convention, so the constructor itself must
    refuse calls that do not present the module-private mint token —
    including calls presenting a fabricated token.
    """

    import simulator.vapour_rail.channels as channels_module

    with pytest.raises(ChannelConstructionError):
        channels_module._OwnerGrant(
            channel_id=CHANNEL_O2,
            owner_id="legacy_pO2_adapter",
            source_kind="legacy_scalar_adapter",
            refusal_only=False,
        )
    with pytest.raises(ChannelConstructionError):
        channels_module._OwnerGrant(
            channel_id=CHANNEL_O2,
            owner_id="legacy_pO2_adapter",
            source_kind="legacy_scalar_adapter",
            refusal_only=False,
            _mint_token=object(),  # fabricated token
        )


def test_grant_forgery_with_stolen_token_still_closed():
    """P2 forgery attempt 2: steal the module-private mint token.

    Even a caller who imports the private token and mints a field-perfect
    look-alike grant cannot use it: the look-alike is not the registered
    registry object, so the identity check in __post_init__ rejects it.
    """

    import simulator.vapour_rail.channels as channels_module

    forged = channels_module._OwnerGrant(
        channel_id=CHANNEL_O2,
        owner_id="legacy_pO2_adapter",
        source_kind="legacy_scalar_adapter",
        refusal_only=False,
        _mint_token=channels_module._GRANT_MINT_TOKEN,  # stolen private token
    )
    assert forged.owner_id == "legacy_pO2_adapter"  # minted, but unregistered
    with pytest.raises(ChannelConstructionError):
        GasChannelPotential(**_o2_point_kwargs(), _owner_grant=forged)


def test_grant_lifting_across_channels_is_closed():
    """P2 forgery attempt 3: lift a genuine O2 grant onto an F2 potential."""

    pot = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-6,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    lifted = pot._owner_grant  # genuine module-minted grant, bound to O2
    reduced = math.log(1.0e-6)
    with pytest.raises(ChannelConstructionError, match="bound to channel"):
        GasChannelPotential(
            channel_id=CHANNEL_F2,
            gas_formula="F2",
            gas_standard_state_id="gas.ideal.F2.1bar.v1",
            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
            temperature_K=1800.0,
            verdict=ChannelVerdictKind.POINT,
            reduced_potential_ln=reduced,
            delta_mu_J_per_mol=GAS_CONSTANT * 1800.0 * reduced,
            source_kind="legacy_scalar_adapter",
            _owner_grant=lifted,
        )


def test_resolver_refusal_grant_cannot_mint_o2_numeric():
    """P2 forgery attempt 4: lift a resolver refusal grant onto a numeric O2."""

    refusal = resolve_channel_potential(
        CHANNEL_F2,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    assert refusal.verdict is ChannelVerdictKind.REFUSAL
    # Channel binding fires first (grant is bound to F2)...
    with pytest.raises(ChannelConstructionError):
        GasChannelPotential(**_o2_point_kwargs(), _owner_grant=refusal._owner_grant)
    # ...and even on its own channel the refusal-only gate still holds.
    with pytest.raises(ChannelConstructionError):
        dataclasses.replace(
            refusal,
            verdict=ChannelVerdictKind.POINT,
            reduced_potential_ln=-1.0,
            delta_mu_J_per_mol=GAS_CONSTANT * 1800.0 * -1.0,
        )


def test_registered_grant_is_a_stable_singleton_per_source():
    """The registry keys grants to real sources: repeated mints are identical."""

    a = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-6,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    b = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-3,
        temperature_K=2000.0,
        reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
    )
    assert a._owner_grant is b._owner_grant


def test_refusal_only_grant_cannot_mint_numeric_potential():
    """A resolver refusal grant must not be upgradable to a number."""

    refusal = resolve_channel_potential(
        CHANNEL_F2,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    assert refusal.verdict is ChannelVerdictKind.REFUSAL
    with pytest.raises(ChannelConstructionError):
        dataclasses.replace(
            refusal,
            verdict=ChannelVerdictKind.POINT,
            reduced_potential_ln=-1.0,
            delta_mu_J_per_mol=GAS_CONSTANT * 1800.0 * -1.0,
        )


def test_grant_source_kind_mismatch_is_closed():
    pot = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-6,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    with pytest.raises(ChannelConstructionError):
        dataclasses.replace(pot, source_kind="runtime_owner")


def test_o2_factory_is_gated_on_the_registered_owner(monkeypatch):
    """Removing the runtime owner from the registry closes the adapter."""

    import simulator.vapour_rail.channels as channels_module

    entry = channels_module.CHANNEL_REGISTRY[CHANNEL_O2]
    ownerless = dataclasses.replace(entry, runtime_owner=None)
    forged_registry = MappingProxyType(
        {**dict(channels_module.CHANNEL_REGISTRY), CHANNEL_O2: ownerless}
    )
    monkeypatch.setattr(
        channels_module, "CHANNEL_REGISTRY", forged_registry
    )
    with pytest.raises(ChannelConstructionError):
        o2_potential_from_pO2_bar(
            pO2_bar=1.0e-6,
            temperature_K=1800.0,
            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        )


# ---------------------------------------------------------------------------
# NEEDS-CHANNEL refusal wired into the runtime composition flow (P1 fix)
# ---------------------------------------------------------------------------


def _baf_rule() -> RequestRule:
    """Contract-complete catalog rule for a BaF-like halide carrier."""

    return RequestRule(
        species_id="BaF",
        source_account="process.cleaned_melt",
        parent_species_ids=frozenset({"BaF"}),
        required_source_atoms=frozenset(),
        solve_group_id="u0_v:BaF",
        applicability_predicate="applicable",
        request_rule_kind="source_inventory_present",
        origin="catalog",
        formula_id="BaF",
        has_pressure_evaluator=True,
        has_alpha=True,
        has_route=True,
        has_formula=True,
    )


def _baf_compiled_species() -> dict:
    """Compiled-species stand-in whose evaluator declares an F2 exchange term."""

    f2_term = compile_channel_term_from_binding(
        participant_formula="F2",
        channel_id=CHANNEL_F2,
        signed_nu=-0.5,
        target_nu=1.0,
        required_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    o2_term = compile_o2_channel_term(
        signed_nu_o2=0.5,
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    evaluator = SimpleNamespace(
        reaction_terms=(o2_term, f2_term),
        pO2_exponent=-0.5,
        pO2_reference_bar=1.0,
        activity_exponent=0.0,
        oxygen_fugacity_channel="intrinsic_melt",
    )
    compiled = SimpleNamespace(
        species_id="BaF",
        evaluator=evaluator,
        vaporisation_coefficients=SimpleNamespace(
            evaporation_alpha={"value": 1.0}
        ),
        source_reaction_activity=None,
    )
    return {"BaF": compiled}


def test_needs_channel_attempt_typed_refusal_by_execution_closure():
    """BaF through refusal_closure: typed owner refusal, not a contract miss."""

    rules = (_baf_rule(),)
    ledger = {"process.cleaned_melt": {"BaF": 1.0}}
    result = refusal_closure(
        requested=frozenset({"BaF"}),
        rules=rules,
        ledger_snapshot=ledger,
        state=VapourResolveState(temperature_K=1800.0),
        catalog_species=_baf_compiled_species(),
    )
    answer = result.answers["BaF"]
    assert answer.is_refused
    # The typed §9 code — never the generic missing_channel_contract.
    assert answer.refusal_code == REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING
    detail = answer.pressure.detail
    assert CHANNEL_F2 in detail
    assert "halide_reservoir_owner_missing" in detail


def test_needs_channel_attempt_typed_refusal_by_execution_batch():
    """Same proof through the full resolve_vapour_batch runtime pipeline."""

    rules = (_baf_rule(),)
    ledger = {"process.cleaned_melt": {"BaF": 1.0}}
    batch = resolve_vapour_batch(
        rules=rules,
        ledger_snapshot=ledger,
        state=VapourResolveState(temperature_K=1800.0),
        catalog_species=_baf_compiled_species(),
        flux_activation_context=FluxActivationContext(
            epoch=FLUX_ACTIVATION_EPOCH_RG_MANIFEST
        ),
    )
    answer = batch.channel("BaF")
    assert answer.is_refused
    assert answer.refusal_code == REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING
    assert "BaF" not in batch.flux_active_species_ids
    assert batch.metadata["n_refused"] == 1


def test_o2_only_evaluator_passes_channel_gate():
    """Regression guard: the gate is inert for O2-only exchange terms."""

    o2_term = compile_o2_channel_term(
        signed_nu_o2=0.5,
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )

    class _O2Eval:
        reaction_terms = (o2_term,)
        pO2_exponent = -0.5
        pO2_reference_bar = 1.0
        activity_exponent = 0.0
        oxygen_fugacity_channel = "transport_headspace"

        def evaluate(self, temperature_K, *, source_activity=None, pO2_bar=None):
            assert pO2_bar is not None
            return SimpleNamespace(
                pressure_pa=1.0e3 * (float(pO2_bar) ** -0.5),
                out_of_range=False,
                acquisition_flag=None,
                status=None,
            )

    compiled = SimpleNamespace(
        species_id="Ba",
        evaluator=_O2Eval(),
        vaporisation_coefficients=SimpleNamespace(
            evaporation_alpha={"value": 1.0}
        ),
        source_reaction_activity=None,
    )
    rule = RequestRule(
        species_id="Ba",
        source_account="process.cleaned_melt",
        parent_species_ids=frozenset({"BaO"}),
        required_source_atoms=frozenset(),
        solve_group_id="u0_v:Ba",
        applicability_predicate="applicable",
        request_rule_kind="source_inventory_present",
        origin="catalog",
        formula_id="Ba",
        has_pressure_evaluator=True,
        has_alpha=True,
        has_route=True,
        has_formula=True,
    )
    result = refusal_closure(
        requested=frozenset({"Ba"}),
        rules=(rule,),
        ledger_snapshot={"process.cleaned_melt": {"BaO": 1.0}},
        state=VapourResolveState(
            temperature_K=1800.0,
            fO2_bar=1.0e-9,
        ),
        catalog_species={"Ba": compiled},
    )
    answer = result.answers["Ba"]
    # Live evaluation, not a channel-gate refusal.
    assert not answer.is_refused
    assert answer.is_flux_active


def test_production_catalog_emits_only_o2_terms(production_catalog):
    """The Phase-1 compiler never emits a non-O2 exchange term, so the
    closure gate cannot fire on the production catalog today (dormant but
    wired — proven by the BaF execution tests above)."""

    n_terms = 0
    for species_id, species in production_catalog.species.items():
        ev = species.evaluator
        if ev is None:
            continue
        for term in ev.reaction_terms:
            n_terms += 1
            assert term.input_id == CHANNEL_O2, (
                f"{species_id}: unexpected non-O2 term {term.input_id}"
            )
    # t-583 adds 25 status-only, non-authoritative O2-dependent evaluators to
    # the 30 pre-existing terms; t-609 adds one FeO association term. No
    # non-O2 channel is admitted.
    assert n_terms == 56


# ---------------------------------------------------------------------------
# Linear-space channel composer (P2): builtin linear rails through channel #1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pO2_bar,p_ref,exponent",
    [
        (1.0e-6, 1.0, -0.5),
        (1.0e-9, 1.0e-9, -0.5),
        (1.0e-12, 1.0e-9, -1.0),
        (50.0, 1.0, 0.25),
        (1.0e-35, 1.0, -0.75),  # below evaluator band
        (1.0e6, 1.0, -0.25),  # above evaluator band
        (MELT_DISSOCIATION_PO2_MIN_BAR, 1.0, -0.5),  # exact MIN edge
        (MELT_DISSOCIATION_PO2_MAX_BAR, 1.0, 0.5),  # exact MAX edge
    ],
)
def test_channel_linear_mass_action_factor_bit_identical(pO2_bar, p_ref, exponent):
    """Linear composer == exact pre-t-571 inline expression (IEEE identity)."""

    term = compile_o2_channel_term(
        signed_nu_o2=-exponent,
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    pot = o2_potential_from_pO2_bar(
        pO2_bar=pO2_bar,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        pO2_reference_bar=p_ref,
    )
    factor = channel_linear_mass_action_factor(term, pot)
    # Pre-migration inline expression from _standard_reaction_pressure_Pa.
    p_ref_legacy = max(1e-30, float(p_ref) or 1.0)
    oxygen = float(pO2_bar)
    legacy = (oxygen / p_ref_legacy) ** float(exponent)
    assert factor == legacy  # bit-identical, not approx


def test_channel_linear_mass_action_factor_typed_errors():
    o2_term = compile_o2_channel_term(
        signed_nu_o2=0.5,
        target_nu=1.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    # Refused potential: no numeric factor may be composed.
    refused = resolve_channel_potential(
        CHANNEL_F2,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    f2_term = compile_channel_term_from_binding(
        participant_formula="F2",
        channel_id=CHANNEL_F2,
        signed_nu=-0.5,
        target_nu=1.0,
        required_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    with pytest.raises(ChannelEvaluationError):
        channel_linear_mass_action_factor(f2_term, refused)
    # Non-O2 channels are not linear-composable even with a point verdict.
    o2_point = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-6,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
    )
    with pytest.raises(ChannelEvaluationError):
        channel_linear_mass_action_factor(f2_term, o2_point)  # channel mismatch
    with pytest.raises(ChannelEvaluationError):
        channel_linear_mass_action_factor(o2_term, refused)  # verdict not Point


def test_finite_center_point_refuses_nonfinite_reduced_delta_and_temperature():
    """Inf/NaN reduced potential is not a certifying Point (degenerate input)."""

    point = o2_potential_from_pO2_bar(
        pO2_bar=1.0e-6,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        authority=True,
    )
    assert point.may_certify() is True
    assert math.isfinite(point.reduced_potential_ln)
    assert math.isfinite(point.delta_mu_J_per_mol)
    for val in (math.inf, -math.inf):
        with pytest.raises(ValueError, match="finite reduced_potential_ln"):
            dataclasses.replace(
                point,
                reduced_potential_ln=val,
                delta_mu_J_per_mol=val,
            )
    with pytest.raises(ValueError):
        dataclasses.replace(
            point,
            reduced_potential_ln=math.nan,
            delta_mu_J_per_mol=math.nan,
        )
    with pytest.raises(ValueError, match="finite positive temperature_K"):
        dataclasses.replace(
            point,
            temperature_K=math.inf,
            delta_mu_J_per_mol=(
                GAS_CONSTANT * math.inf * float(point.reduced_potential_ln)
            ),
        )


def test_compile_o2_channel_term_refuses_nonfinite_stoichiometry():
    """Infinite reaction coefficients are not compiled exponents."""

    with pytest.raises(ValueError, match="signed_nu must be finite"):
        compile_o2_channel_term(
            signed_nu_o2=math.inf,
            target_nu=1.0,
            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        )
    with pytest.raises(ValueError, match="signed_nu must be finite"):
        compile_o2_channel_term(
            signed_nu_o2=-math.inf,
            target_nu=1.0,
            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        )
    with pytest.raises(ValueError, match="target_nu must be finite"):
        compile_o2_channel_term(
            signed_nu_o2=1.0,
            target_nu=math.inf,
            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
        )
    with pytest.raises(ValueError, match="signed_nu must be finite"):
        derived_exponent(math.inf, 1.0)
    with pytest.raises(ValueError, match="signed_nu must be finite"):
        CompiledReactionTerm(
            participant_formula="O2",
            role=ReactionTermRole.EXCHANGE_CHANNEL,
            input_id=CHANNEL_O2,
            signed_nu=math.inf,
            target_nu=1.0,
            derived_exponent=-math.inf,
            standard_state_id="gas.ideal.O2.1bar.v1",
            required_plane=REACTION_PLANE_MELT_INTERFACE,
        )


def test_o2_resolver_unknown_plane_is_typed_refusal():
    """Unknown O2 plane is not rewritten to transport_headspace."""

    pot = resolve_channel_potential(
        CHANNEL_O2,
        temperature_K=1800.0,
        reaction_plane="not_a_plane",
        pO2_bar=1.0e-6,
    )
    assert pot.verdict is ChannelVerdictKind.REFUSAL
    assert pot.refusal_code == REFUSAL_CHANNEL_PLANE_UNSUPPORTED
    assert pot.may_certify() is False
    assert pot.reaction_plane == "not_a_plane"
    owned = resolve_channel_potential(
        CHANNEL_O2,
        temperature_K=1800.0,
        reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
        pO2_bar=1.0e-6,
    )
    assert owned.verdict is ChannelVerdictKind.POINT
    assert owned.reaction_plane == REACTION_PLANE_TRANSPORT_HEADSPACE


# ---------------------------------------------------------------------------
# P2 provider-level differential: the 9 (+SiO) linear-rail species
# ---------------------------------------------------------------------------
#
# The builtin provider computed O2 in linear space for these catalog
# O2-dependent species outside the channel interface (kimi P2, "9/30"):
#
#   metals standard_reaction rail : K, Na, Si
#   liquid_oxide_standard_reaction: Al, Cr, Mn, Ti
#   Ellingham gas/condensed rails : Ca, Mg
#   SiO sqrt mass action          : SiO (10th; pO2_exponent=0 row, hard-coded
#                                   1/sqrt(pO2) — same linear class)
#
# Post-migration each O2 value enters through the owner-gated channel
# factory.  The probe below recomputes the *pre-migration* linear
# expressions from provenance fields and asserts IEEE equality with the
# provider's emitted pressures — including clamp-edge redox states.
#
# Re-review fold ("Ca/Mg/SiO thin"): beyond the shared T × fO2 × transport
# grid, targeted sweeps widen the channel-relevant dimensions — a 12-point
# fO2 sweep for both SiO and the Ca/Mg Ellingham denominator, including
# clamped-below, exact envelope edges, dense interior, and clamped-above.
# Distinct-value gates assert the widened population is real.


def _provider_and_request(
    temperature_C: float,
    *,
    intrinsic_fO2_log: float | None = None,
    transport_pO2_bar: float,
):
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    melt_mol = {
        "SiO2": 50.0,
        "Al2O3": 8.0,
        "CaO": 10.0,
        "MgO": 8.0,
        "Na2O": 0.5,
        "K2O": 0.2,
        "TiO2": 1.0,
        "Cr2O3": 0.2,
        "MnO": 0.2,
        "FeO": 10.0,
    }
    payload = yaml.safe_load(
        (DATA / "vapor_pressures.yaml").read_text(encoding="utf-8")
    )
    provider = BuiltinVaporPressureProvider(payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(melt_mol)},
            species_formula_registry={},
        ),
        temperature_C=temperature_C,
        pressure_bar=1.0e-6,
        control_inputs={
            "pO2_bar": transport_pO2_bar,
            "intrinsic_fO2_log": intrinsic_fO2_log,
        },
    )
    return provider, request, melt_mol, payload


def test_builtin_provider_uses_one_surface_pO2_for_every_channel():
    first_provider, first_request, _, _ = _provider_and_request(
        1600.0,
        intrinsic_fO2_log=-45.0,
        transport_pO2_bar=1.0e-3,
    )
    second_provider, second_request, _, _ = _provider_and_request(
        1600.0,
        intrinsic_fO2_log=-45.0,
        transport_pO2_bar=1.0e-8,
    )
    first = first_provider.dispatch(first_request)
    second = second_provider.dispatch(second_request)

    diagnostic = first.diagnostic
    common_surface_pO2 = diagnostic["surface_oxygen_potential_bar"]
    channel_inputs = diagnostic["surface_oxygen_potential_inputs_bar"]
    assert diagnostic["melt_metal_saturation_floor_notice"]
    assert diagnostic["source_reaction_fO2_bar"] == common_surface_pO2
    assert diagnostic["pO2_bar"] != common_surface_pO2
    assert {"SiO", "Mg"} <= set(channel_inputs)
    assert set(channel_inputs.values()) == {common_surface_pO2}
    output_channels = set(diagnostic["vapor_pressures_Pa"])
    provenance_channels = set(
        diagnostic["vapor_pressure_numerator_provenance"]
    )
    assert output_channels == provenance_channels
    assert provenance_channels <= set(channel_inputs)
    assert all(
        row["pO2_bar"] == common_surface_pO2
        for row in diagnostic["vapor_pressure_numerator_provenance"].values()
    )
    assert first.diagnostic["vapor_pressures_Pa"] == (
        second.diagnostic["vapor_pressures_Pa"]
    )


def test_provider_reaction_powers_match_every_compiled_channel():
    import re

    from engines.builtin.vapor_pressure import (
        BuiltinVaporPressureProvider,
        _compiled_source_reaction_basis,
        _o2_channel_term_and_potential,
        _standard_reaction_pressure_Pa,
    )

    payload = yaml.safe_load(
        (DATA / "vapor_pressures.yaml").read_text(encoding="utf-8")
    )
    provider = BuiltinVaporPressureProvider(payload)
    catalog = provider._vapour_rail_catalog
    assert catalog is not None

    def bare_formula(value: object) -> str:
        return re.sub(r"\([^)]*\)$", "", str(value)).strip()

    compiled_channels = []
    for group in ("metals", "oxide_vapors"):
        for name in provider._vapor_pressure_data.get(group, {}):
            species = catalog.species.get(name)
            if species is None or species.source_reaction_id is None:
                continue
            basis = _compiled_source_reaction_basis(catalog, species)
            assert basis is not None
            reaction = basis["reaction"]
            reactants = reaction["reactants"]
            products = reaction["products"]
            target_formula = bare_formula(species.formula)
            target_nu = sum(
                float(row["stoichiometry"])
                for row in products
                if bare_formula(row["formula"]) == target_formula
            )
            activity_input = reaction.get("activity_input") or {}
            component_id = activity_input.get("component_id")
            activity_nu = sum(
                float(row["stoichiometry"])
                for row in reactants
                if component_id
                and bare_formula(row["formula"]) == bare_formula(component_id)
            )
            nu_o2 = sum(
                float(row["stoichiometry"])
                for row in products
                if bare_formula(row["formula"]) == "O2"
            ) - sum(
                float(row["stoichiometry"])
                for row in reactants
                if bare_formula(row["formula"]) == "O2"
            )
            expected_activity_exponent = activity_nu / target_nu
            expected_pO2_exponent = -nu_o2 / target_nu
            assert basis["activity_exponent"] == pytest.approx(
                expected_activity_exponent
            )
            assert basis["pO2_exponent"] == pytest.approx(
                expected_pO2_exponent
            )

            # The same mass-action composer used by the provider must show the
            # reaction-derived logarithmic slopes, including multi-cation and
            # multi-vapor-coefficient reactions.
            pO2_reference_bar = (
                species.evaluator.pO2_reference_bar
                if species.evaluator is not None
                else 1.0
            )

            def pressure(activity: float, pO2: float) -> float:
                term, potential = _o2_channel_term_and_potential(
                    pO2_exponent=expected_pO2_exponent,
                    pO2_bar=pO2,
                    pO2_reference_bar=pO2_reference_bar,
                    temperature_K=1600.0,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                )
                return _standard_reaction_pressure_Pa(
                    P_reference_Pa=10.0,
                    oxide_activity_value=activity,
                    activity_exponent=expected_activity_exponent,
                    o2_term=term,
                    o2_potential=potential,
                )[0]

            activity = 0.23
            pO2 = 1e-8
            baseline = pressure(activity, pO2)
            activity_shifted = pressure(activity * 10.0, pO2)
            oxygen_shifted = pressure(activity, pO2 * 10.0)
            assert math.log10(activity_shifted / baseline) == pytest.approx(
                expected_activity_exponent, abs=1e-12
            ), name
            assert math.log10(oxygen_shifted / baseline) == pytest.approx(
                expected_pO2_exponent, abs=1e-12
            ), name
            compiled_channels.append(name)

    assert len(compiled_channels) >= 35
    assert {"Al2O", "Al2", "CrO", "Ca2", "Mg2"} <= set(
        compiled_channels
    )


def test_provider_published_log_slopes_follow_compiled_reactions(monkeypatch):
    from engines.builtin import vapor_pressure as provider_module
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider

    provider, request, melt_mol, _ = _provider_and_request(
        1600.0,
        transport_pO2_bar=1.0e-3,
    )
    melt_mol = {**melt_mol, "NiO": 0.2, "CoO": 0.1, "P2O5": 0.1}
    account_view = dataclasses.replace(
        request.account_view,
        accounts={"process.cleaned_melt": melt_mol},
    )
    request = dataclasses.replace(
        request,
        account_view=account_view,
        control_inputs={"pO2_bar": 1.0e-3},
    )
    catalog = provider._vapour_rail_catalog
    assert catalog is not None

    original_activity = provider_module._high_t_activity_for_parent
    activity_scale = {"value": 1.0}

    def scaled_activity(parent_oxide, composition_mol, *, temperature_K, authority):
        result = original_activity(
            parent_oxide,
            composition_mol,
            temperature_K=temperature_K,
            authority=authority,
        )
        if result is None:
            return None
        return dataclasses.replace(
            result,
            activity=float(result.activity) * activity_scale["value"],
        )

    monkeypatch.setattr(
        provider_module, "_high_t_activity_for_parent", scaled_activity
    )

    def dispatch(*, scale: float, pO2_bar: float):
        activity_scale["value"] = scale
        scaled_request = dataclasses.replace(
            request,
            control_inputs={"pO2_bar": pO2_bar},
        )
        return provider.dispatch(scaled_request).diagnostic

    baseline = dispatch(scale=1.0, pO2_bar=1.0e-3)
    activity_changed = dispatch(scale=2.0, pO2_bar=1.0e-3)
    oxygen_changed = dispatch(scale=1.0, pO2_bar=1.0e-2)
    baseline_pressures = baseline["vapor_pressures_Pa"]
    activity_pressures = activity_changed["vapor_pressures_Pa"]
    oxygen_pressures = oxygen_changed["vapor_pressures_Pa"]
    assert baseline["surface_oxygen_potential_bar"] == 1.0e-3
    assert oxygen_changed["surface_oxygen_potential_bar"] == 1.0e-2

    compiled_channels = []
    for group in ("metals", "oxide_vapors"):
        for name in provider._vapor_pressure_data.get(group, {}):
            species = catalog.species.get(name)
            if species is None or species.source_reaction_id is None:
                continue
            basis = _compiled_source_reaction_basis(catalog, species)
            assert basis is not None
            assert name in baseline_pressures
            assert name in activity_pressures
            assert name in oxygen_pressures

            activity_exponent = float(basis["activity_exponent"])
            if activity_exponent:
                activity_before = float(baseline["activities"][name])
                activity_after = float(activity_changed["activities"][name])
                observed_activity_slope = math.log10(
                    activity_pressures[name] / baseline_pressures[name]
                ) / math.log10(activity_after / activity_before)
                assert observed_activity_slope == pytest.approx(
                    activity_exponent, abs=1e-8
                ), name
            else:
                assert activity_pressures[name] == pytest.approx(
                    baseline_pressures[name], rel=1e-12, abs=0.0
                ), name

            observed_pO2_slope = math.log10(
                oxygen_pressures[name] / baseline_pressures[name]
            ) / math.log10(
                oxygen_changed["surface_oxygen_potential_bar"]
                / baseline["surface_oxygen_potential_bar"]
            )
            assert observed_pO2_slope == pytest.approx(
                float(basis["pO2_exponent"]), abs=1e-8
            ), name
            compiled_channels.append(name)

    assert len(compiled_channels) >= 35


def test_ungrounded_binding_floor_caveat_reaches_every_published_channel():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    _, _, _, payload = _provider_and_request(
        1600.0,
        intrinsic_fO2_log=-45.0,
        transport_pO2_bar=1e-3,
    )
    provider = BuiltinVaporPressureProvider(payload)
    result = provider.dispatch(
        IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={"process.cleaned_melt": {"NiO": 1.0}},
                species_formula_registry={},
            ),
            temperature_C=1600.0,
            pressure_bar=1e-6,
            control_inputs={
                "pO2_bar": 1e-3,
                "intrinsic_fO2_log": -45.0,
            },
        )
    )

    floor_notice = result.diagnostic["melt_metal_saturation_floor_notice"]
    assert floor_notice["metal"] == "Ni"
    assert floor_notice["engine_model_caveat"]["kind"] == "engine_model_caveat"
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]
    assert provenance
    assert set(result.diagnostic["vapor_pressures_Pa"]) == set(provenance)
    for row in provenance.values():
        caveat = row["engine_model_caveat"]
        assert caveat["kind"] == "engine_model_caveat"
        floor_caveat = caveat.get(
            "surface_metal_saturation_floor_caveat", caveat
        )
        assert floor_caveat["surface_floor_binding_metal"] == "Ni"


def test_legacy_oxide_pressure_keeps_full_parent_activity_power():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    provider = BuiltinVaporPressureProvider(
        {
            "oxide_vapors": {
                "Ca2": {
                    "antoine": {"A": 1.0, "B": 0.0, "C": 0.0},
                    "valid_range_K": [100.0, 4000.0],
                    "parent_oxide": "CaO",
                    "oxide_activity_exponent": 2.0,
                    "pO2_exponent": 0.0,
                    "reaction": {
                        "formula": "2 CaO(cr) -> Ca2(g) + O2(g)"
                    },
                }
            }
        }
    )

    def predict(cao_mol: float):
        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={
                    "process.cleaned_melt": {"CaO": cao_mol, "SiO2": 1.0}
                },
                species_formula_registry={},
            ),
            temperature_C=1800.0 - 273.15,
            pressure_bar=1.0e-6,
            control_inputs={"pO2_bar": 1.0e-9, "intrinsic_fO2_log": -9.0},
        )
        return provider.dispatch(request)

    first = predict(1.0)
    second = predict(0.5)
    first_pressure = first.diagnostic["vapor_pressures_Pa"]["Ca2"]
    second_pressure = second.diagnostic["vapor_pressures_Pa"]["Ca2"]
    first_activity = first.diagnostic["activities"]["Ca2"]
    second_activity = second.diagnostic["activities"]["Ca2"]
    second_provenance = second.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Ca2"]

    assert second_pressure == pytest.approx(
        second_provenance["P_reference_Antoine_Pa"] * second_activity**2
    )
    assert second_pressure / first_pressure == pytest.approx(
        (second_activity / first_activity) ** 2
    )
def test_provider_retains_prediction_with_typed_caveat_outside_janaf_range():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    provider = BuiltinVaporPressureProvider(
        {
            "oxide_vapors": {
                "CaO_gas": {
                    "antoine": {"A": 1.0, "B": 0.0, "C": 0.0},
                    "valid_range_K": [100.0, 4000.0],
                    "parent_oxide": "CaO",
                    "oxide_activity_exponent": 1.0,
                    "pO2_exponent": 0.0,
                    "reaction": {"formula": "CaO(cr) -> CaO(g)"},
                }
            }
        }
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"CaO": 1.0, "SiO2": 1.0}
            },
            species_formula_registry={},
        ),
        temperature_C=3700.0 - 273.15,
        pressure_bar=1.0e-6,
        control_inputs={"pO2_bar": 1.0e-9, "intrinsic_fO2_log": -9.0},
    )

    result = provider.dispatch(request)

    assert result.diagnostic["vapor_pressures_Pa"]["CaO_gas"] > 0.0
    caveat = result.diagnostic["activity_standard_state_flags"]["CaO_gas"]
    assert caveat["kind"] == "engine_model_caveat"
    assert caveat["conversion_applied"] is False


def test_builtin_linear_rail_o2_bit_identity_differential():
    from engines.builtin.vapor_pressure import (
        BUILTIN_VAPOUR_CHANNEL_SWITCH_K,
        physical_melt_dissociation_pO2_bar,
    )
    from simulator.chemistry.ellingham_thermo import (
        ellingham_delta_g_kj_per_mol_o2,
        ellingham_segment_for_temperature,
        ellingham_stoichiometry,
    )
    from simulator.chemistry.melt_activity import melt_oxide_activity
    # The provider's Ellingham path evaluates K_decomp with the legacy
    # simulator.state gas constant (8.31446), not the CODATA value in
    # simulator.physical_constants — the recomputation must use the same one.
    from simulator.state import GAS_CONSTANT as PROVIDER_GAS_CONSTANT
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    standard_rail = {  # metals standard_reaction rail: species -> parent
        "K": "K2O",
        "Na": "Na2O",
        "Si": "SiO2",
    }
    liquid_rail = {  # liquid_oxide_standard_reaction rail
        "Al": "Al2O3",
        "Cr": "Cr2O3",
        "Mn": "MnO",
        "Ti": "TiO2",
    }
    ellingham_rail = {"Ca": "CaO", "Mg": "MgO"}

    grid_T_C = (1400.0, 1600.0, 1800.0)
    grid_fO2 = (-45.0, -12.0, -9.0, -3.0, 5.0)  # includes both clamp edges
    grid_transport = (1.0e-9, 1.0e-3)

    compared: dict[str, int] = {}
    mismatches: list[str] = []
    # Distinct-value coverage trackers (re-review "Ca/Mg/SiO thin" fold):
    # the channel-relevant dimension of each rail must be sampled at more
    # than a token number of distinct values, not just re-sampled at the
    # same value across an orthogonal grid axis.
    sio_sqrt_factors: set[float] = set()
    camg_denominators: set[float] = set()

    def probe_point(T_C, fO2_log, transport_pO2, *, rails):
        """Dispatch the provider once and compare the requested rails."""

        T_K = T_C + 273.15
        provider, request, melt_mol, payload = _provider_and_request(
            T_C,
            intrinsic_fO2_log=fO2_log,
            transport_pO2_bar=transport_pO2,
        )
        result = provider.dispatch(request)
        diag = result.diagnostic
        pressures = diag["vapor_pressures_Pa"]
        provenance = diag["vapor_pressure_numerator_provenance"]
        legacy_view = vapor_pressure_legacy_view(payload)
        metals = legacy_view["metals"]
        oxides = legacy_view["oxide_vapors"]
        # b274 53b1d191dc floors dissociation fO2 at the binding condensed-
        # metal couple. Recompute the legacy scalar rails from that admitted
        # floor so the differential keeps the intended melt state.
        floor_notice = diag.get("melt_metal_saturation_floor_notice")
        dissociation_fO2_log = (
            float(floor_notice["floor_log10_fO2_bar"])
            if floor_notice is not None
            else fO2_log
        )
        melt_pO2, _clamped = physical_melt_dissociation_pO2_bar(
            dissociation_fO2_log
        )

        def record(species_id, recomputed, label):
            key = (species_id, T_C, fO2_log, transport_pO2)
            emitted = pressures[species_id]
            if emitted != recomputed:
                mismatches.append(
                    f"{label} {key}: emitted={emitted!r} "
                    f"legacy={recomputed!r}"
                )
            compared[species_id] = compared.get(species_id, 0) + 1

        if "standard" in rails:
            for species, parent in standard_rail.items():
                if species not in pressures:
                    continue
                prov = provenance[species]
                row = metals[species]
                e = float(row.get("pO2_exponent", 0.0) or 0.0)
                p_ref = max(
                    1e-30, float(row.get("pO2_reference_bar", 1.0) or 1.0)
                )
                oxygen = min(
                    max(melt_pO2, MELT_DISSOCIATION_PO2_MIN_BAR),
                    MELT_DISSOCIATION_PO2_MAX_BAR,
                )
                legacy = (
                    float(prov["P_reference_Antoine_Pa"])
                    * float(prov["activity_factor"])
                    * (oxygen / p_ref) ** e
                )
                record(species, legacy, "standard_rail")

        if "liquid" in rails:
            for species, parent in liquid_rail.items():
                if species not in pressures:
                    continue
                prov = provenance[species]
                row = metals[species]["liquid_oxide_standard_reaction"]
                e = float(row.get("pO2_exponent", 0.0) or 0.0)
                p_ref = max(
                    1e-30, float(row.get("pO2_reference_bar", 1.0) or 1.0)
                )
                oxygen = min(
                    max(melt_pO2, MELT_DISSOCIATION_PO2_MIN_BAR),
                    MELT_DISSOCIATION_PO2_MAX_BAR,
                )
                legacy = (
                    float(prov["P_reference_Antoine_Pa"])
                    * float(prov["activity_factor"])
                    * (oxygen / p_ref) ** e
                )
                record(species, legacy, "liquid_rail")

        if "ellingham" in rails:
            from simulator.equilibrium import (
                _oxide_liquid_standard_log10_factor_per_oxide,
            )

            for species, parent in ellingham_rail.items():
                if species not in pressures:
                    continue
                prov = provenance[species]
                n_M, n_ox = ellingham_stoichiometry(species)
                oxide_activity = melt_oxide_activity(
                    parent, melt_mol, temperature_K=T_K
                )
                a_oxide = oxide_activity.equivalent_parent_activity(
                    n_ox / n_M
                )
                if T_K > BUILTIN_VAPOUR_CHANNEL_SWITCH_K:
                    # Above the d-207 vapour-channel boundary the
                    # melt-activity authority is OpenIMCC; only the activity
                    # source changes, the Ellingham algebra does not.
                    # Derivation: 2 M + O2 = 2 MO gives n_M = n_ox = 2, so
                    # root = (K * a_MO**2 / pO2)**0.5 = a_MO * sqrt(K / pO2),
                    # and root_new / root_legacy = a_MO,openimcc / a_MO,legacy
                    # at the same K and pO2. Measured on this melt at
                    # 2073.15 K: CaO -1.1436 dex (14x), MgO -1.2010 dex (16x).
                    # So the algebra is still checked exactly, using the
                    # activity the provider actually used.
                    high_t = diag["high_t_melt_activity"]
                    a_high_t = float(high_t["activities_by_oxide"][parent])
                    assert prov["melt_activity_authority"] == "openimcc"
                    assert math.isfinite(a_high_t) and a_high_t > 0.0
                    assert a_high_t != a_oxide, (
                        f"{parent} above the cap still equals the legacy "
                        "constant-gamma activity"
                    )
                    a_oxide = a_high_t
                dG = ellingham_delta_g_kj_per_mol_o2(species, T_K)
                K_decomp = math.exp(
                    dG * 1000.0 / (PROVIDER_GAS_CONSTANT * T_K)
                )
                segment = ellingham_segment_for_temperature(species, T_K)
                if any(
                    marker in segment.phase_basis
                    for marker in (f"{parent}(s)", f"{parent}(cr)")
                ):
                    K_decomp *= 10.0 ** (
                        n_ox
                        * _oxide_liquid_standard_log10_factor_per_oxide(
                            parent, T_K
                        )
                    )
                # Exact pre-migration numerator/root expression.
                numerator = K_decomp * (a_oxide ** n_ox) / melt_pO2
                legacy_root = numerator ** (1.0 / n_M)
                camg_denominators.add(melt_pO2)
                emitted_root = float(prov["raw_metal_activity_root"])
                if emitted_root != legacy_root:
                    mismatches.append(
                        f"ellingham_rail {(species, T_C, fO2_log)}: "
                        f"emitted_root={emitted_root!r} "
                        f"legacy_root={legacy_root!r}"
                    )
                compared[species] = compared.get(species, 0) + 1
                # Re-review fold: also compare the *emitted* pressure, not
                # only the intermediate root provenance field.  Ca/Mg ride
                # the gas_fugacity rail: P_eq = root * P_standard_Pa.
                rail_kind = prov["pressure_rail"]
                if rail_kind == "gas_fugacity":
                    legacy_final = legacy_root * float(prov["P_standard_Pa"])
                else:  # condensed_raoult_psat: capped Raoultian activity
                    legacy_final = min(legacy_root, 1.0) * float(
                        prov["P_reference_Antoine_Pa"]
                    )
                record(species, legacy_final, "ellingham_rail_final")

        if "sio" in rails:
            if "SiO" in pressures:
                prov = provenance["SiO"]
                row = oxides["SiO"]
                sio_ref = max(
                    1e-30,
                    float(
                        row.get("pO2_reference_bar", 1.0e-9) or 1.0e-9
                    ),
                )
                sio_sqrt_factors.add(math.sqrt(sio_ref / melt_pO2))
                legacy = (
                    float(prov["P_reference_Antoine_Pa"])
                    * float(prov["activity_factor"])
                    * math.sqrt(sio_ref / melt_pO2)
                )
                record("SiO", legacy, "sio_sqrt")

    all_rails = frozenset({"standard", "liquid", "ellingham", "sio"})
    for T_C in grid_T_C:
        for fO2_log in grid_fO2:
            for transport_pO2 in grid_transport:
                probe_point(T_C, fO2_log, transport_pO2, rails=all_rails)

    # The shared surface pO2 drives both SiO and Ca/Mg. Sweep its redox input
    # across the clamped-below edge, exact envelope edges, interior, and above.
    for fO2_log in (
        -45.0, -30.0, -25.0, -20.0, -15.0, -12.0,
        -9.0, -6.0, -3.0, 0.0, 2.0, 5.0,
    ):
        probe_point(
            1600.0,
            fO2_log,
            1.0e-9,
            rails=frozenset({"ellingham", "sio"}),
        )

    expected = (
        set(standard_rail) | set(liquid_rail) | set(ellingham_rail) | {"SiO"}
    )
    missing = sorted(expected - set(compared))
    assert not missing, f"species never probed: {missing}"
    low = {k: v for k, v in compared.items() if v < 10}
    assert not low, f"species with thin probe coverage: {low}"
    # Distinct-value gates: the widened population must actually span the
    # channel dimension, not re-sample the same point.
    assert len(sio_sqrt_factors) >= 8, (
        f"SiO sqrt mass action probed at only "
        f"{len(sio_sqrt_factors)} distinct factors"
    )
    assert len(camg_denominators) >= 10, (
        f"Ca/Mg Ellingham division probed at only "
        f"{len(camg_denominators)} distinct melt-pO2 denominators"
    )
    assert not mismatches, (
        f"{len(mismatches)} linear-rail bit-identity mismatches "
        f"(showing up to 10):\n" + "\n".join(mismatches[:10])
    )
