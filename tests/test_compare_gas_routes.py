"""Small route samples and independent negative controls for exact gas records."""
from dataclasses import dataclass, replace
from decimal import Decimal
import json
import math
from pkgutil import resolve_name
import struct
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import warnings

import pytest

from scripts import compare_gas_routes as gas


@pytest.mark.parametrize("field,before,after,expected", [
    ("pressure", 1., math.nextafter(1., math.inf), "pressure.f64: '3ff0000000000000' != '3ff0000000000001'"),
    ("notices", ["floor", "floor"], ["floor"], "notices[1]: 'floor' != '<missing>'"),
    ("key", b"cache-A", b"cache-B", "key.bytes: '63616368652d41' != '63616368652d42'"),
])
def test_compare_detects_change(tmp_path, capsys, field, before, after, expected):
    paths = tmp_path / "base", tmp_path / "out"
    for path, value in zip(paths, (before, after)):
        path.write_text(json.dumps({"E": {field: gas.exact(value)}}))
    assert gas.compare(*paths) == 1
    assert capsys.readouterr().out.strip() == "E." + expected


def test_refusal_losing_only_its_cause():
    from engines import antoine

    with pytest.raises(antoine._AntoineCoefficientRefusal) as caught:
        antoine._read_antoine_coefficients({"A": "bad"})
    before = gas.exact(caught.value)
    caught.value.__cause__ = None
    assert list(gas.differences(before, gas.exact(caught.value), "refusal")) == [
        f"refusal.cause: {before['cause']!r} != None"]


def test_compare_reports_each_path_up_to_section_limit(tmp_path, capsys):
    paths = tmp_path / "base", tmp_path / "out"
    for path, n in zip(paths, (1, 2)):
        path.write_text(json.dumps({"A": [n] * 51, "B": [n] * 2}))
    assert gas.compare(*paths) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 52
    assert lines[-3:] == ["A[49]: 1 != 2", "B[0]: 1 != 2", "B[1]: 1 != 2"]


def test_order_and_scalar_types():
    assert gas.exact({"a": 1, "b": 2}) != gas.exact({"b": 2, "a": 1})
    assert gas.exact(Decimal("1.00")) != gas.exact(1.)
    assert gas.exact(Decimal("1.00")) != gas.exact(Decimal("1"))
    assert gas.exact(-0.) != gas.exact(0.)
    assert list(gas.differences(1, True, "scalar"))


def test_thermo_refusal_preserves_class_cause_and_arguments():
    cases = gas.observe(gas.thermo)
    error = cases["parse.3"]["result"]
    assert error["error"] == "engines.antoine._AntoineCoefficientRefusal"
    assert error["cause"]["error"] == "builtins.ValueError"
    assert error["args"]["tuple"] == [error["text"]]
    assert dict(error["fields"]["map"])["coefficient"] == "A"
    assert cases["ab"]["result"]["tuple"][0] == gas.exact(float.fromhex("0x1.9ab8ac22ada95p+3"))
    assert "simulator.vapour_rail.nasa_cea.ThermoState" in cases["nasa_cea_9.1000.0"]["result"]


def test_activity_sample():
    cases = gas.observe(gas.scalars)
    assert cases["finite.3"]["result"] == gas.exact(float.fromhex("0x1.0cccccccccccdp+1"))
    assert cases["real.0.True"]["result"] is False
    assert cases["real.1.True"]["result"] is True
    assert list(cases["roles.0"]["result"]) == ["simulator.chemistry.standard_state.CatalogStandardStateRoles"]


def test_evaluator_notices_and_repeated_warnings():
    @dataclass
    class Result:
        pressure_pa: float

    def evaluate(temperature_K, *, source_activity=None, pO2_bar=None, reaction_inputs=None):
        for _ in range(2):
            warnings.warn("outside")
        result = Result(0.)
        result.numerical_status = "floor"
        result.extrapolation_notices = ["a", "a"]
        return result

    evaluator = SimpleNamespace(evaluate=evaluate, valid_temperature_K=(1000., 2000.))
    cases = gas.observe(gas.pressure_grid, {"K": evaluator, "missing": None})
    case = cases["K.low.1000.0.1.0"]
    assert [event["message"] for event in case["events"]] == ["outside", "outside"]
    row, = case["result"].values()
    assert row["numerical_status"] == "floor"
    assert row["extrapolation_notices"] == ["a", "a"]


def consumer_cases():
    from tests.test_vapour_batch_request import _minimal_family, _u0_stub
    from simulator.vapour_rail.catalog import compile_vapour_rail_catalog

    rail = compile_vapour_rail_catalog(_minimal_family("K"), u0_manifest=_u0_stub("K"))
    with patch.object(rail, "evaluator_for", autospec=True, return_value=rail.evaluator_for("K")):
        return gas.observe(gas.gas_rows, rail)


def test_consumer_lazy_callback_and_threshold():
    cases = consumer_cases()
    assert cases["log10_pa_le_308.308.1"]["result"]["error"].endswith("GasRowReferencePressureRefusal")
    assert cases["finite_float.2.0.calls"]["result"] == 1
    assert cases["SiO.0.calls"]["result"] == 1


def test_warm_replay_with_engine_double(tmp_path):
    result = tmp_path / "replay.json"
    subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path

sys.modules["openimcc"] = None
from scripts.compare_gas_routes import replay
from scripts.compare_engine_routes import dump

cases = replay(Path(sys.argv[1]), ("cold", "refusal", "warm", "refusal_warm"))
dump(Path(sys.argv[2]), cases)
""", tmp_path / "cache", result], cwd=gas.ROOT, check=True)
    cases = json.loads(result.read_text())
    for name in ("cold", "refusal"):
        assert cases[name]["counters"]["stores"] == 1
        assert cases[name]["native_starts"] == int(name == "cold")
    for name in ("warm", "refusal_warm"):
        assert cases[name]["counters"]["hits"] == 1
        assert cases[name]["native_starts"] == 0


def reject_dust(fn, *args, **kw):
    with patch("simulator.chemistry.melt_activity._MELT_INVENTORY_NUMERICAL_DUST_MOL", 0.):
        return fn(*args, **kw)


def ignore_pressure(fn, **kw):
    if kw["receipt"].component_id == "Na2O":
        kw["receipt"] = replace(kw["receipt"], pressure_bar=kw["reference_state"]["reference_pressure_bar"])
    return fn(**kw)


def accept_copy(fn, potential):
    from simulator.vapour_rail import channels

    grant = potential._owner_grant
    key = grant.channel_id, grant.owner_id, grant.source_kind, grant.refusal_only
    with patch.dict(channels._MINTED_OWNER_GRANTS, {key: grant}):
        return fn(potential)


def double_callback(fn, *args, **kw):
    if kw.get("sio_reference_fallback_bar"):
        kw["activity_callback"]()
    return fn(*args, **kw)


def availability_first(fn, species_id, model):
    from simulator.vapour_rail import catalog

    catalog._pressure_model_availability(model, species_id)
    return fn(species_id, model)


def untranslated(fn, pO2_bar):
    from simulator.vapour_rail.channels import validate_physical_pO2_bar

    return validate_physical_pO2_bar(pO2_bar)


def test_channel_receipts_and_refusal_bases():
    from simulator.vapour_rail.channels import CHANNEL_H2, CHANNEL_O2

    cases = gas.observe(gas.channel_edges)
    for path in ("direct", "factory"):
        error = cases["warning." + path]["result"]
        assert error["error"] == "builtins.UserWarning"
        assert "pO2_outside_evaluator_band" in error["text"]
    assert cases[CHANNEL_O2 + ".potential"]["events"][0]["module"] == "simulator.vapour_rail.channels"
    for key in ("removed.binding", "removed.owner"):
        assert cases[key]["result"]["text"] == f"unknown channel_id {CHANNEL_H2!r}"
    for key in ("changed.potential", "changed.replace"):
        assert cases[key]["result"]["error"] == "builtins.ValueError"
        assert cases[key]["result"]["text"] == "gas_formula 'O2' disagrees with registry 'changed'"
    assert cases[CHANNEL_O2 + ".certify"]["result"] is True
    assert cases[CHANNEL_H2 + ".log"]["result"]["error"] == "simulator.vapour_rail.channels.ChannelEvaluationError"
    assert "builtins.OverflowError" in cases["overflow_compatible"]["result"]["bases"]
    assert "builtins.ZeroDivisionError" in cases["zero_division_compatible"]["result"]["bases"]
    target, notices = cases["publication"]["result"]["tuple"]
    assert list(dict(target["map"])) == ["extrapolation_notices", "floor_notice"]
    assert [dict(n["map"])["reason"] for n in notices] == ["oxygen", "temperature"]


def test_default_oxygen_repeat_summary():
    case = gas.observe(gas.compiler_edges)["oxygen.repeat"]
    assert case["result"] == gas.exact([1e-35, 1e-35])
    warning, summary = case["events"]
    assert warning["warning"] == "UserWarning"
    assert warning["module"] == gas.__name__
    assert "pO2_outside_evaluator_band" in warning["message"]
    assert summary["message"] == (
        "simulator.vapour_rail.channels.validate_physical_pO2_bar:"
        "pO2_outside_evaluator_band: 1 repeats suppressed"
    )


def number(encoded):
    return struct.unpack(">d", bytes.fromhex(encoded["f64"]))[0]


def refusal(result, cls, text):
    assert result["error"] == gas.public_name(cls)
    assert text in result["text"]


def check_outcomes(case, before, after):
    from simulator.chemistry.vapor_pressure_common import EllinghamPressureRefusal
    from simulator.vapour_rail import activity, catalog, channels, nasa_cea
    from tests import test_shomate

    if case == "mixed":
        refusal(before, nasa_cea.NasaCeaDomainError, "objects at 900.0 K and 1100.0 K")
        assert 0. < number(after) < math.inf
    elif case == "shomate.700.0":
        segment = test_shomate._o2_segment()
        for answer, coefficient in ((before, 35.), (after, segment.coefficients[0])):
            state = answer[gas.public_name(nasa_cea.ThermoState)]
            expected = replace(segment, coefficients=(coefficient, *segment.coefficients[1:]))
            assert state["T_K"] == gas.exact(700.)
            assert state["cp_over_R"] == gas.exact(expected.evaluate(700.).cp_over_R)
    elif case == "signed.-1e-12":
        assert before == gas.exact({"SiO2": 1.})
        refusal(after, ValueError, "melt inventory for 'FeO' must be finite and non-negative")
    elif case == "tier.both":
        key = gas.public_name(activity.SourceReactionActivity)
        value, rejected = before[key], after[key]
        assert value["verdict"] == gas.exact(activity.ActivityVerdictKind.STATUS_BEARING_VALUE)
        assert 0. < number(value["value"]) < 1.
        assert value["reason"] == "tier_a_method_pending_independent_validation"
        assert rejected["value"] is None
        assert rejected["verdict"] == gas.exact(activity.ActivityVerdictKind.REFUSAL)
        assert rejected["refusal_code"] == gas.exact(activity.ActivityRefusalCode.CONSISTENCY_GATE_FAILED)
        assert rejected["detail"] == "direct-mu and activity-plus-offset transforms disagree"
    elif case == "pressure.diagnostics":
        skipped, admitted = (dict(dict(v["map"])["records"][0]["map"]) for v in (before, after))
        assert skipped["disposition"] == "standard_state_correction_unavailable"
        assert skipped["detail"] == "receipt pressure does not match the physical reference"
        assert skipped["pressure_provider_Pa"] is None
        assert admitted["disposition"] == "admitted"
        assert number(admitted["pressure_provider_Pa"]) > number(admitted["pressure_builtin_Pa"]) > 0.
    elif case == "plural.199.0":
        key = gas.public_name(catalog.PressureEvaluation)
        first, second = before[key], after[key]
        temperature, oxygen = first["extrapolation_notice"], second["extrapolation_notice"]
        assert "outside domain" in dict(temperature["map"])["reason"]
        assert dict(oxygen["map"])["reason"] == "plural-only oxygen receipt"
        assert first["extrapolation_notices"][:2] == [temperature, oxygen]
        assert second["extrapolation_notices"][:2] == [oxygen, temperature]
        assert first["out_of_range"] and second["out_of_range"]
        assert first["pressure_pa"] == second["pressure_pa"]
        assert first["status"] == second["status"] == catalog.OUT_OF_RANGE_STATUS
    elif case == "forged":
        refusal(before, channels.ChannelConstructionError, "owner grant is not the identity-registered object")
        assert after == "accepted"
    elif case == "oxygen.zero":
        message = "pO2_bar must be finite and positive; got 0.0"
        refusal(before, EllinghamPressureRefusal, message)
        refusal(after, ValueError, message)
        assert before["cause"] == after
    elif case == "SiO.legacy.1e-09.calls":
        assert (before, after) == (1, 2)
    elif case == "endpoint.1":
        assert before == gas.exact((math.ulp(0.), None))
        assert after == gas.exact((math.ulp(0.), "numerical_underflow_floor"))
    elif case == "unbalanced":
        refusal(before, catalog.CatalogCompileError, "K: source reaction is not atom balanced: {'O': 0.5}")
        assert after == gas.exact(("K",))
    elif case == "pure":
        refusal(before, catalog.CatalogCompileError,
                "M: pure_component_saturation_pressure must not declare source_reaction_id")
        log_pressure, exponent = after["tuple"]
        # The balanced M(cr) sublimation fixture has K = exp(-2) at unit activity.
        assert 10. ** number(log_pressure) == pytest.approx(13533.52832366127, rel=1e-12)
        assert exponent == gas.exact(0.)
    elif case == "pending":
        refusal(before, catalog.CatalogCompileError, "K: unknown pressure observable 'invalid'")
        refusal(before["cause"], ValueError, "'invalid' is not a valid PressureObservable")
        refusal(after, catalog.CatalogCompileError, "K.pressure_models[0].availability must be one of")
        refusal(after["cause"], ValueError, "'invalid' is not a valid PressureModelAvailability")
    else:
        pytest.fail(case)


@pytest.mark.parametrize("probe,case,target,mutation", [
    (gas.thermo, "mixed", "openvapour.nasa_cea._reaction_delta_g_over_RT",
     lambda fn, terms: fn([(nu, state.g_over_RT) for nu, state in terms])),
    (gas.thermo, "shomate.700.0", "vapour_rail.shomate.ShomatePolynomial.segment_for",
     lambda fn, self, T_K: self.segments[0] if T_K == 700. else fn(self, T_K)),
    (gas.activity_edges, "signed.-1e-12", "chemistry.melt_activity.single_cation_mole_fractions", reject_dust),
    (gas.activity_edges, "tier.both", "vapour_rail.melt_activity_resolver.MeltActivityResolver.resolve_engine_basis",
     lambda fn, self, query, engine: fn(self, query, replace(engine, engine_ln_activities=(0.,)))),
    (gas.activity_edges, "pressure.diagnostics", "chemistry.activity_swap._receipt_activity", ignore_pressure),
    (gas.competing_notices, "plural.199.0", "openvapour.notices.explicit_singular_notice",
     lambda fn, carrier, key: carrier[key][0] if isinstance(carrier.get(key), list) else fn(carrier, key)),
    (gas.compiler_edges, "forged", "vapour_rail.channels.GasChannelPotential.__post_init__", accept_copy),
    (consumer_cases, "oxygen.zero", "chemistry.ellingham_graph._physical_pO2_bar", untranslated),
    (consumer_cases, "SiO.legacy.1e-09.calls", "chemistry.openvapour.evaluate_gas_row_Pa", double_callback),
    (gas.compiler_edges, "endpoint.1", "openvapour.catalog.realize_log10_pressure_pa",
     lambda fn, log10_pressure: fn(math.nextafter(log10_pressure, -math.inf))
     if log10_pressure == math.log10(math.ulp(0.)) else fn(log10_pressure)),
    (gas.compiler_edges, "unbalanced", "vapour_rail.catalog._validate_balanced_reaction", lambda fn, *a, **kw: None),
    (gas.compiler_edges, "pure", "vapour_rail.catalog._compile_thermo_reference_model",
     lambda fn, **kw: fn(**dict(kw, pressure_kind="equilibrium_partial_pressure"))),
    (gas.compiler_edges, "pending", "vapour_rail.catalog._model_surface", availability_first),
])
def test_detects_route_mutation(probe, case, target, mutation):
    from simulator.vapour_rail import catalog

    args = ()
    if probe is gas.competing_notices:
        from tests.test_vapour_batch_request import _yaml
        rail = catalog.compile_vapour_rail_catalog(_yaml("vapor_pressures.yaml"), emit_u0_request_rules=False)
        args = (rail.evaluator_for("CrO"),)

    def record():
        return (probe() if probe is consumer_cases else gas.observe(probe, *args))[case]["result"]

    if not target.startswith("openvapour."):
        target = "simulator." + target
    original = resolve_name(target)
    before = record()
    try:
        with patch(target, autospec=True,
                   side_effect=lambda *a, **kw: mutation(original, *a, **kw)) as changed:
            after = record()
            assert changed.called
    finally:
        if probe is gas.compiler_edges:
            catalog.clear_vapour_rail_compile_cache()
    check_outcomes(case, before, after)
    assert list(gas.differences(before, after, case))
