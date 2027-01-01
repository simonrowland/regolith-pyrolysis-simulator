"""Read-only query API over pressure-modified (sense-2) Ellingham data.

Diagnostic module for reading the Ellingham diagram at a temperature and pO2
operating point. Reuses the canonical JANAF linear ΔG(T) fits from
:mod:`simulator.chemistry.ellingham_thermo`, Antoine arithmetic from
:mod:`engines.antoine`, and the pO2 dissociation lever from
:mod:`engines.builtin.vapor_pressure` without mutating ledger, vapor authority,
or equilibrium paths.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from engines.antoine import _AntoineCoefficientRefusal
from simulator.chemistry.vapor_pressure_common import (
    EllinghamPressureRefusal,
    _physical_pO2_bar,
)
from simulator.chemistry.openvapour import (
    GasRowReferencePressureRefusal,
    evaluate_gas_row_Pa,
)
from simulator.chemistry.ellingham_thermo import (
    ELLINGHAM_METAL_PHASE_GAS,
    ELLINGHAM_THERMO,
    EllinghamFitSegment,
    ellingham_delta_g_kj_per_mol_o2,
    ellingham_fit_segments,
    ellingham_metal_phase_kind,
    ellingham_segment_for_temperature,
    ellingham_stoichiometry,
)
from simulator.chemistry.gas_rail_authority import (
    _gas_rail_block_is_authoritative,
)
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT_6SIG as GAS_CONSTANT_J_PER_MOL_K,
    PA_PER_BAR,
)
from simulator.yaml_cache import load_cached_safe_yaml

# Six-significant-figure R, same object as simulator.state.GAS_CONSTANT.
ELLINGHAM_STANDARD_PRESSURE_PA = PA_PER_BAR
logger = logging.getLogger(__name__)

# Same evaporation floor used by BuiltinVaporPressureProvider.
EVOLUTION_PRESSURE_FLOOR_PA = 1e-15

_DEFAULT_VAPOR_PRESSURES_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "vapor_pressures.yaml"
)


class _EllinghamZeroDivisionRefusal(EllinghamPressureRefusal, ZeroDivisionError):
    """Typed 0 K refusal remains catchable where the legacy formula divided by zero."""


def _evaluate_ellingham_legacy_gas_row_Pa(
    row: Mapping[str, Any],
    temperature_K: float,
    *,
    refusal_message: str,
    reference_pressure_policy: Literal["finite_float", "log10_pa_le_308"],
    **kwargs: Any,
):
    try:
        return evaluate_gas_row_Pa(
            row,
            temperature_K,
            reference_pressure_policy=reference_pressure_policy,
            **kwargs,
        )
    except GasRowReferencePressureRefusal as exc:
        if float(temperature_K) == 0.0:
            # The base Antoine path at 0 K with C=0 raised ZeroDivisionError;
            # keep the new typed temperature refusal catchable as that type.
            raise _EllinghamZeroDivisionRefusal(refusal_message) from exc
        # A negative T could previously return a finite garbage reference
        # (for example 100 Pa for A=2, B=C=0 at -1 K); refuse invalid T now.
        raise EllinghamPressureRefusal(refusal_message) from exc
    except _AntoineCoefficientRefusal as exc:
        raise EllinghamPressureRefusal(refusal_message) from exc


@dataclass(frozen=True)
class EvolutionRankEntry:
    species: str
    P_eff_Pa: float
    metal_activity: float | None = None


def _require_species(species: str) -> str:
    key = str(species)
    if key not in ELLINGHAM_THERMO:
        raise KeyError(f"unknown Ellingham species: {key}")
    return key


def dissociation_delta_g(species: str, temperature_K: float) -> float:
    """ΔG of the oxide-formation reaction per mol O₂ at ``temperature_K`` (kJ)."""

    return ellingham_delta_g_kj_per_mol_o2(
        _require_species(species),
        float(temperature_K),
    )


def _metallothermic_reductant_for_oxide(
    species: str,
    temperature_K: float,
) -> str | None:
    """Return the stronger Mg or Ca reductant for the oxide at this temperature."""
    target_dG = dissociation_delta_g(species, temperature_K)
    mg_dG = dissociation_delta_g("Mg", temperature_K)
    ca_dG = dissociation_delta_g("Ca", temperature_K)
    # Premise: all three formation values share a mol-O2 basis at the same T.
    # ΔΔG = target dG - reductant-oxide dG; >1 kJ/mol-O2 means the target oxide
    # is less stable by that margin. Equality (including identical lines) stays
    # on the less-reducible side, matching the prior strict comparisons.
    if target_dG > mg_dG + 1.0:
        return "Mg"
    if target_dG > ca_dG + 1.0:
        return "Ca"
    return None


def dissociation_equilibrium_constant(species: str, temperature_K: float) -> float:
    """K for the formation reaction, ``exp(ΔG·1000 / (R·T))``."""

    dG_kJ = dissociation_delta_g(species, temperature_K)
    T_K = float(temperature_K)
    return math.exp(dG_kJ * 1000.0 / (GAS_CONSTANT_J_PER_MOL_K * T_K))


def dissociation_pO2_threshold(
    species: str,
    temperature_K: float,
    *,
    a_oxide: float = 1.0,
) -> float:
    """pO₂ (bar) at which metal activity reaches unity for the parent oxide.

    Solves the same equilibrium used by the builtin vapor provider:
    ``a_M = (K · a_oxide^n_ox / pO2)^(1/n_M) = 1`` with ``a_oxide`` defaulting
    to unity (pure-oxide reference).
    """

    _require_species(species)
    _, n_ox = ellingham_stoichiometry(species)
    K = dissociation_equilibrium_constant(species, temperature_K)
    return K * (max(float(a_oxide), 0.0) ** n_ox)


def metal_activity_factor(
    species: str,
    temperature_K: float,
    pO2_bar: float,
    *,
    a_oxide: float = 1.0,
    clamp: bool = True,
) -> float:
    """Ellingham metal activity ``a_M`` at ``(T, pO2)`` with ``a_oxide``."""

    key = _require_species(species)
    T_K = float(temperature_K)
    segment = ellingham_segment_for_temperature(key, T_K)
    return _metal_activity_factor_from_segment(
        segment,
        T_K,
        pO2_bar,
        a_oxide=a_oxide,
        clamp=clamp,
    )


def _metal_activity_factor_from_segment(
    segment: EllinghamFitSegment,
    temperature_K: float,
    pO2_bar: float,
    *,
    a_oxide: float,
    clamp: bool,
) -> float:
    T_K = float(temperature_K)
    n_M, n_ox = segment.n_M, segment.n_ox
    dG_kJ = segment.delta_g_kJ_per_mol_O2(T_K)
    # Same operation order as dissociation_equilibrium_constant; hoisting the
    # already-selected segment removes lookup/validation only.
    K = math.exp(dG_kJ * 1000.0 / (GAS_CONSTANT_J_PER_MOL_K * T_K))
    pO2 = _physical_pO2_bar(pO2_bar)
    numerator = K * (max(float(a_oxide), 0.0) ** n_ox) / pO2
    if numerator <= 0.0:
        return 0.0
    root = numerator ** (1.0 / n_M)
    return min(root, 1.0) if clamp else root


def _load_default_vapor_pressure_data() -> dict[str, Any]:
    return load_cached_safe_yaml(_DEFAULT_VAPOR_PRESSURES_PATH.read_text())


def _resolve_vapor_pressure_data(
    vapor_pressure_data: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    if vapor_pressure_data is None:
        vapor_pressure_data = _load_default_vapor_pressure_data()
    return vapor_pressure_legacy_view(vapor_pressure_data)


def metal_saturation_pressure_Pa(
    species: str,
    temperature_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> float:
    """Pure-metal saturation pressure (Pa) from the catalog Antoine rail.

    This is *not* oxide-dissociation ``P_eff``. C7's Ca product is metal
    vapor; the metallothermic vapor term needs condensed-metal ``P_sat``.

    Fail-closed categories:
    (1) unknown metal, missing/corrupt Antoine: raise
        :class:`EllinghamPressureRefusal` (missing input — not a zero).
    (2) out-of-domain T with evaluable coefficients: compute.
    (3) catalog ``consumer_status=inactive``: return ``0.0`` (proven zero).
    """

    from engines.builtin.vapor_pressure import vapor_pressure_antoine_coefficients

    data = _resolve_vapor_pressure_data(vapor_pressure_data)
    metals = data.get("metals", {}) or {}
    if species not in metals:
        raise EllinghamPressureRefusal(
            f"species {species!r} not in metals catalog; refusing "
            f"P_sat=0.0 (unknown species is not proof of nonvolatility)"
        )
    sp_data = metals[species] or {}
    if str(sp_data.get("consumer_status", "")).lower() == "inactive":
        return 0.0
    antoine, _src = vapor_pressure_antoine_coefficients(
        sp_data, temperature_K=float(temperature_K)
    )
    evaluation = _evaluate_ellingham_legacy_gas_row_Pa(
        {"species": species, "antoine": antoine},
        temperature_K,
        refusal_message=(
            f"Antoine saturation pressure unavailable for {species!r} at "
            f"T_K={temperature_K!r}; refusing P_sat=0.0 (missing/corrupt "
            "Antoine is not proof of nonvolatility)"
        ),
        reference_pressure_policy="log10_pa_le_308",
        activity_callback=lambda: 1.0,
        oxygen_channels_bar={},
        reference_pressure_kind="antoine",
        species=species,
        nonfinite_field="P_sat_Pa",
    )
    return evaluation.pressure_Pa


def effective_equilibrium_pressure_Pa(
    species: str,
    temperature_K: float,
    pO2_bar: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    a_oxide: float = 1.0,
    vacuum_floor_bar: float = 1e-9,
    continuation: list[tuple[bool, tuple[float, float]]] | None = None,
) -> float:
    """Effective equilibrium pressure on the phase-correct E-08 rail (Pa).

    Declared catalog source reactions own the activity and oxygen terms.
    Rows without one retain their phase-correct Ellingham or fitted reaction
    rail; a pure-element saturation sidecar cannot replace a source reaction.
    """

    from engines.builtin.vapor_pressure import vapor_pressure_antoine_coefficients

    payload = vapor_pressure_data
    if payload is None:
        payload = _load_default_vapor_pressure_data()
    data = _resolve_vapor_pressure_data(payload)
    T_K = float(temperature_K)
    pO2 = _physical_pO2_bar(pO2_bar)
    a_ox = max(float(a_oxide), 0.0)
    oxygen_channels_bar = {
        "intrinsic_melt": pO2,
        "transport_headspace": pO2,
        "pO2": pO2,
    }

    from simulator.vapour_rail.catalog import compiled_catalog_for

    row = (data.get("metals", {}) or {}).get(species)
    if row is None:
        row = (data.get("oxide_vapors", {}) or {}).get(species, {}) or {}
    if str(row.get("consumer_status", "")).lower() == "inactive":
        return 0.0
    catalog_payload = getattr(payload, "catalog_payload", payload)
    reaction_evaluator = None
    if (
        catalog_payload.get("schema_version") == 2
        and (row.get("reference_pressure_model") or row.get("liquid_oxide_standard_reaction"))
    ):
        reaction_evaluator = compiled_catalog_for(catalog_payload).evaluator_for_hot_train(species)
    if reaction_evaluator is not None:
        if a_ox == 0.0:
            return 0.0
        evaluation = evaluate_gas_row_Pa(
            reaction_evaluator,
            T_K,
            activity_callback=lambda: a_ox,
            oxygen_channels_bar=oxygen_channels_bar,
            reference_pressure_kind="compiled_catalog",
        )
        if continuation is not None:
            # The float return used to drop this. Callers that flag
            # catalog_temperature_extrapolated read the same evaluation.
            low, high = reaction_evaluator.valid_temperature_K
            continuation.append(
                (bool(evaluation.out_of_range), (float(low), float(high)))
            )
        if evaluation.out_of_range:
            from simulator.engine_local_config import warn_once_with_summary

            warn_once_with_summary(
                'simulator.chemistry.ellingham_graph:'
                f'{species}:{evaluation.status}',
                f"{species} melt-source reaction: {evaluation.status}; "
                f"continued at {T_K:.6g} K using conservative continuation "
                "outside the certified range",
                stacklevel=2,
            )
        return evaluation.pressure_Pa
    if row.get("reference_pressure_model") or row.get("liquid_oxide_standard_reaction"):
        raise EllinghamPressureRefusal(
            f"{species!r} requires its catalog melt-source reaction; "
            "the legacy projection alone lacks source inputs"
        )

    metals = data.get("metals", {}) or {}
    if species in metals:
        sp_data = metals[species] or {}
        if species not in ELLINGHAM_THERMO:
            raise EllinghamPressureRefusal(
                f"species {species!r} lacks ELLINGHAM_THERMO; refusing "
                f"P_eff=0.0 (missing thermo is not proof of nonvolatility)"
            )
        fit_target = str(sp_data.get("fit_target", "") or "")
        if not math.isfinite(T_K):
            ellingham_metal_phase_kind(species, T_K)
        if fit_target == "standard_reaction_term" and not sp_data.get("antoine"):
            raise EllinghamPressureRefusal(
                f"{species!r} lacks a melt-source reaction evaluator; "
                "a pure-component sidecar is not a melt pressure"
            )
        metal_segment = (
            ellingham_segment_for_temperature(species, T_K)
            if fit_target != "standard_reaction_term"
            else None
        )
        metal_phase_kind = (
            ELLINGHAM_METAL_PHASE_GAS
            if metal_segment is not None
            and f"{species}(g)" in str(metal_segment.phase_basis)
            else None
        )
        gas_rail_rxn = sp_data.get("gas_rail_standard_reaction")
        gas_rail_authoritative = True
        if isinstance(gas_rail_rxn, Mapping):
            # A dormant TE liquid-oxide Pref must not select over JANAF
            # gas-metal Ellingham gas_fugacity (MC-5 Ca).
            gas_rail_authoritative = _gas_rail_block_is_authoritative(
                gas_rail_rxn
            )
        if (
            fit_target != "standard_reaction_term"
            and metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS
            and isinstance(gas_rail_rxn, Mapping)
            and gas_rail_rxn.get("antoine")
            and gas_rail_authoritative
        ):
            # Ca/Mg two-rail gas path: liquid-oxide standard reaction, not
            # solid-oxide Ellingham gas fugacity (pairing fix 2026-07-20).
            antoine_gas = gas_rail_rxn.get("antoine") or {}
            if not isinstance(antoine_gas, Mapping) or not antoine_gas:
                raise EllinghamPressureRefusal(
                    f"Antoine reference pressure unavailable for {species!r} "
                    f"gas-rail at T_K={T_K!r}; refusing P_eff=0.0"
                )
            evaluation = _evaluate_ellingham_legacy_gas_row_Pa(
                gas_rail_rxn,
                T_K,
                refusal_message=(
                    f"Antoine reference pressure unavailable for {species!r} "
                    f"gas-rail at T_K={T_K!r}; refusing P_eff=0.0"
                ),
                reference_pressure_policy="log10_pa_le_308",
                activity_callback=lambda: a_ox,
                oxygen_channels_bar=oxygen_channels_bar,
                reference_pressure_kind="antoine",
                reference_antoine=antoine_gas,
                oxygen_channel="pO2",
                species=species,
                nonfinite_field="P_eff_Pa",
            )
            return max(evaluation.pressure_Pa, 0.0)
        if (
            fit_target != "standard_reaction_term"
            and metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS
        ):
            # Gas-standard Ellingham roots are already fugacity ratios.
            # This rail must not depend on a condensed-phase Antoine block.
            assert metal_segment is not None
            a_M = _metal_activity_factor_from_segment(
                metal_segment,
                T_K,
                pO2,
                a_oxide=a_ox,
                clamp=False,
            )
            evaluation = evaluate_gas_row_Pa(
                sp_data,
                T_K,
                activity_callback=lambda: a_M,
                oxygen_channels_bar=oxygen_channels_bar,
                reference_pressure_kind="standard_pressure",
                reference_pressure_Pa=ELLINGHAM_STANDARD_PRESSURE_PA,
                activity_exponent=1.0,
                pO2_exponent=0.0,
                species=species,
                nonfinite_field="P_eff_Pa",
            )
            return evaluation.pressure_Pa
        antoine, _ = vapor_pressure_antoine_coefficients(sp_data, temperature_K=T_K)
        if not isinstance(antoine, Mapping) or not antoine:
            raise EllinghamPressureRefusal(
                f"Antoine reference pressure unavailable for {species!r} at "
                f"T_K={T_K!r}; refusing P_eff=0.0 (missing/corrupt "
                f"Antoine is not proof of nonvolatility)"
            )
        if fit_target == "standard_reaction_term":
            evaluation = _evaluate_ellingham_legacy_gas_row_Pa(
                sp_data,
                T_K,
                refusal_message=(
                    f"Antoine reference pressure unavailable for {species!r} "
                    f"at T_K={T_K!r}; refusing P_eff=0.0 "
                    "(missing/corrupt Antoine is not proof of nonvolatility)"
                ),
                reference_pressure_policy="log10_pa_le_308",
                activity_callback=lambda: a_ox,
                oxygen_channels_bar=oxygen_channels_bar,
                reference_pressure_kind="antoine",
                reference_antoine=antoine,
                oxygen_channel="pO2",
                species=species,
                nonfinite_field="P_eff_Pa",
            )
            return max(evaluation.pressure_Pa, 0.0)
        assert metal_segment is not None
        evaluation = _evaluate_ellingham_legacy_gas_row_Pa(
            sp_data,
            T_K,
            refusal_message=(
                f"Antoine reference pressure unavailable for {species!r} "
                f"at T_K={T_K!r}; refusing P_eff=0.0 "
                "(missing/corrupt Antoine is not proof of nonvolatility)"
            ),
            reference_pressure_policy="log10_pa_le_308",
            activity_callback=lambda: _metal_activity_factor_from_segment(
                metal_segment, T_K, pO2, a_oxide=a_ox, clamp=True
            ),
            oxygen_channels_bar=oxygen_channels_bar,
            reference_pressure_kind="antoine",
            reference_antoine=antoine,
            activity_exponent=1.0,
            pO2_exponent=0.0,
            species=species,
            nonfinite_field="P_eff_Pa",
        )
        return evaluation.pressure_Pa

    oxide_vapors = data.get("oxide_vapors", {}) or {}
    if species in oxide_vapors:
        row = oxide_vapors[species] or {}
        antoine = (row.get("antoine", {}) or {})
        if not isinstance(antoine, Mapping) or not antoine:
            raise EllinghamPressureRefusal(
                f"Antoine reference pressure unavailable for oxide vapor "
                f"{species!r} at T_K={T_K!r}; refusing P_eff=0.0"
            )
        refusal_message = (
            "Antoine reference pressure unavailable for oxide vapor "
            f"{species!r} at T_K={T_K!r}; refusing P_eff=0.0"
        )
        evaluation = _evaluate_ellingham_legacy_gas_row_Pa(
            row,
            T_K,
            refusal_message=refusal_message,
            reference_pressure_policy="log10_pa_le_308",
            activity_callback=lambda: a_ox,
            oxygen_channels_bar=oxygen_channels_bar,
            reference_pressure_kind="antoine",
            reference_antoine=antoine,
            oxygen_channel="pO2",
            sio_reference_fallback_bar=vacuum_floor_bar,
            species=species,
            nonfinite_field="P_eff_Pa",
        )
        return max(evaluation.pressure_Pa, 0.0)

    raise EllinghamPressureRefusal(
        f"species {species!r} not in metals/oxide_vapors catalog; refusing "
        f"P_eff=0.0 (unknown species is not proof of nonvolatility)"
    )


def evolves(
    species: str,
    temperature_K: float,
    pO2_bar: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    a_oxide: float = 1.0,
    vacuum_floor_bar: float = 1e-9,
) -> bool:
    """Whether ``species`` exceeds the builtin evaporation pressure floor."""

    P_eff = effective_equilibrium_pressure_Pa(
        species,
        temperature_K,
        pO2_bar,
        vapor_pressure_data=vapor_pressure_data,
        a_oxide=a_oxide,
        vacuum_floor_bar=vacuum_floor_bar,
    )
    return P_eff > EVOLUTION_PRESSURE_FLOOR_PA


def evolution_order(
    temperature_K: float,
    pO2_bar: float,
    species_list: Sequence[str],
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    a_oxide: float = 1.0,
    vacuum_floor_bar: float = 1e-9,
) -> tuple[EvolutionRankEntry, ...]:
    """Species ranked by descending ``P_eff`` at the operating point."""

    ranked: list[EvolutionRankEntry] = []
    for species in species_list:
        P_eff = effective_equilibrium_pressure_Pa(
            species,
            temperature_K,
            pO2_bar,
            vapor_pressure_data=vapor_pressure_data,
            a_oxide=a_oxide,
            vacuum_floor_bar=vacuum_floor_bar,
        )
        metal_activity = None
        if species in ELLINGHAM_THERMO:
            clamp_activity = (
                ellingham_metal_phase_kind(species, temperature_K)
                != ELLINGHAM_METAL_PHASE_GAS
            )
            metal_activity = metal_activity_factor(
                species,
                temperature_K,
                pO2_bar,
                a_oxide=a_oxide,
                clamp=clamp_activity,
            )
        ranked.append(
            EvolutionRankEntry(
                species=str(species),
                P_eff_Pa=P_eff,
                metal_activity=metal_activity,
            )
        )
    ranked.sort(key=lambda entry: (-entry.P_eff_Pa, entry.species))
    return tuple(ranked)


def crossover_temperature_C(species_a: str, species_b: str) -> float | None:
    """Sense-1 ladder crossover in °C where the two ΔG lines intersect.

    Returns ``None`` when the algebraic root falls outside the shared JANAF fit
    segment, matching :meth:`BuiltinMetallothermicStepProvider._crossover_temperature_C`.
    """

    for segment_a in ellingham_fit_segments(species_a):
        for segment_b in ellingham_fit_segments(species_b):
            low_K = max(segment_a.range_K[0], segment_b.range_K[0])
            high_K = min(segment_a.range_K[1], segment_b.range_K[1])
            if low_K > high_K:
                continue
            dS_delta = (
                segment_a.dS_f_kJ_per_mol_K_per_mol_O2
                - segment_b.dS_f_kJ_per_mol_K_per_mol_O2
            )
            if abs(dS_delta) < 1e-15:
                continue
            root_K = (
                segment_a.dH_f_kJ_per_mol_O2 - segment_b.dH_f_kJ_per_mol_O2
            ) / dS_delta
            if low_K <= root_K <= high_K:
                return root_K - CELSIUS_TO_KELVIN_OFFSET
    return None


def crossover_temperature(
    species_a: str,
    species_b: str,
) -> float | None:
    """Alias for :func:`crossover_temperature_C` (returns °C)."""

    return crossover_temperature_C(species_a, species_b)


def to_chart_data(
    species_list: Sequence[str] | None = None,
    *,
    T_min_K: float = 1100.0,
    T_max_K: float = 2200.0,
    T_step_K: float = 25.0,
) -> dict[str, list[dict[str, float]]]:
    """ΔG-vs-T polylines as plain data for plotting or export."""

    species = tuple(species_list or ELLINGHAM_THERMO.keys())
    chart: dict[str, list[dict[str, float]]] = {}
    T = float(T_min_K)
    T_end = float(T_max_K)
    step = float(T_step_K)
    if step <= 0.0:
        raise ValueError("T_step_K must be positive")
    while T <= T_end + 1e-9:
        for name in species:
            chart.setdefault(name, []).append(
                {
                    "temperature_K": T,
                    "temperature_C": T - CELSIUS_TO_KELVIN_OFFSET,
                    "delta_g_kJ_per_mol_O2": dissociation_delta_g(name, T),
                }
            )
        T += step
    return chart
