"""Hand-built compiled rows shared by the simulator and isolated package checks."""

import math

from openvapour.nasa_cea import Nasa7Segment, NasaCeaPolynomial, reaction_equilibrium_constant
from openvapour.shomate import ShomatePolynomial, ShomateSegment


def pressures(catalog):
    band = (500., 2000.)
    nasa = NasaCeaPolynomial("M", "nasa_cea_7", "gas", (
        Nasa7Segment(*band, (2.5, 0., 0., 0., 0., 12000., 1.)),))
    shomate = ShomatePolynomial("M", "gas", (
        ShomateSegment(*band, (25., 1., 0., 0., 0., 45., 110., 0.)),))

    def reference(poly):
        def log_pressure(t):
            k = reaction_equilibrium_constant([(1., poly.evaluate(t)), (-1., 0.)])
            return math.log10(poly.reference_pressure_Pa * k)
        return catalog._ReferencePressureModel(poly.family, {}, (), log_pressure)

    models = (catalog._ReferencePressureModel("antoine", dict(A=8., B=5000., C=-50.), ()),
              reference(nasa), reference(shomate))
    result = {}
    for model in models:
        ev = catalog.CompiledPressureEvaluator(
            "M", model.evaluator_family, catalog.PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE,
            "M", band, catalog.ValidationStatus.VALIDATED, model,
            catalog.DEFAULT_EXTRAPOLATION_POLICY, "outside", "acquire",
            activity_exponent=1., pO2_exponent=-.5,
        )
        result[model.evaluator_family] = ev.evaluate(1500., source_activity=.25, pO2_bar=.1).pressure_pa.hex()
    return result


EXPECTED = {
    "antoine": "0x1.b8082b52e478ap+14",
    "nasa_cea_7": "0x1.ebc79f693b38ep+28",
    "shomate": "0x1.a0bded8b80cb8p+27",
}


def compiled_pressures(catalog):
    kinetics = dict(extrapolation_policy=catalog.DEFAULT_EXTRAPOLATION_POLICY,
                    out_of_range_status="outside", acquisition_flag="acquire")
    result = {}
    for family, coefficients in (
        ("antoine", dict(A=7., B=4500., C=-40.)),
        ("nasa_cea_7", [2.5, 0., 0., 0., 0., 12000., 1.]),
        ("shomate", [25., 1., 0., 0., 0., 45., 110., 0.]),
    ):
        model = dict(evaluator_family=family, species_basis="M",
                     pressure_kind="pure_component_saturation_pressure",
                     valid_domain={"temperature_K": [500., 2000.]})
        if family == "antoine":
            model["coefficients"] = coefficients
        else:
            for phase, values in (("gas", coefficients), ("condensed", [1.] + [0.] * (len(coefficients) - 1))):
                model[phase + "_thermo_record"] = dict(
                    standard_state=phase, segments=[dict(T_min_K=500., T_max_K=2000., coefficients=values)])
        ev = catalog._compile_evaluator(
            family_id="metal", species_id="M", row={"formula": "M"}, model=model,
            validation_status=catalog.ValidationStatus.VALIDATED, kinetics=kinetics)
        result[family] = ev.evaluate(1500.).pressure_pa.hex()
    return result


COMPILED_EXPECTED = {
    "antoine": "0x1.029e216cbfabep+13",
    "nasa_cea_7": "0x1.2095c68305216p+20",
    "shomate": "0x1.1b1b9aa9142b9p+28",
}


def check_pressure_resource():
    from openvapour import _pressure_data
    models = _pressure_data.compile_models(_pressure_data.load())
    assert len(models) == 231 and list(models.values()).count(None) == 14
    samples = {}
    for ev in models.values():
        if ev is None or samples.get(ev.evaluator_family, 0) == 2:
            continue
        temperature = sum(ev.valid_temperature_K) / 2
        result = ev.evaluate(temperature, source_activity=1., pO2_bar=1.)
        assert result.pressure_pa > 0
        samples[ev.evaluator_family] = samples.get(ev.evaluator_family, 0) + 1
    assert samples == dict(antoine=2, nasa_cea_9=2, shomate=2, tabulated_equilibrium=2, standard_reaction_term=2)
