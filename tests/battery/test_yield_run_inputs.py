from copy import deepcopy
from dataclasses import replace
import math
from decimal import Decimal

import pytest

from simulator.battery import residue, score
from simulator.battery.enums import Engine, Quantity, RefusalReason


@pytest.fixture(scope="module")
def runs():
    return score.load_score_context(sources=("neuman-2026", "wang-2001"))


def _loss(context, label):
    return next(
        row for row in context.observations.values()
        if score.quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and label in (row.locator.note or "")
    )


@pytest.mark.parametrize(
    "label,mass,seconds,silica",
    [
        # Supplement S1 gram weights and Table 1 fused bead average.
        ("row 1-1;", "0.00002088", 10, 44.1),
        # S1 2-6 is weighed but has no matching Table 1 residue assay.
        ("row 2-6;", "0.00001784", 20, 44.1),
        # Table 2 initial mg and minutes, Table 1 starting comp. b.
        ("row=SC1;", "0.0001653", 3600, 33.8),
        ("row=SC5;", "0.0001663", 0, 33.8),
    ],
)
def test_yield_integrates_printed_charge(runs, label, mass, seconds, silica, monkeypatch):
    row = _loss(runs, label)
    original = residue.predict_mass_loss_fraction
    results = []

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        results.append((args[1], kwargs["observation"], result))
        return result

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", capture)
    engine = Engine.INTERNAL_ANALYTICAL if "SC" in label else Engine.OPENIMCC
    residual, candidate = score.compile_residual(row, engine, context=runs)
    assert residual.numeric is not None, residual.refusal
    experiment, inputs, result = results[0]
    assert any("mass_loss_schedule_assumption" in n.reason for n in residual.notices)
    if "SC" in label:
        # 900 to 1800 C at 20 C/min = 45 one-minute midpoints.
        _, _, segments = residue._mass_loss_thermal_segments(experiment, 2073.15, float(seconds))
        heating = residue._ramp_segments(1173.15, 2073.15, 20 / 60)
        dwell = ((2073.15, float(seconds)),) if seconds else ()
        assert repr(segments) == repr(heating + dwell)
        assert segments[0] == (1183.15, 60)
        assert segments[44] == (2063.15, 60)
        assert sum(t for _, t in segments) == 2700 + seconds
        assert segments[45:] == (((2073.15, seconds),) if seconds else ())
    else:
        assert residue._mass_loss_thermal_segments(experiment, 2273.15, seconds) == (
            2273.15, 0.0, ((2273.15, seconds),)
        )
        decision = residue._mass_loss_method_for_prediction(
            experiment, observation=inputs, temperature_K=2273.15
        )
        if label == "row 1-1;":
            assert decision.buffered_fO2_log == math.log10(101325 / 100000)
            assert "101325" in decision.pressure_assumption
        else:
            assert decision.buffered_fO2_log == -2.33
        assert any("mass_loss_fixed_oxide_stoichiometry" in n.reason for n in residual.notices)
    assert inputs.point_conditions["sample_mass_kg"].state.value == Decimal(mass)
    assert inputs.point_conditions["starting_composition"].state.value["SiO2"] == Decimal(str(silica))
    assert float(result.engine_metadata["duration_s"]) == seconds
    assert "mass_loss_area_default" in result.engine_metadata
    assert any(
        "mass_loss_area_default" in notice.reason for notice in residual.notices
    )
    assert candidate.value.point >= 0
    if "SC" in label:
        assert "element_loss" not in (candidate.provenance or {})
    else:
        assert any("bulk_loss_not_explained_by_evaporation" in n.reason
                   and "0.95%, 2.27%, 4.59%" in n.reason for n in residual.notices)
        loss = candidate.provenance["element_loss"]
        if label == "row 2-6;":
            assert all(x["refusal"] == "missing_assay" for x in loss["ln_fraction_left"].values())
        else:
            assert len(loss["derived_from"]) == 6
            assert all("table_1" in key for key in loss["derived_from"])
            assert loss["independent"] is False
            assert loss["ln_fraction_left"]["K2O"]["refusal"] == "basis_mismatch"


def test_measured_gain_does_not_control_geometry(runs, monkeypatch):
    row = _loss(runs, "row 1-1;")
    assert row.value.point < 0
    experiment = runs.experiments[row.experiment_id]
    siblings = runs._observations_by_experiment[row.experiment_id]
    inputs = score._yield_run_inputs(row, experiment, siblings)
    assert "starting_composition" in inputs.point_conditions
    _, baseline = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=runs)
    assert baseline is not None

    # Keep the same located input, mutate both the workbook endpoint and assay.
    document = deepcopy(score._literature_extract(row.source_id))
    count = 0
    for block in document["species"].values():
        for entry in block.get("context") or ():
            for record in entry.get("values", {}).get("rows", []):
                if "ending_weight_g_as_printed" in record:
                    record["ending_weight_g_as_printed"] = "0.001"
                    count += 1
    assert count == 97  # 49 S1 rows and 48 reprints in S2
    original = score.load_yaml
    monkeypatch.setattr(score, "load_yaml", lambda p: document if p.stem == row.source_id else original(p))
    score._literature_extract.cache_clear()
    score._printed_run_inputs.cache_clear()
    try:
        changed = replace(runs, observations={
            key: replace(o, value=replace(o.value, point=Decimal("0.8")))
            if score.quantity_token(o.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and o.value.point is not None else o
            for key, o in runs.observations.items()
        })
        for reference in (inputs, replace(row, value=replace(row.value, point=Decimal("0.8")))):
            _, candidate = score.compile_residual(reference, Engine.INTERNAL_ANALYTICAL, context=changed)
            assert candidate.value.point == baseline.value.point
    finally:
        score._literature_extract.cache_clear()
        score._printed_run_inputs.cache_clear()


@pytest.mark.parametrize("competing", [False, True])
def test_foreign_or_ambiguous_start_refuses_with_valid_charge(runs, competing):
    row = _loss(runs, "row=SC1;")
    experiment = runs.experiments[row.experiment_id]
    sibling = next(
        o for o in runs._observations_by_experiment[row.experiment_id]
        if score.quantity_token(o.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and score._residue_sample_token(o) == "SC1"
        and "starting_composition" in o.point_conditions
    )
    assert score._resolved_mass_kg(row, "SC1", experiment)[0] == Decimal("0.0001653")
    start = sibling.point_conditions["starting_composition"]
    other = replace(start, locator=replace(
        start.locator, page=start.locator.page if competing else 4, paragraph="other batch",
    ))
    foreign = replace(sibling, point_conditions={"starting_composition": other})
    candidates = [foreign, sibling] if competing else [foreign]
    assert score._yield_run_inputs(row, experiment, candidates) is row


def test_untyped_sample_alone_cannot_supply_start(runs):
    row = _loss(runs, "row 1-1;")
    isolated = replace(runs, observations={row.observation_id: row})
    result, _ = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=isolated)
    assert result.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert result.refusal.detail["reason"] == "initial_composition_not_stated"


def test_point_start_precedes_experiment_charge(runs):
    from simulator.battery.enums import AmountBasis
    from simulator.battery.records import Composition, Located, State

    row = _loss(runs, "row 1-1;")
    experiment = runs.experiments[row.experiment_id]
    sample = replace(
        experiment.sample,
        initial_composition=Located(State.of(Composition(
            basis="oxide", amount_basis=AmountBasis.MASS_PERCENT,
            components=(("MgO", Decimal(100)),),
        )), row.locator),
    )
    point = replace(row, point_conditions={
        "starting_composition": Located(State.of({"SiO2": Decimal(100)}), row.locator),
    })
    assert residue._initial_oxide_wt_percent(sample, point) == {"SiO2": 100}
    assert score._starting_oxide_weights(point, replace(experiment, sample=sample))[0] == {
        "SiO2": Decimal(100)
    }


@pytest.mark.parametrize("label,carrier", [
    ("row 1-1;", "O2"),
    ("row 2-2;", "Ar"),  # printed mixture
    ("row 2-6;", "Ar"),  # mix from matching printed condition
])
def test_levitated_charge_film_and_free_limit(runs, monkeypatch, label, carrier):
    row = _loss(runs, label)
    integrate = residue._hashimoto_integrate_geometry
    calls = []

    def capture(*args, **kwargs):
        result = integrate(*args, **kwargs)
        calls.append((args, kwargs, result))
        return result

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", capture)
    residual, _ = score.compile_residual(row, Engine.OPENIMCC, context=runs)
    assert residual.numeric is not None, residual.refusal
    args, options, film = calls[0]
    assert options.get("carrier_pressure_Pa") == 101325
    assert options["carrier_gas"] == carrier
    assert any("film_without_gas_reaction" in n.reason for n in residual.notices)
    assert options["gas_film_length_m"] == pytest.approx(
        math.sqrt(options["initial_area_m2"] / math.pi)
    )
    assert any("nozzle not printed, film is a lower bound" in n.reason for n in residual.notices)
    assert any("cm3/min reference state unprinted" in n.reason for n in residual.notices)
    flow = args[2].sample_flow
    assert flow.flow_cm3_min == 375
    assert flow.velocity_m_s is None
    if carrier == "Ar":
        assert dict(flow.mixture) == pytest.approx({"Ar": 0.95, "CO2": 0.03045, "CO": 0.01955})
    if label == "row 2-6;":
        assert any("gas mix from the same printed condition" in n.reason for n in residual.notices)
        # Independent cross-section estimate at the hold (film 1285.65 K).
        # Wilke viscosity 60.52 µPa s, actual flow in m³/s at the inlet.
        diameter = (6 * 17.84e-6 / (math.pi * 2700))**(1 / 3)
        mass = 0.95 * 0.039948 + 0.03045 * 0.044010 + 0.01955 * 0.028010
        mdot = 101325 * mass / (8.314462618 * 298.15) * 375e-6 / 60
        point, lower, _ = flow.transport(carrier, 101325, 1285.65, options["gas_film_length_m"])
        assert options["gas_film_length_m"] == pytest.approx(diameter)
        assert point == pytest.approx(4 * mdot / (math.pi * diameter * 60.52e-6), rel=5e-4)
        assert point == lower
    # Hold chemistry fixed to isolate transport in the molecular limit.
    free = integrate(*args, **dict(options, carrier_pressure_Pa=None))
    dilute = integrate(*args, **dict(options, carrier_pressure_Pa=1e-10))
    assert dilute.inventory_mol == free.inventory_mol
    assert film.inventory_mol != free.inventory_mol


def test_formula_transport_proxy_and_printed_film_length(runs, monkeypatch):
    from engines.builtin import evaporation_flux as flux

    proxies = flux._EVAPORATION_LJ_PROXY_MOLAR_MASSES
    assert "MgO" not in proxies
    assert flux._SAMPLE_LJ_PROXY_MOLAR_MASSES["MgO"] == proxies["MgO_gas"]
    monkeypatch.setattr(
        residue, "_mass_loss_printed_crucible_inner_diameter_m",
        lambda experiment: (0.002, "printed"),
    )
    result, _ = score.compile_residual(_loss(runs, "row 1-1;"), Engine.OPENIMCC, context=runs)
    reasons = [notice.reason for notice in result.notices]
    assert any("mass_loss_forced_film" in r and "0.002" in r for r in reasons)
    assert any("transport_proxy" in r and "MgO" in r and "SiO" in r for r in reasons)


def test_partial_transport_discloses_free_loss_share(runs, monkeypatch):
    from engines.builtin import evaporation_flux as flux

    monkeypatch.delitem(flux._SAMPLE_LJ_PROXY_MOLAR_MASSES, "MgO")
    result, _ = score.compile_residual(_loss(runs, "row 1-1;"), Engine.OPENIMCC, context=runs)
    assert result.numeric is not None
    missing = [n.reason for n in result.notices if "missing_transport_parameters: MgO;" in n.reason]
    assert len(missing) == 1
    assert 0 < float(missing[0].split("free_loss_share=")[1]) < 1


@pytest.mark.parametrize("label,pa", [("row 4-4;", 26.584867718554596), ("row 4-1;", 0.0026584867718554596)])
def test_levitation_uses_calibrated_iw_identity(runs, label, pa):
    row = _loss(runs, label)
    assert float(row.identity.fO2_Pa.value) == pa
    decision = residue._mass_loss_method_for_prediction(
        runs.experiments[row.experiment_id], observation=row, temperature_K=2073.15
    )
    assert decision.buffered_fO2_log == math.log10(pa / 100000)
    # Both IW settings use reactive CO/CO2 diluted in argon.
    assert any("film_without_gas_reaction" in flag for flag in decision.flags)


@pytest.mark.parametrize("all_missing", [False, True])
def test_preheat_corner_cannot_drop_missing_transport(monkeypatch, all_missing):
    from engines.builtin import evaporation_flux as flux

    monkeypatch.delitem(flux._SAMPLE_LJ_PROXY_MOLAR_MASSES, "MgO")
    channels = [
        residue.ResidueChannel(name, name, parent, 1.0, "fixture")
        for name, parent in [("MgO", "MgO"), ("Mg", "MgO"), ("O2", None)]
        if not all_missing or name != "Mg"
    ]
    with pytest.raises(residue.ResidueInventoryRefusal, match="MgO") as error:
        residue._mass_loss_corner_bounds(
            {"MgO": 1.0}, channels,
            lambda inventory, logp: {"MgO": 1.0, "Mg": 1.0, "O2": 100000.0},
            unsourced=("MgO", "Mg"), temperature_K=2073.15, area_m2=1e-5,
            duration_s=10, include_sourced=True, carrier_pressure_Pa=101325,
            gas_film_length_m=0.002, buffered_fO2_log=0.0,
        )
    assert error.value.reason == "missing_transport_parameters"
    assert error.value.detail == "MgO"


@pytest.mark.parametrize("printed,missing_method", [(False, False), (True, False), (False, True)])
def test_film_diameter_tracks_only_equivalent_sphere(runs, monkeypatch, printed, missing_method):
    if printed:
        monkeypatch.setattr(
            residue, "_mass_loss_printed_crucible_inner_diameter_m",
            lambda experiment: (0.002, "printed"),
        )
    integrate = residue.integrate_residue_inventory
    steps = []

    def capture(*args, **kwargs):
        if kwargs.get("carrier_pressure_Pa"):
            steps.append((kwargs["area_evolution_m2"][0], kwargs["gas_film_length_m"]))
        return integrate(*args, **kwargs)

    monkeypatch.setattr(residue, "integrate_residue_inventory", capture)
    row = _loss(runs, "row 3-5;")
    if missing_method:
        # Use the printed hold alone so the forward schedule cannot enable
        # sphere_film on behalf of the missing-method route.
        experiment = runs.experiments[row.experiment_id]
        inputs = score._yield_run_inputs(row, experiment, runs._observations_by_experiment[row.experiment_id])
        result = residue.predict_mass_loss_fraction(
            Engine.OPENIMCC.value, replace(experiment, method=None, thermal_schedule=None),
            temperature_K=float(row.identity.temperature_K.value), observation=inputs,
        )
        assert result.mass_loss_fraction > 0
        reasons = result.engine_flags
    else:
        result, _ = score.compile_residual(row, Engine.OPENIMCC, context=runs)
        assert result.numeric is not None
        reasons = [n.reason for n in result.notices]
    (a0, d0), (a1, d1) = steps[:2]
    assert a1 < a0
    assert d1 == pytest.approx(d0 if printed else d0 * math.sqrt(a1 / a0))
    if not printed:
        assert d1 < d0
    expected = "stagnant film estimate (Sh = 2); convection omitted" if missing_method else "Ranz-Marshall"
    assert any(expected in reason for reason in reasons)
    assert not any("lower bound on loss" in reason for reason in reasons)
    assert any("film_without_gas_reaction" in reason for reason in reasons)


def test_alkali_loss_on_retained_basis(runs):
    row = _loss(runs, "row 2-7;")
    siblings = runs._observations_by_experiment[row.experiment_id]
    run = score._yield_run_inputs(row, runs.experiments[row.experiment_id], siblings)
    predicted = {"Na2O": 0.8, "K2O": 0.9}
    _, candidate = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=runs)
    saved = score.to_plain(candidate)["provenance"]["element_loss"]
    assert float(saved["ln_fraction_left"]["K2O"]["predicted"]) < 0
    loss = score._element_loss(run, siblings, predicted, runs.experiments[row.experiment_id])
    na, k = (loss["ln_fraction_left"][x] for x in predicted)
    # Independent Table 1 mass-balance checks in g per 100 g charge.
    assert na["observed"] == pytest.approx(math.log1p(-0.629047 / 2.47), abs=1e-6)
    assert k["observed"] == pytest.approx(math.log1p(-0.439744 / 1.72), abs=1e-6)
    assert k["residual"] == pytest.approx(math.log(0.9) - k["observed"])
    assert k["null"] == 0 and k["null_residual"] == -k["observed"]
    ratio = loss["ln_K_over_ln_Na"]
    assert ratio["diagnostic"] and ratio["null_refusal"] == "undefined_zero_over_zero"
    assert ratio["predicted"] == pytest.approx(math.log(0.9) / math.log(0.8))
    assert ratio["observed"] == pytest.approx(k["observed"] / na["observed"])

    # Synthetic 2x enrichment of the basis. Exactly 10% loss is excluded.
    start = run.point_conditions["starting_composition"].state.value
    def project(**changes):
        assay = [
            replace(o, value=replace(o.value, point=2 * changes.get(
                o.identity.species.formula, start[o.identity.species.formula]
            )))
            for o in siblings if o.observation_id in loss["derived_from"]
        ]
        return score._element_loss(run, assay, predicted, runs.experiments[row.experiment_id])

    exact = project(Na2O=start["Na2O"] * Decimal("0.9"), K2O=Decimal("1"))
    assert exact["ln_K_over_ln_Na"]["refusal"] == "loss_not_above_10_percent"
    gain = project(K2O=start["K2O"] + 1, FeO=start["FeO"] + 1)
    assert gain["ln_fraction_left"]["K2O"]["refusal"] == "apparent_gain"
    assert gain["ln_fraction_left"]["Na2O"]["refusal"] == "below_resolution"
    bad = project(FeO=start["FeO"] + 1, MgO=start["MgO"] + 1)
    assert all(x == {"refusal": "basis_mismatch"} for x in bad["ln_fraction_left"].values())


@pytest.mark.parametrize("engine", [Engine.INTERNAL_ANALYTICAL, Engine.OPENIMCC])
def test_bead_yield_and_oxide_cells_share_one_forward_inventory(runs, monkeypatch, engine):
    bulk = _loss(runs, "row 2-7;")
    cells = [
        row for row in runs._observations_by_experiment[bulk.experiment_id]
        if score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and score._residue_sample_token(row) == "2-7"
        and row.identity.species.formula in ("Na2O", "K2O")
    ]
    assert len(cells) == 2
    context = replace(runs, observations={o.observation_id: o for o in [bulk, *cells]})
    calls = []
    predict = residue.predict_mass_loss_fraction

    def capture(*args, **kwargs):
        result = predict(*args, **kwargs)
        result = replace(result, engine_flags=(*result.engine_flags, "openimcc_extrapolated"))
        calls.append((kwargs["observation"], result))
        return result

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", capture)
    rows, candidates = score.score_store(context, engines=(engine,))
    assert len(calls) == 1
    inputs, result = calls[0]
    assert inputs.observation_id == bulk.observation_id
    assert inputs.provenance["forward_yield"]
    assert len(rows) == 3
    for row in rows:
        assert row.numeric is not None, row.refusal
        candidate = candidates[row.candidate]
        assert candidate.authority is score.Authority.EXTRAPOLATED
        notice = next(n for n in row.notices if n.reason == "openimcc_extrapolated")
        assert notice.kind is score.NoticeKind.OUT_OF_CERTIFIED_BAND
        assert notice.affected_quantities == (score.quantity_token(candidate.identity),)
        assert any("bulk_loss_not_explained_by_evaporation" in n.reason for n in row.notices) == (
            row.reference == bulk.observation_id
        )
        if row.reference == bulk.observation_id:
            assert float(candidate.value.point) == result.mass_loss_fraction
            assert "element_loss" in candidate.provenance
        else:
            oxide = context.observations[row.reference].identity.species.formula
            assert float(candidate.value.point) == result.composition_wt_pct[oxide]
            assert any("mass_loss_levitation_jet" in n.reason for n in row.notices)
            assert not any("congruent oxygen balance" in n.reason for n in row.notices)


@pytest.mark.parametrize("reason", [
    "forward_temperature_mismatch", "forward_duration_mismatch", "ambiguous_forward_bead",
])
def test_conflicting_bead_refuses_shared_inventory_and_diagnostics(runs, reason):
    bulk = _loss(runs, "row 2-7;")
    siblings = runs._observations_by_experiment[bulk.experiment_id]
    cells = [
        row for row in siblings
        if score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and score._residue_sample_token(row) == "2-7"
    ]
    cell = cells[0]
    rows = [bulk, *cells[1:]]
    if reason == "forward_temperature_mismatch":
        cell = replace(cell, identity=replace(
            cell.identity, temperature_K=score.State.of(score.temperature_of(bulk.identity) + 1)
        ))
    elif reason == "forward_duration_mismatch":
        cell = replace(cell, point_conditions={
            **cell.point_conditions,
            "duration_s": score.Located(score.State.of(Decimal("1234")), cell.locator),
        })
    else:
        rows.append(replace(bulk, observation_id=bulk.observation_id + "-repeat"))
    rows.append(cell)
    experiment = runs.experiments[bulk.experiment_id]
    key = bulk.source_id, bulk.experiment_id, "2-7"
    assert score._forward_beads(experiment, rows)[key] == (None, reason)
    for run in rows:
        if score.quantity_token(run.identity) is Quantity.MASS_LOSS_FRACTION:
            inputs = score._yield_run_inputs(run, experiment, rows)
            loss = score._element_loss(inputs, rows, {}, experiment)
            assert all(line == {"refusal": reason} for line in loss["ln_fraction_left"].values())


@pytest.mark.parametrize("refused_run", [True, False], ids=["run_refused", "cell_refused"])
def test_shared_refusal_keeps_run_classification(runs, monkeypatch, refused_run):
    run = _loss(runs, "row 2-7;")
    cell = next(
        row for row in runs._observations_by_experiment[run.experiment_id]
        if score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and score._residue_sample_token(row) == "2-7"
        and row.identity.species.formula == "Na2O"
    )
    # A successful integral still cannot project an oxide absent from the charge.
    cell = replace(cell, identity=replace(
        cell.identity, species=replace(cell.identity.species, formula="XeO3")
    ))
    engine = Engine.INTERNAL_ANALYTICAL
    authority = score.Authority.REFUSED if refused_run else score.Authority.EXTRAPOLATED
    notice = score.Notice(
        kind=score.NoticeKind.OUT_OF_CERTIFIED_BAND,
        affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
        reason="openimcc_extrapolated", origin="engine",
    )
    bulk = score.EnginePrediction(
        engine=engine, channel="yield", authority=authority,
        execution=score.Execution(state=(
            score.ExecutionState.ATTEMPTED_UNAVAILABLE if refused_run else score.ExecutionState.PRODUCED
        )),
        value=None if refused_run else Decimal("0.01"),
        refusal_reason=RefusalReason.ATTEMPTED_UNAVAILABLE if refused_run else None,
        refusal_detail={"reason": "nonconvergence"} if refused_run else {},
        notices=(notice, replace(notice, reason="bulk_loss_not_explained_by_evaporation: repeats")),
    )
    monkeypatch.setattr(score, "_score_predict_with_engine", lambda *args, **kwargs: bulk)
    result = score._forward_bead_prediction(runs, cell, run, engine, {})
    assert result.value is None
    assert result.refusal_detail["reason"] == (
        "nonconvergence" if refused_run else "oxide_not_in_starting_charge"
    )
    assert result.authority is authority
    assert replace(notice, affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,)) in result.notices
    assert all(Quantity.MASS_LOSS_FRACTION not in n.affected_quantities for n in result.notices)
    assert not any("bulk_loss_not_explained_by_evaporation" in n.reason for n in result.notices)


def test_unscheduled_tga_keeps_fixed_film_and_green_yield(monkeypatch):
    source = "yang-teng-seetharaman-2012-vanadium-evaporation"
    context = score.load_score_context(sources=(source,))
    row = context.observations[f"{source}::yang_2012_results_air_mass_loss_fraction"]
    integrate = residue._hashimoto_integrate_geometry
    films = []

    def capture(*args, **kwargs):
        if kwargs.get("carrier_pressure_Pa"):
            films.append((kwargs["gas_film_length_m"], kwargs.get("sphere_film", False)))
        return integrate(*args, **kwargs)

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", capture)
    residual, candidate = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=context)
    assert residual.numeric is not None, residual.refusal
    # Green 9d0427a71a predicts zero here, so the number alone cannot catch
    # an enabled shrinking diameter on an inventory that never loses mass.
    assert candidate.value.point == 0
    assert films and all(diameter > 0 and not shrinking for diameter, shrinking in films)


def test_printed_levitation_flow_vetoes_a_vacuum_donor(runs):
    row = score._yield_flow_conditions(_loss(runs, "row 2-2;"))
    declaration = score._literature_extract("wang-2001-solar-melt-evaporation-residues")["extraction"]
    row = replace(row, provenance={**(row.provenance or {}), "residue_alpha": declaration})
    decision = residue._mass_loss_method_for_prediction(
        runs.experiments[row.experiment_id], observation=row,
        temperature_K=float(row.identity.temperature_K.value),
    )
    assert decision.sample_flow.flow_cm3_min == 375
    assert decision.carrier_gas == "Ar"
    assert not decision.vacuum_alpha
    assert any("declared vacuum conflicts with printed gas" in flag and "CO2" in flag
               for flag in decision.flags)


def test_levitated_mixture_uses_located_fractions_or_discloses_still_film(runs):
    row = score._yield_flow_conditions(_loss(runs, "row 2-2;"))
    experiment = runs.experiments[row.experiment_id]
    conditions = dict(row.point_conditions)
    label = conditions["atmosphere"]
    conditions["atmosphere"] = replace(
        label, state=score.State.of(label.state.value.replace("; ", ";  ")),
    )

    def decision():
        return residue._mass_loss_method_for_prediction(
            experiment, observation=replace(row, point_conditions=conditions),
            temperature_K=float(row.identity.temperature_K.value),
        )

    assert dict(decision().sample_flow.mixture) == pytest.approx(
        {"Ar": 0.95, "CO2": 0.03045, "CO": 0.01955}
    )
    del conditions["gas_composition"]
    fallback = decision()
    assert fallback.sample_flow is None
    assert fallback.carrier_gas == "Ar"
    assert any("no located gas mole fractions" in flag for flag in fallback.flags)
    assert any("Sh = 2" in flag for flag in fallback.flags)

    environment = experiment.pressure_environment
    sweep = environment.sweep_gas
    argon = replace(sweep, state=score.State.of(replace(sweep.state.value, species="Ar")))
    experiment = replace(experiment, pressure_environment=replace(environment, sweep_gas=argon))
    conditions["atmosphere"] = replace(label, state=score.State.of("Ar + CO2"))
    fallback = decision()
    assert fallback.sample_flow is None
    assert fallback.carrier_gas == "Ar"
    assert any("retaining stagnant film with carrier=Ar" in flag for flag in fallback.flags)


@pytest.fixture
def forward_key(monkeypatch):
    keys = []

    def lookup(cache, source_id, engine, selected_experiment_ids=None, *, value=None):
        keys.append(score._residue_prediction_cache_key(source_id, engine, selected_experiment_ids))
        raise LookupError("key captured")

    monkeypatch.setattr(score, "_residue_prediction_cache_entry", lookup)

    def capture(context, run):
        with pytest.raises(LookupError, match="key captured"):
            score._forward_bead_prediction(context, run, run, Engine.OPENIMCC, {})
        return keys.pop()

    return capture


@pytest.mark.parametrize("field, values", [
    ("gas_velocity_m_s", (Decimal(12), Decimal(13))),
    ("gas_flow_rate_cm3_min", (Decimal(374), Decimal(376))),
    ("gas_composition", (Decimal("0.03045"), Decimal("0.000765"))),
])
def test_forward_bead_cache_separates_printed_flow(runs, forward_key, field, values):
    row = score._yield_flow_conditions(_loss(runs, "row 2-2;"))
    keys = []
    for value in values:
        if field == "gas_composition":
            gas = row.point_conditions[field].state.value
            value = replace(gas, components=(
                ("Ar", Decimal("0.95")), ("CO2", value), ("CO", Decimal("0.05") - value),
            ))
        run = replace(row, point_conditions={
            **row.point_conditions,
            field: score.Located(score.State.of(value), row.locator),
        })
        keys.append(forward_key(runs, run))
    assert keys[0] != keys[1]


def test_forward_bead_cache_uses_resolved_sweep_and_pressure(forward_key):
    from tests.battery.test_residue_series_plumbing import _lu_context

    context = _lu_context()
    run = next(
        row for row in context.observations.values()
        if score.quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and (score._residue_sample_token(row) or score._yield_sample_token(row)) == "M08"
    )
    experiment = context.experiments[run.experiment_id]
    environment = experiment.pressure_environment
    sweep = environment.sweep_gas
    keys = []

    for gas, pressure in (("Ar", "101325"), ("He", "101325"), ("Ar", "50662.5")):
        changed = replace(
            environment,
            sweep_gas=replace(sweep, state=score.State.of(replace(sweep.state.value, species=gas))),
            total_pressure_Pa=score.Located(score.State.of(score.Value.point_of(pressure)), run.locator),
        )
        ctx = replace(context, experiments={
            run.experiment_id: replace(experiment, pressure_environment=changed),
        })
        keys.append(forward_key(ctx, run))
    assert len(set(keys)) == 3


@pytest.mark.parametrize("initial_trace", [False, True])
def test_bulk_loss_reports_exhaustion_even_without_active_parents(runs, monkeypatch, initial_trace):
    run = _loss(runs, "row 6-5;")
    if initial_trace:
        integrate = residue._hashimoto_integrate_geometry

        def trace_only(inventory, channels, pressure_model, **kwargs):
            # Keep the other oxides as spectators. The sole volatile parent
            # starts below the floor, so no pressure callback can report it.
            inventory = {**inventory, "Cr2O3": 1e-20}
            channels = [c for c in channels if c.parent_oxide in (None, "Cr2O3")]
            return integrate(inventory, channels, pressure_model, **kwargs)

        monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", trace_only)
    bulk = score._forward_bead_prediction(runs, run, run, Engine.INTERNAL_ANALYTICAL, {})
    assert bulk.value is not None
    notice = next(n.reason for n in bulk.notices if n.reason.startswith("component_exhausted: Cr2O3 at "))
    assert "loss before exhaustion remains in the predicted mass loss" in notice
    assert not any("; retired " in n.reason for n in bulk.notices)
    if initial_trace:
        assert "at 0.0 s" in notice
        assert bulk.value == 0
    else:
        assert bulk.value > 0
