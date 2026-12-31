"""d-338: the scorer infers the stable polymorph of an unnamed pure solid oxide.

The printed record stays unknown. Expected phases and transition temperatures
come from the JANAF readers the scorer uses, not from a hard-coded 1743/1996 K.
"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import simulator.reference_data.janaf as janaf_owner
from simulator.battery.enums import (
    Authority,
    Engine,
    EvidenceClass,
    Phase,
    PolymorphRejectionKind,
    Quantity,
)
from simulator.battery.generators.janaf import (
    _fusion_table_points,
    _interpolate_formation_gibbs,
    _janaf_stable_crystal_set,
    janaf_fusion_energy,
    janaf_solid_stability_transitions,
)
from simulator.battery.generators.bench import _reference_labels
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.records import State, phase_token
from simulator.battery.score import (
    FEO1_5_OUTSIDE_HEMATITE_FIELD_REASON,
    FLAGGED_STRATUM_REFERENCE_PHASE_NEAR_MELTING,
    FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
    REFERENCE_PHASE_NEAR_MELTING_REASON,
    REFERENCE_POLYMORPH_INFERENCE_MARGIN_K,
    REFERENCE_POLYMORPH_INFERRED_REASON,
    REFERENCE_POLYMORPH_NEAR_TRANSITION_REASON,
    REFERENCE_POLYMORPH_QUENCH_OR_METASTABLE_REASON,
    REFERENCE_SOLID_INFERRED_REASON,
    flagged_strata,
    fusion_comparison_reference,
)
from tests.battery import factories as F
from tests.battery.factories import migrate_one_extract
from tests.battery.test_score import _with_activity_reference_polymorph

ROOT = Path(__file__).resolve().parents[2]
EXTRACTS = ROOT / "data" / "literature" / "extracts"


_SIO2_NOTICE_KEYS = {
    "comparison_phase",
    "comparison_table_id",
    "janaf_tridymite",
    "phase",
    "sizing_dex",
    "table_id",
}


def _omitted_solid(
    formula: str,
    temperature: Decimal,
    reason: str,
    point: str = "0.3",
    *,
    fO2_Pa: Decimal | None = None,
    omit_fO2: bool = False,
):
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula=formula,
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis=formula,
        ),
        None,
    )
    endmember = identity.reference_state.value.endmember
    identity = replace(
        identity,
        reference_state=State.of(
            replace(
                identity.reference_state.value,
                endmember=replace(endmember, polymorph=State.unknown(reason)),
            )
        ),
    )
    if omit_fO2:
        identity = replace(identity, fO2_Pa=State.unknown("fO2 not printed"))
    elif fO2_Pa is not None:
        identity = replace(identity, fO2_Pa=State.of(fO2_Pa))
    reference = F.observation(
        f"{formula}-omitted-{temperature}",
        experiment.experiment_id,
        identity,
        Decimal(point),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-d338",
    )
    return reference


def _inference(comparison):
    notice = next(
        item
        for item in comparison.notices
        if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
    )
    return notice, json.loads(notice.reason.split(":", 1)[1])


def _condensed_inference(comparison):
    notice = next(
        item
        for item in comparison.notices
        if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        and json.loads(item.reason.split(":", 1)[1]).get("axis") == "condensed_phase"
    )
    return notice, json.loads(notice.reason.split(":", 1)[1])


def _near_melting(comparison):
    return next(
        (
            item
            for item in comparison.notices
            if item.reason.startswith(f"{REFERENCE_PHASE_NEAR_MELTING_REASON}:")
        ),
        None,
    )


_MIGRATED: dict[str, dict] = {}


def _observations(filename: str) -> dict:
    cached = _MIGRATED.get(filename)
    if cached is None:
        migrator = migrate_one_extract(ROOT, EXTRACTS / filename, index={}, aliases={})
        cached = migrator.result.observations
        _MIGRATED[filename] = cached
    return cached


def _printed_activity(filename: str, marker: str, point: str):
    rows = [
        observation
        for observation in _observations(filename).values()
        if marker in observation.observation_id
        and observation.value.point == Decimal(point)
    ]
    assert len(rows) == 1, [observation.observation_id for observation in rows]
    return rows[0]


def _without_reference_phase(filename: str, marker: str, point: str):
    """Exercise scorer inference even after the extract supplies the phase."""
    row = _printed_activity(filename, marker, point)
    state = row.identity.reference_state.value
    oxide = replace(state.endmember, phase=State.unknown("phase not printed"))
    reference = State.of(replace(state, endmember=oxide))
    return replace(row, identity=replace(row.identity, reference_state=reference))


def _at_temperature(observation, temperature: Decimal):
    return replace(
        observation,
        identity=replace(observation.identity, temperature_K=State.of(temperature)),
    )


def _table_sizing(formula: str, temperature: Decimal) -> tuple[object, str]:
    stable = _janaf_stable_crystal_set(formula, temperature)
    if not stable.alternatives:
        return stable, "not sized"
    nearest = min(
        stable.alternatives,
        key=lambda item: abs(item.gibbs_kJ_per_mol - stable.selected.gibbs_kJ_per_mol),
    )
    selected_points, _digest = _fusion_table_points(stable.selected.table_id)
    nearest_points, _digest = _fusion_table_points(nearest.table_id)
    gap = abs(
        _interpolate_formation_gibbs(selected_points, temperature)
        - _interpolate_formation_gibbs(nearest_points, temperature)
    )
    return stable, str(
        gap * Decimal(1000) / janaf_owner._janaf_rt_ln_10_j_per_mol_K(temperature)
    )


def _silica_identity_change():
    transitions = [
        item
        for item in janaf_solid_stability_transitions("SiO2")
        if item.stable_below.polymorph != item.stable_above.polymorph
    ]
    assert len(transitions) == 1
    return transitions[0]


def test_silica_transition_is_read_from_the_janaf_crystal_tables() -> None:
    change = _silica_identity_change()
    assert change.stable_below.polymorph.value == "quartz"
    assert change.stable_below.table_id == "O-037"
    assert change.stable_above.polymorph.value == "cristobalite_high"
    assert change.stable_above.table_id == "O-035"
    # 1933 K and 1973 K are outside the 25 K solid-solid window.
    for temperature in (Decimal("1933"), Decimal("1973")):
        assert abs(temperature - change.temperature_K) > (
            REFERENCE_POLYMORPH_INFERENCE_MARGIN_K
        )


def test_inferred_phase_tracks_the_table_on_both_sides_of_the_transition() -> None:
    """A hard-coded polymorph fails one of these two temperatures.

    The low side is quartz and the high side is cristobalite in the JANAF
    tables. Removing the table read and writing one phase makes this red.
    """

    change = _silica_identity_change()
    for offset in (Decimal(-30), Decimal(30)):
        temperature = change.temperature_K + offset
        stable, sizing = _table_sizing("SiO2", temperature)
        reference = _omitted_solid("SiO2", temperature, "polymorph not named")
        comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
        _notice, detail = _inference(comparison)
        nearest = min(
            stable.alternatives,
            key=lambda item: abs(
                item.gibbs_kJ_per_mol - stable.selected.gibbs_kJ_per_mol
            ),
        )
        assert set(detail) == _SIO2_NOTICE_KEYS
        assert detail["phase"] == stable.selected.polymorph.value
        assert detail["table_id"] == stable.selected.table_id
        assert detail["comparison_phase"] == nearest.polymorph.value
        assert detail["comparison_table_id"] == nearest.table_id
        assert detail["janaf_tridymite"] == "absent"
        assert detail["sizing_dex"] == sizing
        assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
        assert reference.identity.reference_state.value.endmember.polymorph.is_unknown


def test_within_25k_of_a_table_transition_refuses_typed() -> None:
    """Deleting the 25 K comparison makes the inner temperatures infer and this fails."""

    change = _silica_identity_change()
    for offset in (
        -REFERENCE_POLYMORPH_INFERENCE_MARGIN_K,
        Decimal(0),
        REFERENCE_POLYMORPH_INFERENCE_MARGIN_K,
    ):
        temperature = change.temperature_K + offset
        reference = _omitted_solid("SiO2", temperature, "polymorph not named")
        comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
        assert comparison.value.point == reference.value.point
        assert comparison.identity.reference_state.value.endmember.phase.value is Phase.CR
        assert any(
            notice.reason == REFERENCE_POLYMORPH_NEAR_TRANSITION_REASON
            for notice in comparison.notices
        )
        assert not any(
            notice.reason.startswith("reference_converted_via_fusion;")
            for notice in comparison.notices
        )


def test_quench_or_metastable_reference_statement_refuses_typed() -> None:
    temperature = Decimal("1933")
    for reason in (
        "source states a metastable phase for this reference",
        "the reference solid was quenched from a higher temperature",
    ):
        reference = _omitted_solid("SiO2", temperature, reason)
        comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
        assert comparison.value.point == reference.value.point
        assert any(
            notice.reason == REFERENCE_POLYMORPH_QUENCH_OR_METASTABLE_REASON
            for notice in comparison.notices
        )

    negated = _omitted_solid(
        "SiO2",
        temperature,
        "no quench observation; the paper does not name the polymorph",
    )
    comparison = fusion_comparison_reference(negated, engine=Engine.OPENIMCC)
    _notice, detail = _inference(comparison)
    stable, _sizing = _table_sizing("SiO2", temperature)
    assert detail["phase"] == stable.selected.polymorph.value


def test_unnamed_solid_above_its_melting_crossing_refuses_without_relabeling() -> None:
    temperature = Decimal("1973")
    fusion = janaf_fusion_energy("SiO2", temperature)
    # 1973 K is inside 25 K of the JANAF melting crossing and still scores:
    # melting is not part of the solid-solid guard.
    assert abs(temperature - fusion.melting_temperature_K) <= (
        REFERENCE_POLYMORPH_INFERENCE_MARGIN_K
    )
    below = _omitted_solid("SiO2", temperature, "polymorph not named")
    scored = fusion_comparison_reference(below, engine=Engine.OPENIMCC)
    _notice, detail = _inference(scored)
    assert detail["phase"] == "cristobalite_high"
    assert scored.identity.reference_state.value.endmember.phase.value is Phase.L

    above_temperature = fusion.melting_temperature_K + Decimal(1)
    above = _omitted_solid("SiO2", above_temperature, "polymorph not named")
    refused = fusion_comparison_reference(above, engine=Engine.OPENIMCC)
    assert refused.value.point == above.value.point
    assert refused.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert any(
        notice.reason == "printed_solid_reference_above_melting"
        for notice in refused.notices
    )


def test_stated_polymorph_is_not_replaced_by_the_stable_crystal() -> None:
    reference = _omitted_solid("SiO2", Decimal("1600"), "unused")
    quartz = _with_activity_reference_polymorph(reference.identity, "quartz")
    reference = replace(reference, identity=quartz)
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    notice = next(
        notice
        for notice in comparison.notices
        if notice.reason.startswith("reference_converted_via_fusion;")
    )
    # The named quartz identity selects O-037/O-038 even though the stable
    # solid can differ. Round 6 moved pair diagnostics from the reason into
    # Notice.band; keep this test on the owner's selected pair, not its field.
    assert "tables=O-037/O-038" in (notice.band or "")
    assert "tables=O-035/O-038" not in (notice.band or "")
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert not any(
        notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        for notice in comparison.notices
    )


def _migrated_omitted_activities(filename: str, formula: str, temperature: Decimal):
    migrator = migrate_one_extract(
        ROOT, EXTRACTS / filename, index={}, aliases={}
    )
    rows = []
    for observation in migrator.result.observations.values():
        identity = observation.identity
        if not isinstance(identity, Identity):
            continue
        if quantity_token(identity) is not Quantity.ACTIVITY:
            continue
        stated = identity.temperature_K
        if stated is None or not stated.is_value or stated.value != temperature:
            continue
        state = identity.reference_state
        if state is None or not state.is_value:
            continue
        endmember = state.value.endmember
        if endmember.formula != formula or phase_token(endmember) is not Phase.CR:
            continue
        polymorph = endmember.polymorph
        if (
            polymorph is None
            or not polymorph.is_unknown
            or polymorph.rejection_kind is not PolymorphRejectionKind.OMITTED
        ):
            continue
        rows.append(observation)
    return rows


def test_stolyarova_and_kambayashi_unnamed_silica_score_with_the_flag() -> None:
    stolyarova_text = (
        EXTRACTS / "stolyarova-1996-cao-alumina-silica-kems.yaml"
    ).read_text(encoding="utf-8")
    assert "inferred: true" in stolyarova_text
    assert "secondary evidence" in stolyarova_text

    cases = (
        (
            "stolyarova-1996-cao-alumina-silica-kems.yaml",
            Decimal("1933"),
            30,
            True,
        ),
        (
            "kambayashi-kato-1984-mgo-sio2-1973k.yaml",
            Decimal("1973"),
            16,
            False,
        ),
    )
    for filename, temperature, count, solid_inferred in cases:
        rows = _migrated_omitted_activities(filename, "SiO2", temperature)
        assert len(rows) == count
        stable, sizing = _table_sizing("SiO2", temperature)
        fusion = janaf_owner._janaf_fusion_energy_for_pair(
            "SiO2",
            stable.selected.table_id,
            janaf_fusion_energy("SiO2", temperature).liquid_table,
            temperature,
        )
        assert temperature < fusion.melting_temperature_K
        for observation in rows:
            assert observation.identity.reference_state.value.endmember.polymorph.is_unknown
            comparison = fusion_comparison_reference(
                observation, engine=Engine.OPENIMCC
            )
            notice, detail = _inference(comparison)
            assert notice.kind.value == "derivation_uses_compilation"
            assert set(detail) == _SIO2_NOTICE_KEYS
            assert detail["janaf_tridymite"] == "absent"
            assert detail["phase"] == stable.selected.polymorph.value
            assert detail["table_id"] == stable.selected.table_id
            assert detail["sizing_dex"] == sizing
            assert comparison.identity.reference_state.value.endmember.phase.value is (
                Phase.L
            )
            assert comparison.value.point != observation.value.point
            assert any(
                item.reason.startswith("reference_converted_via_fusion;")
                for item in comparison.notices
            )
            assert (
                any(
                    item.reason == REFERENCE_SOLID_INFERRED_REASON
                    for item in comparison.notices
                )
                is solid_inferred
            )
            assert observation.identity.reference_state.value.endmember.polymorph.is_unknown


def test_sizing_at_1873_names_the_janaf_partner_with_literal_dex() -> None:
    """Dex values are the printed JANAF gap, not a second copy of the formula.

    SiO2 at 1873 K is cristobalite_high O-035 versus quartz O-037.
    Al2O3 at 1873 K is corundum Al-096 versus delta Al-097.
    JANAF has no tridymite table, and the silica notice says so.
    """

    silica = fusion_comparison_reference(
        _omitted_solid("SiO2", Decimal("1873"), "polymorph not named"),
        engine=Engine.OPENIMCC,
    )
    _notice, detail = _inference(silica)
    assert detail["phase"] == "cristobalite_high"
    assert detail["table_id"] == "O-035"
    assert detail["comparison_phase"] == "quartz"
    assert detail["comparison_table_id"] == "O-037"
    assert detail["janaf_tridymite"] == "absent"
    assert detail["sizing_dex"] == "0.03963421821224556086346039045"

    alumina = fusion_comparison_reference(
        _omitted_solid("Al2O3", Decimal("1873"), "polymorph not named"),
        engine=Engine.OPENIMCC,
    )
    _notice, detail = _inference(alumina)
    assert detail["phase"] == "corundum"
    assert detail["table_id"] == "Al-096"
    assert detail["comparison_phase"] == "delta"
    assert detail["comparison_table_id"] == "Al-097"
    assert "janaf_tridymite" not in detail
    assert detail["sizing_dex"] == "0.1036086765831357903632982043"


def test_alo1_5_squares_onto_corundum_before_the_fusion_shift() -> None:
    """Removing the square leaves the printed 0.0253 as the solid activity."""

    printed = Decimal("0.0253")
    reference = _omitted_solid(
        "AlO1.5", Decimal("1873"), "polymorph not named", point="0.0253"
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    _notice, detail = _inference(comparison)
    assert detail["printed_formula"] == "AlO1.5"
    assert detail["dimer_formula"] == "Al2O3"
    assert detail["phase"] == "corundum"
    assert detail["table_id"] == "Al-096"
    assert Decimal(detail["dimer_solid_activity"]) == Decimal("0.00064009")
    assert comparison.value.point == Decimal(
        "0.0001883871712739844995859130963"
    )
    assert reference.value.point == printed
    assert any(
        "source_activity_solid=0.00064009" in notice.reason
        for notice in comparison.notices
    )


def test_cro1_5_squares_onto_eskolaite() -> None:
    reference = _omitted_solid(
        "CrO1.5", Decimal("1873"), "polymorph not named", point="0.2"
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    _notice, detail = _inference(comparison)
    assert detail["phase"] == "eskolaite"
    assert detail["table_id"] == "Cr-014"
    assert detail["dimer_formula"] == "Cr2O3"
    assert Decimal(detail["dimer_solid_activity"]) == Decimal("0.04")
    assert detail["sizing_dex"] == "not sized"
    assert detail["comparison_phase"] is None
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert comparison.value.point == Decimal(
        "0.004340183395386964107579969876"
    )
    assert any(
        "source_activity_solid=0.04" in notice.reason
        for notice in comparison.notices
    )
    assert reference.value.point == Decimal("0.2")


def test_feo1_5_outside_the_hematite_field_refuses_typed() -> None:
    """Deleting the fO2 comparison lets a reducing row proceed to Fe2O3."""

    # Hayashi prints 10^-9 atm = 0.000101325 Pa. That is below the
    # hematite-magnetite equilibrium at 1573 K.
    printed = Decimal("0.000101325")
    reference = _omitted_solid(
        "FeO1.5",
        Decimal("1573"),
        "polymorph not named",
        point="0.2",
        fO2_Pa=printed,
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.CR
    notice = next(
        item
        for item in comparison.notices
        if item.reason == FEO1_5_OUTSIDE_HEMATITE_FIELD_REASON
    )
    assert "Fe-030/Fe-032" in notice.band
    assert "6 Fe2O3 = 4 Fe3O4 + O2" in notice.band
    assert f"printed fO2={printed} Pa" in notice.band
    assert not any(
        item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        for item in comparison.notices
    )

    absent = _omitted_solid(
        "FeO1.5",
        Decimal("1573"),
        "polymorph not named",
        omit_fO2=True,
    )
    refused = fusion_comparison_reference(absent, engine=Engine.OPENIMCC)
    assert refused.value.point == absent.value.point
    assert any(
        item.reason == FEO1_5_OUTSIDE_HEMATITE_FIELD_REASON
        and "printed fO2=absent" in item.band
        for item in refused.notices
    )


def test_feo1_5_inside_the_hematite_field_still_needs_a_fusion_pair() -> None:
    """1 bar is above the 1573 K equilibrium. Fe2O3 has no JANAF liquid table."""

    reference = _omitted_solid(
        "FeO1.5",
        Decimal("1573"),
        "polymorph not named",
        fO2_Pa=Decimal("100000"),
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point == reference.value.point
    assert not any(
        item.reason == FEO1_5_OUTSIDE_HEMATITE_FIELD_REASON
        for item in comparison.notices
    )
    assert any(
        "no JANAF fusion table pair for Fe2O3" in item.reason
        for item in comparison.notices
    )


def test_inferred_polymorph_is_a_flagged_stratum_for_magemin() -> None:
    """Dropping the stratum registration leaves this MAGEMin comparison unflagged."""

    silica = fusion_comparison_reference(
        _omitted_solid("SiO2", Decimal("1873"), "polymorph not named"),
        engine=Engine.MAGEMIN,
    )
    assert FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED in flagged_strata(
        silica.notices
    )
    assert silica.value.point == Decimal("0.2738337894904822878984987920")

    lime = fusion_comparison_reference(
        _omitted_solid("CaO", Decimal("1873"), "polymorph not named"),
        engine=Engine.MAGEMIN,
    )
    assert FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED in flagged_strata(
        lime.notices
    )
    assert lime.value.point == Decimal("0.3")
    assert lime.identity.reference_state.value.endmember.phase.value is Phase.CR


def _score(observation):
    return fusion_comparison_reference(observation, engine=Engine.OPENIMCC)


def test_unprinted_pure_oxide_infers_solid_or_liquid_at_T() -> None:
    """The printed phase stays unknown. The scorer names the stable one.

    Al2O3 at 2000 K is solid in the JANAF pair (accepted melting point
    2327 K). FeO at 1873.15 K is liquid wüstite. Na2O at 1673 K is liquid
    on the Na-012/Na-013 pair. MnO has no JANAF pair, so the bridge is the
    cited dH_fus*(1-T/Tm) and the notice says dCp_fus is neglected.
    """

    alumina = _printed_activity(
        "shornikov-2008-redox-oxide-evaporation.yaml",
        "shornikov_2008_t2_al2o3_activity",
        "0.0119",
    )
    assert phase_token(alumina.identity.reference_state.value.endmember) is None
    compared = _score(alumina)
    polymorph_notice, polymorph = _inference(compared)
    assert "axis" not in polymorph
    assert polymorph["phase"] == "corundum"
    assert polymorph["table_id"] == "Al-096"
    assert polymorph["comparison_table_id"] == "Al-097"
    notice, detail = _condensed_inference(compared)
    assert notice.authority is Authority.CERTIFIED
    assert detail["phase"] == "solid"
    assert detail["table_id"] == "Al-096"
    assert detail["comparison_phase"] == "liquid"
    assert detail["comparison_table_id"] == "Al-100"
    assert detail["accepted_melting_temperature_K"] == "2327"
    fusion = janaf_owner._janaf_fusion_energy_for_pair(
        "Al2O3", "Al-096", "Al-100", Decimal("2000.0")
    )
    assert detail["sizing_dex"] == str(
        abs(fusion.delta_g_fus_kJ_per_mol * Decimal(1000))
        / janaf_owner._janaf_rt_ln_10_j_per_mol_K(Decimal("2000.0"))
    )
    assert compared.value.point != alumina.value.point
    assert compared.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        item.reason.startswith("reference_converted_via_fusion;")
        for item in compared.notices
    )
    assert _near_melting(compared) is None
    assert FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED in flagged_strata(
        compared.notices
    )
    assert phase_token(alumina.identity.reference_state.value.endmember) is None
    assert polymorph_notice.reason.startswith(
        f"{REFERENCE_POLYMORPH_INFERRED_REASON}:"
    )

    feo = _without_reference_phase(
        "di-donato-granati-2000.yaml",
        "di_donato_2000_t2_slag1_r1",
        "0.015",
    )
    compared = _score(feo)
    notice, detail = _condensed_inference(compared)
    assert detail["phase"] == "liquid"
    assert detail["phase_name"] == "wüstite"
    assert detail["table_id"] == "Fe-019"
    assert detail["comparison_table_id"] == "Fe-018"
    assert detail["sizing_dex"] == "0"
    assert compared.value.point == feo.value.point
    assert compared.identity.reference_state.value.endmember.phase.value is Phase.L
    assert notice.authority is Authority.CERTIFIED
    assert not any(
        item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        and "corundum" in item.reason
        for item in compared.notices
    )

    na2o = _printed_activity(
        "beerkens-2003-sulfate-decomposition-na2o-activity.yaml",
        "beerkens_2003_float_glass_activity_at_1673K",
        "1.7E-8",
    )
    compared = _score(na2o)
    _notice, detail = _condensed_inference(compared)
    assert detail["phase"] == "liquid"
    assert detail["table_id"] == "Na-013"
    assert detail["comparison_table_id"] == "Na-012"
    assert detail["sizing_dex"] == "0"
    assert compared.value.point == na2o.value.point
    assert _near_melting(compared) is None

    mno = _without_reference_phase(
        "di-donato-granati-2000.yaml",
        "di_donato_2000_t4_slag1_r1",
        "0.034",
    )
    compared = _score(mno)
    notice, detail = _condensed_inference(compared)
    assert detail["phase"] == "solid"
    assert detail["table_id"] == "BU-2745"
    assert detail["comparison_table_id"] == "BU-2746"
    assert detail["dCp_fus"] == "neglected"
    assert detail["fusion_estimate"] == "dH_fus*(1-T/Tm)"
    assert detail["source"] == "cited_fusion_enthalpy"
    assert notice.authority is Authority.BRIDGE
    assert Decimal(detail["converted_activity_liquid"]) == compared.value.point
    assert compared.value.point != mno.value.point
    assert compared.identity.reference_state.value.endmember.phase.value is Phase.L
    assert not any(
        item.reason.startswith("reference_converted_via_fusion;")
        for item in compared.notices
    )
    assert phase_token(mno.identity.reference_state.value.endmember) is None


def _burcat_mno_enthalpy_J_per_mol(melting_K: Decimal) -> Decimal:
    """NASA-7 H/R at Tm from the cited Burcat coefficients, times the CEA R.

    Written here, not read from ``_cited_fusion_enthalpy_J_per_mol``.
    """

    solid = (
        Decimal("1.35627103E+01"),
        Decimal("-2.23122322E-02"),
        Decimal("2.45011706E-05"),
        Decimal("-1.09793320E-08"),
        Decimal("1.74986515E-12"),
        Decimal("-5.02522690E+04"),
        Decimal("-6.60188273E+01"),
    )
    liquid = (
        Decimal("-2.63748329E+01"),
        Decimal("5.81346781E-02"),
        Decimal("-3.75984688E-05"),
        Decimal("1.07961809E-08"),
        Decimal("-1.16134596E-12"),
        Decimal("-2.88800210E+04"),
        Decimal("1.56912584E+02"),
    )

    def enthalpy_over_r(coefficients: tuple[Decimal, ...]) -> Decimal:
        a1, a2, a3, a4, a5, a6, _a7 = coefficients
        temperature = melting_K
        return (
            a1 * temperature
            + a2 * temperature**2 / 2
            + a3 * temperature**3 / 3
            + a4 * temperature**4 / 4
            + a5 * temperature**5 / 5
            + a6
        )

    return (enthalpy_over_r(liquid) - enthalpy_over_r(solid)) * Decimal(
        "8.314510"
    )


def test_liquid_activity_conversion_sign_pins_mno_magnitude() -> None:
    """Flipping exp(-dG/RT) to exp(+dG/RT) makes this red.

    Di Donato MnO ``di_donato_2000_t4_slag1_r1`` is recomputed from the
    Burcat coefficients, ``_janaf_fusion_gibbs_kJ_per_mol``, and
    a_s*exp(-dG/RT). The notice field is not the expected value.
    """

    mno = _without_reference_phase(
        "di-donato-granati-2000.yaml",
        "di_donato_2000_t4_slag1_r1",
        "0.034",
    )
    assert mno.identity.temperature_K.is_value
    temperature = mno.identity.temperature_K.value
    assert temperature == Decimal("1873.15")
    melting_K = Decimal("2115")
    delta_h_J = _burcat_mno_enthalpy_J_per_mol(melting_K)
    delta_g_J = janaf_owner._janaf_fusion_gibbs_kJ_per_mol(
        delta_h_J / Decimal(1000),
        temperature,
        melting_K,
    ) * Decimal(1000)
    solid_activity = Decimal("0.034")
    expected = solid_activity * (
        -delta_g_J / (janaf_owner.JANAF_R_J_MOL_K * temperature)
    ).exp()
    assert expected == Decimal("0.02462590395650434246336402397")
    assert expected < solid_activity
    compared = _score(mno)
    assert compared.value.point == expected
    assert compared.value.point < solid_activity


def test_enthalpy_estimate_near_melting_names_the_cited_marker() -> None:
    """Burcat 2115 K is not a crossing of the scorer thermo table.

    Ten kelvin under that marker still infers the solid. The notice is
    BRIDGE and names Burcat. The JANAF path stays CERTIFIED; that sentence
    is pinned on the Shornikov SiO2 row in the margin test.
    """

    mno = _without_reference_phase(
        "di-donato-granati-2000.yaml",
        "di_donato_2000_t4_slag1_r1",
        "0.034",
    )
    edged = _score(_at_temperature(mno, Decimal("2105")))
    near = _near_melting(edged)
    assert near is not None
    assert near.authority is Authority.BRIDGE
    assert near.certification is not None
    assert "Burcat" in near.certification
    assert "2115" in near.certification
    assert "scorer thermo table" not in near.certification
    _notice, detail = _condensed_inference(edged)
    assert detail["phase"] == "solid"
    assert detail["axis"] == "condensed_phase"


def test_within_25k_of_melting_flags_and_still_infers() -> None:
    """Deleting the margin comparison makes this red.

    Shornikov 2008 SiO2 at 2000 K is a real liquid inside the margin.
    Shults 1994 SiO2 at 1983 K is a real solid inside the margin. The
    same Shornikov identity, moved onto the crossing plus or minus the
    margin, keeps the flag; one millikelvin further out drops it. The
    row is still inferred. This is not the polymorph near-transition
    refusal.
    """

    silica = _printed_activity(
        "shornikov-2008-redox-oxide-evaporation.yaml",
        "shornikov_2008_t2_sio2_activity",
        "0.152",
    )
    compared = _score(silica)
    near = _near_melting(compared)
    assert near is not None
    assert near.authority is Authority.CERTIFIED
    assert (
        near.certification == "melting crossing of the scorer thermo table at T"
    )
    _notice, detail = _condensed_inference(compared)
    assert detail["phase"] == "liquid"
    assert detail["table_id"] == "O-038"
    assert detail["comparison_table_id"] == "O-035"
    assert detail["sizing_dex"] == "0"
    assert compared.value.point == silica.value.point
    assert compared.identity.reference_state.value.endmember.phase.value is Phase.L
    assert FLAGGED_STRATUM_REFERENCE_PHASE_NEAR_MELTING in flagged_strata(
        compared.notices
    )
    assert not any(
        item.reason == REFERENCE_POLYMORPH_NEAR_TRANSITION_REASON
        for item in compared.notices
    )
    crossing = Decimal(detail["melting_temperature_K"])
    margin = REFERENCE_POLYMORPH_INFERENCE_MARGIN_K
    for temperature in (crossing - margin, crossing + margin):
        edged = _score(_at_temperature(silica, temperature))
        assert _near_melting(edged) is not None
        _edge_notice, edge = _condensed_inference(edged)
        assert edge["phase"] == ("solid" if temperature < crossing else "liquid")
    for temperature in (
        crossing - margin - Decimal("0.001"),
        crossing + margin + Decimal("0.001"),
    ):
        outside = _score(_at_temperature(silica, temperature))
        assert _near_melting(outside) is None
        _outside_notice, outside_detail = _condensed_inference(outside)
        assert outside_detail["axis"] == "condensed_phase"

    shults = _printed_activity(
        "shults-1994-mullite-evaporation.yaml",
        "shults_1994_t6_sio2_activity_1983k",
        "0.18",
    )
    compared = _score(shults)
    _polymorph_notice, polymorph = _inference(compared)
    assert set(polymorph) == _SIO2_NOTICE_KEYS
    assert polymorph["phase"] == "cristobalite_high"
    assert polymorph["table_id"] == "O-035"
    near = _near_melting(compared)
    assert near is not None
    _notice, detail = _condensed_inference(compared)
    assert detail["phase"] == "solid"
    assert detail["table_id"] == "O-035"
    assert detail["comparison_table_id"] == "O-038"
    assert compared.value.point != shults.value.point
    assert any(
        item.reason.startswith("reference_converted_via_fusion;")
        for item in compared.notices
    )
    assert phase_token(shults.identity.reference_state.value.endmember) is None


def test_removing_the_pure_component_basis_returns_phase_unknown() -> None:
    """The inference is the pure-component basis. Without it the row is unchanged."""

    alumina = _printed_activity(
        "shornikov-2008-redox-oxide-evaporation.yaml",
        "shornikov_2008_t2_al2o3_activity",
        "0.0119",
    )
    inferred = _score(alumina)
    _notice, detail = _condensed_inference(inferred)
    assert detail["phase"] == "solid"
    state = alumina.identity.reference_state.value
    mutated_state = replace(state, component_basis="not-this-oxide")
    mutated = replace(
        alumina,
        identity=replace(
            alumina.identity, reference_state=State.of(mutated_state)
        ),
    )
    compared = _score(mutated)
    assert compared is mutated
    assert compared.value.point == alumina.value.point
    assert phase_token(compared.identity.reference_state.value.endmember) is None
    assert not any(
        item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        for item in compared.notices
    )
    label, _reported = _reference_labels(
        compared.identity.reference_state.value,
        "raoultian_pure_liquid_endmember",
    )
    assert "phase_unknown" in label


def test_chromium_activity_at_janaf_node() -> None:
    # At 1800 K Cr-014 and Cr-015 print -666.534 and -628.733 kJ/mol.
    # Squaring 0.2 then applying the 37.801 kJ/mol penalty gives this value.
    reference = _omitted_solid(
        "CrO1.5", Decimal("1800"), "polymorph not named", point="0.2"
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.INTERNAL_ANALYTICAL)
    assert abs(comparison.value.point - Decimal("0.00319976444346428")) < Decimal("1e-16")


def test_dimer_comparison_uses_parent_species_and_preserves_printed_point() -> None:
    for printed, parent in (("CrO1.5", "Cr2O3"), ("AlO1.5", "Al2O3")):
        solid = _omitted_solid(printed, Decimal("1800"), "not named", point="0.2")
        liquid = replace(
            solid, identity=F.activity_identity(formula=printed, component_basis=printed)
        )
        for reference in (solid, liquid):
            comparison = fusion_comparison_reference(reference, engine=Engine.INTERNAL_ANALYTICAL)
            assert comparison.identity.species.formula == parent
            assert comparison.identity.reference_state.value.endmember.formula == parent
            assert reference.identity.species.formula == printed
            assert reference.value.point == Decimal("0.2")
            assert any("offset_dex=-0.6989" in n.reason for n in comparison.notices)
        assert comparison.value.point == Decimal("0.04")
        assert fusion_comparison_reference(liquid, engine=Engine.CATALOG_EVALUATOR) is liquid
        gamma = replace(
            liquid, identity=replace(liquid.identity, quantity=Quantity.ACTIVITY_COEFFICIENT)
        )
        assert fusion_comparison_reference(gamma, engine=Engine.OPENIMCC) is gamma


def test_zero_fusion_shift_breaks_chromium_pin(monkeypatch) -> None:
    import pytest
    from simulator.battery import score

    monkeypatch.setattr(score, "_liquid_activity_from_solid", lambda point, *_a, **_kw: point)
    with pytest.raises(AssertionError):
        test_chromium_activity_at_janaf_node()


def test_dimer_printed_band_uses_single_cation_point() -> None:
    from simulator.battery import score
    from simulator.battery.enums import UncertaintyKind
    from simulator.battery.records import Uncertainty
    from tests.battery.test_score import _context, _predict

    experiment = F.kems_experiment()
    identity = F.activity_identity(formula="CrO1.5", component_basis="CrO1.5")
    engine = Engine.INTERNAL_ANALYTICAL
    for unit, width, expected in (
        ("dex", "0.1", Decimal("0.3919927969080108")),
        # The wider side in dex is the distance from 0.04 to 0.19².
        ("dimensionless", "0.01", (Decimal("0.04") / Decimal("0.0361")).log10()
         * score.NORMAL_95_TICKET_MULTIPLIER),
        ("relative", "0.05", (Decimal("0.04") / Decimal("0.0361")).log10()
         * score.NORMAL_95_TICKET_MULTIPLIER),
    ):
        raw = {"value": width, "unit": unit, "confidence_level": "one_sigma"}
        row = replace(
            F.observation("liquid-cr-band", experiment.experiment_id, identity, Decimal("0.2")),
            uncertainty=Uncertainty(
                kind=UncertaintyKind.PRINTED, locator=F.loc(page=4, table="2"),
                verbatim=raw, value=Decimal(width), basis=unit,
            ),
        )
        working = fusion_comparison_reference(row, engine=engine)
        residual, _ = score.compile_residual(
            row, engine, context=_context(F.work(), experiment, row, review="reviewed"),
            prediction=replace(
                _predict(Decimal("0.04"), working.identity), engine=engine, channel=engine.value
            ),
        )
        assert residual.numeric is not None, residual.refusal
        assert residual.numeric.value == 0
        band = residual.numeric.decision_band
        assert band is not None
        assert abs(band.value - expected) < Decimal("1e-24")
        assert row.value.point == Decimal("0.2")
        assert working.uncertainty.verbatim == raw


def test_explicit_solid_mno_uses_burcat_for_chen_and_shi() -> None:
    for row in (
        _printed_activity("chen-2022-sio2-mno-slag-activities.yaml",
                          "chen22_table2_mno_activity_row_01", "0.001569"),
        _printed_activity("shi-2025-mno-activity-eaf-spinel.yaml",
                          "shi2025_table6_row_1_mno_activity", "0.04137"),
    ):
        assert row.identity.reference_state.value.endmember.phase.value is Phase.CR
        temperature = row.identity.temperature_K.value
        melting = Decimal("2115")
        enthalpy = _burcat_mno_enthalpy_J_per_mol(melting)
        factor = (-enthalpy * (1 - temperature / melting) / (Decimal("8.31441") * temperature)).exp()
        converted = _score(row)
        assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
        assert abs(converted.value.point / row.value.point - factor) < Decimal("1e-20")
        at_1873 = _score(_at_temperature(row, Decimal("1873")))
        assert abs(at_1873.value.point / row.value.point - Decimal("0.724127688552726")) < Decimal("1e-15")


def test_explicit_solid_mno_at_melting_boundary() -> None:
    row = _printed_activity("di-donato-granati-2000.yaml", "di_donato_2000_t4_slag1_r1", "0.034")
    below, at, above = (
        _score(_at_temperature(row, Decimal(t))) for t in ("2114.99", "2115", "2115.01")
    )
    assert below.value.point < at.value.point == above.value.point == row.value.point
    for converted in (below, at):
        assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
        assert _near_melting(converted) is not None
    assert above.identity.reference_state.value.endmember.phase.value is Phase.CR
