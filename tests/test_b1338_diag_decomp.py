"""Temporary b-1338 diagnostic. Both tests fail on purpose.

The failure text is the measurement. This file is not a pin. It is safe to
copy onto a commit that does not have the nested surface balance: every
simulator symbol is resolved inside the test, and a missing record is
reported instead of raising ImportError.

Units in the decomposition text: T in C, pressures in Pa, B and S in mol/s,
K and C in mol/(s Pa), q and q0 in mol/s. q0 = K * P_eq_ref (no backpressure,
batch pO2). psink is the law sink: the species-record sink on the duct path,
and 0 on the carrier path (p = P q / S). Snapshot hour is melt.hour + 1
because the hour counter increments after evaporation.

The 950 C C0 inlet pin is not one of these cases. The functions
e61286f45f changes are not on that test's call path before the inlet
assert, so this file does not rerun it and does not repin it.

When the capture holds ``closed_form_terms``, K, C, p_sink, P_eq and
the oxygen partial are the nested solve's own values. The identity
then compares that product with the committed q. ``q_inner`` is the
flow the closed form committed. A miss against q_inner is
``identity_open_on_solve_terms``. A miss only against the committed q
is the parent-inventory depletion factor when
``committed/inner`` matches that factor to 1e-9. The factor is the
power series for the mean of exp(-k t) over one hour, not the
solver's expm1. Without those terms the line still rebuilds K and C
from the partial map.
"""

from __future__ import annotations

import hashlib
import json
import math
import re

import pytest

# Pre-b-1338 campaign pins. The obtained/pin ratio uses these, not the
# provisional repins on this branch.
_HEAD_OLD_KG_HR = 0.06423669542196676
_LUNAR_OLD_SIO_KG = 7.73192177231e-06
_MARS_OLD_SIO_KG = 1.04863654893e-05
_HEAD_SPECIES = ("Na", "K", "Fe")
_KNOWN_SPECIES = frozenset(
    {
        "Al",
        "AlO",
        "Ca",
        "CaO_gas",
        "Cr",
        "CrO",
        "CrO2",
        "Fe",
        "FeO",
        "K",
        "K2",
        "K2O",
        "K2O_gas",
        "Mg",
        "MgO_gas",
        "Mn",
        "Na",
        "Na2",
        "Na2O",
        "Na2O_gas",
        "O2",
        "P2",
        "PO",
        "PO2",
        "Si",
        "SiO",
        "SiO2",
        "SiO2_gas",
        "Ti",
        "TiO",
        "TiO2_gas",
    }
)
_SPECIES_PARENT = re.compile(r"species", re.IGNORECASE)
_SEGMENT_KEY = re.compile(
    r"^(?:stage[_-]?\d+[a-z]?|.*segment.*|pipe(?:[_-].+)?)$",
    re.IGNORECASE,
)
_MESSAGE_LIMIT = 60000


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _float_map(value):
    if not isinstance(value, dict):
        return {}
    mapped = {}
    for key, item in value.items():
        number = _num(item)
        if number is not None:
            mapped[str(key)] = number
    return mapped


def _term_number(value):
    """Like ``_num``, but keeps infinity. Closed-form C or K can be inf."""

    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return None
    return number


def _term_map(value):
    if not isinstance(value, dict):
        return {}
    mapped = {}
    for species, term in value.items():
        if not isinstance(term, dict):
            continue
        fields = {}
        for key, item in term.items():
            number = _term_number(item)
            if number is not None:
                fields[str(key)] = number
        mapped[str(species)] = fields
    return mapped


def _g(value):
    if value is None:
        return "unmeasured"
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "unmeasured"
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return format(float(value), ".8g")


def _full(value):
    number = _num(value)
    if number is None:
        return "unmeasured"
    return format(number, ".16g")


def _fail_on_purpose(text):
    if len(text) > _MESSAGE_LIMIT:
        text = text[: _MESSAGE_LIMIT - 12] + "\nTRUNCATED"
    pytest.fail(text, pytrace=False)


def _k_mol_s_pa(record, total_p, area, film):
    """K = A / ((r_interface + r_melt + r_gas * P / P_film) * M)."""

    r_interface = record.get("r_interface")
    r_melt = record.get("r_melt")
    r_gas_ref = record.get("r_gas")
    molar = record.get("molar_mass_kg_mol")
    if None in (r_interface, r_melt, r_gas_ref, molar, area, total_p):
        return None
    if min(r_interface, r_melt, r_gas_ref, area) < 0.0 or molar <= 0.0 or total_p < 0.0:
        return None
    if r_gas_ref > 0.0:
        if film is None or film <= 0.0:
            return None
        r_gas = r_gas_ref * total_p / film
    else:
        r_gas = 0.0
    resistance = r_interface + r_melt + r_gas
    if resistance < 0.0 or not math.isfinite(resistance):
        return None
    if resistance == 0.0:
        return math.inf if area > 0.0 else 0.0
    if area == 0.0:
        return 0.0
    return area / (resistance * molar)


def _p_eq(record, p_o2):
    """P_eq = P_eq_ref * (pO2 / p_ref)^e, with the solver's vacuum fallback."""

    p_ref = record.get("p_eq_ref_Pa")
    exponent = record.get("p_o2_exponent")
    reference = record.get("p_o2_ref_Pa")
    if p_ref is None or exponent is None:
        return None
    equilibrium = max(0.0, p_ref)
    if (
        exponent == 0.0
        or reference is None
        or reference <= 0.0
        or p_o2 is None
        or p_o2 <= 0.0
    ):
        return equilibrium
    try:
        scaled = equilibrium * (p_o2 / reference) ** exponent
    except (OverflowError, ValueError, ZeroDivisionError):
        return None
    if not math.isfinite(scaled) or scaled < 0.0:
        return None
    return scaled


def _freeze(sim, flux):
    diagnostic = getattr(sim, "_surface_backpressure_diagnostic", None)
    diagnostic = dict(diagnostic) if isinstance(diagnostic, dict) else {}
    records = []
    raw_records = getattr(sim, "_surface_equilibrium_species_records", None) or ()
    for record in raw_records:
        if not isinstance(record, dict) or not record.get("species"):
            continue
        records.append(
            {
                "species": str(record.get("species")),
                "sink_Pa": _num(record.get("sink_Pa")),
                "p_eq_ref_Pa": _num(record.get("p_eq_ref_Pa")),
                "p_o2_exponent": _num(record.get("p_o2_exponent")),
                "p_o2_ref_Pa": _num(record.get("p_o2_ref_Pa")),
                "r_interface": _num(record.get("r_interface")),
                "r_melt": _num(record.get("r_melt")),
                "r_gas": _num(record.get("r_gas")),
                "molar_mass_kg_mol": _num(record.get("molar_mass_kg_mol")),
                "nu_o2": _num(record.get("nu_o2")),
            }
        )
    melt = getattr(sim, "melt", None)
    raw_hour = getattr(melt, "hour", None)
    try:
        snap_hour = int(raw_hour) + 1
    except (TypeError, ValueError):
        snap_hour = None
    context = getattr(sim, "_langmuir_flux_closure_context", None)
    film = None
    if isinstance(context, dict):
        film = _num(context.get("film_pressure_Pa"))
    rates = _float_map(getattr(flux, "species_kg_hr", None))
    p_mbar = _num(getattr(melt, "p_total_mbar", None))
    closed_terms = _term_map(diagnostic.get("closed_form_terms"))
    draws, debit_floor = _supply_draws(sim, records, closed_terms)
    melt_kg = {}
    ledger = getattr(sim, "atom_ledger", None)
    reader = getattr(ledger, "kg_by_account", None)
    if callable(reader):
        melt_kg = _float_map(reader("process.cleaned_melt"))
    return {
        "records": records,
        "partials": _float_map(diagnostic.get("partial_pressures_Pa")),
        "conductance": _float_map(diagnostic.get("conductance_mol_s_Pa")),
        "balance_kg_hr": _float_map(diagnostic.get("balance_flux_kg_hr")),
        "regime": diagnostic.get("regime"),
        "carrier_mol_s": _num(diagnostic.get("carrier_molar_flow_mol_s")),
        "carrier_gas": diagnostic.get("carrier_gas"),
        "carrier_partial_Pa": _num(diagnostic.get("carrier_partial_pressure_Pa")),
        "T_C": _num(getattr(melt, "temperature_C", None)),
        "Pcover_Pa": None if p_mbar is None else p_mbar * 100.0,
        "area_m2": _num(getattr(melt, "melt_surface_area_m2", None)),
        "film_Pa": film,
        "snap_hour": snap_hour,
        "rates_kg_hr": rates,
        "iterations": diagnostic.get("iterations"),
        "residual_Pa": _num(diagnostic.get("residual_Pa")),
        "status": diagnostic.get("status"),
        "closed_form_terms": closed_terms,
        "draws": draws,
        "melt_kg": melt_kg,
        "debit_floor_kg_hr": debit_floor,
        "host_supply_kg_hr": _float_map(
            getattr(sim, "_wall_supply_computed_kg_hr", None)
        ),
        "published_kg_hr": _float_map(
            getattr(flux, "published_species_kg_hr", None)
        ),
    }


def _install(monkeypatch, surfaces, steps):
    try:
        from simulator.core import PyrolysisSimulator
    except ImportError as exc:
        return f"unmeasured: PyrolysisSimulator import {type(exc).__name__}: {exc}"

    surface = getattr(PyrolysisSimulator, "_calculate_surface_closed_evaporation", None)
    step = getattr(PyrolysisSimulator, "step", None)
    if surface is not None:

        def _wrapped_surface(self, *args, **kwargs):
            flux = surface(self, *args, **kwargs)
            try:
                surfaces.append(_freeze(self, flux))
            except Exception as exc:  # diagnostic must not hide the campaign
                surfaces.append({"capture_error": f"{type(exc).__name__}: {exc}"})
            return flux

        monkeypatch.setattr(
            PyrolysisSimulator,
            "_calculate_surface_closed_evaporation",
            _wrapped_surface,
        )
    if step is not None:

        def _wrapped_step(self, *args, **kwargs):
            before_sio2 = None
            ledger = getattr(self, "atom_ledger", None)
            reader = getattr(ledger, "kg_by_account", None)
            if callable(reader):
                before_sio2 = _num(reader("process.cleaned_melt").get("SiO2"))
            snapshot = step(self, *args, **kwargs)
            try:
                flux = getattr(snapshot, "evap_flux", None)
                rates = _float_map(getattr(flux, "species_kg_hr", None))
                after_sio2 = None
                parent_eq = None
                if callable(reader):
                    after_sio2 = _num(reader("process.cleaned_melt").get("SiO2"))
                if before_sio2 is not None and after_sio2 is not None:
                    try:
                        from simulator.accounting.formulas import (
                            resolve_species_formula,
                        )

                        registry = getattr(self, "species_formula_registry", None)
                        m_sio = resolve_species_formula(
                            "SiO", registry
                        ).molar_mass_kg_per_mol()
                        m_sio2 = resolve_species_formula(
                            "SiO2", registry
                        ).molar_mass_kg_per_mol()
                        if m_sio2 > 0.0:
                            parent_eq = (before_sio2 - after_sio2) * m_sio / m_sio2
                    except Exception:
                        parent_eq = None
                steps.append(
                    {
                        "hour": getattr(snapshot, "hour", None),
                        "T_C": _num(getattr(snapshot, "temperature_C", None)),
                        "total_kg_hr": _num(getattr(flux, "total_kg_hr", None)),
                        "rates_kg_hr": rates,
                        "parent_eq_kg": _num(parent_eq),
                    }
                )
            except Exception as exc:
                steps.append({"capture_error": f"{type(exc).__name__}: {exc}"})
            return snapshot

        monkeypatch.setattr(PyrolysisSimulator, "step", _wrapped_step)
    if surface is None:
        return "surface method absent"
    return None


def _record(capture, species):
    for record in capture.get("records") or ():
        if record.get("species") == species:
            return record
    return None


def _carrier_partial(capture):
    stored = capture.get("carrier_partial_Pa")
    if stored is not None:
        return stored, capture.get("carrier_gas") or "stored"
    partials = capture.get("partials") or {}
    named = capture.get("carrier_gas")
    if named and named in partials:
        return partials[named], named
    record_species = {
        record.get("species") for record in (capture.get("records") or ())
    }
    record_species.add("O2")
    candidates = {
        key: value
        for key, value in partials.items()
        if key not in record_species and value > 0.0
    }
    if not candidates:
        return None, None
    key = max(candidates, key=candidates.get)
    return candidates[key], key


def _transport_factor(k_value, conductance):
    if k_value is None or conductance is None:
        return None
    if math.isinf(conductance) and math.isfinite(k_value):
        return 1.0
    if math.isinf(k_value) and math.isfinite(conductance):
        return 0.0
    if (
        not math.isfinite(k_value)
        or not math.isfinite(conductance)
        or (k_value + conductance) == 0.0
    ):
        return None
    return conductance / (k_value + conductance)


def _flow_ratio(flow, q0):
    if flow is None or q0 is None:
        return None
    if math.isinf(q0):
        return 0.0 if math.isfinite(flow) else None
    if not math.isfinite(flow) or not math.isfinite(q0) or q0 == 0.0:
        return None
    return flow / q0


def _identity_rel(product, ratio):
    if (
        product is None
        or ratio is None
        or not math.isfinite(product)
        or not math.isfinite(ratio)
    ):
        return "unmeasured", None
    scale = max(abs(product), abs(ratio))
    rel = 0.0 if scale == 0.0 else abs(product - ratio) / scale
    return ("ok" if rel <= 1.0e-9 else "FAIL"), rel


def _series_depletion_factor(k_per_hr):
    """Mean of exp(-k t) on a one-hour step, as a power series.

    Premise: the parent draw is first order, so the rate at t hours is
    raw * exp(-k t). Algebra: the committed rate is the integral mean
    sum_n (-k)^n / (n+1)!. This series does not call expm1. Units: k is
    1/h and the sum is dimensionless. Limit: k = 0 leaves the factor 1.
    """

    if k_per_hr is None or not math.isfinite(k_per_hr) or k_per_hr < 0.0:
        return None
    if k_per_hr == 0.0:
        return 1.0
    total = 0.0
    term = 1.0
    for n in range(0, 64):
        total += term
        term *= -k_per_hr / (n + 2)
        if abs(term) <= 1.0e-18 * max(1.0, abs(total)):
            break
    return total


def _supply_draws(sim, records, terms):
    """Inner kg/h draws that clear the debit floor, with parent stoich."""

    try:
        from simulator.evaporation import (
            _evaporation_stoich,
            _vapour_debit_floor_kg_hr,
        )
    except ImportError:
        return [], None
    floor = float(_vapour_debit_floor_kg_hr())
    molar = {
        record.get("species"): record.get("molar_mass_kg_mol")
        for record in records
        if record.get("species")
    }
    vapors = getattr(sim, "vapor_pressures", None) or {}
    registry = getattr(sim, "species_formula_registry", None)
    draws = []
    for species, term in terms.items():
        q_inner = term.get("q_mol_s")
        mass = molar.get(species)
        if q_inner is None or mass is None or mass <= 0.0:
            continue
        raw_kg_hr = float(q_inner) * float(mass) * 3600.0
        if raw_kg_hr <= floor:
            continue
        sp_data = {}
        for section in ("metals", "oxide_vapors"):
            block = vapors.get(section) or {}
            if isinstance(block, dict) and isinstance(block.get(species), dict):
                sp_data = block[species]
                break
        if not sp_data:
            continue
        stoich = _evaporation_stoich(str(species), sp_data, registry)
        draws.append(
            {
                "species": str(species),
                "parent": str(stoich["parent_oxide"]),
                "raw_kg_hr": raw_kg_hr,
                "oxide_per": float(stoich["oxide_per_product_kg"]),
                "o2_per": float(stoich.get("O2_per_product_kg") or 0.0),
            }
        )
    return draws, floor


def _depletion_factor(capture, species):
    """Independent parent factor for one committed species.

    Returns (factor, k_per_hr, parent). Oxygen consumption is not this
    factor; a consuming row stays unmeasured so it cannot be signed off
    as the parent integral.
    """

    draws = capture.get("draws") or ()
    mine = None
    for draw in draws:
        if draw.get("species") == species:
            mine = draw
            break
    if mine is None:
        return None, None, None
    parent = mine.get("parent")
    available = (capture.get("melt_kg") or {}).get(parent)
    if parent is None or available is None or available <= 0.0:
        return None, None, parent
    if float(mine.get("o2_per") or 0.0) < -1.0e-12:
        return None, None, parent
    total_draw = 0.0
    for draw in draws:
        if draw.get("parent") != parent:
            continue
        raw = draw.get("raw_kg_hr")
        oxide = draw.get("oxide_per")
        if raw is None or oxide is None:
            return None, None, parent
        total_draw += float(raw) * float(oxide)
    if total_draw <= 0.0:
        return 1.0, 0.0, parent
    k_per_hr = total_draw / float(available)
    return _series_depletion_factor(k_per_hr), k_per_hr, parent


def _decompose(capture, species, snap_kg_hr):
    """Return the species line, identity status, committed q/q0, and product.

    The status is ok, FAIL, or unmeasured. q/q0 is the committed flow
    over q0. The fourth value is the factor product, for the
    flux-weighted campaign trace. The relative check uses the unrounded
    product and ratio. With solve terms, the status fails when either
    the inner flow or the committed flow misses 1e-9.
    """

    if capture is None:
        return (
            f"  {species} unmeasured: balance records absent"
            f" snap_kg_hr={_g(snap_kg_hr)}",
            "unmeasured",
            None,
            None,
        )
    if capture.get("capture_error"):
        return (
            f"  {species} unmeasured: {capture['capture_error']}",
            "unmeasured",
            None,
            None,
        )
    record = _record(capture, species)
    if record is None:
        return (
            f"  {species} unmeasured: no species record"
            f" snap_kg_hr={_g(snap_kg_hr)}",
            "unmeasured",
            None,
            None,
        )
    partials = capture.get("partials") or {}
    p_total = sum(partials.values()) if partials else None
    p_o2_key = "O2" in partials
    p_o2 = partials.get("O2", 0.0)
    regime = str(capture.get("regime") or "")
    carrier_b = capture.get("carrier_mol_s")
    carrier = regime == "carrier_balance" or (
        carrier_b is not None and carrier_b > 0.0
    )
    solved_s = None
    carrier_key = None
    if carrier:
        p_carrier, carrier_key = _carrier_partial(capture)
        p_sink = 0.0
        if (
            carrier_b is not None
            and carrier_b > 0.0
            and p_carrier is not None
            and p_carrier > 0.0
            and p_total is not None
            and p_total > 0.0
        ):
            solved_s = p_total * carrier_b / p_carrier
            conductance = solved_s / p_total
        else:
            conductance = None
    else:
        p_sink = record.get("sink_Pa")
        conductance = (capture.get("conductance") or {}).get(species)
        solved_s = None
    film = capture.get("film_Pa")
    area = capture.get("area_m2")
    k_value = _k_mol_s_pa(record, p_total, area, film)
    p_eq_ref = record.get("p_eq_ref_Pa")
    p_eq = _p_eq(record, p_o2)
    exponent = record.get("p_o2_exponent")
    term = (capture.get("closed_form_terms") or {}).get(species)
    use_terms = isinstance(term, dict) and "q_mol_s" in term
    q_inner = None
    if use_terms:
        # The solve's own operands. Do not mix these with a C rebuilt
        # from the later partial map.
        k_value = term.get("K_mol_s_Pa")
        conductance = term.get("C_mol_s_Pa")
        p_sink = term.get("p_sink_Pa")
        p_eq_ref = term.get("P_eq_ref_Pa")
        p_eq = term.get("P_eq_Pa")
        exponent = term.get("p_o2_exponent")
        if "oxygen_partial_Pa" in term:
            p_o2 = term.get("oxygen_partial_Pa")
            p_o2_key = True
        q_inner = term.get("q_mol_s")
    molar = record.get("molar_mass_kg_mol")
    solved_kg_hr = (capture.get("rates_kg_hr") or {}).get(species)
    if solved_kg_hr is None or molar is None or molar <= 0.0:
        q_mol_s = None
    else:
        q_mol_s = solved_kg_hr / (molar * 3600.0)
    if k_value is None or p_eq_ref is None:
        q0 = None
    elif math.isinf(k_value):
        q0 = math.inf
    else:
        q0 = k_value * max(0.0, p_eq_ref)
    transport = _transport_factor(k_value, conductance)
    oxygen = None
    if p_eq is not None and p_eq_ref not in (None, 0.0):
        oxygen = p_eq / p_eq_ref
    drive = None
    if p_eq is not None and p_sink is not None:
        # The law clips q to 0 when P_eq <= p_sink. A negative drive
        # would miss that closed form.
        if p_eq <= p_sink:
            drive = 0.0
        else:
            drive = (p_eq - p_sink) / p_eq
    product = None
    if None not in (transport, oxygen, drive):
        product = transport * oxygen * drive
        if not math.isfinite(product):
            product = None
    ratio = _flow_ratio(q_mol_s, q0)
    identity, rel = _identity_rel(product, ratio)
    inner_ratio = _flow_ratio(q_inner, q0) if use_terms else None
    inner_status, inner_rel = (
        _identity_rel(product, inner_ratio) if use_terms else ("unmeasured", None)
    )
    if use_terms and inner_status == "FAIL":
        identity = "FAIL"
    finding = ""
    dep_factor, dep_k, dep_parent = _depletion_factor(capture, species)
    committed_over_inner = None
    if (
        q_mol_s is not None
        and q_inner not in (None, 0.0)
        and math.isfinite(q_mol_s)
        and math.isfinite(float(q_inner))
    ):
        committed_over_inner = q_mol_s / float(q_inner)
    dep_status, dep_rel = (
        _identity_rel(committed_over_inner, dep_factor)
        if dep_factor is not None
        else ("unmeasured", None)
    )
    if use_terms:
        if inner_status == "FAIL":
            finding = " identity_open_on_solve_terms"
        elif dep_status == "ok":
            # The operand product matches q_inner. The committed flow is
            # that inner flow times the parent depletion factor.
            identity = "ok"
            finding = " depletion_factor_closes"
            if species == "SiO":
                finding += " sio_residue_is_parent_depletion"
        elif dep_status == "FAIL":
            identity = "FAIL"
            finding = " depletion_does_not_close"
        elif identity == "FAIL":
            finding = " committed_q_not_inner_closed_form"
    balance_kg_hr = (capture.get("balance_kg_hr") or {}).get(species)
    balance_note = ""
    if (
        balance_kg_hr is not None
        and solved_kg_hr is not None
        and abs(balance_kg_hr - solved_kg_hr) > 1.0e-12 * max(1.0, abs(solved_kg_hr))
    ):
        balance_note = f" balance_kg_hr={_g(balance_kg_hr)}"
    snap_note = ""
    if snap_kg_hr is not None and solved_kg_hr is not None:
        if abs(snap_kg_hr - solved_kg_hr) > 1.0e-12 * max(1.0, abs(solved_kg_hr)):
            snap_note = f" snap_kg_hr={_g(snap_kg_hr)}"
    elif snap_kg_hr is not None:
        snap_note = f" snap_kg_hr={_g(snap_kg_hr)}"
    sink_note = ""
    record_sink = record.get("sink_Pa")
    if carrier and record_sink not in (None, 0.0):
        sink_note = f" sink_rec={_g(record_sink)}"
    o2_note = "" if p_o2_key else " pO2_key=absent"
    carrier_note = f" carrier_key={carrier_key}" if carrier and carrier_key else ""
    solve_note = ""
    if use_terms:
        solve_note = (
            f" src=solve q_inner={_g(q_inner)}"
            f" id_inner={inner_status} rel_inner={_g(inner_rel)}"
            f" committed/inner={_g(committed_over_inner)}"
            f" dep={_g(dep_factor)} k_per_h={_g(dep_k)} parent={dep_parent or '-'}"
            f" rel_dep={_g(dep_rel)}{finding}"
        )
    line = (
        f"  {species} K={_g(k_value)} C={_g(conductance)} psink={_g(p_sink)}"
        f"{sink_note} Peq_ref={_g(p_eq_ref)} pO2={_g(p_o2)}{o2_note}"
        f" Peq={_g(p_eq)} e={_g(exponent)} q={_g(q_mol_s)} q0={_g(q0)}"
        f" q_kg_hr={_g(solved_kg_hr)}{snap_note}{balance_note}{carrier_note}"
        f" | C/(K+C)={_g(transport)} Peq/Peq_ref={_g(oxygen)}"
        f" (Peq-psink)/Peq={_g(drive)} prod={_g(product)} q/q0={_g(ratio)}"
        f" id={identity} rel={_g(rel)}{solve_note}"
    )
    return line, identity, ratio, product


def _header(label, capture, step):
    if capture is None:
        hour = None if step is None else step.get("hour")
        temperature = None if step is None else step.get("T_C")
        return (
            f"{label} h={hour} T={_g(temperature)}"
            " Pcover=unmeasured B=unmeasured S=na"
            " regime=unmeasured balance=absent"
        )
    if capture.get("capture_error"):
        return f"{label} unmeasured: {capture['capture_error']}"
    regime = str(capture.get("regime") or "")
    carrier_b = capture.get("carrier_mol_s")
    carrier = regime == "carrier_balance" or (
        carrier_b is not None and carrier_b > 0.0
    )
    solved_s = None
    if carrier:
        p_carrier, _key = _carrier_partial(capture)
        p_total = sum((capture.get("partials") or {}).values())
        if (
            carrier_b is not None
            and carrier_b > 0.0
            and p_carrier is not None
            and p_carrier > 0.0
            and p_total > 0.0
        ):
            solved_s = p_total * carrier_b / p_carrier
    p_total = sum((capture.get("partials") or {}).values()) or None
    hour = capture.get("snap_hour")
    if step is not None and step.get("hour") is not None:
        hour = step.get("hour")
    temperature = capture.get("T_C")
    if step is not None and step.get("T_C") is not None:
        temperature = step.get("T_C")
    return (
        f"{label} h={hour} T={_g(temperature)}"
        f" Pcover={_g(capture.get('Pcover_Pa'))} Ptot={_g(p_total)}"
        f" B={_g(carrier_b)} S={_g(solved_s) if carrier else 'na'}"
        f" regime={regime or 'unmeasured'}"
        f" area={_g(capture.get('area_m2'))} Pfilm={_g(capture.get('film_Pa'))}"
        f" it={capture.get('iterations')} res={_g(capture.get('residual_Pa'))}"
        f" status={capture.get('status')}"
    )


def _match_capture(captures, hour):
    """Pair a snapshot hour with the surface capture taken during that step.

    ``snap_hour`` is ``melt.hour + 1`` at evaporation time, which is the
    snapshot hour. If that misses, one earlier hour is accepted and named
    so a counter offset is visible instead of dropping the measurement.
    """

    if hour is None:
        return None, "no-hour"
    exact = [item for item in captures if item.get("snap_hour") == hour]
    if exact:
        return exact[-1], "exact"
    shifted = [item for item in captures if item.get("snap_hour") == hour - 1]
    if shifted:
        return shifted[-1], "snap_hour=hour-1"
    return None, "miss"


def _ratio(obtained, old):
    if obtained is None or old in (None, 0.0):
        return None
    return obtained / old


def _short_exc(exc):
    text = f"{type(exc).__name__}: {exc}"
    if len(text) > 240:
        return text[:240] + "..."
    return text


def _run_head(monkeypatch):
    try:
        from simulator.state import CampaignPhase
        from tests import test_capacity_coupling as capacity_tests
    except ImportError as exc:
        raise RuntimeError(
            f"unmeasured: head setup import {type(exc).__name__}: {exc}"
        ) from exc
    builder = getattr(capacity_tests, "_real_capacity_sim", None)
    if builder is None:
        raise RuntimeError("unmeasured: _real_capacity_sim absent")
    phase = getattr(CampaignPhase, "C0", None)
    if phase is None:
        raise RuntimeError("unmeasured: CampaignPhase.C0 absent")
    sim = builder()
    sim.start_campaign(phase)
    sim.melt.temperature_C = 1600.0
    if hasattr(sim, "_compute_capacity_coupling_shadow"):

        def _refuse_capacity(_equilibrium):
            raise AssertionError(
                "default-off live path must not compute capacity"
            )

        monkeypatch.setattr(sim, "_compute_capacity_coupling_shadow", _refuse_capacity)
    return sim.step()


def _run_sio(feedstock_id):
    try:
        from simulator.runner import build_sio_yield_report
    except ImportError as exc:
        raise RuntimeError(
            f"unmeasured: build_sio_yield_report import {type(exc).__name__}: {exc}"
        ) from exc
    report = build_sio_yield_report(feedstock_id=feedstock_id)
    if isinstance(report, tuple):
        report = report[0]
    return report


def _weighted_campaign_line(captures, steps, species, obtained, old):
    """Flux-share-weighted sum of per-step factors versus the campaign ratio.

    Each hour's weight is that hour's species flux over the campaign
    sum. The factor is the closed-form product, or q/q0 when the
    product was not formed. Hours with neither are left out of the sum
    and out of ``weight``.
    """

    rows = []
    flux_sum = 0.0
    for step in steps:
        rate = _num((step.get("rates_kg_hr") or {}).get(species))
        if rate is None:
            continue
        flux_sum += rate
        rows.append((step, rate))
    weighted = 0.0
    weight = 0.0
    n = 0
    if flux_sum > 0.0:
        for step, rate in rows:
            capture, _match = _match_capture(captures, step.get("hour"))
            _line, _status, ratio, product = _decompose(capture, species, rate)
            factor = product if product is not None else ratio
            if factor is None or not math.isfinite(factor):
                continue
            share = rate / flux_sum
            weighted += share * factor
            weight += share
            n += 1
    camp = _ratio(obtained, old)
    compared = None
    if n and camp not in (None, 0.0):
        compared = weighted / camp
    shown = weighted if n else None
    return (
        f"  tip_flux_weighted_not_green={_g(shown)} weight={_g(weight)} n={n}"
        f" weighted/camp={_g(compared)}"
    )


def _hour_trace(label, captures, steps):
    """Per-hour tip SiO factors. Green hours come from the paired run."""

    lines = [
        f"  hour_trace {label} tip. q is the committed mol/s, K C Peq are"
        " the solve terms, dep is the independent parent factor."
        " green q is not in this process; weight by green kg from the"
        " paired run at 0ef47e3c09."
    ]
    sio_sum = 0.0
    parent_sum = 0.0
    parent_n = 0
    for step in steps:
        if step.get("capture_error"):
            lines.append(f"  h=? unmeasured: {step['capture_error']}")
            continue
        rate = _num((step.get("rates_kg_hr") or {}).get("SiO"))
        hour = step.get("hour")
        capture, match = _match_capture(captures, hour)
        _line, status, _ratio, _product = _decompose(capture, "SiO", rate)
        factor, k_per_hr, _parent = _depletion_factor(capture or {}, "SiO")
        term = ((capture or {}).get("closed_form_terms") or {}).get("SiO") or {}
        parent_eq = _num(step.get("parent_eq_kg"))
        if rate is not None:
            sio_sum += rate
        if parent_eq is not None:
            parent_sum += parent_eq
            parent_n += 1
        transport = _transport_factor(
            term.get("K_mol_s_Pa"), term.get("C_mol_s_Pa")
        )
        lines.append(
            f"  h={hour} T={_g(step.get('T_C'))} qkg={_g(rate)}"
            f" q={_g(term.get('q_mol_s'))} K={_g(term.get('K_mol_s_Pa'))}"
            f" C={_g(term.get('C_mol_s_Pa'))} Peq={_g(term.get('P_eq_Pa'))}"
            f" Pref={_g(term.get('P_eq_ref_Pa'))} psink={_g(term.get('p_sink_Pa'))}"
            f" e={_g(term.get('p_o2_exponent'))} trans={_g(transport)}"
            f" dep={_g(factor)} k={_g(k_per_hr)} id={status} match={match}"
            f" parent_eq={_g(parent_eq)}"
        )
    lines.append(
        f"  tip_sio_sum_kg={_full(sio_sum)} tip_parent_eq_sum_kg={_full(parent_sum)}"
        f" n_parent={parent_n}"
    )
    return lines


def _mg_supply_line(label, captures):
    """Hour-1 Mg supply against the 1e-12 kg debit floor."""

    capture = None
    for item in captures:
        if item.get("snap_hour") == 1:
            capture = item
            break
    if capture is None and captures:
        capture = captures[0]
    if not isinstance(capture, dict):
        return f"  Mg {label} unmeasured"
    host = (capture.get("host_supply_kg_hr") or {}).get("Mg")
    published = (capture.get("published_kg_hr") or {}).get("Mg")
    debit = (capture.get("rates_kg_hr") or {}).get("Mg")
    return (
        f"  Mg {label} h={capture.get('snap_hour')} host_kg_hr={_full(host)}"
        f" published_kg_hr={_full(published)} debit_kg_hr={_full(debit)}"
        f" floor_kg_hr={_g(capture.get('debit_floor_kg_hr'))}"
    )


def _c_derivation(capture):
    """Chapman-Enskog film versus the carrier escape that the solve calls C."""

    lines = [
        "  C derivation. SiO, 1000 Pa N2, carrier_balance, T=1365 C."
        " The reported C is the sweep escape, not the gas film."
    ]
    try:
        from simulator.condensation import (
            DEFAULT_SHERWOOD_LAMINAR,
            _LENNARD_JONES_PARAMS,
            _chapman_enskog_d_ab_m2_s,
            _stirring_enhanced_sherwood,
        )
        from simulator.overhead import DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
    except ImportError as exc:
        return [f"  C derivation unmeasured: {type(exc).__name__}: {exc}"]
    sio = _LENNARD_JONES_PARAMS["SiO"]
    n2 = _LENNARD_JONES_PARAMS["N2"]
    temperature_k = 1365.0 + 273.15
    pressure_pa = 1000.0
    diffusivity = _chapman_enskog_d_ab_m2_s("SiO", temperature_k, pressure_pa, "N2")
    sherwood = _stirring_enhanced_sherwood(radial_stir_factor=1.0)
    # data/setpoints.yaml pipe_diameter_m. The continuum film law uses this
    # diameter as L in k_g = Sh*D/(L*R*T). It is not a measured thickness.
    film_length_m = 0.12
    gas_r = 8.314462618
    k_mt = sherwood * diffusivity / (film_length_m * gas_r * temperature_k)
    area = _num((capture or {}).get("area_m2"))
    if area is None:
        area = 0.41006003
    c_film = area * k_mt
    sweep_b = float(DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S)
    c_sweep = sweep_b / pressure_pa
    term = ((capture or {}).get("closed_form_terms") or {}).get("SiO") or {}
    k_value = _num(term.get("K_mol_s_Pa"))
    conductance = _num(term.get("C_mol_s_Pa"))
    record = _record(capture or {}, "SiO") or {}
    r_interface = record.get("r_interface")
    r_gas = record.get("r_gas")
    r_melt = record.get("r_melt") or 0.0
    film_share = None
    if (
        r_interface is not None
        and r_gas is not None
        and (r_interface + r_gas + r_melt) > 0.0
    ):
        film_share = r_gas / (r_interface + r_gas + r_melt)
    split = None
    if (
        k_value not in (None, 0.0)
        and conductance is not None
        and math.isfinite(k_value)
        and math.isfinite(conductance)
    ):
        split = conductance / (k_value + conductance)
    sigma_ab = (sio[0] + n2[0]) / 2.0
    epsilon_ab = math.sqrt(sio[1] * n2[1])
    lines.append(
        f"  D_SiO-N2={_full(diffusivity)} m2/s T_K={_g(temperature_k)} P_Pa={_g(pressure_pa)}"
        f" sigma_SiO_A={sio[0]} eps_SiO_K={sio[1]} source=estimated_sparse"
        f" sigma_N2_A={n2[0]} eps_N2_K={n2[1]} source=BSL_Table_E.1"
        f" sigma_AB_A={_g(sigma_ab)} eps_AB_K={_g(epsilon_ab)}"
    )
    lines.append(
        f"  Sh={_g(sherwood)} laminar={DEFAULT_SHERWOOD_LAMINAR} radial_stir=1"
        f" L_m={film_length_m} k_mt_mol_s_m2_Pa={_full(k_mt)}"
        f" C_film=A*k_mt={_full(c_film)} A_m2={_g(area)}"
        f" C_sweep=B/P={_full(c_sweep)} B_mol_s={sweep_b}"
    )
    lines.append(
        f"  printed_K={_full(k_value)} printed_C={_full(conductance)}"
        f" C/(K+C)={_full(split)} film_share_of_series_r={_full(film_share)}"
        " C/(K+C) is the sweep escape over the film-limited series HK."
        " The film is r_gas inside K (evaporation_flux continuum branch)."
        " Green at 0ef47e3c09 has that film and _sio_oxygen_pressure_factor"
        " and has no carrier C. The one-sided tip factor is C/(K+C) from"
        " DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S (overhead.py)."
    )
    return lines


def _campaign_clause(obtained, old, step_ratio, extra):
    camp = _ratio(obtained, old)
    compared = None
    if step_ratio is not None and camp not in (None, 0.0):
        compared = step_ratio / camp
    return (
        f"  camp obtained={_full(obtained)} old={_full(old)}"
        f" obtained/pin={_g(camp)} step_q/q0={_g(step_ratio)}"
        f" (q/q0)/(obtained/pin)={_g(compared)} {extra}"
        " caveat=representative-step"
    )


def test_b1338_diag_surface_decomposition(monkeypatch):
    surfaces = []
    steps = []
    install_note = _install(monkeypatch, surfaces, steps)
    lines = [
        "b1338 decomp temporary fail. units T_C P_Pa B_mol_s S_mol_s"
        " K,C_mol/(s Pa) q,q0_mol/s. q0=K*Peq_ref."
        " decomp q/q0=[C/(K+C)]*[Peq/Peq_ref]*[(Peq-psink)/Peq]"
        " rel<=1e-9. representative-step caveat: the head pin is this"
        " hour's total, not one species; each SiO pin is the 24 h"
        " ledger, not the max-SiO hour. (q/q0)/(obtained/pin) compares"
        " those factors."
    ]
    if install_note:
        lines.append(f"install: {install_note}")
    identity = {"ok": 0, "FAIL": 0, "unmeasured": 0}
    lead = []

    def _take(line, status):
        lines.append(line)
        identity[status] = identity.get(status, 0) + 1

    surface_mark = len(surfaces)
    step_mark = len(steps)
    try:
        _run_head(monkeypatch)
    except Exception as exc:
        lines.append(f"HEAD run failed: {_short_exc(exc)}")
    head_surfaces = surfaces[surface_mark:]
    head_steps = steps[step_mark:]
    head_step = head_steps[-1] if head_steps else None
    head_hour = None if head_step is None else head_step.get("hour")
    head_capture, head_match = _match_capture(head_surfaces, head_hour)
    if head_capture is None and len(head_surfaces) == 1:
        head_capture, head_match = head_surfaces[0], "only"
    lines.append(
        _header(
            f"HEAD default-off C0 n_surface={len(head_surfaces)}"
            f" n_step={len(head_steps)} match={head_match}",
            head_capture,
            head_step,
        )
    )
    head_rates = {} if head_step is None else head_step.get("rates_kg_hr") or {}
    head_total = None if head_step is None else head_step.get("total_kg_hr")
    na_ratio = None
    na_share = None
    for species in _HEAD_SPECIES:
        line, status, ratio, _product = _decompose(
            head_capture, species, head_rates.get(species)
        )
        _take(line, status)
        if species == "Na":
            na_ratio = ratio
    if head_total not in (None, 0.0) and head_rates.get("Na") is not None:
        na_share = head_rates["Na"] / head_total
    lines.append(
        _campaign_clause(
            head_total,
            _HEAD_OLD_KG_HR,
            na_ratio,
            f"Na_kg_share_of_hour_total={_g(na_share)}",
        )
    )
    lead.append(
        "HEAD obtained/pin="
        f"{_g(_ratio(head_total, _HEAD_OLD_KG_HR))} Na_q/q0={_g(na_ratio)}"
    )

    for feedstock_id, old_kg in (
        ("lunar_mare_low_ti", _LUNAR_OLD_SIO_KG),
        ("mars_basalt", _MARS_OLD_SIO_KG),
    ):
        surface_mark = len(surfaces)
        step_mark = len(steps)
        obtained = None
        try:
            report = _run_sio(feedstock_id)
            obtained = _num(report.get("sio_evolved_kg")) if isinstance(report, dict) else None
            if not isinstance(report, dict):
                lines.append(
                    f"SIO {feedstock_id} report type={type(report).__name__}"
                )
        except Exception as exc:
            lines.append(f"SIO {feedstock_id} run failed: {_short_exc(exc)}")
        case_surfaces = surfaces[surface_mark:]
        case_steps = steps[step_mark:]
        ranked = [
            item
            for item in case_steps
            if _num((item.get("rates_kg_hr") or {}).get("SiO")) is not None
        ]
        if ranked:
            # Equal SiO rates keep the earlier snapshot hour.
            chosen = max(
                ranked,
                key=lambda item: (
                    item["rates_kg_hr"]["SiO"],
                    -(item.get("hour") or 0),
                ),
            )
        else:
            chosen = None
        chosen_hour = None if chosen is None else chosen.get("hour")
        capture, match = _match_capture(case_surfaces, chosen_hour)
        if capture is None and len(case_surfaces) == 1:
            capture, match = case_surfaces[0], "only"
        snap_sio = None
        if chosen is not None:
            snap_sio = (chosen.get("rates_kg_hr") or {}).get("SiO")
        flux_sum = sum(
            (item.get("rates_kg_hr") or {}).get("SiO", 0.0) for item in case_steps
        )
        hour_share = None
        if snap_sio is not None and flux_sum > 0.0:
            hour_share = snap_sio / flux_sum
        lines.append(
            _header(
                f"SIO {feedstock_id} max-SiO n_surface={len(case_surfaces)}"
                f" n_step={len(case_steps)} match={match}",
                capture,
                chosen,
            )
        )
        line, status, ratio, _product = _decompose(capture, "SiO", snap_sio)
        _take(line, status)
        lines.append(
            _campaign_clause(
                obtained,
                old_kg,
                ratio,
                f"hour_SiO_kg_hr={_g(snap_sio)} flux_sum_kg={_g(flux_sum)}"
                f" hour_flux_share={_g(hour_share)}",
            )
        )
        lines.append(
            _weighted_campaign_line(
                case_surfaces, case_steps, "SiO", obtained, old_kg
            )
        )
        lines.append(_mg_supply_line(feedstock_id, case_surfaces))
        lines.extend(_hour_trace(feedstock_id, case_surfaces, case_steps))
        if feedstock_id == "lunar_mare_low_ti":
            lines.extend(_c_derivation(capture))
        parent_sum = sum(
            value
            for item in case_steps
            if (value := _num(item.get("parent_eq_kg"))) is not None
        )
        parent_rel = None
        if obtained not in (None, 0.0):
            parent_rel = abs(parent_sum - obtained) / abs(obtained)
        lines.append(
            f"  parent_eq_vs_obtained rel={_g(parent_rel)}"
            f" parent_sum={_full(parent_sum)} obtained={_full(obtained)}"
        )
        lead.append(
            f"SIO {feedstock_id} obtained/pin={_g(_ratio(obtained, old_kg))}"
            f" SiO_q/q0={_g(ratio)}"
        )

    summary = (
        f"identity_ok={identity['ok']} identity_fail={identity['FAIL']}"
        f" identity_unmeasured={identity['unmeasured']}"
    )
    _fail_on_purpose("\n".join([summary, *lead, *lines, "FOOTER " + summary, *lead]))


def _coating_digest(payload):
    species_sum = {}
    species_n = {}
    segment_sum = {}
    segment_n = {}
    pair_sum = {}
    pair_n = {}
    leaf_n = 0
    hasher = hashlib.sha256()

    def _add(bucket_sum, bucket_n, key, number):
        bucket_sum[key] = bucket_sum.get(key, 0.0) + number
        bucket_n[key] = bucket_n.get(key, 0) + 1

    def _walk(node, species, segment, children_are_species):
        nonlocal leaf_n
        if isinstance(node, bool) or node is None:
            return
        if isinstance(node, (int, float)):
            if not math.isfinite(float(node)):
                token = "nonfinite"
                number = None
            else:
                number = float(node)
                token = format(number, ".12g")
            leaf_n += 1
            hasher.update(
                f"{species or '-'}|{segment or '-'}|{token}\n".encode("utf-8")
            )
            if number is None:
                return
            if species:
                _add(species_sum, species_n, species, number)
            if segment:
                _add(segment_sum, segment_n, segment, number)
            if species and segment:
                _add(pair_sum, pair_n, f"{species}|{segment}", number)
            return
        if isinstance(node, dict):
            child_flag = children_are_species
            for key in sorted(node):
                name = str(key)
                next_species = species
                if child_flag or name in _KNOWN_SPECIES:
                    next_species = name
                next_segment = name if _SEGMENT_KEY.search(name) else segment
                _walk(
                    node[key],
                    next_species,
                    next_segment,
                    bool(_SPECIES_PARENT.search(name)),
                )
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item, species, segment, False)

    _walk(payload, None, None, False)
    lines = [
        f"numeric_leaves={leaf_n} leafsha={hasher.hexdigest()}",
        "species sums are every finite numeric leaf under that species key.",
        "segment sums are every finite numeric leaf under that segment key.",
        "pairs are leaves under both. Sums mix units; diff the lines, not the unit.",
    ]
    for name in sorted(species_sum):
        lines.append(
            f"species {name} n={species_n[name]} sum={format(species_sum[name], '.8g')}"
        )
    for name in sorted(segment_sum):
        lines.append(
            f"segment {name} n={segment_n[name]} sum={format(segment_sum[name], '.8g')}"
        )
    for name in sorted(pair_sum):
        lines.append(
            f"pair {name} n={pair_n[name]} sum={format(pair_sum[name], '.8g')}"
        )
    return lines


def _engagement_line(engagement):
    if not isinstance(engagement, dict):
        return f"engagement type={type(engagement).__name__}"
    parts = []
    for key in ("engaged", "total_count"):
        if key in engagement:
            parts.append(f"{key}={engagement[key]}")
    by_hour = engagement.get("by_hour")
    if isinstance(by_hour, list):
        numbers = [item for item in by_hour if _num(item) is not None]
        parts.append(f"by_hour_n={len(by_hour)} by_hour_num_sum={_g(sum(numbers))}")
    elif isinstance(by_hour, dict):
        parts.append(f"by_hour_keys={len(by_hour)}")
    return "engagement " + " ".join(parts)


def test_b1338_diag_coating_golden_digest():
    try:
        from tests import coating_golden
    except ImportError as exc:
        _fail_on_purpose(
            f"unmeasured: tests.coating_golden import {type(exc).__name__}: {exc}"
        )
    produce = getattr(coating_golden, "produce_coating_golden", None)
    if produce is None:
        _fail_on_purpose("unmeasured: produce_coating_golden absent")
    produced = produce()
    if not isinstance(produced, tuple) or len(produced) < 2:
        _fail_on_purpose(
            f"unmeasured: produce_coating_golden returned {type(produced).__name__}"
        )
    preimage, engagement = produced[0], produced[1]
    if not isinstance(preimage, (bytes, bytearray)):
        _fail_on_purpose(f"unmeasured: golden preimage type={type(preimage).__name__}")
    payload = json.loads(preimage)
    digest = _coating_digest(payload)
    header = (
        "b1338 coating digest temporary fail. "
        f"sha256={hashlib.sha256(preimage).hexdigest()} "
        f"{_engagement_line(engagement)}"
    )
    _fail_on_purpose("\n".join([header, *digest]))
