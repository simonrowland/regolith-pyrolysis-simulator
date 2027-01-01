"""The package resource is a reproducible projection of the live catalogue."""

from copy import deepcopy
from dataclasses import astuple
from unittest.mock import patch
import warnings

from openvapour import _pressure_data, catalog as physical
from scripts import compare_gas_routes as gas, generate_openvapour_catalog as generate
from simulator.vapour_rail import catalog
from simulator.yaml_cache import load_cached_safe_yaml


def test_pressure_resource_is_current():
    payload = load_cached_safe_yaml(generate.SOURCE.read_bytes())
    reversed_families = dict(reversed(list(payload["families"].items())))
    catalog.clear_vapour_rail_compile_cache()
    try:
        catalog.compile_vapour_rail_catalog(dict(payload, families=reversed_families), emit_u0_request_rules=False)
        expected = generate.projection()
    finally:
        catalog.clear_vapour_rail_compile_cache()
    assert generate.OUTPUT.read_bytes() == generate.render(expected)
    assert gas.exact(_pressure_data.load()) == gas.exact(expected)


def test_physical_text_requires_exact_source():
    payload = deepcopy(load_cached_safe_yaml(generate.SOURCE.read_bytes()))
    source = {key: row for family in payload["families"].values()
              for key, row in family["physical_properties"]["species"].items()}
    rows = generate._physical_rows(payload)
    for species, path, before, after in generate._PHYSICAL_TEXT:
        for key in species:
            original, projected = source[key], rows[key]
            for part in path[:-1]:
                original, projected = original[part], projected[part]
            assert original[path[-1]] == before
            assert projected[path[-1]] == after != before
    source["SO2"]["reaction"]["basis"] += " Revised phase."
    try:
        generate._physical_rows(payload)
    except ValueError as exc:
        assert "SO2" in str(exc) and "basis" in str(exc)
    else:
        raise AssertionError("changed saturation basis silently overwritten")


def _outcomes(evaluators):
    cases = {}

    def take(case, evaluate, *args, **kwargs):
        try:
            result = evaluate(*args, **kwargs)
        except Exception as error:
            cases[case] = gas.exact(error)
        else:
            if case.endswith(".notices"):
                # Diagnostic admission belongs to the simulator's evidence policy.
                cases[case] = gas.exact({k: v for k, v in result.items()
                                         if k != "diagnostic_admission_notice"})
            else:
                cases[case] = gas.exact((astuple(result), getattr(result, "numerical_status", None),
                                         result.extrapolation_notice))
            return result

    # A continuation-only notice is intentionally absent from public notices.
    notice = {}
    log_pressure = evaluators["SiO"]._out_of_domain_log10_continuation(100., temperature_notice=notice)
    cases["SiO.continuation"] = gas.exact((log_pressure, notice))
    with warnings.catch_warnings(), patch.object(
        catalog.CompiledPressureEvaluator, "_floor_notice", autospec=True, return_value=None
    ):
        warnings.simplefilter("ignore")
        gas.pressure_grid(take, evaluators)
        for key, ev in evaluators.items():
            if ev is not None:
                take(key + ".invalid", ev.evaluate, 0., source_activity=1., pO2_bar=1.)
    return cases


def test_pressure_resource_matches_live_catalogue():
    payload = load_cached_safe_yaml(generate.SOURCE.read_bytes())
    rail = catalog.compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    data = _pressure_data.load()
    projected = _pressure_data.compile_models(data)
    citations = {
        key: row["provenance_disclosure"]["source_citation"]["status"]
        for family in payload["families"].values()
        for key, row in family["physical_properties"]["species"].items()
    }
    assert list(projected) == list(citations)
    assert projected.keys() == rail.species.keys()
    live = {}
    for key in projected:
        species = rail.species[key]
        entry = data["models"][key]
        assert entry["row"]["source_citation_status"] == citations[key]
        assert entry["family_id"] == species.family_id
        assert entry["validation_status"] == species.validation_status.value
        assert physical._model_surface(key, entry["model"]) == (
            species.pressure_observable, species.valid_temperature_K
        )
        # b-189-exempt: compare pending and inactive rows too
        live[key] = species.evaluator
        assert (projected[key] is None) == (live[key] is None), key
        if live[key] is not None:
            assert projected[key].evaluator_family == live[key].evaluator_family
            assert projected[key].oxygen_fugacity_channel == live[key].oxygen_fugacity_channel
    expected = _outcomes(live)
    actual = _outcomes(projected)
    assert list(actual) == list(expected)
    assert any(k.endswith(".notices") and v["map"]
               for k, v in actual.items())
    for case, value in expected.items():
        assert actual[case] == value, case


def test_extract_refusal_order():
    payload = load_cached_safe_yaml(generate.SOURCE.read_bytes())
    data = _pressure_data.load()
    records = data["models"]["TiO"]["model"]["species_thermo"]
    first, missing = (records[key]["extract_ref"] for key in ("Ti", "TiO"))
    source = missing["source_id"]
    observations = data["extracts"][source]["observations"]
    del observations[missing["observation_id"]]
    extract = deepcopy(catalog._load_thermo_extract(source, field="TiO"))
    for row in extract["species"].values():
        row["observations"] = [obs for obs in row["observations"]
                               if obs["observation_id"] != missing["observation_id"]]
    load = catalog._load_thermo_extract

    def altered(source_id, *, field):
        if source_id == source:
            return extract
        return load(source_id, field=field)

    def refusal(compile_model, *args, **kwargs):
        try:
            compile_model(*args, **kwargs)
        except catalog.CatalogCompileError as exc:
            return type(exc), str(exc)
        raise AssertionError("invalid catalogue compiled")

    with (
        patch.object(catalog, "_load_thermo_extract", autospec=True, side_effect=altered),
        patch.dict(catalog._THERMO_OBSERVATION_CACHE, clear=True),
    ):
        for bad_first in (False, True):
            if bad_first:
                oid = first["observation_id"]
                observations[oid]["segments"][0]["a_coefficients"] = [0.]
                record, = (obs for row in extract["species"].values() for obs in row["observations"]
                           if obs["observation_id"] == oid)
                record["values"]["segments"][0]["a_coefficients"] = [0.]
            catalog._THERMO_OBSERVATION_CACHE.clear()
            catalog.clear_vapour_rail_compile_cache()
            expected = refusal(catalog.compile_vapour_rail_catalog, payload, emit_u0_request_rules=False)
            assert ("NASA-9 segment" if bad_first else missing["observation_id"]) in expected[1]
            assert refusal(_pressure_data.compile_models, data) == expected
