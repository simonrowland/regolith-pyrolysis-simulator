"""Melt-activity observations are not held to the engine_point contract.

A melt activity or activity coefficient needs a normalized composition, a
point temperature, and a reference state that matches the engine. For melt
activity, oxygen is required when the composition or measured species holds
a multivalent element. That oxygen is one fO2 from the row ladder, the same
value on every engine. Other quantities follow their identity input profile.
Pressure is not an activity input. Missing composition or temperature is a
typed gap; missing fO2 follows the shared ladder and its stated default.
"""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

import simulator.battery.consumer_inputs as consumer_inputs_module
import simulator.battery.generators.bench as bench_generator
import simulator.battery.migrate as migrate_module
from simulator.battery.consumer_inputs import REQUIREMENTS, collect_consumer_inputs
from simulator.battery.enums import (
    AmountBasis,
    BenchIdentityBasis,
    MethodToken,
    Phase,
    Quantity,
    ReferenceStateConvention,
    ValueKind,
)
from simulator.battery.generators import melt_activity_requests
from simulator.battery.generators.bench import _engine_reports_formula
from simulator.battery.identity import Identity, profile_for
from simulator.battery.migrate import fill_identity
from simulator.battery.records import (
    Bench,
    BenchIdentity,
    Composition,
    Sample,
    Species,
    StandardState,
    State,
    Value,
)
from simulator.battery.waypoints import (
    MELT_ACTIVITY_ENGINES,
    GapReason,
    ReadinessStatus,
    WaypointAuthority,
    consumer_readiness,
)
from tests.battery import factories as f


def _composition(*pairs: tuple[str, str]) -> Composition:
    return Composition(
        "oxides",
        tuple((name, Decimal(amount)) for name, amount in pairs),
        AmountBasis.MOLE_FRACTION,
    )


def test_fill_identity_retains_known_uncompared_activity_axes() -> None:
    composition = _composition(("CaO", "0.5"), ("Al2O3", "0.5"))
    oxygen = State.of(Decimal("1e-8"))
    pressure = State.of(Decimal("101325"))

    identity = fill_identity(
        Quantity.ACTIVITY,
        Species("Al2O3", Phase.L),
        composition=State.of(composition),
        fO2_Pa=oxygen,
        total_pressure_Pa=pressure,
    )

    assert "fO2_Pa" not in profile_for(identity).required
    assert "total_pressure_Pa" not in profile_for(identity).required
    assert identity.fO2_Pa == oxygen
    assert identity.total_pressure_Pa == pressure


@pytest.mark.parametrize(
    ("extract_name", "quantity", "observation_id_part"),
    (
        (
            "basu-2008-feo-steelmaking.yaml",
            Quantity.ACTIVITY,
            "basu_2008_tii_s01_a_feo_1873k",
        ),
        (
            "li-2005-na-al-phosphate-fe-activities.yaml",
            Quantity.ACTIVITY_COEFFICIENT,
            "li_2005_table_1_feo_activity_coefficient",
        ),
        (
            "gaillard-2003-hydrous-silicic-melt-activity.yaml",
            Quantity.ACTIVITY,
            "gaillard_2003_table4_run2_a_feo",
        ),
        (
            "oneill-2002-feo-activity-coefficients-cmas.yaml",
            Quantity.ACTIVITY_COEFFICIENT,
            "oneill_2002_table7_feo",
        ),
    ),
    ids=("basu", "li", "gaillard", "oneill"),
)
def test_real_feo_activity_compositions_reach_openimcc(
    extract_name: str, quantity: Quantity, observation_id_part: str
) -> None:
    """Kill mutation: remove the FeO activity wt%-to-mole conversion."""

    from pathlib import Path

    from simulator.battery.enums import Engine, ExecutionState, NoticeKind
    from simulator.battery.generators.bench import activity_request_for_engine
    from simulator.battery.migrate import oxide_molar_mass
    from simulator.battery.score import flagged_strata, predict_with_engine
    from tests.battery.factories import migrate_one_extract

    root = Path(__file__).resolve().parents[2]
    extract = root / "data" / "literature" / "extracts" / extract_name
    migrator = migrate_one_extract(root, extract, index=None, aliases={})
    migrator.finalize()
    candidates = [
        row
        for row in migrator.result.observations.values()
        if row.source_id == extract.stem
        and row.identity.quantity.is_value
        and row.identity.quantity.value is quantity
        and row.identity.species.formula == "FeO"
        and observation_id_part in row.observation_id
    ]
    assert candidates, extract_name
    observation = candidates[0]
    if extract.stem == "gaillard-2003-hydrous-silicic-melt-activity":
        observation = next(
            row for row in candidates if ":row=2/1:" in row.observation_id
        )
    experiment = migrator.result.experiments[observation.experiment_id]
    request = activity_request_for_engine(
        experiment, observation, Engine.OPENIMCC.value
    )

    assert request is not None, extract_name
    if extract.stem == "oneill-2002-feo-activity-coefficients-cmas":
        assert not any(
            flag.get("flag_id") == "reference_state_default"
            for flag in request.readiness.flags
        )
        prediction = predict_with_engine(
            Engine.OPENIMCC, observation, experiment=experiment
        )
        assert prediction.execution.state is ExecutionState.PRODUCED
    if extract.stem == "basu-2008-feo-steelmaking":
        joint_gap = next(
            (
                gap
                for gap in request.readiness.gaps
                if gap.waypoint == "metal_saturation_condition"
            ),
            None,
        )
        assert joint_gap is not None, extract_name
        assert not any(
            gap.waypoint in {"composition", "normalized_composition"}
            for gap in request.readiness.gaps
        ), extract_name
        assert any(
            "fO2 and a_FeO must be solved jointly from bulk composition" in reason
            for reason in joint_gap.missing
        )

        # The OpenIMCC closed redox owner solves a_FeO and fO2 from the row's
        # bulk composition and the stated Fe-metal-saturation condition.
        prediction = predict_with_engine(
            Engine.OPENIMCC, observation, experiment=experiment
        )
        assert prediction.execution.state is ExecutionState.PRODUCED
        assert (
            prediction.execution.call_evidence
            == "openimcc.redox.evaluate_redox:closed_fe_metal_saturation"
        )
        assert prediction.identity is not None
        assert prediction.identity.fO2_Pa is not None
        assert prediction.identity.fO2_Pa.is_value
        assert prediction.requested_composition is not None
        assert prediction.requested_composition.is_value
        requested_composition = prediction.requested_composition.value.as_map()

        printed_wt_pct = {
            "CaO": Decimal("51.63"),
            "SiO2": Decimal("16.88"),
            "FeO": Decimal("17.53"),
            "MgO": Decimal("4.49"),
            "P2O5": Decimal("3.65"),
        }
        unnormalized_moles = {
            oxide: amount / oxide_molar_mass(oxide)
            for oxide, amount in printed_wt_pct.items()
        }
        total_moles = sum(unnormalized_moles.values(), Decimal("0"))
        expected_mole_fractions = {
            oxide: amount / total_moles
            for oxide, amount in unnormalized_moles.items()
        }
        assert expected_mole_fractions["FeO"] == Decimal(
            "0.1541614656272997301077782643"
        )
        assert requested_composition == expected_mole_fractions
        assert any(
            notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
            and "d-460 stated default" in notice.reason
            and "solved jointly" in notice.reason
            for notice in prediction.notices
        )
        assert "out_of_certified_band" in flagged_strata(prediction.notices)
        return

    assert request.readiness.status is ReadinessStatus.READY, extract_name
    assert request.payload is not None, extract_name
    composition_mol = request.payload["composition_mol"]
    assert len(composition_mol) > 1, extract_name
    assert sum(composition_mol.values()) == pytest.approx(1.0), extract_name

    if extract.stem == "gaillard-2003-hydrous-silicic-melt-activity":
        sample_31 = next(
            row
            for row in migrator.result.observations.values()
            if row.source_id == extract.stem
            and "gaillard_2003_table4_run3_a_feo" in row.observation_id
            and ":row=3/1:" in row.observation_id
        )
        for row, water in (
            (observation, Decimal("5.21")),
            (sample_31, Decimal("3.03")),
        ):
            notice = next(
                (
                    item
                    for item in row.notices
                    if item.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
                    and f"H2O={water} wt%" in item.reason
                    and "mole fractions cover listed oxides only"
                    in item.reason
                ),
                None,
            )
            assert notice is not None
            assert notice.original == water
            assert notice.band == (
                "omitted printed closure volatile; mole fractions cover "
                "listed oxides only"
            )
            assert "out_of_certified_band" in flagged_strata(row.notices)


def test_unclosed_wt_percent_waypoint_requires_matching_out_of_band_notice() -> None:
    from pathlib import Path

    from simulator.battery.enums import NoticeKind
    from tests.battery.factories import migrate_one_extract

    root = Path(__file__).resolve().parents[2]
    extract = root / "data" / "literature" / "extracts" / "basu-2008-feo-steelmaking.yaml"
    migrator = migrate_one_extract(root, extract, index=None, aliases={})
    migrator.finalize()
    observation = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == extract.stem
        and "basu_2008_tii_s01_a_feo_1873k" in row.observation_id
    )
    experiment = migrator.result.experiments[observation.experiment_id]
    bench = Bench(
        getattr(experiment, "bench_id", None) or observation.observation_id,
        getattr(experiment, "work_id", None) or observation.source_id,
        BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
    )

    def matching_unclosed_notice(notice) -> bool:
        return (
            notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
            and notice.origin == observation.observation_id
            and notice.original == Decimal("94.18")
        )

    with_notice = collect_consumer_inputs(
        experiment, bench, observation
    ).waypoints["normalized_composition"]
    assert with_notice.selected is not None
    assert any(matching_unclosed_notice(notice) for notice in observation.notices)

    without_notice = replace(
        observation,
        notices=tuple(
            notice
            for notice in observation.notices
            if not matching_unclosed_notice(notice)
        ),
    )
    refused = collect_consumer_inputs(
        experiment, bench, without_notice
    ).waypoints["normalized_composition"]
    assert refused.selected is None
    assert refused.absence is not None
    assert refused.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM


def test_nonfinite_activity_pressure_stays_required() -> None:
    identity = fill_identity(
        Quantity.ACTIVITY,
        Species("Al2O3", Phase.L),
        composition=State.of(_composition(("CaO", "0.5"), ("Al2O3", "0.5"))),
        total_pressure_Pa=State.of(Decimal("NaN")),
    )

    assert "total_pressure_Pa" in profile_for(identity).required


def test_standalone_activity_prediction_closes_its_engine_handle(monkeypatch) -> None:
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine
    import simulator.battery.score as score_module
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    from simulator.battery.enums import AmountBasis, EvidenceClass
    from simulator.battery.records import Composition
    from tests.battery import factories as F
    from simulator.diagnostic_helpers.binary_pot_battery import EquilibrateCell

    experiment = F.tabulation_experiment(T_K=Decimal("1703"))
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    observation = F.observation(
        "standalone-activity-handle",
        experiment.experiment_id,
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1703"),
            component_basis="SiO2",
            composition=composition,
        ),
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    close_calls: list[int] = []

    class FakeBackend:
        def close(self) -> None:
            close_calls.append(1)

    opened: list[EngineHandle] = []

    def open_fake_engine(name: str) -> EngineHandle:
        handle = EngineHandle(
            name=name,
            backend=FakeBackend(),
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )
        opened.append(handle)
        return handle

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", open_fake_engine)
    monkeypatch.setattr(
        score_module,
        "_activity_request_or_contract_refusal",
        lambda *_args, **_kwargs: (
            F.activity_request(
                Engine.THERMOENGINE,
                payload={
                    "composition_mol": {"SiO2": 0.5, "Al2O3": 0.5},
                }
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "equilibrate_cell",
        lambda _handle, pot, **kwargs: EquilibrateCell(
            pot_id=pot.pot_id,
            engine=Engine.THERMOENGINE.value,
            temperature_K=kwargs["temperature_K"],
            po2=kwargs["po2"],
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={"SiO2_Liq": 0.9},
            gas_partial_pressures_Pa={},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        ),
    )

    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        observation,
        experiment=experiment,
    )

    assert prediction.value is not None
    assert len(opened) == 1
    assert close_calls == [1]


def test_predict_with_engine_forwards_intrinsic_fo2_mode_to_activity_contract(
    monkeypatch,
) -> None:
    from simulator.battery.enums import Engine, Fo2Mode
    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine

    experiment = f.tabulation_experiment(T_K=Decimal("1703"))
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    observation = f.observation(
        "activity-intrinsic-fo2-mode",
        experiment.experiment_id,
        f.activity_identity(
            formula="SiO2",
            T_K=Decimal("1703"),
            component_basis="SiO2",
            composition=composition,
        ),
        Decimal("0.5"),
    )
    seen_modes: list[Fo2Mode] = []

    def activity_request_for_engine(
        _experiment,
        _observation,
        _engine,
        *,
        bench,
        fo2_mode=Fo2Mode.SHARED_LADDER,
    ):
        seen_modes.append(fo2_mode)
        return None

    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        activity_request_for_engine,
    )

    for handles in ({}, None):
        prediction = predict_with_engine(
            Engine.THERMOENGINE,
            observation,
            experiment=experiment,
            handles=handles,
            fo2_mode=Fo2Mode.ENGINE_INTRINSIC,
        )
        assert prediction.refusal_reason is not None

    assert seen_modes == [Fo2Mode.ENGINE_INTRINSIC, Fo2Mode.ENGINE_INTRINSIC]


def _reference_state(
    formula: str = "Na2O",
    basis: str = "oxide",
    phase: Phase = Phase.L,
    convention: ReferenceStateConvention = ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER,
) -> State:
    return State.of(StandardState(
        convention,
        Species(formula, phase),
        basis,
        Decimal("1"),
    ))


def _activity_identity(
    composition: Composition | None,
    *,
    known_reference: bool = True,
    formula: str = "Na2O",
    basis: str = "oxide",
    species_formula: str | None = None,
    phase: Phase = Phase.L,
    convention: ReferenceStateConvention = ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER,
) -> Identity:
    composition_state = (
        State.unknown("no composition mapped from source")
        if composition is None
        else State.of(composition)
    )
    return Identity(
        quantity=Quantity.ACTIVITY,
        species=Species(species_formula or formula, Phase.L),
        per=State.unknown("test"),
        temperature_K=State.of(Decimal("1473.15")),
        reference_state=(
            _reference_state(formula, basis, phase, convention)
            if known_reference
            else State.unknown("qualifier does not name a reference_state")
        ),
        composition=composition_state,
        fO2_Pa=State.unknown("test"),
        total_pressure_Pa=State.unknown("test"),
        subtype=State.not_applicable("activity does not use subtype"),
    )


def _case(
    *,
    composition: Composition | None,
    identity_composition: Composition | None = None,
    oxygen: Decimal | None = None,
    pressure: Value | None = None,
    temperature: Value | None = None,
    quantity: Quantity = Quantity.ACTIVITY,
    known_reference: bool = True,
    formula: str = "Na2O",
    basis: str = "oxide",
    species_formula: str | None = None,
    phase: Phase = Phase.L,
    convention: ReferenceStateConvention = ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER,
):
    """One activity row. Pressure, when set, is an interval so engine_point cannot use it."""
    sample_composition = composition
    experiment = replace(
        f.kems_experiment(),
        sample=Sample(
            initial_composition=None if sample_composition is None else f.located(sample_composition),
        ),
        thermal_schedule=None,
        pressure_environment=replace(
            f.kems_experiment().pressure_environment,
            total_pressure_Pa=f.located(
                pressure if pressure is not None else Value(
                    ValueKind.INTERVAL, interval_low=Decimal("1"), interval_high=Decimal("10"),
                )
            ),
        ),
    )
    bench = Bench(
        "bench", "work-1", BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
    )
    point = {
        "temperature_K": f.located(
            temperature if temperature is not None else Decimal("1473.15")
        )
    }
    if oxygen is not None:
        point["fO2_log"] = f.located(oxygen)
    identity = _activity_identity(
        identity_composition if identity_composition is not None else composition,
        known_reference=known_reference,
        formula=formula,
        basis=basis,
        species_formula=species_formula,
        phase=phase,
        convention=convention,
    )
    if quantity is not Quantity.ACTIVITY:
        identity = replace(identity, quantity=State.of(quantity))
    observation = replace(
        f.observation("obs", experiment.experiment_id, identity, Decimal("1e-7")),
        point_conditions=point,
        source_id="ts1985",
    )
    return experiment, bench, observation


def _melt(experiment, bench, observation):
    return melt_activity_requests(
        collect_consumer_inputs(experiment, bench, observation),
        experiment=experiment,
        bench=bench,
        observation=observation,
    )


def _install_scoring_cell(
    monkeypatch,
    *,
    melt_activities=None,
    gas_pressures=None,
    endmember_standard_gibbs_J_mol=None,
):
    seen = {"cell_calls": []}

    def _open(name):
        return SimpleNamespace(
            name=name,
            available=True,
            unavailable_reason=None,
            supports_intrinsic_fO2=False,
        )

    def _cell(_handle, _pot, *, po2, **_kwargs):
        seen["cell_calls"].append(
            {"mode": po2.mode, "po2_bar": po2.po2_bar}
        )
        return SimpleNamespace(
            status="ok",
            refusal_reason=None,
            melt_activities=dict(melt_activities or {}),
            melt_activity_coefficients={},
            gas_partial_pressures_Pa=dict(gas_pressures or {}),
            hostname="test",
            exit_code=0,
            exit_signal=None,
            notices=[],
            authority=None,
            certified_band=None,
            endmember_standard_gibbs_J_mol=dict(
                endmember_standard_gibbs_J_mol or {}
            ),
        )

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    return seen


def test_requirement_tuple_does_not_include_pressure_or_oxygen():
    assert REQUIREMENTS["melt_activity"] == ("normalized_composition", "temperature_K")
    assert "pressure_boundary" not in REQUIREMENTS["melt_activity"]
    assert "oxygen_condition" not in REQUIREMENTS["melt_activity"]


def test_no_iron_without_oxygen_is_ready_and_engine_point_stays_gap():
    # The liquid-basis engines are ready. MAGEMin requires the production
    # fusion owner to convert this liquid reference to its quartz standard.
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert [item.readiness.engine for item in results] == list(MELT_ACTIVITY_ENGINES)
    liquid_basis = [item for item in results if item.readiness.engine != "magemin"]
    assert all(item.readiness.status is ReadinessStatus.READY for item in liquid_basis)
    assert all(item.readiness.gaps == () for item in liquid_basis)
    magemin = next(item for item in results if item.readiness.engine == "magemin")
    assert magemin.readiness.status is ReadinessStatus.NOT_APPLICABLE
    payload = results[0].payload
    assert payload["engine"] == "alphamelts"
    assert payload["temperature_C"] == pytest.approx(1473.15 - 273.15)
    assert payload["composition_mol"]["Na2O"] == pytest.approx(0.4)
    assert payload["composition_mol"]["SiO2"] == pytest.approx(0.6)
    assert "fO2_log" not in payload
    assert "pressure_bar" not in payload
    assert results[0].provenance["output_routes"]["pressure_bar"]["authority"] == "not_an_input"
    engine_point = [
        item for item in consumer_readiness(experiment, bench, observation)
        if item.consumer == "engine_point"
    ]
    assert engine_point
    assert all(item.status is ReadinessStatus.GAP for item in engine_point)
    assert all(
        any(gap.waypoint == "oxygen_condition" for gap in item.gaps)
        for item in engine_point
    )


def test_iron_without_oxygen_is_a_typed_refusal():
    """No printed fO2: every liquid-basis engine gets the same borrowed fO2.

    MAGEMin still refuses the liquid reference. engine_point stays on the
    oxygen gap; the ladder does not fill that consumer.
    """

    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    comparable = [
        item for item in results
        if item.readiness.engine != "magemin"
    ]
    assert {item.readiness.engine for item in comparable} == {
        "alphamelts", "thermoengine", "openimcc", "internal-analytical",
    }
    assert all(item.readiness.status is ReadinessStatus.READY for item in comparable)
    assert all(item.payload is not None for item in comparable)
    assert len({item.payload["fO2_log"] for item in comparable}) == 1
    assert all(item.payload["fO2_tier"] == 4 for item in comparable)
    assert all(item.payload["fO2_route"] == "intrinsic_melt_fO2" for item in comparable)
    assert all(item.payload["fO2_borrowed"] is True for item in comparable)
    magemin = next(item for item in results if item.readiness.engine == "magemin")
    assert magemin.readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert magemin.payload is None
    engine_point = [
        item for item in consumer_readiness(experiment, bench, observation)
        if item.consumer == "engine_point"
    ]
    assert engine_point
    assert all(item.status is ReadinessStatus.GAP for item in engine_point)
    assert all(
        any(gap.waypoint == "oxygen_condition" for gap in item.gaps)
        for item in engine_point
    )


def test_non_vacuum_iron_without_oxygen_uses_flagged_ambient_default():
    from simulator.battery.score import (
        FLAGGED_STRATUM_STATED_DEFAULT_FO2,
        _payload_fo2_notice,
        flagged_strata,
    )

    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    experiment = replace(experiment, method=State.of(MethodToken.TABULATION))

    results = _melt(experiment, bench, observation)
    comparable = [item for item in results if item.readiness.engine != "magemin"]

    assert all(item.readiness.status is ReadinessStatus.READY for item in comparable)
    assert all(item.payload is not None for item in comparable)
    assert all(item.payload["fO2_route"] == "ambient_air_default" for item in comparable)
    assert all(item.payload["fO2_borrowed"] is False for item in comparable)
    for item in comparable:
        default_flag = next(
            flag
            for flag in item.readiness.flags
            if flag["flag_id"] == "fO2_log"
        )
        assert default_flag["authority"] == "extrapolated"
        assert "original_reason=" in default_flag["notice"]
        assert "default=ambient air at 1 atm" in default_flag["notice"]
        notice = _payload_fo2_notice(Quantity.ACTIVITY, item.payload)
        assert notice is not None
        assert notice.kind.value == "fallback"
        assert notice.authority.value == "extrapolated"
        assert FLAGGED_STRATUM_STATED_DEFAULT_FO2 in flagged_strata((notice,))


def test_pump_text_without_vacuum_bound_blocks_ambient_fO2():
    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    experiment = replace(experiment, method=State.of(MethodToken.TABULATION))
    bench = replace(
        bench,
        pumping_type=f.located(
            "mechanical vacuum pump", page=1, section="apparatus"
        ),
    )

    results = _melt(experiment, bench, observation)
    comparable = [item for item in results if item.readiness.engine != "magemin"]

    assert all(item.payload is not None for item in comparable)
    assert all(
        item.payload["fO2_route"] == "intrinsic_melt_fO2"
        for item in comparable
    )
    assert all(
        item.payload["fO2_route"] != "ambient_air_default"
        for item in comparable
    )


def test_iron_with_point_oxygen_is_ready():
    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-9"),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert all(
        item.readiness.status is ReadinessStatus.READY
        for item in results if item.readiness.engine != "magemin"
    )
    ready = [item for item in results if item.readiness.engine != "magemin"]
    assert all(item.payload["fO2_log"] == float(Decimal("-9")) for item in ready)
    assert all(item.payload["fO2_tier"] == 1 for item in ready)
    assert all(item.payload["fO2_borrowed"] is False for item in ready)
    assert len({item.payload["fO2_route"] for item in ready}) == 1
    assert "pressure_bar" not in results[0].payload


def test_zero_iron_does_not_demand_oxygen():
    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0"), ("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert all(
        item.readiness.status is ReadinessStatus.READY
        for item in results if item.readiness.engine != "magemin"
    )
    assert "fO2_log" not in results[0].payload


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_missing_composition_is_refused_and_not_defaulted(quantity):
    experiment, bench, observation = _case(
        composition=None,
        identity_composition=None,
        formula="SiO2",
        quantity=quantity,
    )
    # _case copies composition into the identity. Pass unknown on both sides.
    observation = replace(
        observation,
        identity=replace(
            observation.identity,
            composition=State.unknown("no composition mapped from source"),
        ),
    )
    results = _melt(experiment, bench, observation)
    assert all(item.payload is None for item in results)
    status_by_engine = {
        item.readiness.engine: item.readiness.status for item in results
    }
    assert status_by_engine["alphamelts"] is ReadinessStatus.GAP
    assert status_by_engine["thermoengine"] is ReadinessStatus.GAP
    assert status_by_engine["internal-analytical"] is (
        ReadinessStatus.GAP
        if quantity is Quantity.ACTIVITY
        else ReadinessStatus.NOT_APPLICABLE
    )
    assert status_by_engine["magemin"] is ReadinessStatus.NOT_APPLICABLE
    openimcc_matches, _reason = _engine_reports_formula("openimcc", "SiO2")
    assert status_by_engine["openimcc"] is (
        ReadinessStatus.GAP
        if openimcc_matches
        else ReadinessStatus.NOT_APPLICABLE
    )
    assert results[0].readiness.gaps[0].waypoint == "normalized_composition"
    assert results[0].readiness.gaps[0].reason is GapReason.MISSING_EVIDENCE
    assert not any(gap.waypoint == "oxygen_condition" for gap in results[0].readiness.gaps)


def test_identity_composition_outranks_a_different_sample_bulk():
    sample = _composition(("K2O", "0.333"), ("SiO2", "0.667"))
    row = _composition(("K2O", "0.25"), ("SiO2", "0.75"))
    experiment, bench, observation = _case(
        composition=sample, identity_composition=row, formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert results[0].readiness.status is ReadinessStatus.READY
    assert results[0].payload["composition_mol"]["K2O"] == pytest.approx(0.25)
    assert results[0].provenance["output_routes"]["composition_mol"]["route"] == "identity_composition"
    engine_point_inputs = collect_consumer_inputs(experiment, bench, observation)
    sample_route = engine_point_inputs.waypoints["normalized_composition"].selected
    assert sample_route.route == "normalized_initial_composition"
    assert float(sample_route.value["K2O"]) == pytest.approx(0.333)


def test_activity_coefficient_uses_the_same_contract():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        quantity=Quantity.ACTIVITY_COEFFICIENT,
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    internal_analytical = next(
        item for item in results if item.readiness.engine == "internal-analytical"
    )
    assert internal_analytical.readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert internal_analytical.payload is None
    assert all(
        item.readiness.status is ReadinessStatus.READY
        for item in results
        if item.readiness.engine not in {"internal-analytical", "magemin"}
    )
    assert next(
        item for item in results if item.readiness.engine == "magemin"
    ).readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert results[0].payload["quantity"] == "activity_coefficient"
    assert results[0].payload["reference_state"] == "raoultian_pure_liquid_endmember"
    activity = _melt(*_case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
    ))
    assert activity[0].payload["quantity"] == "activity"
    assert activity[0].payload["quantity"] != results[0].payload["quantity"]
    assert activity[0].payload["reference_state"] == results[0].payload["reference_state"]
    imcc = next(item for item in results if item.readiness.engine == "openimcc")
    assert imcc.payload["reference_state"] == "raoultian_pure_liquid_oxide_parent"
    assert imcc.payload["quantity"] == "activity_coefficient"


def test_other_quantities_are_not_applicable_and_do_not_loosen_engine_point():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
    )
    observation = replace(observation, identity=f.o2_identity())
    results = _melt(experiment, bench, observation)
    assert all(item.readiness.status is ReadinessStatus.NOT_APPLICABLE for item in results)
    assert all(item.payload is None for item in results)
    assert all(item.readiness.gaps == () for item in results)
    engine_point = [
        item for item in consumer_readiness(experiment, bench, observation)
        if item.consumer == "engine_point" and item.engine == "openimcc"
    ]
    assert engine_point[0].status is not ReadinessStatus.READY


def _has_reference_state_default(results):
    return any(
        flag.get("flag_id") == "reference_state_default"
        for result in results
        for flag in result.readiness.flags
    )


def _bench_for_migrated_observation(migrator, experiment, observation):
    if experiment.bench_id is not None:
        bench = migrator.result.benches.get(experiment.bench_id)
        if bench is not None:
            return bench
    return Bench(
        experiment.bench_id or observation.observation_id,
        experiment.work_id or observation.source_id or observation.observation_id,
        BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
    )


def test_printed_pure_liquid_reference_scores_without_default_flag():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=True,
        formula="Na2O",
        phase=Phase.L,
    )
    results = _melt(experiment, bench, observation)
    assert any(item.payload is not None for item in results)
    assert not _has_reference_state_default(results)


def test_unprinted_kems_oxide_reference_uses_stable_phase_default_and_flag():
    from simulator.battery.enums import Engine, ExecutionState
    from simulator.battery.score import predict_with_engine

    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=False,
        formula="Na2O",
        temperature=Value.point_of(Decimal("2000")),
    )
    observation = replace(
        observation, source_id="kems-053-stolyarova-1991"
    )
    results = _melt(experiment, bench, observation)
    assert any(item.payload is not None for item in results)
    assert _has_reference_state_default(results)
    default_flag = next(
        flag
        for item in results
        for flag in item.readiness.flags
        if flag.get("flag_id") == "reference_state_default"
    )
    assert default_flag["authority"] == "extrapolated"
    assert "Na2O" in default_flag["notice"]
    assert "2000" in default_flag["notice"]
    prediction = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment
    )
    assert prediction.execution.state is ExecutionState.PRODUCED


@pytest.mark.parametrize(
    ("formula", "temperature_K", "expected_phase"),
    (
        ("SiO2", "1873.15", Phase.CR),
        ("SiO2", "2200", Phase.L),
        ("CaO", "1873.15", Phase.CR),
        ("MgO", "1873.15", Phase.CR),
        ("Al2O3", "1873.15", Phase.CR),
        ("Na2O", "1873.15", Phase.L),
    ),
    ids=("silica-solid", "silica-liquid", "cao", "mgo", "alumina", "soda"),
)
def test_unprinted_reference_phase_uses_the_shared_stability_decision(
    formula, temperature_K, expected_phase
):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        known_reference=False,
        formula=formula,
        temperature=Value.point_of(Decimal(temperature_K)),
    )

    resolution = collect_consumer_inputs(
        experiment, bench, observation
    ).reference_state

    assert resolution.authority is WaypointAuthority.EXTRAPOLATED
    assert resolution.state is not None
    assert resolution.state.endmember.phase.value is expected_phase


def test_mutation_probe_janaf_o037_transition_does_not_set_silica_default(
    monkeypatch,
):
    original = migrate_module._janaf_melting_point

    def quartz_table_transition(formula):
        if formula == "SiO2":
            return Decimal("1696"), "NIST-JANAF O-037: 1696 II <-> LIQUID"
        return original(formula)

    monkeypatch.setattr(
        migrate_module, "_janaf_melting_point", quartz_table_transition
    )
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        known_reference=False,
        formula="SiO2",
        temperature=Value.point_of(Decimal("1873.15")),
    )

    resolution = collect_consumer_inputs(
        experiment, bench, observation
    ).reference_state

    assert resolution.state is not None
    assert resolution.state.endmember.phase.value is Phase.CR


def test_unprinted_compound_oxide_reference_uses_the_same_janaf_default():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=False,
        formula="NaBO2",
        temperature=Value.point_of(Decimal("2000")),
    )

    resolution = collect_consumer_inputs(
        experiment, bench, observation
    ).reference_state

    assert resolution.authority is WaypointAuthority.EXTRAPOLATED
    assert resolution.state is not None
    assert resolution.state.endmember.formula == "NaBO2"


@pytest.mark.parametrize(
    "reason",
    (
        "source names a vapour reference; no typed vapour convention exists",
        "source standard_state is not typed: virtual reference melt with X SiO2 = 0.45",
        "CSA6 is a multicomponent melt reference, not a pure oxide",
    ),
    ids=("vapour-reference", "non-oxide-reference", "multicomponent-melt-reference"),
)
def test_explicit_untyped_reference_basis_still_refuses_as_mismatch(reason):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=False,
        formula="Na2O",
    )
    observation = replace(
        observation,
        identity=replace(
            observation.identity,
            reference_state=State.unknown(reason),
        ),
    )
    results = _melt(experiment, bench, observation)
    assert all(item.payload is None for item in results)
    assert all(item.readiness.status is ReadinessStatus.NOT_APPLICABLE for item in results)
    assert results[0].readiness.gaps[0].reason is GapReason.REFERENCE_STATE_MISMATCH
    assert not _has_reference_state_default(results)


def test_real_printed_reference_melt_is_not_defaulted_to_a_pure_oxide():
    from pathlib import Path

    from tests.battery.factories import migrate_one_extract

    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/inoue-suito-1982-na-silicate-sulfur-partitions.yaml"
    migrator = migrate_one_extract(root, extract, index=None, aliases={})
    migrator.finalize()
    observation = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == extract.stem
        and "inoue_suito_1982_na2o_activity_haller_1250" in row.observation_id
    )
    experiment = migrator.result.experiments[observation.experiment_id]
    bench = _bench_for_migrated_observation(migrator, experiment, observation)
    results = _melt(experiment, bench, observation)
    assert observation.identity.reference_state.is_unknown
    assert "reference melt" in observation.identity.reference_state.reason
    assert all(item.payload is None for item in results)
    assert results[0].readiness.gaps[0].reason is GapReason.REFERENCE_STATE_MISMATCH
    assert not _has_reference_state_default(results)


def test_real_untyped_liquid_wuestite_reference_is_not_defaulted():
    from pathlib import Path

    from tests.battery.factories import migrate_one_extract

    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/colson-floden-haugen-2005-nio-feo-o2-activities.yaml"
    migrator = migrate_one_extract(root, extract, index=None, aliases={})
    migrator.finalize()
    observation = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == extract.stem
        and "p007_t03_r02_c04" in row.observation_id
    )
    experiment = migrator.result.experiments[observation.experiment_id]
    bench = _bench_for_migrated_observation(migrator, experiment, observation)
    results = _melt(experiment, bench, observation)
    assert all(item.payload is None for item in results)
    assert results[0].readiness.gaps[0].reason is GapReason.REFERENCE_STATE_MISMATCH
    assert not _has_reference_state_default(results)


def test_mutation_probe_reference_default_flag_cannot_be_dropped(monkeypatch):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=False,
        formula="Na2O",
        temperature=Value.point_of(Decimal("2000")),
    )
    original = bench_generator._readiness_flags

    def drop_default_flag(provenance, payload):
        return tuple(
            flag
            for flag in original(provenance, payload)
            if flag.get("flag_id") != "reference_state_default"
        )

    monkeypatch.setattr(bench_generator, "_readiness_flags", drop_default_flag)
    with pytest.raises(AssertionError):
        assert _has_reference_state_default(_melt(experiment, bench, observation))


def test_mutation_probe_default_cannot_override_a_printed_reference(monkeypatch):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        known_reference=True,
        formula="Na2O",
        phase=Phase.L,
    )
    original = consumer_inputs_module.resolve_melt_activity_reference_state

    def default_even_when_printed(row, method, temperature):
        row = replace(
            row,
            identity=replace(
                row.identity,
                reference_state=State.unknown("qualifier does not name a reference_state"),
            ),
        )
        return original(row, method, temperature)

    monkeypatch.setattr(
        consumer_inputs_module,
        "resolve_melt_activity_reference_state",
        default_even_when_printed,
    )
    with pytest.raises(AssertionError):
        assert not _has_reference_state_default(_melt(experiment, bench, observation))


@pytest.mark.parametrize("oxide", ["TiO2", "Cr2O3", "MnO", "V2O3", "Eu2O3", "CeO2", "SO3", "Ga2O3"])
def test_multivalent_oxide_without_oxygen_is_a_typed_refusal(oxide):
    experiment, bench, observation = _case(
        composition=_composition((oxide, "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    comparable = [
        item for item in results if item.readiness.engine != "magemin"
    ]
    assert all(item.readiness.status is ReadinessStatus.READY for item in comparable)
    assert all(item.payload is not None for item in comparable)
    assert len({item.payload["fO2_log"] for item in comparable}) == 1
    assert all(item.payload["fO2_tier"] == 4 for item in comparable)
    assert all(item.payload["fO2_borrowed"] is True for item in comparable)
    assert "internal-analytical" in {item.readiness.engine for item in comparable}
    engine_point = [
        item for item in consumer_readiness(experiment, bench, observation)
        if item.consumer == "engine_point"
    ]
    assert engine_point
    assert all(item.status is ReadinessStatus.GAP for item in engine_point)


@pytest.mark.parametrize("alias", ["FeO_tot", "FeO*", "FeOT", "FeOt", "FeO_total", "feo_tot"])
def test_iron_alias_without_oxygen_is_a_typed_refusal(alias):
    experiment, bench, observation = _case(
        composition=_composition((alias, "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    comparable = [item for item in results if item.readiness.engine != "magemin"]
    assert all(item.payload is None for item in comparable)
    assert all(item.readiness.status is ReadinessStatus.GAP for item in comparable)
    signatures = [
        tuple((gap.waypoint, gap.reason, gap.missing) for gap in item.readiness.gaps)
        for item in comparable
    ]
    assert len(set(signatures)) == 1
    oxygen = [
        gap for gap in comparable[0].readiness.gaps
        if gap.waypoint == "oxygen_condition"
    ]
    assert len(oxygen) == 1
    assert alias in oxygen[0].missing


def test_zero_iron_does_not_hide_another_multivalent_oxide():
    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0"), ("TiO2", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    comparable = [item for item in results if item.readiness.engine != "magemin"]
    assert all(item.readiness.status is ReadinessStatus.READY for item in comparable)
    assert all(item.payload is not None for item in comparable)
    assert len({item.payload["fO2_log"] for item in comparable}) == 1
    assert all(item.payload["fO2_tier"] == 4 for item in comparable)
    assert all(item.payload["fO2_borrowed"] is True for item in comparable)
    assert "FeO" not in comparable[0].payload["composition_mol"] or (
        comparable[0].payload["composition_mol"]["FeO"] == 0.0
    )


def test_measured_gallium_requires_oxygen_when_the_bulk_is_cmas():
    experiment, bench, observation = _case(
        composition=_composition(
            ("Al2O3", "0.1"), ("CaO", "0.2"), ("MgO", "0.1"), ("SiO2", "0.6"),
        ),
        formula="SiO2",
        species_formula="Ga",
    )
    results = _melt(experiment, bench, observation)
    assert all(item.payload is None for item in results)
    assert all(
        item.readiness.status is ReadinessStatus.NOT_APPLICABLE for item in results
    )
    assert all(
        any(
            gap.waypoint == "reference_state"
            and gap.reason is GapReason.REFERENCE_STATE_MISMATCH
            for gap in item.readiness.gaps
        )
        for item in results
    )
    assert all(
        not any(gap.waypoint == "oxygen_condition" for gap in item.readiness.gaps)
        for item in results
    )


@pytest.mark.parametrize(
    ("convention", "phase", "basis", "formula"),
    [
        (ReferenceStateConvention.HENRIAN_LIQUID, Phase.L, "oxide", "Na2O"),
        (ReferenceStateConvention.HENRIAN_SOLID, Phase.CR, "oxide", "Na2O"),
        (ReferenceStateConvention.HYPOTHETICAL_1WT_PCT, Phase.L, "oxide", "Na2O"),
        (ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.CR, "oxide", "Na2O"),
        (ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.G, "oxide", "K"),
        (ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.L, "single_cation", "NaO0.5"),
    ],
)
def test_mismatched_reference_state_is_refused(convention, phase, basis, formula):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
    )
    state = StandardState(convention, Species(formula, phase), basis, Decimal("1"))
    observation = replace(
        observation,
        identity=replace(observation.identity, reference_state=State.of(state)),
    )
    results = _melt(experiment, bench, observation)
    assert all(item.payload is None for item in results)
    assert all(item.readiness.status is ReadinessStatus.NOT_APPLICABLE for item in results)
    gap = results[0].readiness.gaps[0]
    assert gap.waypoint == "reference_state"
    assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
    assert gap.missing[0].startswith(convention.value)
    assert gap.missing[1] == "raoultian_pure_liquid_endmember"
    assert gap.missing[0] != gap.missing[1]
    imcc = next(item for item in results if item.readiness.engine == "openimcc")
    assert imcc.payload is None
    assert imcc.readiness.gaps[0].missing[1] == "raoultian_pure_liquid_oxide_parent"


_FUSION_OWNS = "JANAF fusion comparison owns this solid reference and was not applied"
_FUSION_LIQUID_OWNS = "liquid-to-crystal JANAF fusion comparison was not applied"
_FUSION_COEFFICIENT = (
    "fusion bridge converts activities only; "
    "no owned solid-to-liquid coefficient conversion"
)


def test_reference_mismatch_names_the_missing_quantity():
    """A refused reference names the bridge the project does not own.

    The engine side stays the short reported convention. The row side keeps
    the convention prefix and appends the missing quantity.

    The coefficient, oxide-basis, and species-mismatch rows are the
    gate-removal mutation. Drop the fusion bridge-block check and each of
    them receives the ownership sentence, and ``fusion_comparison_reference``
    stops returning the same observation.
    """

    def _clause(convention, phase, formula, basis="oxide"):
        experiment, bench, observation = _case(
            composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
            oxygen=Decimal("-9"),
            formula=formula,
            basis=basis,
            phase=phase,
            convention=convention,
        )
        results = _melt(experiment, bench, observation)
        gap = results[0].readiness.gaps[0]
        assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
        assert gap.missing[0].startswith(convention.value)
        assert gap.missing[1] == "raoultian_pure_liquid_endmember"
        return gap.missing[0]

    henrian = _clause(ReferenceStateConvention.HENRIAN_LIQUID, Phase.L, "Na2O")
    assert "missing infinite-dilution activity coefficient for Na2O" in henrian
    one_weight = _clause(
        ReferenceStateConvention.HYPOTHETICAL_1WT_PCT, Phase.L, "Na2O"
    )
    assert "missing infinite-dilution activity coefficient for Na2O" in one_weight
    solid = _clause(ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.CR, "Na2O")
    assert (
        "fusion bridge requires component_basis equal to the formula; "
        "basis oxide is not Na2O"
    ) in solid
    assert "missing JANAF fusion table pair for Na2O" not in solid
    # K2O has crystal table K-012 and no liquid table, so it is outside the
    # JANAF fusion pair map. The missing-pair sentence stays on this row.
    unpaired = _clause(
        ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.CR, "K2O"
    )
    assert "missing JANAF fusion table pair for K2O" in unpaired
    owned = _clause(
        ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.CR, "SiO2", "SiO2"
    )
    assert _FUSION_OWNS in owned
    assert "missing JANAF fusion table pair" not in owned
    gas = _clause(ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER, Phase.G, "K")
    assert "no owned conversion from a gas reference" in gas

    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        formula="Na2O",
    )
    unphased = StandardState(
        ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER,
        Species("Na2O", State.unknown("source does not state the reference phase")),
        "oxide",
        Decimal("1"),
    )
    observation = replace(
        observation,
        identity=replace(observation.identity, reference_state=State.of(unphased)),
    )
    gap = _melt(experiment, bench, observation)[0].readiness.gaps[0]
    assert gap.missing[0].startswith("raoultian_pure_endmember")
    assert "missing source reference phase" in gap.missing[0]
    assert gap.missing[1] == "raoultian_pure_liquid_endmember"

    def _blocked(clause, *, quantity=Quantity.ACTIVITY, basis="SiO2", species_formula=None, point=None, phase=Phase.CR):
        experiment, bench, observation = _case(
            composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
            oxygen=Decimal("-9"),
            formula="SiO2",
            basis=basis,
            phase=phase,
            species_formula=species_formula,
            quantity=quantity,
        )
        if point is not None:
            observation = replace(observation, value=Value.point_of(point))
        results = _melt(experiment, bench, observation)
        gaps = [
            item.readiness.gaps[0]
            for item in results
            if item.readiness.gaps
            and item.readiness.gaps[0].waypoint == "reference_state"
        ]
        assert gaps
        for gap in gaps:
            assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
            assert _FUSION_OWNS not in gap.missing[0]
            assert _FUSION_LIQUID_OWNS not in gap.missing[0]
            assert clause in gap.missing[0]
            assert gap.missing[0].startswith("raoultian_pure_endmember")
        assert results[0].readiness.gaps[0].missing[1] == "raoultian_pure_liquid_endmember"
        from simulator.battery.enums import Engine
        from simulator.battery.score import fusion_comparison_reference

        unchanged = fusion_comparison_reference(observation, engine=Engine.ALPHAMELTS)
        assert unchanged is observation
        return results

    _blocked(_FUSION_COEFFICIENT, quantity=Quantity.ACTIVITY_COEFFICIENT)
    _blocked(
        "fusion bridge requires component_basis equal to the formula; "
        "basis oxide is not SiO2",
        basis="oxide",
    )
    _blocked(
        "fusion bridge requires the measured species to be the formula; "
        "species Al2O3 is not SiO2",
        species_formula="Al2O3",
    )
    _blocked(
        "fusion bridge converts a positive activity point only; "
        "no owned conversion of a non-positive point",
        point=Decimal("0"),
    )

    liquid_experiment, liquid_bench, liquid_observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        formula="SiO2",
        basis="oxide",
        phase=Phase.L,
    )
    liquid = _by_engine(_melt(liquid_experiment, liquid_bench, liquid_observation))
    magemin_gap = liquid["magemin"].readiness.gaps[0]
    assert magemin_gap.missing[1] == "raoultian_native_crystal_activity"
    assert _FUSION_LIQUID_OWNS not in magemin_gap.missing[0]
    assert _FUSION_OWNS not in magemin_gap.missing[0]
    assert (
        "fusion bridge requires component_basis equal to the formula; "
        "basis oxide is not SiO2"
    ) in magemin_gap.missing[0]
    from simulator.battery.enums import Engine
    from simulator.battery.score import fusion_comparison_reference

    assert (
        fusion_comparison_reference(liquid_observation, engine=Engine.MAGEMIN)
        is liquid_observation
    )

    cao_experiment, cao_bench, cao_observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        formula="CaO",
        basis="CaO",
        phase=Phase.CR,
    )
    cao = _by_engine(_melt(cao_experiment, cao_bench, cao_observation))
    cao_gap = cao["magemin"].readiness.gaps[0]
    assert cao_gap.reason is GapReason.REFERENCE_STATE_MISMATCH
    assert cao_gap.missing[0].startswith("raoultian_pure_endmember:cr:CaO:CaO")
    assert cao_gap.missing[1] == "raoultian_native_crystal_activity"
    assert _FUSION_OWNS not in cao_gap.missing[0]
    assert _FUSION_LIQUID_OWNS not in cao_gap.missing[0]
    assert "no MAGEMin native melt activity for CaO" in cao_gap.missing[0]
    assert (
        fusion_comparison_reference(cao_observation, engine=Engine.MAGEMIN)
        is cao_observation
    )


def test_magemin_omitted_dimer_keeps_the_squared_crystal():
    """An omitted AlO1.5 or CrO1.5 solid squares onto the dimer and stays a crystal.

    MAGEMin has no native melt activity for Al2O3 or Cr2O3. The rewritten
    formula is absent, so the owner returns that squared crystal. Indexing
    the native table with the rewritten formula raises KeyError.
    """

    from simulator.battery.enums import Engine
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )
    from tests.battery.test_d338_reference_polymorph import _omitted_solid

    rows = (
        ("AlO1.5", "0.0253", Decimal("0.00064009")),
        ("CrO1.5", "0.2", Decimal("0.04")),
    )
    for formula, printed, squared in rows:
        reference = _omitted_solid(
            formula, Decimal("1873"), "polymorph not named", point=printed,
        )
        comparison = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)
        assert comparison.value.point == squared
        assert (
            comparison.identity.reference_state.value.endmember.phase.value
            is Phase.CR
        )
        assert any(
            notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
            for notice in comparison.notices
        )


def test_accepted_reference_is_named_on_the_payload():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert results[0].payload["reference_state"] == "raoultian_pure_liquid_endmember"
    assert results[0].payload["quantity"] == "activity"
    assert "fO2_log" not in results[0].payload


def test_internal_analytical_reports_activity_but_not_coefficient():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
    )
    activity = next(
        item for item in _melt(experiment, bench, observation)
        if item.readiness.engine == "internal-analytical"
    )
    assert activity.readiness.status is ReadinessStatus.READY
    assert activity.payload is not None
    assert activity.payload["quantity"] == "activity"

    coefficient_experiment, coefficient_bench, coefficient_observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="SiO2",
        quantity=Quantity.ACTIVITY_COEFFICIENT,
    )
    coefficient = next(
        item for item in _melt(
            coefficient_experiment, coefficient_bench, coefficient_observation,
        )
        if item.readiness.engine == "internal-analytical"
    )
    assert coefficient.readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert coefficient.payload is None


def test_scorer_commands_one_borrowed_fo2_for_a_multivalent_gap(monkeypatch):
    seen: dict[str, object] = {}

    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        seen[str(_handle.name)] = po2.po2_bar
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"SiO2": 0.2, "SiO2_Liq": 0.2},
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "engine_reason": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    experiment, _bench, observation = _case(
        composition=_composition(("TiO2", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    predictions = [
        predict_with_engine(engine, observation, experiment=experiment, isolated=False)
        for engine in (Engine.ALPHAMELTS, Engine.THERMOENGINE, Engine.OPENIMCC)
    ]
    assert len(set(seen.values())) == 1
    assert next(iter(seen.values())) is not None
    assert all(prediction.value is not None for prediction in predictions)
    assert all(prediction.refusal_reason is None for prediction in predictions)
    assert all(
        any(
            notice.origin == "fo2_ladder"
            and notice.reason.startswith("fo2_tier=4;")
            and notice.reason.endswith("; borrowed")
            for notice in prediction.notices
        )
        for prediction in predictions
    )
    assert all(
        prediction.refusal_detail.get("reason") != "engine_default"
        for prediction in predictions
    )


def test_redox_free_activity_is_scored_without_an_oxygen_input(monkeypatch):
    seen = _install_scoring_cell(
        monkeypatch,
        melt_activities={"SiO2": 0.4},
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, _bench, observation = _case(
        composition=_composition(
            ("SiO2", "0.5"), ("CaO", "0.3"), ("Al2O3", "0.2"),
        ),
        formula="SiO2",
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS, observation, experiment=experiment, isolated=False,
    )

    assert seen["cell_calls"] == [{"mode": "not_an_input", "po2_bar": None}]
    assert prediction.value == Decimal('0.4')


def test_alphamelts_activity_score_surfaces_invalid_oxide_notice(monkeypatch):
    """Kill mutation:

    ``drop_activity_repair_notice_forwarding_in_predict_with_engine``
    """

    from engines.alphamelts.domain import (
        _canonical_oxide_activity_map_with_notices,
    )
    from simulator.battery.enums import Engine, NoticeKind
    from simulator.battery.score import predict_with_engine

    activities = {
        "SiO2_Liq": 0.42,
        "Al2O3": float("nan"),
        "FeO": 0.0,
    }
    retained, repair_warnings = _canonical_oxide_activity_map_with_notices(
        activities
    )
    assert retained == {"SiO2": 0.42}

    _install_scoring_cell(monkeypatch, melt_activities=activities)
    experiment, _bench, observation = _case(
        composition=_composition(
            ("SiO2", "0.5"), ("CaO", "0.3"), ("Al2O3", "0.2"),
        ),
        formula="SiO2",
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        isolated=False,
    )

    assert prediction.value == Decimal("0.42")
    assert len(prediction.notices) == 3
    assert [notice.kind for notice in prediction.notices] == [
        NoticeKind.INPUT_OMITTED,
        NoticeKind.INPUT_OMITTED,
        NoticeKind.INPUT_OMITTED,
    ]
    oxide_notices = [
        notice
        for notice in prediction.notices
        if notice.origin == "engine:alphamelts"
    ]
    assert [notice.reason for notice in oxide_notices] == list(repair_warnings)
    oxygen_notices = [
        notice
        for notice in prediction.notices
        if notice.origin == "score:predict_with_engine"
    ]
    assert len(oxygen_notices) == 1
    assert oxygen_notices[0].reason.endswith(
        "oxygen is not an input and was omitted"
    )


def test_multivalent_psat_without_oxygen_keeps_green_scorer_decision(monkeypatch):
    seen = _install_scoring_cell(monkeypatch, gas_pressures={"FeO": 3.0})
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment = f.tabulation_experiment()
    observation = f.observation(
        "feo-psat",
        experiment.experiment_id,
        f.psat_identity("FeO"),
        Decimal("1"),
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        isolated=False,
    )

    assert prediction.value == Decimal("3.0")
    assert prediction.refusal_reason is None
    assert seen["cell_calls"] == [{"mode": "not_an_input", "po2_bar": None}]


def test_fe_free_psat_numeric_residual_keeps_omitted_oxygen_mode(monkeypatch):
    seen = _install_scoring_cell(monkeypatch, gas_pressures={"Na": 4.0})
    from simulator.battery.enums import Engine
    from simulator.battery.score import (
        ScoreContext,
        predict_with_engine,
        score_store,
    )

    work = f.work()
    experiment = f.tabulation_experiment()
    observation = f.observation(
        "na-psat",
        experiment.experiment_id,
        f.psat_identity("Na"),
        Decimal("2"),
        source_id="janaf-4th",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={observation.observation_id: observation},
        extract_review={"janaf-4th": "reviewed"},
        hostname="test",
    )

    def predict(engine, candidate, *, handles=None, experiment=None):
        return predict_with_engine(
            engine,
            candidate,
            experiment=experiment,
            isolated=False,
        )

    residuals, _candidates = score_store(
        context,
        engines=(Engine.ALPHAMELTS,),
        predict=predict,
    )

    assert seen["cell_calls"] == [{"mode": "not_an_input", "po2_bar": None}]
    assert residuals[0].numeric is not None
    assert residuals[0].numeric.value == Decimal("0.3010299956639812")


def test_redox_active_no_input_refuses_as_typed_scorer_input_error():
    from simulator.battery.enums import Engine, RefusalReason
    from simulator.battery.score import _oxygen_input_request

    experiment, _bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        formula="SiO2",
    )
    identity = observation.identity
    assert identity is not None
    composition = identity.composition
    assert composition is not None and composition.is_value

    decision = _oxygen_input_request(
        engine=Engine.ALPHAMELTS,
        channel="melt_activity",
        sources=(),
        identity=identity,
        requested=identity.composition,
        quantity=Quantity.ACTIVITY,
        composition_value=composition.value,
        input_notices=[],
    )

    assert decision.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert decision.refusal_detail['reason'] == 'missing_fO2'
    assert decision.refusal_detail['multivalent'] == ['FeO']


def test_scorer_compares_activity_and_coefficient_to_different_maps(monkeypatch):
    seen = {}

    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        seen["mode"] = po2.mode
        seen["po2_bar"] = po2.po2_bar
        seen["pressure_bar"] = _kwargs.get("physical_pressure_bar")
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"Na2O": 0.2},
            "melt_activity_coefficients": {"Na2O": 0.5},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import melt_quantity_report, predict_with_engine

    # a = gamma * x on the Na2O 0.4 row: 0.5 * 0.4 = 0.2.
    assert melt_quantity_report(
        Quantity.ACTIVITY, {"Na2O": 0.2}, {"Na2O": 0.5},
    )["Na2O"] == pytest.approx(0.2)
    assert melt_quantity_report(
        Quantity.ACTIVITY_COEFFICIENT, {"Na2O": 0.2}, {"Na2O": 0.5},
    )["Na2O"] == pytest.approx(0.5)
    assert melt_quantity_report(Quantity.ACTIVITY_COEFFICIENT, {"Na2O": 0.2}, {}) is None

    experiment, _bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
    )
    activity = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment, isolated=False,
    )
    assert seen["mode"] == "not_an_input"
    assert seen["po2_bar"] is None
    assert seen["pressure_bar"] is None
    assert activity.value == Decimal("0.2")

    coefficient_observation = replace(
        observation,
        identity=replace(observation.identity, quantity=State.of(Quantity.ACTIVITY_COEFFICIENT)),
    )
    coefficient = predict_with_engine(
        Engine.OPENIMCC, coefficient_observation, experiment=experiment, isolated=False,
    )
    assert coefficient.value == Decimal("0.5")
    assert coefficient.value != activity.value


def test_printed_oxygen_is_commanded_and_not_the_engine_default(monkeypatch):
    seen = {}

    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        seen["mode"] = po2.mode
        seen["po2_bar"] = po2.po2_bar
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"Na2O": 0.2},
            "melt_activity_coefficients": {"Na2O": 0.5},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, _bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-7"),
    )
    prediction = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment, isolated=False,
    )
    assert seen["mode"] == "commanded"
    assert seen["po2_bar"] == pytest.approx(1e-7)
    assert seen["mode"] != "engine_default"
    assert prediction.value == Decimal("0.2")


def test_alphamelts_activity_uses_printed_oxygen_and_matches_direct_call(monkeypatch):
    calls = []

    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        calls.append((po2.mode, po2.po2_bar))
        activity = 0.25 + (po2.po2_bar or 0.0)
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"SiO2": activity},
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, _bench, observation = _case(
        composition=_composition(
            ("Na2O", "0.2"), ("K2O", "0.2"), ("SiO2", "0.6"),
        ),
        oxygen=Decimal("-7"),
        formula="SiO2",
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS, observation, experiment=experiment, isolated=False,
    )
    assert calls == [("commanded", pytest.approx(1e-7))]
    assert prediction.value == Decimal(str(0.25 + 1e-7))

    direct = _cell(
        _open("alphamelts"), None,
        po2=type("Po2", (), {"mode": "commanded", "po2_bar": 1e-7})(),
    )
    assert float(prediction.value) == pytest.approx(
        direct.melt_activities["SiO2"], rel=1e-9,
    )


def test_coefficient_without_a_gamma_map_is_refused(monkeypatch):
    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"Na2O": 0.2},
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, _bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        quantity=Quantity.ACTIVITY_COEFFICIENT,
    )
    prediction = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment, isolated=False,
    )
    assert prediction.value is None
    assert prediction.refusal_detail["reason"] == "engine_reported_activity_not_coefficient"


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_temperature_interval_is_refused(quantity):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        temperature=Value(ValueKind.INTERVAL, interval_low=Decimal("1400"), interval_high=Decimal("1500")),
        quantity=quantity,
        formula="SiO2",
    )
    results = _melt(experiment, bench, observation)
    assert results[0].readiness.status is ReadinessStatus.GAP
    assert any(
        gap.waypoint == "temperature_K" and gap.reason is GapReason.INTERVAL_NEEDS_POINT
        for gap in results[0].readiness.gaps
    )
    assert results[0].payload is None


def _by_engine(results):
    return {item.readiness.engine: item for item in results}


_MELTS_ACTIVITY = ("alphamelts", "thermoengine")
_IMCC_ACTIVITY = ("openimcc",)


def _assert_melts_parent_oxide_refused(item, formula: str) -> None:
    assert item.payload is None
    assert item.readiness.status is ReadinessStatus.NOT_APPLICABLE
    gap = item.readiness.gaps[0]
    assert gap.waypoint == "reference_state"
    assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
    assert formula in gap.missing[0]
    assert "typed-refusal:melts_endmember_not_parent_oxide" in gap.missing[1]
    assert formula in gap.missing[1]


@pytest.mark.parametrize("formula", ["Na2O", "MgO", "CaO", "K2O"])
@pytest.mark.parametrize("basis", ["oxide", "parent", "parent_oxide"])
def test_janaf_closed_parent_oxide_is_ready_for_melts(formula, basis):
    """Bridge parents are admitted. The bridge runs after the engine."""
    experiment, bench, observation = _case(
        composition=_composition((formula, "0.4"), ("SiO2", "0.6")),
        formula=formula,
        basis=basis,
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _IMCC_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_oxide_parent"
    for engine in _MELTS_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY, item.readiness.gaps
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_endmember"
        assert item.payload["quantity"] == "activity"
    analytical = results["internal-analytical"]
    assert analytical.readiness.status is ReadinessStatus.READY
    magemin = results["magemin"]
    assert magemin.payload is None
    assert magemin.readiness.status is ReadinessStatus.NOT_APPLICABLE


@pytest.mark.parametrize("formula", ["Na2O", "CaO", "K2O"])
def test_parent_oxide_activity_coefficient_stays_a_melts_refusal(formula):
    """The endmember bridge converts activities, not coefficients."""
    experiment, bench, observation = _case(
        composition=_composition((formula, "0.4"), ("SiO2", "0.6")),
        formula=formula,
        quantity=Quantity.ACTIVITY_COEFFICIENT,
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _MELTS_ACTIVITY:
        _assert_melts_parent_oxide_refused(results[engine], formula)


def test_formula_basis_names_ts1985_parent_oxide_for_imcc():
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="Na2O",
        basis="Na2O",
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _IMCC_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_oxide_parent"
    for engine in _MELTS_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY, item.readiness.gaps
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_endmember"


@pytest.mark.parametrize("basis", ["oxide", "parent", "parent_oxide"])
def test_feo_parent_row_is_ready_for_melts_when_oxygen_is_printed(basis):
    experiment, bench, observation = _case(
        composition=_composition(("FeO", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-7"),
        formula="FeO",
        basis=basis,
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _IMCC_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY
        assert item.payload["fO2_log"] == pytest.approx(-7)
        assert item.payload["reference_state"] == "raoultian_pure_liquid_oxide_parent"
    for engine in _MELTS_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY, item.readiness.gaps
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_endmember"
        assert item.payload["quantity"] == "activity"


@pytest.mark.parametrize("basis", ["oxide", "parent", "parent_oxide"])
def test_cr2o3_parent_row_is_ready_for_melts_when_oxygen_is_printed(basis):
    experiment, bench, observation = _case(
        composition=_composition(("Cr2O3", "0.2"), ("SiO2", "0.8")),
        oxygen=Decimal("-7"),
        formula="Cr2O3",
        basis=basis,
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _MELTS_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.READY, item.readiness.gaps
        assert item.payload is not None
        assert item.payload["reference_state"] == "raoultian_pure_liquid_endmember"
        assert item.payload["quantity"] == "activity"
    imcc = results["openimcc"]
    assert imcc.payload is None
    assert imcc.readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert "not_imcc_parent_oxide:Cr2O3" in imcc.readiness.gaps[0].missing[1]


def test_oneill_feo_activity_coefficient_refusal_is_typed_per_engine():
    from simulator.battery.enums import Engine, ExecutionState, RefusalReason
    from simulator.battery.score import predict_with_engine

    experiment, _bench, observation = _case(
        composition=_composition(
            ("CaO", "0.2395"),
            ("MgO", "0.1465"),
            ("Al2O3", "0.0874"),
            ("SiO2", "0.4973"),
            ("FeO", "0.0293"),
        ),
        oxygen=Decimal("-12.61"),
        quantity=Quantity.ACTIVITY_COEFFICIENT,
        formula="FeO",
        basis="FeO",
    )

    alpha = predict_with_engine(
        Engine.ALPHAMELTS, observation, experiment=experiment, isolated=False,
    )
    assert alpha.value is None
    assert alpha.execution.state is ExecutionState.NOT_PROBED
    assert alpha.refusal_reason is RefusalReason.UNSUPPORTED
    assert alpha.refusal_detail["reason"] == "reference_state_mismatch"
    assert alpha.refusal_detail["engine_convention"].startswith(
        "typed-refusal:melts_endmember_not_parent_oxide:FeO:"
    )
    assert "pure-FeO liquid standard state the model does not define" in (
        alpha.refusal_detail["engine_convention"]
    )

    magemin = predict_with_engine(
        Engine.MAGEMIN, observation, experiment=experiment, isolated=False,
    )
    assert magemin.value is None
    assert magemin.execution.state is ExecutionState.NOT_PROBED
    assert magemin.refusal_reason is RefusalReason.UNSUPPORTED
    assert magemin.refusal_detail["reason"] == "reference_state_mismatch"
    assert magemin.refusal_detail["engine_convention"] == (
        "typed-refusal:magemin_no_native_activity:FeO"
    )


def test_single_cation_formula_with_oxide_token_is_not_scored_as_parent_oxide(monkeypatch):
    """NaO0.5 is single-cation even when the basis token says oxide. It is not a(Na2O)."""
    opened: list[str] = []

    def _open(name):
        opened.append(name)
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"Na2O": 0.2},
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="NaO0.5",
        basis="oxide",
        species_formula="Na2O",
    )
    results = _by_engine(_melt(experiment, bench, observation))
    assert set(results) == set(MELT_ACTIVITY_ENGINES)
    for item in results.values():
        assert item.payload is None
        assert item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        gap = item.readiness.gaps[0]
        assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
        assert "NaO0.5" in gap.missing[0]
    for engine in (Engine.ALPHAMELTS, Engine.THERMOENGINE, Engine.OPENIMCC):
        prediction = predict_with_engine(
            engine, observation, experiment=experiment, isolated=False,
        )
        assert prediction.value is None
        assert prediction.value != Decimal("0.2")
    assert opened == []


def test_na2sio3_endmember_is_not_ready_for_imcc(monkeypatch):
    opened: list[str] = []

    def _open(name):
        opened.append(name)
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {"Na2SiO3": 0.2, "SiO2": 0.55},
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        formula="Na2SiO3",
        basis="oxide",
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _IMCC_ACTIVITY:
        item = results[engine]
        assert item.payload is None
        assert item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        gap = item.readiness.gaps[0]
        assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
        assert "Na2SiO3" in gap.missing[0]
        assert "Na2SiO3" in gap.missing[1]
    for engine in _MELTS_ACTIVITY:
        _assert_melts_parent_oxide_refused(results[engine], "Na2SiO3")
    for engine in (Engine.OPENIMCC, Engine.ALPHAMELTS):
        prediction = predict_with_engine(
            engine, observation, experiment=experiment, isolated=False,
        )
        assert prediction.value is None
        assert prediction.value != Decimal("0.2")
    assert opened == []


@pytest.mark.parametrize(
    ("formula", "basis"),
    [("NaO0.5", "NaO0.5"), ("Na2SiO3", "Na2SiO3"), ("K", "K")],
)
def test_formula_basis_does_not_broaden_parent_oxide_recognition(formula, basis):
    experiment, bench, observation = _case(
        composition=_composition(("Na2O", "0.4"), ("SiO2", "0.6")),
        oxygen=Decimal("-9"),
        formula=formula,
        basis=basis,
    )
    results = _by_engine(_melt(experiment, bench, observation))
    assert all(item.payload is None for item in results.values())
    assert all(
        item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        for item in results.values()
    )
    assert all(
        item.readiness.gaps[0].reason is GapReason.REFERENCE_STATE_MISMATCH
        for item in results.values()
    )


def test_formula_basis_does_not_hide_tridymite_phase_mismatch():
    experiment, bench, observation = _case(
        composition=_composition(("SiO2", "0.6"), ("Na2O", "0.4")),
        oxygen=Decimal("-9"),
        formula="SiO2",
        basis="SiO2",
        phase=Phase.CR,
    )
    state = StandardState(
        ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER,
        Species("SiO2", Phase.CR, polymorph=State.of("tridymite")),
        "SiO2",
        Decimal("1"),
    )
    observation = replace(
        observation,
        identity=replace(observation.identity, reference_state=State.of(state)),
    )
    results = _by_engine(_melt(experiment, bench, observation))
    assert all(item.payload is None for item in results.values())
    assert all(
        item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        for item in results.values()
    )
    assert all(
        item.readiness.gaps[0].reason is GapReason.REFERENCE_STATE_MISMATCH
        for item in results.values()
    )


def test_scorer_compares_canonical_oxide_activity_not_raw_labels(monkeypatch):
    """SiO2_Liq is the raw label. The compared number is a(SiO2). Na, K, and Fe are not."""

    def _open(name):
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": {
                "SiO2_Liq": 0.42,
                "Na": 0.08,
                "K": 0.03,
                "Fe": 0.25,
            },
            "melt_activity_coefficients": {},
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import match_reported_species, predict_with_engine

    raw = {"SiO2_Liq": 0.42, "Na": 0.08, "K": 0.03, "Fe": 0.25}
    experiment, _bench, observation = _case(
        composition=_composition(("SiO2", "0.6"), ("Al2O3", "0.4")),
        formula="SiO2",
    )
    for engine in (Engine.ALPHAMELTS, Engine.THERMOENGINE, Engine.OPENIMCC):
        prediction = predict_with_engine(
            engine, observation, experiment=experiment, isolated=False,
        )
        assert prediction.value == Decimal("0.42")
        assert prediction.value != Decimal("0.08")
        assert prediction.value != Decimal("0.03")
        assert prediction.value != Decimal("0.25")

    element_experiment, _bench, element_observation = _case(
        composition=_composition(("SiO2", "0.6"), ("Al2O3", "0.4")),
        formula="SiO2",
        species_formula="Na",
    )
    for engine in (Engine.ALPHAMELTS, Engine.OPENIMCC):
        element = predict_with_engine(
            engine, element_observation, experiment=element_experiment, isolated=False,
        )
        assert element.value is None
        assert element.value != Decimal("0.08")

    assert match_reported_species("SiO2", raw, oxide_activity=True) == ("SiO2", 0.42)
    assert match_reported_species("Na2O", {"Na": 0.2, "K": 0.03, "Fe": 0.25}, oxide_activity=True) is None
    assert match_reported_species("Na", {"Na": 0.08}, oxide_activity=True) is None
    assert match_reported_species("Na", {"Na": 0.08}) == ("Na", 0.08)


def test_match_reported_species_accepts_exact_gas_suffix():
    """SiO2_gas is the vapour adapter's oxide-collision name, not a fuzzy stem."""

    from simulator.battery.score import match_reported_species

    reported = {"SiO2_gas": 12.5, "Na": 0.08, "FeO_association_gas": 3.0}
    assert match_reported_species("SiO2", reported) == ("SiO2_gas", 12.5)
    assert match_reported_species("SiO2", reported, oxide_activity=True) is None
    assert match_reported_species("SiO2", {"SiO2gas": 1.0}) is None
    assert match_reported_species("SiO2", {"SiO2_gaseous": 1.0}) is None
    assert match_reported_species("Na", reported) == ("Na", 0.08)
    assert match_reported_species("FeO", reported) is None
    assert match_reported_species("FeO", {"FeO_gas": 4.0}) == ("FeO_gas", 4.0)
    both = {"SiO2": 1.5, "SiO2_gas": 12.5}
    assert match_reported_species("SiO2", both) == ("SiO2", 1.5)


def _fake_engine(monkeypatch, activities, gammas=None):
    opened: list[str] = []

    def _open(name):
        opened.append(name)
        return type("Handle", (), {
            "name": name,
            "available": True,
            "unavailable_reason": None,
            "supports_intrinsic_fO2": False,
        })()

    def _cell(_handle, _pot, *, po2, **_kwargs):
        return type("Cell", (), {
            "status": "ok",
            "refusal_reason": None,
            "melt_activities": dict(activities),
            "melt_activity_coefficients": dict(gammas or {}),
            "gas_partial_pressures_Pa": {},
            "hostname": "test",
            "exit_code": 0,
            "exit_signal": None,
            "notices": [],
            "authority": None,
            "certified_band": None,
        })()

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    return opened


def test_h2o_endmember_is_refused_when_melts_adapter_rejects_composition(monkeypatch):
    """H2O's label is understood, but the MELTS composition adapter rejects it."""

    from engines.alphamelts.domain import (
        MELTS_PARENT_OXIDE_NOT_ENDMEMBER,
        canonical_oxide_activity_map,
        melts_endmember_to_parent_oxide_activity,
    )
    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    present, present_reason = melts_endmember_to_parent_oxide_activity({"H2O": 0.3}, "H2O")
    liquid, _liquid_reason = melts_endmember_to_parent_oxide_activity({"H2O_Liq": 0.31}, "H2O")
    assert present == pytest.approx(0.3)
    assert present_reason == ""
    assert liquid == pytest.approx(0.31)
    assert "H2O" not in canonical_oxide_activity_map({"H2O": 0.3, "SiO2_Liq": 0.42})

    experiment, bench, observation = _case(
        composition=_composition(("H2O", "0.2"), ("SiO2", "0.8")),
        formula="H2O",
    )
    results = _by_engine(_melt(experiment, bench, observation))
    for engine in _MELTS_ACTIVITY:
        item = results[engine]
        assert item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        assert item.payload is None
        gap = item.readiness.gaps[0]
        assert gap.reason is GapReason.REFERENCE_STATE_MISMATCH
        assert "H2O" in gap.missing[1]
    for engine in _IMCC_ACTIVITY:
        item = results[engine]
        assert item.payload is None
        assert item.readiness.status is ReadinessStatus.NOT_APPLICABLE
        gap = item.readiness.gaps[0]
        assert "H2O" in gap.missing[0]
        assert "not_imcc_parent_oxide" in gap.missing[1]
        assert MELTS_PARENT_OXIDE_NOT_ENDMEMBER not in gap.missing[1]

    opened = _fake_engine(
        monkeypatch,
        {"H2O": 0.3, "SiO2_Liq": 0.42, "Na": 0.08},
        {"H2O": 1.7},
    )
    for engine in (Engine.ALPHAMELTS, Engine.THERMOENGINE):
        prediction = predict_with_engine(
            engine, observation, experiment=experiment, isolated=False,
        )
        assert prediction.value is None
        assert prediction.refusal_detail["reason"] == "reference_state_mismatch"
    imcc_before = len(opened)
    imcc = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment, isolated=False,
    )
    assert imcc.value is None
    assert imcc.value != Decimal("0.3")
    assert len(opened) == imcc_before

    coefficient_observation = replace(
        observation,
        identity=replace(observation.identity, quantity=State.of(Quantity.ACTIVITY_COEFFICIENT)),
    )
    coefficient = predict_with_engine(
        Engine.ALPHAMELTS, coefficient_observation, experiment=experiment, isolated=False,
    )
    assert coefficient.value is None
    assert coefficient.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []


def test_scorer_compares_the_admitted_endmember_not_a_different_species(monkeypatch):
    """Only the measured species named by the admitted endmember is scoreable."""

    from simulator.battery.enums import Engine
    from simulator.battery.score import predict_with_engine

    composition = _composition(("Na2O", "0.4"), ("SiO2", "0.6"))

    def _score(engine, species, activities, gammas=None, quantity=Quantity.ACTIVITY):
        opened = _fake_engine(monkeypatch, activities, gammas)
        experiment, _bench, observation = _case(
            composition=composition,
            formula="SiO2",
            species_formula=species,
            quantity=quantity,
        )
        prediction = predict_with_engine(
            engine, observation, experiment=experiment, isolated=False,
        )
        return prediction, opened

    imcc_compound_only, opened = _score(Engine.OPENIMCC, "Na2SiO3", {"Na2SiO3": 0.2})
    assert imcc_compound_only.value is None
    assert imcc_compound_only.value != Decimal("0.2")
    assert imcc_compound_only.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    melts_both, opened = _score(
        Engine.ALPHAMELTS,
        "Na2O",
        {"Na2O": 0.2, "SiO2_Liq": 0.42, "Na": 0.08},
    )
    assert melts_both.value is None
    assert melts_both.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    melts_only_parent, opened = _score(Engine.ALPHAMELTS, "Na2O", {"Na2O": 0.2})
    assert melts_only_parent.value is None
    assert melts_only_parent.value != Decimal("0.2")
    assert melts_only_parent.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    imcc_both, opened = _score(
        Engine.OPENIMCC,
        "Na2O",
        {"Na2O": 0.2, "SiO2": 0.55},
    )
    assert imcc_both.value is None
    assert imcc_both.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    imcc_compound, opened = _score(
        Engine.OPENIMCC,
        "Na2SiO3",
        {"Na2SiO3": 0.2, "SiO2": 0.55},
    )
    assert imcc_compound.value is None
    assert imcc_compound.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    melts_compound, opened = _score(
        Engine.ALPHAMELTS,
        "Na2SiO3",
        {"Na2SiO3": 0.2, "SiO2_Liq": 0.42},
    )
    assert melts_compound.value is None
    assert melts_compound.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []

    coefficient, opened = _score(
        Engine.OPENIMCC,
        "Na2SiO3",
        {"Na2SiO3": 0.2, "SiO2": 0.55},
        {"Na2SiO3": 9.9, "SiO2": 1.5},
        Quantity.ACTIVITY_COEFFICIENT,
    )
    assert coefficient.value is None
    assert coefficient.value != Decimal("0.2")
    assert coefficient.refusal_detail["reason"] == "reference_state_mismatch"
    assert opened == []
