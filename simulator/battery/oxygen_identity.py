"""Canonical printed-oxygen identity and gas-mixture evidence helpers.

Migration, prediction-identity construction, and comparison all use this
conversion, so one printed log becomes one ``identity.fO2_Pa``. Comparison
does not convert again: it checks exact equality of states this function
built. A sibling that writes a resolved log into a comparison identity
imports this module. It is a leaf: it does not import the migrator or the
scorer.

Printed gas descriptions and their evaluation temperature are interpreted
here as part of the same oxygen identity domain. The row retains the
printed log. Engine commands use bar and comparison identities retain the
exact pascal conversion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Mapping, Sequence

from simulator.battery.decimal_tokens import decimal_token as _dec_str
from simulator.battery.enums import ValueKind
from simulator.battery.records import Located, Value
from simulator.physical_constants import BAR_PA_DECIMAL

# 1 bar = 1e5 Pa exactly. An atmosphere frame passes 101325 Pa instead.
BAR_PA = BAR_PA_DECIMAL


def log10_fo2_to_pa(
    log10_fO2: Decimal, reference_pressure_pa: Decimal = BAR_PA
) -> Decimal:
    """log10 fO2 (bar) -> Pa = 10^x × 1e5.

    An atm frame uses 101325 Pa instead of 1e5. Callers pass that reference.
    Unit check: 10^x is dimensionless, so 10^x × Pa is Pa.
    Sanity: log10 fO2 = -9.56 (bar) -> 2.754e-5 Pa
    (1e5 × 10^-9.56 = 0.00002754228703338166448631210659 Pa).
    """

    return reference_pressure_pa * (Decimal(10) ** log10_fO2)


_ATM_BAR = Decimal("1.01325")

# Dry-air O2 is 20.946% by volume (IUPAC Gold Book, "composition of pure air",
# doi:10.1351/goldbook.C01214). The U.S. Standard Atmosphere 1976 table gives
# 20.9476%: 0.0016 percentage points higher, i.e. log10(0.209476/0.20946)
# = +3.3e-5 dex, below the precision of every four-place pin here. For
# ideal gases that volume fraction equals the mole fraction: log10(0.20946) is
# -0.67890 at 1 bar total, and log10(0.20946 × 1.01325) is -0.67318 at 1 atm
# total (both to five decimal places). Versus 0.2095, the delta is
# log10(0.20946 / 0.2095) = -0.00008293 dex (~1e-4), below the precision of
# every printed four-place pin except when rounding flips its fourth place;
# these anchors change from -0.6788/-0.6731 to -0.6789/-0.6732.
_AIR_O2_MOLE_FRACTION = Decimal("0.20946")


def _oxygen_pressure_point(located: object) -> Decimal | None:
    if not isinstance(located, Located) or not located.state.is_value:
        return None
    raw = located.state.value
    if isinstance(raw, Value):
        if raw.kind is not ValueKind.POINT or raw.point is None:
            return None
        raw = raw.point
    if isinstance(raw, Decimal) and raw.is_finite():
        return raw
    return None


def _printed_oxygen_input(observation: object) -> tuple[Decimal, Decimal] | None:
    """Return (log10 bar, exact Pa) for a printed point, without rounding through float."""
    conditions = getattr(observation, "point_conditions", None) or {}
    located = conditions.get("fO2_log")
    log = _oxygen_pressure_point(located)
    if log is None or located.inference is not None:
        return None
    # For x = log10(f/P0), log10(f/bar) = x + log10(P0/bar).
    # Only non-bar logs carry P0. Compute Pa directly from x so a rounded
    # or conflicting comparison pressure can never select the command.
    reference = _oxygen_pressure_point(conditions.get("fO2_log_reference_Pa"))
    if reference is None:
        return log, log10_fo2_to_pa(log)
    return log + (reference / BAR_PA).log10(), log10_fo2_to_pa(log, reference)


def _gas_mixture_evaluation_temperature(
    stated_temperature: Located[Any] | None,
    run_temperature_K: Decimal | None,
) -> tuple[Decimal | None, str | None, str | None]:
    """Use the source's gas-fO2 temperature, or visibly fall back to run T."""

    if stated_temperature is None:
        if (
            run_temperature_K is None
            or not run_temperature_K.is_finite()
            or run_temperature_K <= 0
        ):
            return None, None, None
        return (
            run_temperature_K,
            "source does not state the gas-fO2 evaluation temperature; "
            f"run temperature {_dec_str(run_temperature_K)} K used "
            "for the gas-mixture check",
            None,
        )

    if not isinstance(stated_temperature, Located) or not stated_temperature.state.is_value:
        reason = (
            stated_temperature.state.reason
            if isinstance(stated_temperature, Located)
            else "malformed temperature evidence"
        )
        return (
            None,
            None,
            "gas_mix_fo2_band_unavailable: source gas-fO2 evaluation "
            f"temperature is not a point: {reason or 'unknown'}",
        )

    raw = stated_temperature.state.value
    temperature = (
        raw.point
        if isinstance(raw, Value) and raw.kind is ValueKind.POINT
        else raw if isinstance(raw, Decimal) else None
    )
    if (
        temperature is None
        or not temperature.is_finite()
        or temperature <= 0
    ):
        return (
            None,
            None,
            "gas_mix_fo2_band_unavailable: source gas-fO2 evaluation "
            "temperature must be a positive finite point",
        )
    return temperature, None, None


def _atmosphere_kind(
    as_printed: str,
) -> tuple[str, Decimal, Decimal | None] | None:
    """Recognise only explicitly printed air or pure oxygen atmospheres."""

    text = as_printed.strip().casefold().replace("₂", "2")
    compact = re.sub(r"\s+", " ", text)
    air = re.fullmatch(r"(?:dry )?air(?: at 1(?:\.0+)? (atm|bar))?", compact)
    if air is not None:
        unit = air.group(1)
        total_pressure_bar = (
            _ATM_BAR if unit == "atm" else Decimal(1) if unit == "bar" else None
        )
        return "air", _AIR_O2_MOLE_FRACTION, total_pressure_bar
    oxygen = re.fullmatch(
        r"(?:pure )?(?:o2|oxygen)(?: at 1(?:\.0+)? (atm|bar))?", compact
    )
    if oxygen is not None:
        unit = oxygen.group(1)
        total_pressure_bar = (
            _ATM_BAR if unit == "atm" else Decimal(1) if unit == "bar" else None
        )
        return "pure O2", Decimal(1), total_pressure_bar
    if re.fullmatch(
        r"o2\s+\d+(?:\.\d+)?\s*[×x]\s*\d+(?:\.\d+)?\s*sccm",
        compact,
    ):
        return "pure O2", Decimal(1), None
    return None


# ``CO/CO2 = 10`` puts CO on top. ``CO2/CO = 10`` puts CO2 on top.
# ``_printed_sccm_gas_mixture`` is a different grammar (colon ratios and
# SCCM flows) and is the migration admission gate. Extending that gate
# would reclassify extracts, so this prose reader stays separate and is
# the only parser of this print.
_PROSE_GAS_RATIO = re.compile(
    r"(?:(?:ar|n2|he)(?: carrier)?[ ,;:+-]+)?"
    r"(?:(?:h2o?|co2?)[/-](?:h2o?|co2?) (?:gas mixture|mixed gas);\s*)?"
    r"(?:p_)?(h2o?|co2?)\s*/\s*(?:p_)?(h2o?|co2?)\s*=\s*"
    r"(\d*\.\d+|\d+)(?: \(table \d+ ratio\))?"
    r"(?:[ ,;]+(?:in )?(?:ar|n2|he)(?: carrier)?)?",
    re.IGNORECASE,
)
_PROSE_GRAPHITE_CO = re.compile(
    r"(?:co\s*[-–—]\s*c|c\s*[-–—]\s*co)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PrintedRedoxAtmosphere:
    """One decision for the printed atmosphere labels on a valence row.

    ``absent`` and ``air`` keep the DP-010 air default. ``gas_couple`` is a
    printed hydrogen or carbon oxide ratio (left-hand gas carries ``species_mol``'s
    first amount). ``graphite_co`` is printed CO–C with no pressure.
    ``unresolved`` is any other controlled atmosphere, or two couples that
    disagree. Callers must not replace ``unresolved`` with ambient air.
    """

    kind: str
    text: str = ""
    species_mol: tuple[tuple[str, Decimal], ...] = ()


def classify_printed_redox_atmosphere(text: str) -> PrintedRedoxAtmosphere:
    """Read one atmosphere label. Air reuses ``_atmosphere_kind``."""

    compact = re.sub(r"\s+", " ", text.strip())
    if not compact:
        return PrintedRedoxAtmosphere("absent", "")
    kind = _atmosphere_kind(compact)
    if kind is not None and kind[0] == "air":
        return PrintedRedoxAtmosphere("air", compact)
    ratio = _PROSE_GAS_RATIO.fullmatch(compact)
    if ratio is not None:
        left, right, amount = ratio.groups()
        left, right = left.upper(), right.upper()
        if {left, right} in ({"H2", "H2O"}, {"CO", "CO2"}):
            parsed_amount = Decimal(amount)
            if parsed_amount > 0:
                return PrintedRedoxAtmosphere(
                    "gas_couple",
                    compact,
                    ((left, parsed_amount), (right, Decimal(1))),
                )
    if _PROSE_GRAPHITE_CO.fullmatch(compact) is not None:
        return PrintedRedoxAtmosphere("graphite_co", compact)
    return PrintedRedoxAtmosphere("unresolved", compact)


def valence_printed_atmosphere_labels(
    point_conditions: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Run atmosphere labels and the located run gas mixture."""

    if not point_conditions:
        return ()
    labels: list[str] = []
    for key in ("atmosphere", "atmosphere_as_printed", "gas_mix"):
        located = point_conditions.get(key)
        value = None
        if isinstance(located, Located):
            state = located.state
            if state.is_value:
                value = state.value
        elif isinstance(located, str):
            value = located
        if isinstance(value, str):
            text = value.strip()
            if text:
                labels.append(text)
    return tuple(labels)


def resolve_printed_redox_atmospheres(
    labels: tuple[str, ...],
) -> PrintedRedoxAtmosphere:
    """Collapse every printed label to one atmosphere decision.

    A blank row is ``absent``. Every label that is air is ``air``. One
    gas ratio or CO–C label is that couple, even if another label
    says air. Any other controlled text, or two couples that name
    different ratios, is ``unresolved``.
    """

    if not labels:
        return PrintedRedoxAtmosphere("absent")
    parsed = tuple(classify_printed_redox_atmosphere(label) for label in labels)
    if any(item.kind == "unresolved" for item in parsed):
        text = next(item.text for item in parsed if item.kind == "unresolved")
        return PrintedRedoxAtmosphere("unresolved", text)
    couples = tuple(
        item for item in parsed if item.kind in {"gas_couple", "graphite_co"}
    )
    if not couples:
        return parsed[0]
    first = couples[0]
    for other in couples[1:]:
        if first.kind != other.kind:
            return PrintedRedoxAtmosphere("unresolved", first.text)
        if first.kind == "gas_couple":
            # Compare the same named gases exactly, including reciprocal labels.
            (left, a), (right, b) = first.species_mol
            amounts = dict(other.species_mol)
            if left not in amounts or (
                Fraction(a) * Fraction(amounts[right]) != Fraction(b) * Fraction(amounts[left])
            ):
                return PrintedRedoxAtmosphere("unresolved", first.text)
    return first


def _last_printed_digit(value: Decimal) -> Decimal:
    return Decimal(1).scaleb(value.as_tuple().exponent)


def _display_fo2_dex(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.0001")), "+.4f")


def _row_printed_atmospheres(
    raw_item: object, experiment_atmospheres: Sequence[str]
) -> tuple[str, ...]:
    """A run's explicit gas label narrows its experiment-set evidence."""

    if isinstance(raw_item, Mapping):
        values = raw_item.get("values")
        containers = (raw_item, values) if isinstance(values, Mapping) else (raw_item,)
        for container in containers:
            for key in (
                "gas_mix_as_printed",
                "atmosphere_as_printed",
                "gas_mixture_as_printed",
            ):
                value = container.get(key)
                if isinstance(value, Mapping):
                    state = value.get("state")
                    value = state.get("value") if isinstance(state, Mapping) else None
                if isinstance(value, str) and value.strip():
                    return (value.strip(),)
    return tuple(experiment_atmospheres)


def _printed_sccm_gas_mixture(
    as_printed: str,
) -> tuple[dict[str, Decimal], dict[str, float]] | None:
    """Parse printed flow/ratio gas mixtures to normalized mole fractions."""

    normalized = as_printed.replace("₂", "2").replace("₀", "0")
    ratio = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(CO2|CO|H2O|H2)\s*:\s*"
        r"(\d+(?:\.\d+)?)\s*(CO2|CO|H2O|H2)\s*",
        normalized,
        re.IGNORECASE,
    )
    if ratio is not None:
        first_amount, first_species, second_amount, second_species = ratio.groups()
        if first_species.upper() == second_species.upper():
            return None
        amounts = {
            first_species.upper(): Decimal(first_amount),
            second_species.upper(): Decimal(second_amount),
        }
        total = sum(amounts.values())
        if total <= 0:
            return None
        # Volume ratio at common T/P is mole ratio. Normalizing the total to
        # one mole makes the WGS inputs dimensionless mole fractions.
        return (
            {name: amount / total for name, amount in amounts.items()},
            {name: 0.0 for name in amounts},
        )
    flow_ratio = re.fullmatch(
        r"\s*(CO2|CO|H2O|H2)\s*:\s*(CO2|CO|H2O|H2)\s*:\s*(N2|AR)\s*=\s*"
        r"(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*:\s*"
        r"(\d+(?:\.\d+)?)\s*(?:c\.c\.s/min)?\s*",
        normalized,
        re.IGNORECASE,
    )
    if flow_ratio is not None:
        first_species, second_species, inert_species, *raw_amounts = flow_ratio.groups()
        first_species, second_species, inert_species = (
            first_species.upper(), second_species.upper(), inert_species.upper()
        )
        if first_species == second_species:
            return None
        amounts = tuple(Decimal(value) for value in raw_amounts)
        if any(amount < 0 for amount in amounts) or sum(amounts) <= 0:
            return None
        total = sum(amounts)
        # c.c.s/min is a volumetric-flow unit; common T/P makes its ratios
        # proportional molar flows. N2 is normalized with the whole feed and
        # remains in the total pressure while contributing no reactive atoms.
        # Its dilution effect cancels only when dissociation is negligible;
        # CO2/H2O dissociation has Δn=1/2 and responds to partial pressure.
        return (
            dict(zip((first_species, second_species, inert_species), (amount / total for amount in amounts))),
            {name: 0.0 for name in (first_species, second_species, inert_species)},
        )
    pieces = normalized.split("+")
    species_mol: dict[str, Decimal] = {}
    relative_precision: dict[str, float] = {}
    component = re.compile(
        r"^\s*(CO2|CO|O2|H2O|H2|N2|AR)\s+(\d+(?:\.\d+)?)\s*[×x]\s*"
        r"(\d+(?:\.\d+)?)\s*SCCM\s*$",
        re.IGNORECASE,
    )
    for piece in pieces:
        match = component.fullmatch(piece)
        if match is None:
            return None
        species = match.group(1).upper()
        fraction = Decimal(match.group(2))
        flow = Decimal(match.group(3))
        if species in species_mol or fraction <= 0 or flow <= 0:
            return None
        species_mol[species] = fraction * flow
        # The printed percent and SCCM value both contribute to this component
        # flow's absolute last-digit uncertainty.
        relative_precision[species] = float(
            _last_printed_digit(fraction) / fraction
            + _last_printed_digit(flow) / flow
        )
    if len(species_mol) < 2:
        return None
    total = sum(species_mol.values())
    return (
        {name: amount / total for name, amount in species_mol.items()},
        relative_precision,
    )
