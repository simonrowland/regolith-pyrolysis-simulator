"""Scorer fO2 for Rego graphite + CO rows, against JANAF stated-CO anchors.

The anchors -16.590 and -16.129 are the JANAF C(gr) + 1/2 O2 = CO values
at 1 atm (1.01325 bar), not the Jakobsson–Oskarsson fit. Table I total
pressures are not all exactly 1 atm, so a row matches the anchor only when
its stated p_CO is close to 1 atm. Every row must match the production
JANAF resolver at its own stated pressure.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from simulator.battery.enums import Engine, Quantity
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.migrate import (
    bench_from_plain,
    experiment_from_plain,
    load_yaml,
    observation_from_plain,
)
from simulator.battery.records import Composition, nominal_pressure_pa
from simulator.battery.score import _oxygen_input_request
from simulator.oxygen_buffers import (
    CCO_IN_CALIBRATION_VALIDITY,
    CCO_OUT_OF_BAND_NOTICE,
    cco_buffered_fO2,
    log10_fo2_c_co_bar,
)
from simulator.physical_constants import PA_PER_BAR

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "rego-1985-na2o-sio2-transpiration"
WORK = ROOT / "data/literature/works/10.1007_bf02679722.yaml"
EXTRACT_V2 = ROOT / "data/literature/extracts-v2" / f"{SOURCE}.yaml"
# 1 atm in bar. JANAF anchors at this p_CO, from the C-093 formation table,
# not from the JO1994 coefficients.
ATM_BAR = 1.01325
JANAF_LOG_FO2_AT_1_ATM = {1573.15: -16.590, 1673.15: -16.129}
REGIME = "regime=stated_pCO_equals_P_bar"
NOT_THE_FIT = "not_JO1994_CCO_fit"


def _rego_bundle():
    work = load_yaml(WORK)
    experiments = {
        exp.experiment_id: exp
        for exp in (
            experiment_from_plain(raw) for raw in work.get("experiments") or []
        )
    }
    benches = {
        bench.id: bench
        for bench in (bench_from_plain(raw) for raw in work.get("benches") or [])
    }
    observations = [
        observation_from_plain(raw)
        for raw in (load_yaml(EXTRACT_V2).get("observations") or [])
    ]
    return experiments, benches, observations


def test_janaf_resolver_matches_one_atmosphere_anchors() -> None:
    for temperature_K, anchor in JANAF_LOG_FO2_AT_1_ATM.items():
        resolved = log10_fo2_c_co_bar(temperature_K, ATM_BAR)
        assert resolved == pytest.approx(anchor, abs=0.005)
        assert resolved < -16.0


def test_scorer_commands_stated_co_janaf_on_rego_partial_pressure_rows() -> None:
    experiments, benches, observations = _rego_bundle()
    matched = {temperature: 0 for temperature in JANAF_LOG_FO2_AT_1_ATM}
    anchor_hits = {temperature: 0 for temperature in JANAF_LOG_FO2_AT_1_ATM}
    for observation in observations:
        identity = observation.identity
        if not isinstance(identity, Identity):
            continue
        if quantity_token(identity) is not Quantity.P_PARTIAL:
            continue
        temperature_state = identity.temperature_K
        if (
            temperature_state is None
            or not temperature_state.is_value
            or temperature_state.value is None
        ):
            continue
        temperature = float(temperature_state.value)
        anchor_T = next(
            (
                candidate
                for candidate in JANAF_LOG_FO2_AT_1_ATM
                if math.isclose(temperature, candidate, abs_tol=1e-6)
            ),
            None,
        )
        if anchor_T is None:
            continue
        pressure_pa = nominal_pressure_pa(identity.total_pressure_Pa)
        assert pressure_pa is not None
        p_co_bar = float(pressure_pa) / PA_PER_BAR
        composition = None
        composition_state = identity.composition
        if (
            composition_state is not None
            and composition_state.is_value
            and isinstance(composition_state.value, Composition)
        ):
            composition = composition_state.value
        experiment = experiments[observation.experiment_id]
        bench = benches[experiment.bench_id]
        notices: list = []
        decision = _oxygen_input_request(
            engine=Engine.INTERNAL_ANALYTICAL,
            channel="internal-analytical",
            sources=("rego-stated-co",),
            identity=identity,
            requested=identity.composition,
            quantity=Quantity.P_PARTIAL,
            composition_value=composition,
            input_notices=notices,
            observation=observation,
            experiment=experiment,
            bench=bench,
            temperature_K=temperature,
        )
        assert decision.mode == "commanded"
        assert decision.po2_bar is not None and decision.po2_bar > 0.0
        scorer_log = math.log10(decision.po2_bar)
        expected = log10_fo2_c_co_bar(temperature, p_co_bar)
        assert scorer_log == pytest.approx(expected, abs=0.005)
        assert scorer_log < -16.0
        assert any(
            REGIME in notice.reason and NOT_THE_FIT in notice.reason
            for notice in notices
        )
        matched[anchor_T] += 1
        if abs(scorer_log - JANAF_LOG_FO2_AT_1_ATM[anchor_T]) <= 0.005:
            anchor_hits[anchor_T] += 1
    assert matched == {1573.15: 15, 1673.15: 16}
    assert anchor_hits[1573.15] >= 1
    assert anchor_hits[1673.15] >= 1


def test_one_atmosphere_cco_api_stays_out_of_band() -> None:
    for temperature_K, anchor in JANAF_LOG_FO2_AT_1_ATM.items():
        point = cco_buffered_fO2(temperature_K, ATM_BAR, reference_buffer=None)
        assert CCO_OUT_OF_BAND_NOTICE in point.validity
        assert point.log10_fO2_bar == pytest.approx(anchor, abs=0.005)


def test_jo1994_fit_still_applies_inside_its_calibrated_band() -> None:
    # Calibrated-field pin already owned by the CCO buffer tests.
    point = cco_buffered_fO2(1473.15, 10_000.0, reference_buffer=None)
    assert point.validity == CCO_IN_CALIBRATION_VALIDITY
    assert point.log10_fO2_bar.hex() == "-0x1.2a112bd90b710p+3"
    stated = log10_fo2_c_co_bar(1473.15, 10_000.0)
    assert point.log10_fO2_bar != pytest.approx(stated, abs=1e-3)
