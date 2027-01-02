"""Record independent gas routes or compare two records on the same interpreter."""
import argparse
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import fields, is_dataclass, replace
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from functools import partial
from itertools import count, islice
import json
import math
from pathlib import Path
import pickle
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import compare_trace as trace
from scripts import prove_t609_cross_revision_additivity as grid


PRESSURE_CLASSES = ("VaporPressureComputationError", "_VaporPressureComputationOverflowError",
                    "_VaporPressureComputationZeroDivisionError", "VaporPressureNumericalOverflowError",
                    "EllinghamPressureRefusal")

RELOCATIONS = (
    *grid.THERMO_CLASS_RELOCATIONS,
    *(("simulator.chemistry.vapor_pressure_common", "openvapour.vapor_pressure_common", name)
      for name in PRESSURE_CLASSES),
    ("engines.antoine", "openvapour.antoine", "_AntoineCoefficientRefusal"),
    ("simulator.chemistry.standard_state", "openvapour.standard_state", "CatalogStandardStateRoles"),
)


def public_name(cls):
    for old, new, name in RELOCATIONS:
        if name == cls.__name__ and cls.__module__ in (old, new):
            if getattr(sys.modules[old], name) is not cls:
                raise AssertionError(f"{old}.{name} no longer exports the observed class")
            if new in sys.modules and getattr(sys.modules[new], name) is not cls:
                raise AssertionError(f"{new}.{name} differs from its old export")
            return f"{old}.{name}"
    return f"{cls.__module__}.{cls.__qualname__}"


def references(take):
    from engines import antoine
    from simulator.chemistry import openvapour, standard_state, vapor_pressure_common as pressure
    from simulator.vapour_rail import catalog, channels, nasa_cea, shomate

    modules = {module.__name__: module for module in (
        antoine, standard_state, nasa_cea, shomate, channels, pressure, openvapour, catalog)}
    for old, new, name in RELOCATIONS:
        cls = getattr(modules[old], name)
        public = public_name(cls)
        expected = new if (ROOT / (new.replace(".", "/") + ".py")).exists() else old
        if cls.__module__ != expected or cls.__qualname__ != name:
            raise AssertionError(public)
        legacy = f"c{old}\n{name}\n.".encode()
        if pickle.loads(legacy) is not cls:
            raise AssertionError(public)
        take(public + ".qualified", str, f"{cls.__module__}.{cls.__qualname__}")
        written = pickle.dumps(cls, 0)
        if pickle.loads(written) is not cls:
            raise AssertionError(public)
        take(public + ".pickle", bytes, written)
        take(public + ".bases", tuple, map(public_name, cls.__mro__[1:]))


def public_references(record):
    # Keep the actual new GLOBAL and qualified name in the file for inspection.
    if not isinstance(record.get("A"), dict):
        return
    for old, new, name in RELOCATIONS:
        for suffix, ref in (("qualified", lambda m: f"{m}.{name}"),
                            ("pickle", lambda m: exact(f"c{m}\n{name}\np0\n.".encode()))):
            case = record.get("A", {}).get(f"{old}.{name}.{suffix}")
            if case and case["result"] == ref(new):
                case["result"] = ref(old)


def exact(value):
    cls = type(value)
    if cls in (str, int, bool, type(None)):
        return value
    if cls in (float, bytes):
        return trace.exact(value)
    if cls is tuple:
        return {"tuple": [exact(v) for v in value]}
    if cls is list:
        return [exact(v) for v in value]
    if cls is dict:
        return {"map": [[exact(k), exact(v)] for k, v in value.items()]}
    name = public_name(cls)
    if name == "simulator.vapour_rail.channels._OwnerGrant":
        return {name: {k: exact(getattr(value, k)) for k in cls.__slots__}}
    if isinstance(value, BaseException):
        attrs = dict(vars(value))
        if is_dataclass(value):
            attrs.update({f.name: getattr(value, f.name) for f in fields(value)})
        return dict(error=name, bases=[public_name(c) for c in cls.__mro__[1:]], args=exact(value.args), text=str(value),
                    cause=exact(value.__cause__), fields=exact(attrs))
    if isinstance(value, Decimal):
        return {name: str(value)}
    if isinstance(value, Enum):
        return {name: [value.name, exact(value.value)]}
    if isinstance(value, Mapping):
        return {name: exact(dict(value))}
    if isinstance(value, (tuple, list)):
        return {name: [exact(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        return {name: sorted(map(exact, value), key=json.dumps)}
    if isinstance(value, (Path, Fraction)):
        return {name: str(value)}
    if cls.__module__.startswith("numpy"):
        return {name: [str(value.dtype), list(value.shape), value.tobytes().hex()]}
    if isinstance(value, (float, int, str)):
        return {name: trace.exact(value)}
    if is_dataclass(value) or isinstance(value, SimpleNamespace):
        attrs = {f.name: getattr(value, f.name) for f in fields(value)} if is_dataclass(value) else {}
        attrs.update(getattr(value, "__dict__", {}))
        if name == "simulator.diagnostic_helpers.binary_pot_battery.EquilibrateCell":
            for field in trace.CELL_METADATA:  # hostname, wall_s, cpu_s
                attrs.pop(field, None)
        return {name: {k: exact(v) for k, v in attrs.items()}}
    raise TypeError(name)


def differences(a, b, path):
    if type(a) is type(b) and isinstance(a, (dict, list)):
        if isinstance(a, list):
            a, b = dict(enumerate(a)), dict(enumerate(b))
        for key in dict.fromkeys((*a, *b)):
            child = f"{path}[{key}]" if isinstance(key, int) else f"{path}.{key}"
            if key in a and key in b:
                yield from differences(a[key], b[key], child)
            else:
                yield f"{child}: {a.get(key, '<missing>')!r} != {b.get(key, '<missing>')!r}"
    elif type(a) is not type(b) or a != b:
        yield f"{path}: {a!r} != {b!r}"


def compare(before, after):
    a, b = (json.loads(p.read_text()) for p in (before, after))
    public_references(a)
    public_references(b)
    failed = False
    for section in sorted(a.keys() | b.keys()):
        for diff in islice(differences(a.get(section), b.get(section), section), 50):
            print(diff)
            failed = True
    return int(failed)


def observe(section, *args):
    cases, events = {}, []

    def take(case, fn, *pos, **kw):
        if case in cases:
            raise ValueError(case)
        try:
            result = fn(*pos, **kw)
        except Exception as exc:
            result = exc
        cases[case] = dict(result=exact(result), events=events.copy())
        events.clear()
        return result

    with ExitStack() as stack:
        stack.enter_context(patch.object(trace, "emit", lambda log, **event: log.append(event)))
        trace.observe_warnings(stack, events, include_module=True)
        section(take, *args)
    cases["trailing"] = events
    return cases


def thermo(take):
    from engines import antoine as a
    from simulator.physical_constants import GAS_CONSTANT, PA_PER_BAR
    from simulator import physical_constants as constants
    from simulator.vapour_rail import nasa_cea as n, shomate
    from tests import test_nasa_cea_evaluator as nasa, test_shomate as sh

    references(take)
    for name in ("GAS_CONSTANT", "GAS_CONSTANT_DECIMAL", "GAS_CONSTANT_10SIG", "J_PER_KJ", "PA_PER_BAR",
                 "MELT_DISSOCIATION_PO2_MIN_BAR", "MELT_DISSOCIATION_PO2_MAX_BAR"):
        take(name, getattr, constants, name)
    notices, seen = [], set()
    for i, row in enumerate([None, {}, {"A": False}, {"A": "bad"}, {"A": math.inf},
                             {"A": -1, "B": 2}, {"form": "A-B/T_K", "coefficients": {"A": 1, "B": 2}},
                             {"A": -1, "B": 2, "C": -1800}]):
        parsed = take(f"parse.{i}", a._read_antoine_coefficients, row)
        if isinstance(parsed, a._AntoineCoefficientRefusal):
            for _ in range(2):
                a._append_antoine_skip_notice(notices, seen, row or {}, species="Fe", site="gas",
                    temperature_K=1800., reason=a._antoine_skip_reason_for_refusal(parsed))
        elif isinstance(parsed, tuple):
            take(f"log.{i}", a._antoine_log10_pressure, *parsed, 1800.)
    for p in (0., 1., math.inf):
        take(f"omitted.{p}", a._antoine_skip_notices_for_omitted_species, notices, {"Fe": p})
    take("overflow", a._read_antoine_coefficients, dict(A=10**400, B=1., C=0.))
    take("ab", a.antoine_ab_from_enthalpy_entropy, 400000., 150., gas_constant=GAS_CONSTANT,
         standard_pressure=PA_PER_BAR)
    for h in (400000., -1e10):
        take(f"clausius.{h}", a.clausius_clapeyron_pressure, 1.23e11, h, 1800., gas_constant=GAS_CONSTANT)
    gas = n.NasaCeaPolynomial("X", "nasa_cea_7", "gas",
        (nasa._const_cp_nasa7(200., 1000.), nasa._const_cp_nasa7(1000., 3000., 4.)))
    take("mixed", n.reaction_equilibrium_constant, [(1., gas.evaluate(900.)), (-1., gas.evaluate(1100.))])
    segment = sh._o2_segment()
    for i, raw in enumerate((dict(zip("ABCDEFGH", segment.coefficients)), segment.coefficients, {})):
        take(f"coefficients.{i}", shomate.coefficients_from_mapping, raw)
    for poly in (gas, nasa._o2_poly(), replace(sh._o2_poly(), segments=(
            segment, replace(segment, T_min_K=700., T_max_K=1200.,
                             coefficients=(35., *segment.coefficients[1:]))))):
        family = poly.family
        take(f"{family}.record", lambda: poly)
        take(f"{family}.convention", replace, poly, standard_state="invalid")
        state = poly.evaluate(poly.segments[1].T_min_K)
        take(f"{family}.SI", lambda: (state.cp_J_per_mol_K, state.h_J_per_mol,
                                      state.s_J_per_mol_K, state.g_J_per_mol))
        take(f"{family}.invalid", replace, poly.segments[0], T_max_K=0.)
        take(f"{family}.gap", replace, poly, segments=(poly.segments[0],
             replace(poly.segments[1], T_min_K=poly.segments[1].T_min_K + 1)))
        for edge in (poly.T_min_K, poly.segments[1].T_min_K, poly.T_max_K):
            for t in (math.nextafter(edge, 0.), edge, math.nextafter(edge, math.inf)):
                state = take(f"{family}.{t}", poly.evaluate, t)
                if isinstance(state, n.ThermoState):
                    take(f"{family}.K.{t}", n.reaction_equilibrium_constant, [(1., state)], T_K=t)
        if isinstance(poly, n.NasaCeaPolynomial):
            take(f"{family}.psat", poly.pure_psat_over_Pstd, replace(gas, standard_state="condensed"), 900.)
            take(f"{family}.join", n.continuity_residuals, poly, 1000.)
        else:
            take("formation", poly.formation_enthalpy_J_per_mol)


def scalars(take):
    import numpy as np
    from simulator import scalar_boundary as scalar
    from simulator.chemistry import standard_state
    from tests.chemistry import test_activity_swap as swap

    for i, x in enumerate((True, "2", "bad", Decimal("2.10"), np.float64(1.), np.bool_(True), math.inf)):
        for strings in (True, False):
            take(f"real.{i}.{strings}", scalar.is_declared_real_scalar, x, allow_numeric_str=strings)
        take(f"finite.{i}", scalar.finite_float, x)
    for i, row in enumerate(({}, swap._row(producer_phase="solid")["source_reactions"][0])):
        take(f"roles.{i}", standard_state.catalog_standard_state_roles, row)


def activities(take):
    from simulator import electrolysis
    from simulator.chemistry import melt_activity as m
    from simulator.melt_backend import liquid_reference as liquid
    from simulator.vapour_rail.activity import activity_from_chemical_potentials
    from tests.chemistry import test_activity_swap as swap
    from tests.fixtures.openvapour import generate as g

    scalars(take)
    for oxide in (*m.MELT_OXIDE_ACTIVITY_COEFFICIENTS, "P2O5", "SrO", "unknown"):
        for t in (1800., 1823., 1923., 2000.):
            account = {**g.ACTIVITY_INVENTORY_BASE_MOL, oxide: 1.}
            take(f"domain.{oxide}.{t}", m.melt_oxide_gamma_domain_authority, oxide, t)
            result = take(f"{oxide}.{t}", m.melt_oxide_activity, oxide, account, temperature_K=t)
            if isinstance(result, m.MeltOxideActivity):
                take(f"{oxide}.{t}.provenance", result.provenance)
        take(f"electrolysis.{oxide}", electrolysis.mre_oxide_activity, oxide, account)
    for edge in (1e-12, m.MELT_OXIDE_ENDMEMBER_CONTINUITY_BLEND_START, 1.):
        for x in (math.nextafter(edge, 0.), edge, math.nextafter(edge, math.inf)):
            take(f"blend.{x}", m.table_gamma_effective, .2, x)
            take(f"dust.{x}", m.melt_oxide_activity, "FeO", {"FeO": x, "SiO2": 1.})
    take("ideal", m.single_cation_mole_fractions, {"SrO": 1., "SiO2": 2.}, parse_untabulated_oxides=True)
    take("mu", activity_from_chemical_potentials, 95000., 100000., 1600.)
    offset = take("offset", liquid.single_cation_offset, "Na2O", Decimal("1234.56789"))
    take("canonical", liquid._canonical_log10_activity, Decimal("-2"), Decimal("1600"), offset)
    activity_edges(take)
    data = g._load_yaml("vapor_pressures.yaml")
    provider = swap.BuiltinVaporPressureProvider(data)
    take("exposure", swap._metal_pair, provider, "Mg", 2650.)
    sim, _ = g._build_baseline_sim(g.FEEDSTOCKS[0], data, g._load_yaml("feedstocks.yaml"),
                                   g._load_yaml("setpoints.yaml"))
    g._set_simulator_state(sim, 1800., g.STANDARD_OXYGEN)
    take("extraction", sim._build_c5_ellingham_ladder_diagnostic, step_info={"species": ["FeO"]},
         declared_rung_V=1., pO2_bar=1e-9)


def activity_edges(take):
    from simulator.chemistry import melt_activity as m
    from tests import test_melt_activity_resolver as tier
    from tests.chemistry import test_activity_swap as swap

    for x in (-1e-12, math.nextafter(-1e-12, -math.inf)):
        take(f"signed.{x}", m.single_cation_mole_fractions, {"FeO": x, "SiO2": 1.})
    resolver = tier.MeltActivityResolver()
    q = tier._query("CaO", fractions={"CaO": .1}, temperature_K=1600.)
    source = tier._tier_a_source_state(resolver, "CaO")
    mixture = 100000. + tier.GAS_CONSTANT * q.temperature_K * -2.
    args = tier.TierAEngineInput(("CaO",), (1.,), 95000., (-2.,), (100000.,), (mixture,),
                                 source, "fixture")
    for label, query, inp in (("both", q, args),
                              ("zero", q, replace(args, engine_ln_activities=(0.,), mixture_mu_J_per_mol=(100000.,))),
                              ("wrong", replace(q, target_standard_state=source), args),
                              ("inconsistent", q, replace(args, mixture_mu_J_per_mol=(0.,)))):
        take(f"tier.{label}", resolver.resolve_engine_basis, query, inp)
    parent = swap._receipt("Na2O", basis="parent", provider_mu0_J_per_mol=1000., reference_mu0_J_per_mol=400.)
    for label, row, receipt, value in (
        ("ok", swap._row(), swap._receipt(), .3), ("missing", swap._row(), None, .3),
        ("pseudo", swap._row(fit_target="pseudo"), swap._receipt(), .3),
        ("wrong", swap._row(), swap._receipt(phase="solid"), .3),
        ("failure", swap._row(exponent=2.), swap._receipt(), 1e200),
        ("parent", swap._row(), parent, .25),
        ("pressure", swap._row(), replace(parent, pressure_bar=2.), .25)):
        key = receipt.component_id if receipt else "NaO0.5"
        swaps = swap.ActivitySwapMap({key: value}, {key: receipt} if receipt else {})
        take(f"{label}.baseline", swap._evaluate, row, built_in=.5, activity_map=None)
        take(f"{label}.paired", swap._evaluate, row, built_in=.5, activity_map=swaps)
        take(f"{label}.diagnostics", swaps.diagnostic_payload)


def variants(payload):
    from simulator.vapour_rail import catalog as c
    fits = c.bound_effective_fit_evidence(payload)
    for emit in (False, True):
        for bound in (None, fits):
            yield f"u0={emit}.bound={bound is not None}", dict(
                emit_u0_request_rules=emit, bound_effective_fits=bound, u0_manifest=None)


def pressure_grid(take, evaluators):
    from simulator.vapour_rail import catalog as c, instrumentation

    for key, ev in evaluators.items():
        if ev is None:
            continue
        for point, t in (*grid._evaluation_temperatures(ev), ("below", 100.), ("above", 25000.)):
            for p in grid.PO2_GRID_BAR:
                case = f"{key}.{point}.{t}.{p}"
                result = take(case, ev.evaluate, t, source_activity=1., pO2_bar=p)
                if isinstance(result, c.PressureEvaluation):
                    take(case + ".notices", instrumentation.public_carrier_notices, result)


def catalogue(take):
    from simulator.vapour_rail import catalog as c, instrumentation
    from tests import test_vapour_batch_request as batch, test_vapour_rail_catalog as fixtures

    payload = batch._yaml("vapor_pressures.yaml")
    context = next(row for row in fixtures._live_bound_effective_fit_contexts() if row["species_id"] == "Fe")
    copied = fixtures._unevidenced_law_copy("Fe", context)
    for label, options in variants(payload):
        rail = c.compile_vapour_rail_catalog(payload, **options)
        # b-189-exempt: differential proof includes inactive rows
        evaluators = {key: row.evaluator for key, row in rail.species.items()}
        take(label + ".dispositions", lambda: {
            k: (s.validation_status, evaluators[k] is not None, s.source_reaction_activity)
            for k, s in rail.species.items()})
        take(label + ".rules", lambda: rail.request_rules)

        def fit():
            admitted = c.compile_vapour_rail_catalog(copied, **options)
            # b-189-exempt: measure bound-fit admission without hot-train selection
            return admitted.evaluator_for("Fe").evaluate(100., source_activity=.25, pO2_bar=1e-35)

        fe = take(label + ".copied.Fe", fit)
        if isinstance(fe, c.PressureEvaluation):
            take(label + ".copied.Fe.notices", instrumentation.public_carrier_notices, fe)
        sio = take(label + ".offband.SiO", evaluators["SiO"].evaluate, 100., source_activity=.25, pO2_bar=1e-35)
        if isinstance(sio, c.PressureEvaluation):
            take(label + ".offband.SiO.notices", instrumentation.public_carrier_notices, sio)
        evaluator_edges(lambda case, *a, **kw: take(label + "." + case, *a, **kw), rail, evaluators)
        if options["emit_u0_request_rules"] or options["bound_effective_fits"] is not None:
            for key, ev in evaluators.items():
                if ev is not None:
                    take(f"{label}.{key}", ev.evaluate, 1800., source_activity=1., pO2_bar=1.)
            continue
        take("legacy", rail.legacy_view)
        for key, ev in evaluators.items():
            if ev is not None and ev.reference_model.thermo_log10_pressure is not None:
                take(key + ".closure", grid._digest, grid._canonical(ev.reference_model))
                take(key + ".base_removed", hasattr, ev.reference_model, "_association_base")
        pressure_grid(take, evaluators)
        competing_notices(take, evaluators["CrO"])
    channel_edges(take)
    compiler_edges(take)
    small = batch._minimal_family("K", validation_status="pending_validation")
    k = c.compile_vapour_rail_catalog(small, u0_manifest=batch._u0_stub("K"))
    for enabled in (True, False):
        take(f"batch.{enabled}", k.resolve_batch, {"process.cleaned_melt": {"K": 1., "K2O": 1., "KO0.5": 1.}},
             batch._state_with_k_activity(temperature_K=1500., melt_activity_shadow_enabled=enabled),
             flux_activation_context=batch._pre_rg_activation_context("K"))
    small["schema_version"] = 0
    take("mutated", c.compile_vapour_rail_catalog, small, u0_manifest=batch._u0_stub("K"))
    source = "nasa-cea-thermo"
    oid = c._thermo_extract_dependencies(payload)[source]["observation_ids"][0]
    ref = dict(source_id=source, observation_id=oid)
    record = c._thermo_extract_observation(ref, field="probe")
    for phase in ("wrong", None):
        take(f"phase.{phase}", c._polynomial_from_thermo_record, family="nasa_cea_9",
             name=oid, record=dict(record, standard_state=phase))
    record["standard_state"] = "mutated"
    take("extract.reloaded", c._thermo_extract_observation, ref, field="probe")
    for count in (0, 2):
        extract = dict(source_id=source, species={"X": {"observations": [ref] * count}})
        with patch.object(c, "_load_thermo_extract", autospec=True, return_value=extract):
            take(f"matches.{count}", c._thermo_extract_observation, ref, field="probe")
    compile_lookups(take, payload)


def compile_lookups(take, payload):
    from simulator.vapour_rail import catalog as c

    captured = c._captured_association_base
    identities = []

    def admission(evaluator):
        base = captured(evaluator)
        if base is not None:
            closure = evaluator.reference_model.thermo_log10_pressure.__closure__
            identities.append((evaluator.species_id, any(cell.cell_contents is base for cell in closure)))
        return base

    resolve = c._thermo_extract_observation

    def observation(ref, *, field):
        record = resolve(ref, field=field)
        if case == "extract.coefficients.first" and field == "TiO.species_thermo[Ti]":
            record["segments"][0]["a_coefficients"] = [0.]
        return record

    for case in ("extract.valid", "extract.competing", "extract.coefficients.first"):
        if case == "extract.competing":
            row = payload["families"]["oxide_vapors_tio_family"]["physical_properties"]["species"]["TiO"]
            records = row["pressure_models"][0]["species_thermo"]
            for formula in ("TiO", "O2"):
                records[formula]["extract_ref"]["observation_id"] = "missing_" + formula
        c.clear_vapour_rail_compile_cache()
        with (
            patch.object(c, "_captured_association_base", autospec=True, side_effect=admission),
            patch.object(c, "_thermo_extract_observation", autospec=True,
                         side_effect=observation) as lookup,
        ):
            take(case, lambda: tuple(c.compile_vapour_rail_catalog(payload, emit_u0_request_rules=False).species))
        take(case + ".lookups", lambda: [(call.args[0]["source_id"], call.args[0]["observation_id"],
                                         call.kwargs["field"]) for call in lookup.call_args_list])
        if case == "extract.valid":
            take("composite.base_identity", tuple, identities)


def evaluator_edges(take, rail, evaluators):
    from simulator.vapour_rail import channels
    from tests import test_vapour_batch_request as batch

    for key in ("SiO", "CrO", "MnO_gas", "SiO2_gas", "P4O10"):
        row = rail.species[key]
        ev = evaluators[key]
        for i, (t, a, p) in enumerate(((0., 1., 1.), (math.nan, 1., 1.), (1800., -1., 1.),
                (1800., 0., 1.), (1800., math.inf, 1.), (1800., None, 1.), (1800., 1., None),
                (1800., 1., 0.), (1800., 1., math.nan), (100., 1e-320, 1e-35), (3000., 1e308, 101.))):
            take(f"{key}.edge.{i}", ev.evaluate, t, source_activity=a, pO2_bar=p)
        decl = row.source_reaction_activity
        if decl is not None:
            act = batch.SourceReactionActivity(decl.component_id, 1., batch.ActivityVerdictKind.STATUS_BEARING_VALUE,
                None, "explicit", decl.standard_state, "melt", "mu", "state", None, "fixture", ln_value=0.)
            for state in ("state", "wrong"):
                take(f"{key}.shadow.{state}", ev.evaluate_typed_shadow, 100., activity=act,
                     pO2_bar=1e-35, expected_component_id=decl.component_id,
                     expected_standard_state=decl.standard_state, expected_state_fingerprint=state)
    ev = evaluators["SiO"]
    oxygen = channels.o2_potential_from_pO2_bar(pO2_bar=1e-6, temperature_K=1800.,
        reaction_plane=channels.REACTION_PLANE_TRANSPORT_HEADSPACE, pO2_reference_bar=ev.pO2_reference_bar)
    take("typed", ev.evaluate, 1800., source_activity=.9, pO2_bar=1e-12,
         reaction_inputs=channels.ReactionThermoInputs("other", "state", {"a": .2, "b": .3},
                                                       {channels.CHANNEL_O2: oxygen}))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        take("warning.error", ev.evaluate, 1800., source_activity=1., pO2_bar=1e-35)


def competing_notices(take, evaluator):
    from simulator.vapour_rail import catalog as c
    from tests import test_vapour_batch_request as batch

    k = c.compile_vapour_rail_catalog(batch._minimal_family("K"), u0_manifest=batch._u0_stub("K"))
    # b-189-exempt: compare continuation-only and real temperature notices
    tabulated = k.evaluator_for("K")
    original = c.o2_potential_from_pO2_bar

    def plural(**kwargs):
        potential = original(**kwargs)
        notice = dict(reason="plural-only oxygen receipt", authority_level="extrapolated",
                      certified_band={"pO2_bar": [1e-30, 100.]})
        object.__setattr__(potential, "observation_or_setpoint_receipt", {
            "extrapolation_notice": [notice],
            "floor_inversion_notice": dict(notice, reason="explicit oxygen floor inversion")})
        return potential

    with patch.object(c, "o2_potential_from_pO2_bar", autospec=True, side_effect=plural):
        for t in (900., 1500.):
            take(f"plural.{t}", tabulated.evaluate, t, source_activity=.25, pO2_bar=1.)
        take("plural.199.0", evaluator.evaluate, 199., source_activity=1., pO2_bar=1.)


def channel_edges(take):
    from types import MappingProxyType
    from simulator.chemistry import vapor_pressure_common as pressure
    from simulator.vapour_rail import channels as ch, instrumentation as notices

    def publish():
        nested = MappingProxyType({"band": (1., 2.)})
        first = {"reason": "oxygen", "certified_band": nested}
        carrier = {"extra": {"extrapolation_notices": [first, {"continuation": "only"}, first,
                                                       {"reason": "temperature"}],
                             "floor_notice": [{"reason": "floor"}]}}
        target = {}
        notices.apply_public_carrier_notices(target, carrier)
        return target, notices.notice_attribute(target["extrapolation_notices"])

    take("publication", publish)
    owner = sys.modules[ch.GasChannelPotential.__module__]
    take("registry", dict, owner.CHANNEL_REGISTRY)
    for formula in (" O2 (g)", "O2", "O2+", "CO2"):
        take("dioxygen." + formula, ch.is_dioxygen_formula, formula)
    plane = ch.REACTION_PLANE_MELT_INTERFACE
    for path, module, fn, kwargs in (
        ("direct", __name__, ch.validate_physical_pO2_bar, {}),
        ("factory", ch.__name__, ch.o2_potential_from_pO2_bar, dict(temperature_K=1800., reaction_plane=plane)),
    ):
        with warnings.catch_warnings():
            warnings.filterwarnings("error", category=UserWarning, module=f"^{re.escape(module)}$")
            take("warning." + path, fn, pO2_bar=1e-35, **kwargs)

    original = ch.o2_potential_from_pO2_bar(pO2_bar=1., temperature_K=1800., reaction_plane=plane)
    registry = dict(owner.CHANNEL_REGISTRY)
    del registry[ch.CHANNEL_H2]
    registry[ch.CHANNEL_O2] = replace(registry[ch.CHANNEL_O2], gas_formula="changed")
    with patch.object(owner, "CHANNEL_REGISTRY", MappingProxyType(registry)):
        take("changed.replace", replace, original, state_fingerprint="next")
        take("removed.binding", ch.compile_channel_term_from_binding, participant_formula="H2",
             channel_id=ch.CHANNEL_H2, signed_nu=-.25, target_nu=1., required_plane=plane)
        take("removed.owner", ch.resolve_channel_potential, ch.CHANNEL_H2)
        take("changed.potential", ch.resolve_channel_potential, ch.CHANNEL_O2,
             temperature_K=1800., pO2_bar=1.)
    for channel in (ch.CHANNEL_O2, ch.CHANNEL_H2):
        term = take(channel + ".term", ch.compile_channel_term_from_binding,
                    participant_formula=owner.CHANNEL_REGISTRY[channel].gas_formula + "(g)",
                    channel_id=channel, signed_nu=-.25, target_nu=1., required_plane=plane)
        potential = take(channel + ".potential", ch.resolve_channel_potential, channel,
                         temperature_K=1800., pO2_bar=1e-35, authority=True)
        take(channel + ".inputs", ch.ReactionThermoInputs, "r", "state", {}, {channel: potential})
        take(channel + ".certify", potential.may_certify)
        take(channel + ".ratio", potential.as_log10_fugacity_ratio)
        take(channel + ".log", ch.channel_log10_contribution, term, potential)
        take(channel + ".linear", ch.channel_linear_mass_action_factor, term, potential)
    for oxygen, reference in ((1e-320, 1e100), (1e100, 1e-320)):
        for base10 in (True, False):
            take(f"ratio.{oxygen}.{base10}", ch._log_oxygen_ratio, oxygen, reference, base10=base10)
    for i, value in enumerate((False, 0., math.inf, "0.1")):
        take(f"physical.{i}", pressure._physical_pO2_bar, value)
        take(f"finite.{i}", pressure._require_finite_vapor_value, value, species="Fe", field="P")
    for flag in ("overflow_compatible", "zero_division_compatible"):
        take(flag, pressure._nonfinite_error, math.inf, species="Fe", field="P", **{flag: True})
    take("pow10", pressure._pow10_pressure_or_raise, 400., species="Fe", field="P")
    for i, pair in enumerate((None, (1,), ("a", 2), ("1", 2))):
        take(f"range.{i}", pressure._range_tuple, pair)


def compiler_edges(take):
    from copy import copy
    from openvapour.catalog import realize_log10_pressure_pa
    from simulator.vapour_rail import catalog as c, channels
    from tests import test_vapour_rail_catalog as fixtures, test_vapour_batch_request as batch
    from tests import test_vr4b_runtime_thermo_families as thermo
    from tests.test_t571_channels_phase1 import _o2_point_kwargs
    from simulator import engine_local_config as local

    def repeated():
        with warnings.catch_warnings(), patch.object(local, "_WARNING_REPEAT_COUNTS", {}):
            warnings.simplefilter("default")
            results = [channels.validate_physical_pO2_bar(1e-35) for _ in range(2)]
            local._flush_warning_repeat_summaries()
            return results

    take("oxygen.repeat", repeated)
    genuine = channels.o2_potential_from_pO2_bar(
        pO2_bar=1e-6, temperature_K=1800., reaction_plane=channels.REACTION_PLANE_MELT_INTERFACE)

    def forge():
        channels.GasChannelPotential(**_o2_point_kwargs(), _owner_grant=copy(genuine._owner_grant))
        return "accepted"

    take("forged", forge)
    endpoint = math.log10(math.nextafter(0., math.inf))
    for i, x in enumerate((math.nextafter(endpoint, -math.inf), endpoint, math.nextafter(endpoint, math.inf))):
        take(f"endpoint.{i}", realize_log10_pressure_pa, x)
    unbalanced = fixtures._reaction_fixture()
    row = unbalanced["families"]["potassium_test_family"]["physical_properties"]["species"]["K"]
    row["source_reactions"][0]["products"][1]["stoichiometry"] = .5

    def pure(bad_record=False, observable="pure_component_saturation_pressure"):
        model = dict(source_reaction_id="m_subl", species_thermo={
            "M": thermo._const_nasa7(standard_state="gas"),
            "M(cr)": thermo._const_nasa7(standard_state="condensed_solid", a7=2.)})
        reaction = dict(id="m_subl", reactants=[dict(formula="M(cr)", stoichiometry=1.)],
                        products=[dict(formula="M", stoichiometry=1.)])
        if bad_record:
            model["species_thermo"]["M"]["extract_ref"] = {}
        reference, exponent = c._compile_thermo_reference_model(
            species_id="M", row={"formula": "M", "source_reactions": [reaction]}, model=model,
            evaluator_family="nasa_cea_7", pressure_kind=observable,
            domain_low=400., domain_high=1500., pO2_exponent=0., pO2_exponent_declared=False,
            pO2_reference_bar=1.)
        return reference.log10_pressure(1000.), exponent

    take("pure", pure)
    take("observable.before.extract", pure, True)
    take("mixed.extract", pure, True, "equilibrium_partial_pressure")

    def psat_closure():
        psat, _ = c._compile_thermo_reference_model(
            species_id="M", row={}, model=dict(
                gas_thermo_record=thermo._const_nasa7(standard_state="gas"),
                condensed_thermo_record=thermo._const_nasa7(standard_state="condensed_solid", a7=2.)),
            evaluator_family="nasa_cea_7", pressure_kind="pure_component_saturation_pressure",
            domain_low=400., domain_high=1500., pO2_exponent=0., pO2_exponent_declared=False,
            pO2_reference_bar=1.)
        return grid._canonical(psat)

    take("psat.closure", psat_closure)
    take("bad.coefficients", c._compile_reference_model, "M", dict(evaluator_family="antoine", coefficients={}))
    take("bad.domain", c._domain_temperature_bounds, {"temperature_K": [1000., 500.]}, field="M")
    take("bad.family", c._normalize_thermo_family, "unknown", field="M")
    for value in (None, 1):
        take(f"formula.{value}", c._formula_atoms, value)
    unavailable = batch._minimal_family("K", availability="unavailable_pending_acquisition")
    model = unavailable["families"]["k_test_family"]["physical_properties"]["species"]["K"]["pressure_models"][0]
    model["reference_pressure_model"] = {}
    # b-189-exempt: a pending row must have no evaluator
    take("pending.valid", lambda: c.compile_vapour_rail_catalog(
        unavailable, emit_u0_request_rules=False).species["K"].evaluator is None)
    pending = batch._minimal_family("K", availability="invalid")
    pending["families"]["k_test_family"]["physical_properties"]["species"]["K"]["pressure_models"][0][
        "pressure_kind"] = "invalid"
    for label, payload in (("unbalanced", unbalanced), ("pending", pending)):
        take(label, lambda: tuple(c.compile_vapour_rail_catalog(payload, emit_u0_request_rules=False).species))


def gas_rows(take, rail):
    from simulator.chemistry import ellingham_graph as eg
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa
    from tests.chemistry.test_activity_swap import _row
    split = {"intrinsic_melt": 1e-12, "transport_headspace": 1e-6}
    for species in ("SiO", "Na", "SiO2_gas"):
        for i, channels in enumerate((split, {}, dict(split, transport_headspace=0.))):
            calls = []
            # b-189-exempt: isolate gas arithmetic from hot-train routing
            take(f"{species}.{i}", evaluate_gas_row_Pa, rail.evaluator_for(species), 1800.,
                 activity_callback=lambda: calls.append(True) or .5, oxygen_channels_bar=channels,
                 reference_pressure_kind="compiled_catalog")
            take(f"{species}.{i}.calls", len, calls)
    for field, activity, oxygen, options in (
        ("reference", 1., 1., dict(reference_pressure_Pa=math.inf)),
        ("activity", 2., 1., {}),
        ("oxygen", 1., 2., dict(pO2_exponent=1.)),
        ("sio", 1., .01, dict(sio_reference_fallback_bar=1.)),
    ):
        calls = []
        take("nonfinite." + field, evaluate_gas_row_Pa, {}, 1800., species="SiO",
             activity_callback=lambda: calls.append(True) or activity, oxygen_channels_bar={"pO2": oxygen},
             reference_pressure_kind="standard_pressure", reference_pressure_field="reference",
             activity_nonfinite_field="activity", oxygen_nonfinite_field="oxygen", sio_nonfinite_field="sio",
             **dict({"reference_pressure_Pa": 1e308}, **options))
        take("nonfinite." + field + ".calls", len, calls)
    take("activity.before.oxygen", evaluate_gas_row_Pa, {}, 1800., species="Na",
         activity_callback=lambda: 2., oxygen_channels_bar={"intrinsic_melt": 0.},
         reference_pressure_kind="standard_pressure", reference_pressure_Pa=1e308,
         activity_nonfinite_field="activity", oxygen_channel="intrinsic_melt", pO2_exponent=-.5)
    take("oxygen.zero", eg.effective_equilibrium_pressure_Pa, "Fe", 1800., 0., vapor_pressure_data={})
    for oxygen in (1e-9, 1e-320):
        calls = []
        take(f"SiO.legacy.{oxygen}", evaluate_gas_row_Pa, {}, 1800., species="SiO",
             activity_callback=lambda: calls.append(True) or .5, oxygen_channels_bar={"pO2": oxygen},
             reference_pressure_kind="standard_pressure", reference_pressure_Pa=10.,
             sio_reference_fallback_bar=1e-9)
        take(f"SiO.legacy.{oxygen}.calls", len, calls)
    for policy in ("finite_float", "log10_pa_le_308", "diagnostic_finite"):
        for a in (2., 308.1, 309., -400.):
            calls = []
            take(f"{policy}.{a}", evaluate_gas_row_Pa, _row(), 1800., species="Na",
                 activity_callback=lambda: calls.append(True) or .5, oxygen_channels_bar=split,
                 reference_pressure_kind="antoine", reference_antoine=dict(A=a, B=0., C=0.),
                 reference_pressure_policy=policy)
            take(f"{policy}.{a}.calls", len, calls)


def recorded_melt(take, sim, g):
    from simulator.melt_backend import liquid_reference, openimcc_bridge as bridge

    hot = json.loads(g.FIXTURE_PATH.read_text())["above_1950K_divergence"]
    d = hot["openimcc_outcome"]["simulator_refresh_selection"]
    native = d["openimcc_activities_by_oxide"]
    metadata = {key: d["openimcc_" + key] for key in (
        "pack_model_id", "pack_version", "pack_digest", "flags", "envelope_status",
        "extrapolated", "coverage", "acid_sink_ratio")}
    result = bridge.OpenImccCleanedMeltResult(SimpleNamespace(
        **metadata, openimcc_version=d["openimcc_version"], parent_oxide_x_star_ratios={},
        notices=[n for n in d["openimcc_notices"] if isinstance(n, str)]),
        {}, d["composition_policy"], native)

    def factor(parent, temperature_K, version, digest):
        ratio = d["seam"][parent]["openimcc_activity"] / native[parent]
        return ratio, d["vapour_liquid_standard"][parent], None

    with (patch.object(bridge, "evaluate_cleaned_melt", autospec=True, return_value=result) as solve,
          patch.object(bridge, "evaluate_gas", autospec=True, return_value={"Fe": 9876.5}) as gas,
          patch.object(liquid_reference, "vapour_factor", autospec=True, side_effect=factor)):
        outcome = take("openimcc.refresh", g._capture_fallback_via_simulator_refresh, sim,
                       temperature_K=hot["input"]["temperature_K"], oxygen=g.STANDARD_OXYGEN)
        solve.assert_called()
        gas.assert_not_called()
    if outcome["entrypoint_outcome"] != "completed" or "snapshot" not in outcome["fallback"]:
        raise AssertionError(outcome)
    selected = sim._last_vapor_pressure_diagnostic["high_t_melt_activity"]
    fe = selected["seam"]["FeO"]
    if (selected["provider"] != "openimcc" or fe["selected_activity"] == fe["below_cap_activity"]
            or fe["selected_activity"] != d["seam"]["FeO"]["selected_activity"]):
        raise AssertionError(fe)


def consumers(take):
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry import ellingham_graph as eg
    from simulator.diagnostic_helpers import alphamelts_volatility as vol, binary_pot_battery as battery
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.vapour_rail import catalog, wall_saturation
    from tests.chemistry import test_openvapour_frozen_baselines as frozen
    from tests.fixtures.openvapour import generate as g

    data, feeds, settings = (g._load_yaml(n + ".yaml") for n in ("vapor_pressures", "feedstocks", "setpoints"))
    rail = catalog.compile_vapour_rail_catalog(data.catalog_payload)
    gas_rows(take, rail)
    from engines.builtin.vapor_pressure import _record_activity_swap_reference
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa
    from tests.chemistry.test_activity_swap import ActivitySwapMap, _receipt

    swaps = ActivitySwapMap({"CaO": .2}, {"CaO": _receipt("CaO", phase="crystalline", temperature_K=1950.)},
                            {"intrinsic_melt": "imposed"})
    _record_activity_swap_reference(swaps, rail, "Ca2")
    calls = []
    take("compiled.pair", evaluate_gas_row_Pa, rail.evaluator_for_hot_train("Ca2", process_phase=None),
         1950., activity_callback=lambda: calls.append(True) or .4, activity_factor_activity=.4,
         oxygen_channels_bar={"intrinsic_melt": .1}, reference_pressure_kind="compiled_catalog",
         activity_map=swaps)
    take("compiled.calls", len, calls)
    take("compiled.diagnostics", swaps.diagnostic_payload)
    for name in ("Fe", "Mg", "Na"):
        take(name + ".saturation", eg.metal_saturation_pressure_Pa, name, 1800.)
        take(name + ".effective", eg.effective_equilibrium_pressure_Pa, name, 1800., 1e-12)
    for family in data.catalog_payload["families"].values():
        for key, row in family["physical_properties"]["species"].items():
            if row.get("wall_reactions"):
                take("wall." + key, wall_saturation.resolve_wall_saturation, row,
                     species_id=key, T_K=1800., pO2_Pa=1e-4)
    backend = AlphaMELTSBackend()
    for i, acts in enumerate(({}, {"FeO": .2, "SiO2": .6})):
        wt = {"FeO": 30., "SiO2": 70.}
        take(f"alpha.{i}", backend._activities_times_antoine, 1500., acts, wt, pO2_bar=1e-9)
        take(f"volatility.{i}", vol._analytical_vapor_pressures_from_activities, vapor_pressure_data=data,
             temperature_C=1500., pO2_bar=1e-9, melt_oxide_activities=acts, composition_wt_pct=wt)
    # Freeze before refresh mutates the fallback object. The historical snapshots
    # otherwise digest provenance and stringify exceptions.
    def snapshot(result):
        key = f"{case}.snapshot.{next(snapshots)}"
        take(key, lambda: result)
        return {"snapshot": key}

    def raw(value):
        if value is getattr(sim, "_last_vapor_pressure_diagnostic", None) and isinstance(value, dict):
            take(case + ".diagnostic", lambda: value)
            return value.copy()
        return value

    with patch.multiple(g, _normalize=raw, _typed_exception=lambda exc: exc,
                        _snapshot=snapshot, _refresh_diagnostic_snapshot=lambda value: value):
        for feed in g.FEEDSTOCKS:
            sim, _ = g._build_baseline_sim(feed, data, feeds, settings)
            sim.backend = None
            provider = BuiltinVaporPressureProvider(data)
            cell = battery._InternalAnalyticalBatteryBackend()
            case = feed
            mol = sim.atom_ledger.mol_by_account()["process.cleaned_melt"]
            kg, selection = g._battery_oxide_composition(feeds[feed])
            for label, t in (*g.TEMPERATURE_CASES_K, ("split", 1873.15)):
                case = g._case_id(feed, label)
                snapshots = count()
                args = dict(temperature_K=t, oxygen=g.SPLIT_OXYGEN if label == "split" else g.STANDARD_OXYGEN)
                take(case + ".refresh", g._capture_fallback_via_simulator_refresh, sim, **args)
                take(case + ".provider", provider.dispatch, g._provider_request(account_mol=mol,
                     species_formula_registry=sim.species_formula_registry, **args))
                take(case + ".battery", g._capture_battery_point, cell, composition_kg=kg, **args)
                take(case + ".bridge", g._capture_oxide_activity_bridge_case, feedstock_key=feed,
                     composition_wt_pct=selection["selected_composition_wt_pct"], vapor_pressure_data=data, **args)
            if feed == g.FEEDSTOCKS[0]:
                case, snapshots = "openimcc", count()
                recorded_melt(take, sim, g)
                case = "Fe.omitted"
                take("Fe.omitted", g._capture_fe_omitted_oxygen_observation, provider, sim.species_formula_registry)
                case = "Ag"
                take("Ag", g._capture_cleaned_melt_ag_refusal, sim.atom_ledger.kg_by_account()["process.cleaned_melt"],
                     temperature_K=1873.15, oxygen=g.STANDARD_OXYGEN)
                take("flux", g._capture_evaporation_flux_consumer, sim, temperature_K=1873.15, oxygen=g.STANDARD_OXYGEN)
        take("bridge.refusals", g._capture_oxide_activity_bridge_refusals)
        take("scorer", g._capture_battery_scorer_bridge_rows)
    sim = frozen._semantics_sim(data, feeds, settings)
    for allowed in (True, False):
        sim._allow_fallback_vapor = allowed
        for status, _ in (("ok", "ok"), *frozen._NON_OK_STATUS_CASES):
            eq = SimpleNamespace(vapor_pressures_Pa={"SiO": 12.5}, vapor_pressures_source={"SiO": "backend"},
                                 activity_coefficients={"SiO": .25}, warnings=[], diagnostics={})
            case = f"empty.{allowed}.{status!r}"
            with patch.object(sim, "_dispatch_only", autospec=True, return_value=frozen._empty_kernel_result(status)):
                take(case, sim._refresh_vapor_pressures_from_kernel, eq)
                take(case + ".after", lambda: (eq, sim._last_vapor_pressure_diagnostic))


def identities(take):
    from simulator.optimize.evaluate import DEFAULT_VAPOR_PRESSURE_PROVIDER_ID, _vapor_pressure_provider_code_fingerprint
    from simulator.vapour_rail import catalog as c
    from tests.test_vapour_batch_request import _yaml

    payload = _yaml("vapor_pressures.yaml")
    for label, options in variants(payload):
        take(label, c._compile_input_identity, payload, **options)
        hint = c._COMPILE_IDENTITY_HINTS[id(payload), options["emit_u0_request_rules"]]
        take(label + ".marshal", grid._sha256_bytes, hint[1])
    take("extracts", c._thermo_extract_dependencies, payload)
    take("provider", _vapor_pressure_provider_code_fingerprint, DEFAULT_VAPOR_PRESSURE_PROVIDER_ID)
    c.vapor_pressure_legacy_view(payload)
    take("legacy.keys", tuple, c._legacy_view_cache)

    registrations(take, c.compile_vapour_rail_catalog(payload))


def registrations(take, rail):
    from simulator.vapour_rail import run_disclosure as disclosure
    from simulator.vapour_rail.channels import ReactionThermoInputs

    # b-189-exempt: measure direct registration before replay
    evaluate = rail.evaluator_for("SiO").evaluate
    # b-189-exempt: count only the outer composite execution
    composite = rail.evaluator_for("AlO2")
    assert composite.reference_model.physical_composite_ood
    typed = ReactionThermoInputs("other", "state", {"a": .2, "b": .3})
    for name, method, temperature, activity, oxygen, inputs in (
        ("invalid", evaluate, 0., .5, 1., None),
        ("direct", evaluate, 100., .5, 1e-35, None),
        ("typed", evaluate, 2000., .9, 1., typed),
        ("composite", composite.evaluate, 2000., .9, 1., None),
        ("composite.outside", composite.evaluate, 100., .9, 1., None),
    ):
        with disclosure.disclosure_scope(inherit=False), patch.object(
            disclosure, "register_executed_law", autospec=True, side_effect=disclosure.register_executed_law
        ) as register:
            take(name, method, temperature, source_activity=activity, pO2_bar=oxygen, reaction_inputs=inputs)
            take(name + ".registrations", int, register.call_count)
            if name == "direct":
                snapshot = take("registered", disclosure.active_snapshot)
    with disclosure.disclosure_scope(inherit=False):
        disclosure.reregister_cached_disclosures(snapshot)
        take("replayed", disclosure.active_snapshot)


def replay(path, names):
    from scripts import compare_alphamelts as alpha, compare_engine_routes as routes
    from simulator.vapour_rail import run_disclosure as disclosure

    observe_call = routes.observe
    cell_type = public_name(routes.battery.EquilibrateCell)

    def capture(stack, owner, name, log, *, failure=None):
        def raised(exc):
            return dict(exception=exact(exc), **(failure(exc) if failure else {}))
        observe_call(stack, owner, name, log, failure=raised)

    data = {}
    # The cache hashes the binary. Use the same fixture bytes on every host.
    fixture = alpha.FIXTURES / "base.json"
    with (patch.object(alpha.local, "find_alphamelts_binary", autospec=True, return_value=fixture),
          patch.object(alpha, "observe_warnings", partial(trace.observe_warnings, include_module=True)),
          patch.object(routes, "exact", exact), patch.object(alpha, "exact", exact),
          patch.object(routes, "observe", capture), patch.object(alpha, "observe", capture)):
        for name in names:
            with disclosure.disclosure_scope(inherit=False):
                row = routes.record_case("battery." + name, path, "alphamelts")
                row["disclosures"] = exact(disclosure.active_snapshot())
                counts = row["counters"]
                warm = name in ("warm", "refusal_warm")
                expected = (1, 0, 0) if warm else (0, 0, 0) if name == "bypass" else (0, 1, 1)
                actual = tuple(counts.get(k, 0) for k in ("hits", "misses", "stores"))
                cell = row["result"][cell_type]
                status = "refusal" if name.startswith("refusal") else "ok"
                if (actual != expected or cell["status"] != status or
                        (name == "bypass" and any("engine_cache_key" in e for e in row["events"])) or
                        row["native_starts"] != int(not warm and status == "ok")):
                    raise AssertionError((name, counts, cell["status"], row["native_starts"]))
                data[name] = row
    return data


def cache_cases(write, read):
    from simulator import engine_cache as cache
    if read is not None and not read.is_file():
        raise FileNotFoundError(read)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cold.sqlite"
        data = replay(path, ("cold", "refusal", "warm", "refusal_warm", "bypass"))
        if write is not None:
            cache.snapshot_cache(path, write)
        fresh = Path(tmp) / "fresh.json"
        subprocess.run([sys.executable, __file__, "_warm", fresh, read or write or path], check=True)
        data["fresh"] = json.loads(fresh.read_text())
        data.update(replay(path, ("hot",)))
        return data


SECTIONS = dict(A=thermo, B=activities, C=catalogue, D=consumers, E=identities)


def record(out, section=None, write=None, read=None):
    if not section:
        with tempfile.TemporaryDirectory() as tmp, out.open("w") as stream:
            stream.write("{")
            for key in SECTIONS:
                part = Path(tmp) / key
                cmd = [sys.executable, __file__, "record", part, "--section", key]
                if key == "E" and (write or read):
                    cmd.extend(["--write-warm-cache" if write else "--read-warm-cache", write or read])
                subprocess.run(cmd, check=True)
                if key != "A":
                    stream.write(",")
                stream.write(part.read_text().strip()[1:-1])
            stream.write("}\n")
        return
    cases = observe(SECTIONS[section])
    if section == "E":
        cases["cache"] = cache_cases(write, read)
    with out.open("w") as stream:
        json.dump({section: cases}, stream, allow_nan=False, separators=(",", ":"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("record", "compare", "_warm"))
    parser.add_argument("out", type=Path)
    parser.add_argument("other", type=Path, nargs="?")
    parser.add_argument("--section", choices=SECTIONS)
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--write-warm-cache", type=Path)
    seed.add_argument("--read-warm-cache", type=Path)
    args = parser.parse_args()
    if args.action != "record" and args.other is None:
        parser.error("second path required")
    if args.action == "compare":
        sys.exit(compare(args.out, args.other))
    with patch.dict(sys.modules, openimcc=None):
        if args.action == "_warm":
            from scripts.compare_engine_routes import dump
            dump(args.out, replay(args.other, ("warm", "refusal_warm")))
        else:
            record(args.out, args.section, args.write_warm_cache, args.read_warm_cache)
