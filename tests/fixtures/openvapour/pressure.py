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
