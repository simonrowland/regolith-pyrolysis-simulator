"""Shared engine-origin rules for solved oxygen-balance notices."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence

from scipy.optimize import brentq

from simulator.battery.enums import CellMaterial, Engine, NoticeKind
from simulator.battery.records import Located, Notice
from simulator.physical_constants import GAS_CONSTANT
from simulator.vacuum_oxygen_balance import (
    OxygenBalanceBracketBoundary,
    _OXYGEN_GAS_ALPHA,
    _OXYGEN_GAS_ALPHA_SOURCE,
    _VacuumOxygenBalance,
    _VacuumOxygenChannel,
)

# Battery callers still import the shared channel types from this module.
__all__ = [
    "OxygenBalanceBracketBoundary",
    "_OXYGEN_GAS_ALPHA",
    "_OXYGEN_GAS_ALPHA_SOURCE",
    "_VacuumOxygenBalance",
    "_VacuumOxygenChannel",
]

IMCC_ENGINES: frozenset[Engine] = frozenset({Engine.OPENIMCC})
OXYGEN_BALANCE_EFFUSION_ENGINES: frozenset[Engine] = frozenset(
    {
        Engine.OPENIMCC,
        Engine.INTERNAL_ANALYTICAL,
        Engine.VAPOROCK,
        Engine.ALPHAMELTS,
    }
)
OXYGEN_BALANCE_NOTICE_PREFIX = "fo2_oxygen_balance_effusion_solved:"
_MODELLED_REACTIVE_CELL = frozenset({CellMaterial.W, CellMaterial.MO})


def _cell_material_class(
    materials: Sequence[Located[CellMaterial]] | None,
) -> str:
    if not materials:
        return "unknown"
    values: list[CellMaterial] = []
    for material in materials:
        if not material.state.is_value or not isinstance(material.state.value, CellMaterial):
            return "unknown"
        values.append(material.state.value)
    if any(
        material in {
            CellMaterial.W,
            CellMaterial.MO,
            CellMaterial.TA,
            CellMaterial.NB,
            CellMaterial.C_GRAPHITE,
            CellMaterial.RE,
        }
        for material in values
    ):
        return "reactive"
    if all(material in {CellMaterial.PT, CellMaterial.IR} for material in values):
        return "inert"
    return "not_inert"


def _uniform_modelled_reactive_cell(
    materials: Sequence[Located[CellMaterial]] | None,
) -> str | None:
    """W or Mo when every typed entry is that same modelled reservoir metal."""

    if not materials:
        return None
    values: list[CellMaterial] = []
    for material in materials:
        if not material.state.is_value or not isinstance(material.state.value, CellMaterial):
            return None
        values.append(material.state.value)
    if not values:
        return None
    metal = values[0]
    if metal not in _MODELLED_REACTIVE_CELL:
        return None
    if any(item is not metal for item in values):
        return None
    return metal.value


def _cell_oxygen_class(
    materials: Sequence[Located[CellMaterial]] | None,
) -> tuple[str, str | None]:
    """Return material class and the modeled W/Mo oxygen reservoir, if any."""

    material_class = _cell_material_class(materials)
    modelled = (
        _uniform_modelled_reactive_cell(materials)
        if material_class == "reactive"
        else None
    )
    return material_class, modelled


def _net_evaporation_pressure_Pa(pressure_Pa: float, background_pressure_Pa: float) -> float:
    """HKL driving pressure; zero background preserves the vacuum expression."""
    return max(0.0, pressure_Pa - background_pressure_Pa)


class _ResiduePressures(dict[str, float]):
    """Equilibrium Pa with the FeO activity evaluated at this same trial pO2."""

    feo_activity: float | None = None


def _solve_vacuum_oxygen_balance(
    pressure_model: Callable[[float], Mapping[str, float]],
    channels: Sequence[_VacuumOxygenChannel],
    *,
    temperature_K: float,
    background_pressure_Pa: float = 0.0,
    bulk_oxygen_Pa: float = 0.0,
    bracket_log10_pO2_bar: tuple[float, float] = (-30.0, 0.0),
    on_accepted_evaluation: Callable[[float], None] | None = None,
) -> _VacuumOxygenBalance:
    """Solve an alpha-weighted, engine-supplied vacuum pressure model.

    Premise: in free evaporation, the outgoing oxygen atoms carried by gas
    channels must equal the oxygen removed with their parent oxides. For
    channel ``i`` the vacuum Hertz-Knudsen molar flux is
    ``J_i = alpha_i * p_i / sqrt(2*pi*M_i*R*T)``; the root is therefore
    ``sum_i (nO_i - dO_i) * alpha_i * p_i / sqrt(M_i) = 0``. Pressure-model
    inputs and outputs are Pa (the independent root coordinate is
    ``log10(pO2 / bar)``), ``M_i`` is kg/mol, and ``T`` is K. The omitted
    ``1/sqrt(2*pi*R*T)`` is common to every term and is restored when this
    function reports mol m^-2 s^-1 fluxes. With one channel, a nonzero
    oxygen difference cannot close at positive pressure; a zero difference
    makes that channel neutral and leaves no pO2 constraint. If every active
    alpha is multiplied by the same positive factor, it multiplies both
    sides equally and cancels from the root. Different channel alphas do not
    cancel and must be applied before solving.

    ``pressure_model`` must be the pressure law for the engine being evaluated.
    Channel alpha and provenance come from that evaluation's runtime catalog;
    oxygen-gas channels may carry an explicitly declared oxygen-gas alpha.
    Dormant/reporting-only channels are omitted by setting ``active=False``.
    """

    temperature = float(temperature_K)
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError("temperature_K must be finite and positive")
    if not math.isfinite(background_pressure_Pa) or background_pressure_Pa < 0.0:
        raise ValueError("background_pressure_Pa must be finite and nonnegative")
    low, high = bracket_log10_pO2_bar
    if not (math.isfinite(low) and math.isfinite(high) and low < high <= 0.0):
        raise ValueError("pO2 bracket must be finite, increasing, and at most 1 bar")

    active_channels: list[_VacuumOxygenChannel] = []
    seen: set[str] = set()
    strictly_monotone = False
    for channel in channels:
        if channel.species in seen:
            raise ValueError(f"duplicate oxygen-balance channel {channel.species!r}")
        seen.add(channel.species)
        if not channel.active:
            continue
        if not isinstance(channel.alpha_source, str) or not channel.alpha_source.strip():
            raise ValueError(f"alpha provenance is required for {channel.species!r}")
        values = (
            channel.molar_mass_kg_per_mol,
            channel.oxygen_atoms,
            channel.parent_oxygen_demand,
            channel.pO2_exponent,
            channel.alpha,
        )
        if not all(math.isfinite(float(value)) for value in values):
            raise ValueError(f"non-finite oxygen-channel data for {channel.species!r}")
        if channel.molar_mass_kg_per_mol <= 0.0:
            raise ValueError(f"molar mass must be positive for {channel.species!r}")
        if channel.oxygen_atoms < 0.0 or channel.parent_oxygen_demand < 0.0:
            raise ValueError(f"oxygen counts must be non-negative for {channel.species!r}")
        if channel.alpha < 0.0:
            raise ValueError(f"alpha must be non-negative for {channel.species!r}")
        if channel.alpha == 0.0:
            continue
        signed_weight = (
            channel.oxygen_atoms - channel.parent_oxygen_demand
        ) / math.sqrt(channel.molar_mass_kg_per_mol)
        slope_sign = signed_weight * channel.pO2_exponent
        if slope_sign < 0.0:
            raise ValueError(
                f"oxygen-balance flux is non-monotone for {channel.species!r}"
            )
        strictly_monotone = strictly_monotone or slope_sign > 0.0
        active_channels.append(channel)
    if not active_channels or not strictly_monotone:
        raise ValueError("oxygen-balance flux is not strictly monotone for active channels")

    def molar_flux(
        channel: _VacuumOxygenChannel, pressure: float, *, gross: bool = False,
    ) -> float:
        # Only the flux uses the bulk-partial ceiling. Keep equilibrium Peq
        # untouched for the power-law validation and thermodynamic root axis.
        # A gross flux subtracts no far-field pressure; the closure check uses
        # it for the sensitivity of the balance to the root.
        if gross:
            drive = pressure
        elif channel.species == "O2" and bulk_oxygen_Pa:
            # A carrier impurity opposes only O2 escape. Use signed drive
            # in trial evaluations so the balance can cross zero.
            drive = pressure - bulk_oxygen_Pa
        else:
            drive = (_net_evaporation_pressure_Pa(pressure, background_pressure_Pa)
                     if background_pressure_Pa else pressure)
        return channel.alpha * drive / math.sqrt(
            2.0 * math.pi * GAS_CONSTANT * temperature * channel.molar_mass_kg_per_mol
        )

    def evaluate(
        logp: float, model_pressures: Mapping[str, float] | None = None,
    ) -> tuple[float, dict[str, float], float]:
        if model_pressures is None:
            model_pressures = pressure_model(logp)
        if not isinstance(model_pressures, Mapping):
            raise ValueError("pressure model must return a species-to-Pa mapping")
        pressures: dict[str, float] = {}
        nets = []
        for channel in active_channels:
            try:
                pressure = float(model_pressures[channel.species])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"pressure model is missing a valid {channel.species!r} pressure"
                ) from exc
            if not math.isfinite(pressure) or pressure < 0.0:
                raise ValueError(
                    f"pressure model returned invalid {channel.species!r} pressure"
                )
            pressures[channel.species] = pressure
            flux = molar_flux(channel, pressure)
            # (nu_O(gas) - nu_O(parent)) * J gives mol O m^-2 s^-1.
            # Subtract before summing so congruent gas contributes exactly
            # zero even when it dwarfs the channels setting the root.
            nets.append((channel.oxygen_atoms - channel.parent_oxygen_demand) * flux)
        residual = math.fsum(nets)
        scale = math.fsum(map(abs, nets))
        # All nets vanish for purely congruent loss. The physical pO2=0
        # limit below still retains the neutral carriers.
        return residual, pressures, scale

    f_low = evaluate(low)[0]
    f_high = evaluate(high)[0]
    bracket_boundary: OxygenBalanceBracketBoundary | None = None
    closure_allowance = 0.0
    parent_channels = [channel for channel in active_channels if channel.parent_oxygen_demand > 0.0]
    zero_oxygen_boundary = background_pressure_Pa == bulk_oxygen_Pa == 0.0 and all(
        channel.oxygen_atoms >= channel.parent_oxygen_demand and channel.pO2_exponent >= 0.0
        and (channel.oxygen_atoms == channel.parent_oxygen_demand or channel.pO2_exponent > 0.0)
        for channel in parent_channels
    ) and all(
        channel.pO2_exponent > 0.0
        for channel in active_channels if channel.parent_oxygen_demand == 0.0
    )
    if zero_oxygen_boundary:
        # Without an oxygen supplier the root is pO2=0. Neutral oxide gases
        # retain their pressures; oxygen-consuming gases and free O/O2 vanish.
        # Validate every exponent at a finite anchor before taking the limit.
        root = low
    elif f_low == 0.0:
        root = low
        bracket_boundary = "lower"
    elif f_high == 0.0:
        root = high
        bracket_boundary = "upper"
    elif f_low > 0.0 and f_high > 0.0:
        # The residual is oxygen flux minus parent-oxygen demand and increases
        # with pO2. Positive values at both endpoints put the root below the
        # bracket (for example, a root at -40 gives positive residuals at -30
        # and 0), so only this same-sign case holds the lower floor.
        root = low
        bracket_boundary = "lower"
    elif f_low < 0.0 and f_high < 0.0:
        raise ValueError("vacuum oxygen balance has no root in the declared pO2 bracket")

    if bracket_boundary is not None or zero_oxygen_boundary:
        residual, pressures, scale = evaluate(root)
    else:
        # Brent limits error in log pO2. Near a background pressure the
        # net flux can need finer resolution. A jump still fails closure.
        for tolerance in (1.0e-12, 1.0e-15):
            root = brentq(
                lambda value: evaluate(value)[0],
                low,
                high,
                xtol=tolerance,
                rtol=tolerance,
                maxiter=200,
            )
            residual, pressures, scale = evaluate(root)
            # Gross oxygen terms vary as 10**(e*x), so their derivatives
            # are ln(10)*e*gross before subtracting the fixed background.
            # Allow a few ulps in Brent's x (spacing ~ eps*|x|), expressed
            # as a balance error in mol O m^-2 s^-1 like the net terms.
            sensitivity = math.fsum(
                abs(c.pO2_exponent * (c.oxygen_atoms - c.parent_oxygen_demand)
                    * molar_flux(c, pressures[c.species], gross=True))
                for c in active_channels
            )
            roundoff = 8 * math.ulp(1.0) * max(1.0, abs(root)) * math.log(10) * sensitivity
            closure_allowance = 1.0e-9 * scale + roundoff
            if abs(residual) <= closure_allowance:
                break
        else:
            raise ValueError(f"relative oxygen imbalance {abs(residual) / scale!r} exceeds closure bound")

    if bracket_boundary != "lower":
        probe_low = max(low, root - 0.1)
        probe_high = root + 0.1

        def probe(logp: float) -> dict[str, float]:
            trial = pressure_model(logp)
            checked = evaluate(logp, trial)[1]
            if isinstance(trial, _ResiduePressures) and checked.get("Fe", 0.0) > 0:
                # FeO(l) ⇌ Fe(g) + ½ O2(g), K = (p_Fe/p°) sqrt(pO2/p°) / a_FeO.
                # IA also varies intrinsic redox at each trial. At fixed T,
                # Δlog p_Fe = Δlog a_FeO − ½ Δlog pO2. Divide out the measured
                # activity only on these probe copies. A constant activity
                # cancels, and the root and flux still use the original Pa.
                activity = trial.feo_activity
                if activity is None or not math.isfinite(activity) or activity <= 0:
                    raise ValueError("invalid ferrous activity for Fe pressure law")
                checked["Fe"] /= activity
            return checked

        lower_pressures = probe(probe_low)
        upper_pressures = probe(probe_high)
        for channel in active_channels:
            pressure = pressures[channel.species]
            if pressure <= 1.0e-300:
                continue
            lower_pressure = lower_pressures[channel.species]
            upper_pressure = upper_pressures[channel.species]
            if lower_pressure <= 0.0 or upper_pressure <= 0.0:
                raise ValueError(
                    f"pressure law for {channel.species!r} is not positive around the root"
                )
            observed_exponent = (
                math.log10(upper_pressure) - math.log10(lower_pressure)
            ) / (probe_high - probe_low)
            if abs(observed_exponent - channel.pO2_exponent) > 1.0e-6:
                raise ValueError(
                    f"pressure law exponent mismatch for {channel.species!r}: "
                    f"declared {channel.pO2_exponent}, observed {observed_exponent}"
                )

    if on_accepted_evaluation is not None:
        on_accepted_evaluation(root)

    if zero_oxygen_boundary:
        residual, pressures, scale = evaluate(root, {
            channel.species: (
                0.0 if channel.pO2_exponent > 0.0 else pressures[channel.species]
            )
            for channel in active_channels
        })
    fluxes = {
        channel.species: molar_flux(channel, pressures[channel.species])
        for channel in active_channels
    }
    return _VacuumOxygenBalance(
        pO2_bar=0.0 if zero_oxygen_boundary else 10.0**root,
        bracket_boundary=bracket_boundary,
        pressures_Pa=pressures,
        channel_fluxes_mol_m2_s=fluxes,
        oxygen_atom_flux_mol_m2_s=math.fsum(
            c.oxygen_atoms * fluxes[c.species] for c in active_channels
        ),
        parent_oxygen_demand_flux_mol_m2_s=math.fsum(
            c.parent_oxygen_demand * fluxes[c.species] for c in active_channels
        ),
        relative_residual=abs(residual) / scale if scale else 0.0,
        closure_allowance_mol_m2_s=closure_allowance,
        alpha_sources={
            channel.species: channel.alpha_source for channel in active_channels
        },
    )


def has_own_engine_solved_oxygen_balance(
    engine: Engine | None,
    notices: Sequence[Notice],
) -> bool:
    return engine in OXYGEN_BALANCE_EFFUSION_ENGINES and any(
        notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        and notice.origin == f"engine:{engine.value}"
        and notice.reason.startswith(OXYGEN_BALANCE_NOTICE_PREFIX)
        for notice in notices
    )
