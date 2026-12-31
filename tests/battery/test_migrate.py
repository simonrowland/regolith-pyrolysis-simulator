"""Migration lift: identity, conservation, no-default, corpus validation."""

from __future__ import annotations

import csv
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
import sys
import unicodedata
from collections import Counter
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import (
    AmountBasis,
    PerBasis,
    AdmissionStatus,
    BenchIdentityBasis,
    AssetRole,
    EvidenceClass,
    Engine,
    ExecutionState,
    FO2Channel,
    IdentityEqualKind,
    MethodToken,
    MEASURED_EVIDENCE,
    NoticeKind,
    Phase,
    Polymorph,
    PolymorphRejectionKind,
    Quantity,
    Rail,
    RawInputStatus,
    ResidualStatus,
    ReferenceStateConvention,
    RefusalReason,
    StateTag,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.identity import atm_to_pa, identity_equal, quantity_token
from simulator.battery.score import (
    ScoreContext,
    liquid_model_subsolidus_sample_notice,
    parse_migration_headline,
    predict_with_engine,
    score_store,
)
from simulator.battery.migrate import (
    REPO_ROOT,
    _notice_from_plain,
    _pressure_observation_temperature_K,
    DuplicateContextIdError,
    QUEUE_SCHEMA_VERSION,
    DuplicateObservationIdError,
    _convert_compilation_amount,
    FE3_FE2_RATIO_PRINTED_FIELDS,
    fe3_fe2_ratio_from_ferric_fraction,
    fe3_fe2_ratio_from_oxide_wt_pct,
    MigrationResult,
    QueueEntry,
    Migrator,
    UnknownRailSpellingError,
    UnresolvedEquipmentContextError,
    canonicalize_doi,
    canonicalize_rail,
    citation_hash,
    compilation_family_from_store_path,
    convert_area_to_m2,
    convert_areal_mass_to_kg_per_m2,
    convert_density_to_kg_per_m3,
    convert_mass_to_kg,
    convert_pressure_to_pa,
    convert_temperature_to_k,
    wt_pct_to_mole_fraction,
    dump_yaml,
    iter_observation_store_paths,
    lineage_parents_from_source,
    source_derivation_from_source,
    _derivation_inputs_requirement_error,
    load_migrated_context,
    QUANTITY_SOURCE_FIELDS,
    map_phase,
    _kelley_king_formula_phase_suffix,
    map_quantity,
    select_declared_source,
    parse_quantity_suffix,
    split_qualified_quantity,
    QUANTITY_ALIASES,
    _HISTORICAL_PREFIX_STEMS,
    compilation_quantity_from_record,
    choose_read_from,
    is_compilation_record_path,
    compilation_record_asset_id,
    compilation_column_series_from_record,
    compilation_source_basis,
    _provenance_from_extract,
    _source_method_uncertainty_from_plain,
    _initial_charge_only_composition_proxy,
    _named_material_mixture_binding,
    _named_fraction_bound_selection,
    _queue_work_counts,
    _initial_oxide_map_from_values,
    _located_printed_and_initial,
    fill_identity,
    load_migrated_store,
    expand_queue_entries,
    group_queue_entries,
    migrate,
    observation_from_plain,
    migration_queue_document,
    reference_state_from_extract,
    _mole_fraction_composition_from_values,
    _standard_state_from_plain,
    lift_vaporization_reaction_from_ledger_note,
    pressure_from_equipment,
    resolve_equipment_context,
    to_plain,
    work_id_for,
    write_outputs,

)
from simulator.battery.stable_ids import series_point_id, series_row_extra
from tests.helpers.named_manifests import assert_named_rows, load_named_manifest


_FAST_SAFE_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def test_ion_current_comparison_provenance_assumes_unreported_pairing() -> None:
    from simulator.battery.validity import comparison_method_cell_constant_cancels
    from simulator.battery.migrate import (
        _comparison_method_cancellation_notice_reason,
    )

    values = {
        "method_as_printed": "ion current comparison against the individual pure-oxide standard",
    }
    provenance = _provenance_from_extract(
        {}, values, None, quantity=Quantity.ACTIVITY
    )
    assert provenance is not None
    assert provenance["comparison_method"]["kind"] == "comparison_ratio"
    assert provenance["melt_reference_pairing"]["kind"] == (
        "same_effective_setup_assumed"
    )
    assert comparison_method_cell_constant_cancels(provenance)
    reason = _comparison_method_cancellation_notice_reason(provenance)
    assert "assumes cancellation" in reason
    assert "same instrument" in reason
    assert "same-cell pairing not printed" in reason

    coefficient = _provenance_from_extract(
        {}, values, None, quantity=Quantity.ACTIVITY_COEFFICIENT
    )
    assert coefficient is not None
    assert coefficient["comparison_method"]["kind"] == "comparison_ratio"
    assert _provenance_from_extract(
        {}, values, None, quantity=Quantity.P_PARTIAL
    ) is None

    integrated = _provenance_from_extract(
        {},
        {"method": "analytical integration of measured ion-current ratios"},
        None,
        quantity=Quantity.ACTIVITY,
    )
    assert integrated is None

    gibbs_duhem_integrated = _provenance_from_extract(
        {},
        {
            "method_as_printed": (
                "Activities calculated by Gibbs–Duhem integration of the "
                "measured ion-current ratio and composition data."
            )
        },
        None,
        quantity=Quantity.ACTIVITY,
    )
    assert gibbs_duhem_integrated is None

    different = _provenance_from_extract(
        {},
        {
            **values,
            "method_as_printed": (
                "ion current comparison; sample and standard measured in different cell geometries"
            ),
        },
        None,
        quantity=Quantity.ACTIVITY,
    )
    assert different is not None
    assert different["melt_reference_pairing"]["kind"] == (
        "different_cells_or_geometry"
    )
    assert not comparison_method_cell_constant_cancels(different)


def test_activity_reduction_uses_one_row_method_and_excludes_both_integrations() -> None:
    from simulator.battery.validity import comparison_method_cell_constant_cancels

    comparison = _provenance_from_extract(
        {
            "derivation": {
                "method": {
                    "state": {
                        "tag": "value",
                        "value": "Ion-current comparison against the row's oxide standard.",
                    },
                    "locator": {"page": 2, "equation": "4"},
                },
            },
        },
        {
            "method_as_printed": (
                "Gibbs-Duhem integration of ion-current ratios for the BaB2O4 series."
            ),
        },
        None,
        quantity=Quantity.ACTIVITY,
    )
    assert comparison is not None
    assert comparison["comparison_method"]["kind"] == "comparison_ratio"
    assert comparison_method_cell_constant_cancels(comparison)

    for method in (
        "Gibbs-Duhem integration of measured ion-current ratios",
        "Ion-current ratio integration Eq. (22)",
    ):
        integrated = _provenance_from_extract(
            {}, {"method_as_printed": method}, None, quantity=Quantity.ACTIVITY
        )
        assert integrated is None


def test_located_integration_overrides_printed_comparison() -> None:
    located_integration = _provenance_from_extract(
        {
            "derivation": {
                "method": {
                    "state": {
                        "tag": "value",
                        "value": "Gibbs-Duhem integration of measured ion-current ratios.",
                    },
                    "locator": {"page": 2, "equation": "4"},
                },
            },
        },
        {
            "method_as_printed": "Ion-current comparison against an oxide standard.",
        },
        None,
        quantity=Quantity.ACTIVITY,
    )
    assert located_integration is None


def test_generic_ion_current_ratio_label_does_not_create_comparison_provenance() -> None:
    provenance = _provenance_from_extract(
        {"derivation": {"relation": "a_MgO = p_Mg p_O/(p_Mg° p_O°), Eq. (27)."}},
        {
            "method": "Eq. (27) reduction of partial-pressure or ion-current ratios.",
            "method_as_printed": "Activity a_MgO using Eq. (27).",
        },
        None,
        quantity=Quantity.ACTIVITY,
    )

    assert provenance is None


def test_vapour_provenance_keeps_explicit_condensed_form() -> None:
    condensed_form = {"state": "liquid_melt", "basis": "explicit_author"}
    provenance = _provenance_from_extract(
        {
            "condensed_form": condensed_form,
            "phase": "K2O-SiO2_binary_silicate_melt",
        },
        {},
        None,
        quantity=Quantity.P_PARTIAL,
    )

    assert provenance == {"measured_condensed_form": condensed_form}


@pytest.mark.parametrize(
    ("pairing_kind", "expected_pairing"),
    (
        (None, "same_effective_setup_assumed"),
        ("not_printed", "same_effective_setup_assumed"),
        ("not_reported", "same_effective_setup_assumed"),
        ("unknown", "same_effective_setup_assumed"),
        ("same_cell", "same_cell"),
    ),
)
def test_comparison_pairing_migration_golden_pin(
    pairing_kind: str | None, expected_pairing: str
) -> None:
    provenance = _provenance_from_extract(
        {},
        {
            "method": "ion current comparison",
            "provenance": {
                "melt_reference_pairing": {"kind": pairing_kind},
            },
        },
        None,
        quantity=Quantity.ACTIVITY,
    )

    assert provenance is not None
    assert provenance["melt_reference_pairing"]["kind"] == expected_pairing


@pytest.mark.parametrize(
    ("comparison_kind", "expected_kind"),
    (("ratio", "ratio"), ("comparison_ratio", "comparison_ratio")),
)
def test_comparison_ratio_kind_migration_golden_pin(
    comparison_kind: str, expected_kind: str
) -> None:
    provenance = _provenance_from_extract(
        {},
        {
            "method": "ion current comparison",
            "provenance": {"comparison_method": {"kind": comparison_kind}},
        },
        None,
        quantity=Quantity.ACTIVITY,
    )

    assert provenance is not None
    assert provenance["comparison_method"]["kind"] == expected_kind


def test_persisted_kems_activity_recovers_comparison_method_from_calibration(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.battery import factories as F
    from simulator.battery.records import State

    work = F.work()
    experiment = F.kems_experiment(
        "persisted-comparison-activity", work.work_id, kn=Decimal("20")
    )
    assert experiment.apparatus is not None
    experiment = replace(
        experiment,
        apparatus=replace(
            experiment.apparatus,
            calibration={
                "method": F.located(
                    "ion-current comparison using silver vapor pressure as standard",
                    note="Calibration pressure values are listed in Table 3.",
                ),
                "reference_substance": F.located("silver vapor"),
            },
        ),
    )
    phase_text = "CaO-Al2O3-SiO2 liquid oxide melt"
    activity_identity = F.activity_identity()
    identity = replace(
        activity_identity,
        species=replace(
            activity_identity.species,
            phase=State.unknown(
                f"phase string {phase_text!r} is not in the closed automatic map"
            ),
        ),
    )
    observation = F.observation(
        "persisted-comparison-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    works_dir = tmp_path / "data" / "literature" / "works"
    extracts_dir = tmp_path / "data" / "literature" / "extracts-v2"
    works_dir.mkdir(parents=True)
    extracts_dir.mkdir(parents=True)
    dump_yaml(
        {
            "work": to_plain(work),
            "experiments": [to_plain(experiment)],
        },
        works_dir / "persisted-comparison.yaml",
    )
    dump_yaml(
        {"observations": [to_plain(observation)]},
        extracts_dir / "persisted-comparison.yaml",
    )

    def assert_persisted_comparison() -> None:
        _works, _experiments, observations = load_migrated_store(tmp_path)
        migrated = observations[observation.observation_id]
        assert migrated.identity.species.phase.is_value
        assert migrated.identity.species.phase.value is Phase.L
        assert migrated.provenance is not None
        assert migrated.provenance["melt_reference_pairing"]["kind"] == (
            "same_effective_setup_assumed"
        )
        notice = next(
            notice
            for notice in migrated.notices
            if notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
        )
        assert "assumes cancellation" in notice.reason
        assert "same-cell pairing not printed" in notice.reason

    assert_persisted_comparison()
    with monkeypatch.context() as mutation:
        import simulator.battery.migrate as migration_module

        original = migration_module._provenance_from_extract

        def locator_note_overrides_method(obs, values, inherited, *, quantity):
            note = values.get("method_as_printed")
            if isinstance(note, str) and note.strip():
                values = {"method": note}
            return original(obs, values, inherited, quantity=quantity)

        mutation.setattr(
            migration_module,
            "_provenance_from_extract",
            locator_note_overrides_method,
        )
        with pytest.raises(AssertionError):
            assert_persisted_comparison()


def test_reference_phase_convention_notice_round_trips_and_legacy_notice_stays_valid() -> None:
    from simulator.battery.enums import Authority
    from simulator.battery.records import Notice

    notice = Notice(
        kind=NoticeKind.REFERENCE_PHASE_BY_CONVENTION,
        affected_quantities=(Quantity.DELTA_FG,),
        reason=(
            "JANAF web table prints no phase; ideal-gas reference state per the "
            "monograph convention, page not held"
        ),
        origin="O-029 (O) reference-element table",
        authority=Authority.CONVENTION,
        certification="fetch the JANAF 4th ed. printed page for the table",
    )
    payload = to_plain(notice)
    assert payload["kind"] == "reference_phase_by_convention"
    assert payload["authority"] == "convention"
    assert payload["certification"] == "fetch the JANAF 4th ed. printed page for the table"
    assert _notice_from_plain(payload) == notice

    legacy = {
        "kind": "source_disagreement",
        "affected_quantities": ["delta_fG"],
        "reason": "legacy notice",
        "origin": "legacy-source",
    }
    decoded_legacy = _notice_from_plain(legacy)
    assert decoded_legacy.authority is None
    assert decoded_legacy.certification is None
    assert to_plain(decoded_legacy) == legacy
from simulator.battery.records import (
    INITIAL_CHARGE_ONLY_PROXY_FLAG,
    INITIAL_CHARGE_ONLY_PROXY_NOTICE,
    Bench,
    BenchIdentity,
    Composition,
    Derivation,
    Located,
    Locator,
    Notice,
    Reaction,
    Species,
    State,
    Value,
    as_decimal,
)
from tests.battery import load_observation_store_summary
from simulator.battery.validate import (
    AncestryFailure,
    _asset_ids,
    _observation_lineage,
    validate_corpus,
)
from simulator.yaml_cache import YAML12SafeLoader, load_cached_safe_yaml
from tests.battery import factories as F

FIXTURE_EXTRACT = {
    "schema_version": "literature_extract.v1",
    "source_id": "fixture-source",
    "source": {
        "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
        "doi": "10.1234/FIXTURE",
    },
    "extraction": {"method": "unit_test", "date": "2026-09-13", "worker": "pytest"},
    "review_status": "draft",
    "fidelity_samples": [
        {
            "path": "species.Na.observations[na_psat].values.series",
            "value": [{"T_K": 1200.0, "pressure_atm": 1.0}],
            "note": "fixture",
            "locator": {"table": "I", "page": 2},
        }
    ],
    "species": {
        "Na": {
            "observations": [
                {
                    "observation_id": "na_psat",
                    "type": "psat_series",
                    "locator": {"table": "I", "page": 2},
                    "phase": "gas",
                    "regime": "knudsen_effusion",
                    "units": "atm",
                    "uncertainty": {"note": "printed ±"},
                    "values": {
                        "quantity": "pure_Psat",
                        "method_class": "measured_direct",
                        "admission_status": "admitted",
                        "series": [
                            {"T_K": 1200.0, "pressure_atm": 1.0},
                            {"T_K": 1300.0, "pressure_atm": 2.0},
                        ],
                    },
                }
            ]
        }
    },
}


def _write_min_tree(root: Path, extract: dict | None = None) -> Path:
    extracts = root / "data" / "literature" / "extracts"
    extracts.mkdir(parents=True)
    (root / "data" / "literature" / "compilations").mkdir(parents=True)
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_index.v1",
                "scan": {"corpus_root": "regolith-corpus"},
                "sources": [
                    {
                        "source_id": "fixture-source",
                        "citation": "Fixture, A. (2026), Test Journal 1:1",
                        "doi": "10.1234/FIXTURE",
                        "corpus": {
                            "commit": "abc123",
                            "raw": {
                                "path": "raw/fixture.pdf",
                                "sha256": "deadbeef",
                            },
                        },
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    doc = extract if extract is not None else FIXTURE_EXTRACT
    (extracts / "fixture-source.yaml").write_text(
        yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
    )
    return root


def test_source_notices_are_inherited_by_series_points(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["notices"] = [
        {
            "kind": NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION.value,
            "affected_quantities": [Quantity.P_SAT.value],
            "reason": "formula derived from a source-printed sample composition",
            "origin": "Table 1 sample row",
        }
    ]

    result = migrate(_write_min_tree(tmp_path / "source-notice", extract), write=False)
    rows = tuple(result.observations.values())

    assert len(rows) == 2
    _assert_series_inherits_composition_notice(rows)


def _assert_series_inherits_composition_notice(rows) -> None:
    assert all(
        any(
            notice.kind is NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION
            for notice in row.notices
        )
        for row in rows
    )


def test_source_notice_inheritance_probe_detects_dropped_row_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["notices"] = [
        {
            "kind": NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION.value,
            "affected_quantities": [Quantity.P_SAT.value],
            "reason": "formula derived from a source-printed sample composition",
            "origin": "Table 1 sample row",
        }
    ]
    original_emit = Migrator._emit_exploded_point

    def drop_composition_notice(self, *args, **kwargs):
        kwargs["notices"] = tuple(
            notice
            for notice in kwargs.get("notices", ())
            if notice.kind is not NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION
        )
        return original_emit(self, *args, **kwargs)

    monkeypatch.setattr(Migrator, "_emit_exploded_point", drop_composition_notice)
    result = migrate(_write_min_tree(tmp_path / "source-notice-mutant", extract), write=False)
    with pytest.raises(AssertionError):
        _assert_series_inherits_composition_notice(tuple(result.observations.values()))


def test_values_method_is_used_when_extract_regime_is_absent(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    observation = extract["species"]["Na"]["observations"][0]
    observation.pop("regime")
    observation["values"]["method"] = (
        "KEMS ion-current intensities converted to partial pressures using "
        "the thesis calibration (Eq. 2)."
    )

    result = migrate(_write_min_tree(tmp_path / "fallback", extract), write=False)
    migrated = next(iter(result.observations.values()))
    experiment = result.experiments[migrated.experiment_id]
    assert experiment.method == State.of(MethodToken.KNUDSEN_EFFUSION)

    explicit_regime = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    observation = explicit_regime["species"]["Na"]["observations"][0]
    observation["regime"] = "unmapped source regime"
    observation["values"]["method"] = (
        "KEMS ion-current intensities converted to partial pressures using "
        "the thesis calibration (Eq. 2)."
    )
    result = migrate(
        _write_min_tree(tmp_path / "explicit-regime", explicit_regime), write=False
    )
    migrated = next(iter(result.observations.values()))
    experiment = result.experiments[migrated.experiment_id]
    assert experiment.method.is_unknown


def _migrate_real_extract(
    tmp_path: Path,
    name: str,
    *,
    write: bool = False,
    use_repository_index_row: bool = False,
    extract_doc: dict | None = None,
):
    src = REPO_ROOT / "data" / "literature" / "extracts" / name
    doc = (
        extract_doc
        if extract_doc is not None
        else yaml.safe_load(src.read_text(encoding="utf-8"))
    )
    assert isinstance(doc, dict)
    root = tmp_path / "tree"
    extracts = root / "data" / "literature" / "extracts"
    extracts.mkdir(parents=True)
    (root / "data" / "literature" / "compilations").mkdir(parents=True)
    source = doc.get("source") if isinstance(doc.get("source"), dict) else {}
    source_id = doc.get("source_id") or src.stem
    if use_repository_index_row:
        repository_index = yaml.safe_load(
            (REPO_ROOT / "data" / "literature" / "INDEX.yaml").read_text(
                encoding="utf-8"
            )
        )
        index_row = next(
            row for row in repository_index["sources"] if row["source_id"] == source_id
        )
    else:
        index_row = {
            "source_id": source_id,
            "citation": source.get("citation") or src.stem,
            "doi": source.get("doi"),
        }
    index = {"schema_version": "literature_index.v1", "sources": [index_row]}
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(index, sort_keys=False),
        encoding="utf-8",
    )
    extract_text = (
        yaml.safe_dump(doc, sort_keys=False)
        if extract_doc is not None
        else src.read_text(encoding="utf-8")
    )
    (extracts / name).write_text(extract_text, encoding="utf-8")
    return migrate(root, write=write)


def _migrate_extract_path(path: Path):
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(path)
    migrator.finalize()
    return migrator.result.observations


def _legacy_ratio_only_provenance(original):
    """Restore the old rule that treated any ion-current ratio as comparison evidence."""

    def classify(obs, values, inherited, *, quantity):
        method_text = " ".join(
            str(values.get(key) or "")
            for key in ("method", "experimental_method", "method_as_printed")
        ).casefold().replace("-", " ").replace("–", " ")
        if (
            quantity in {Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT}
            and "ion current ratio" in method_text
        ):
            return original(
                {},
                {"method_as_printed": "ion-current comparison"},
                inherited,
                quantity=quantity,
            )
        return original(obs, values, inherited, quantity=quantity)

    return classify


def test_plante_eq4_method_locator_and_comparison_mutation(monkeypatch) -> None:
    import simulator.battery.migrate as migration_module

    path = REPO_ROOT / "data/literature/extracts/kems-021-plante-1992-feo.yaml"

    def assert_integrated_rows_have_no_comparison() -> None:
        observations = _migrate_extract_path(path)
        rows = [
            row
            for row in observations.values()
            if row.source_id == "kems-021-plante-1992-feo"
            and row.identity.species.formula == "FeO"
            and row.locator is not None
            and row.locator.table == "2"
        ]
        assert len(rows) == 9
        for row in rows:
            assert row.identity.temperature_K.is_value
            assert row.identity.temperature_K.value == Decimal("1973")
            assert row.derivation is not None
            method = row.derivation.method
            assert method is not None
            assert method.state.value == (
                "Activity coefficients at 1973 K were calculated by analytical "
                "integration of Eq. (4)."
            )
            assert method.locator is not None
            assert method.locator.page == 2
            assert method.locator.published_page == 1277
            assert method.locator.pdf_page_index == 1
            assert method.locator.equation == "4"
            assert not any(
                notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
                for notice in row.notices
            )

    assert_integrated_rows_have_no_comparison()
    with monkeypatch.context() as mutation:
        mutation.setattr(
            migration_module,
            "_provenance_from_extract",
            _legacy_ratio_only_provenance(
                migration_module._provenance_from_extract
            ),
        )
        with pytest.raises(AssertionError):
            assert_integrated_rows_have_no_comparison()


def test_shornikov_2018_activity_methods_are_bound_to_equations_and_mutation(
    monkeypatch,
) -> None:
    import simulator.battery.migrate as migration_module

    path = (
        REPO_ROOT
        / "data/literature/extracts/shornikov-2018-spinel-solid-solutions.yaml"
    )
    methods = {
        "eq27": ("27", 5, 1451, 4, "Activity a_MgO using Eq. (27)."),
        "eq28": ("28", 5, 1451, 4, "Activity a_Al2O3 using Eq. (28)."),
        "eq41": ("41", 7, 1453, 6, "Activity a_MgO using Eq. (41)."),
        "eq42": ("42", 7, 1453, 6, "Activity a_Al2O3 using Eq. (42)."),
        "t3_aal2o3_eq29": (
            "29",
            6,
            1452,
            5,
            "Gibbs-Duhem integration, Eq. (29).",
        ),
    }

    def assert_rows_are_not_comparisons() -> None:
        observations = _migrate_extract_path(path)
        for suffix, (
            equation,
            page,
            published_page,
            pdf_page,
            printed_method,
        ) in methods.items():
            rows = [
                row
                for row in observations.values()
                if row.source_id == "shornikov-2018-spinel-solid-solutions"
                and f"_{suffix}" in row.observation_id
            ]
            assert len(rows) == 12, suffix
            if suffix == "eq27":
                assert any(
                    "inferred=true" in notice.reason
                    and "Eqs. (27) and (28) define the activities" in notice.reason
                    for notice in rows[0].notices
                )
            for row in rows:
                assert row.identity.temperature_K.is_value
                assert row.identity.temperature_K.value == Decimal("2100")
                assert row.point_conditions is not None
                pressure_kind = row.point_conditions["pressure_kind"]
                assert pressure_kind.state.is_unknown
                assert pressure_kind.locator is not None
                oxygen = row.point_conditions["fO2_Pa"]
                assert oxygen.state.is_value
                assert oxygen.locator is not None
                assert row.derivation is not None
                method = row.derivation.method
                assert method is not None
                assert method.state.value == printed_method
                assert method.locator is not None
                assert method.locator.page == page
                assert method.locator.published_page == published_page
                assert method.locator.pdf_page_index == pdf_page
                assert method.locator.equation == equation
                assert not any(
                    notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
                    for notice in row.notices
                ), row.observation_id

    assert_rows_are_not_comparisons()
    with monkeypatch.context() as mutation:
        mutation.setattr(
            migration_module,
            "_provenance_from_extract",
            _legacy_ratio_only_provenance(
                migration_module._provenance_from_extract
            ),
        )
        with pytest.raises(AssertionError):
            assert_rows_are_not_comparisons()


def test_fold_one_classifier_mutation_breaks_lopatin_and_shornikov_rows(
    tmp_path: Path, monkeypatch
) -> None:
    import simulator.battery.migrate as migration_module

    original = migration_module._provenance_from_extract

    def legacy_gibbs_duhem_precedence(obs, values, inherited, *, quantity):
        method_text = " ".join(
            str(values.get(key) or "")
            for key in ("method", "experimental_method", "method_as_printed")
        ).casefold().replace("_", " ").replace("-", " ").replace("–", " ")
        legacy_comparison_tokens = (
            *migration_module._ION_CURRENT_COMPARISON_METHOD_TOKENS,
            "ion current ratio",
        )
        has_comparison = any(
            token in method_text for token in legacy_comparison_tokens
        )
        if (
            quantity in {Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT}
            and has_comparison
        ):
            method = (
                "Gibbs-Duhem integration of ion-current ratios"
                if "gibbs duhem" in method_text and "integrat" in method_text
                else "ion-current comparison"
            )
            return original(
                {}, {"method_as_printed": method}, inherited, quantity=quantity
            )
        return original(obs, values, inherited, quantity=quantity)

    monkeypatch.setattr(
        migration_module, "_provenance_from_extract", legacy_gibbs_duhem_precedence
    )
    lopatin = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/lopatin-2023-na-barium-borate-kems.yaml")
        .read_text(encoding="utf-8")
    )
    mixed_method = (
        "KEMS ion-current comparison with pure sodium borate and boron oxide standards; "
        "BaB2O4 activity by graphical Gibbs–Duhem integration."
    )
    for formula in ("NaBO2", "B2O3"):
        for row in lopatin["species"][formula]["observations"]:
            method = row["values"].get("method_as_printed", "")
            if "KEMS ion-current comparison with pure" in method:
                row["values"]["method_as_printed"] = mixed_method
    lopatin_result = _migrate_real_extract(
        tmp_path / "lopatin", "lopatin-2023-na-barium-borate-kems.yaml", extract_doc=lopatin
    )
    lost_comparisons = [
        row
        for row in lopatin_result.observations.values()
        if row.source_id == "lopatin-2023-na-barium-borate-kems"
        and row.identity.species.formula in {"NaBO2", "B2O3"}
        and not any(
            notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
            for notice in row.notices
        )
    ]
    with pytest.raises(AssertionError):
        assert not lost_comparisons

    shornikov_result = _migrate_real_extract(
        tmp_path / "shornikov", "shornikov-2020-cao-tio2-melts.yaml"
    )
    integrated_ids = {
        row.observation_id
        for row in shornikov_result.observations.values()
        if row.source_id == "shornikov-2020-cao-tio2-melts"
        and row.identity.species.formula == "TiO2"
        and row.identity.quantity.value is Quantity.ACTIVITY
        and "eq22" in row.observation_id.casefold()
    }
    falsely_compared = [
        observation_id
        for observation_id in integrated_ids
        if any(
            notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
            for notice in shornikov_result.observations[observation_id].notices
        )
    ]
    with pytest.raises(AssertionError):
        assert not falsely_compared


def test_norris_2016_table_5_7_migrates_all_retention_rows_with_conditions(
    tmp_path: Path,
) -> None:
    from simulator.battery.migrate import wt_pct_to_mole_fraction
    from simulator.battery.residue import _printed_fm_definition
    from simulator.battery.score import rail_for_quantity

    result = _migrate_real_extract(
        tmp_path, "norris-2016-trace-volatility-thesis.yaml"
    )
    rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "norris-2016-trace-volatility-thesis"
        and observation.locator.table == "5.7"
    ]
    norris_rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "norris-2016-trace-volatility-thesis"
    ]
    time_series_rows = [
        observation for observation in norris_rows
        if observation.locator.table == "5.6"
    ]
    assert len(time_series_rows) == 160
    assert len(norris_rows) == 224
    assert {
        str(observation.locator.note or "").partition("row=")[2].partition(";")[0]
        for observation in time_series_rows
    } == {
        "F006", "F007", "F008", "F010", "F012", "F013", "F014",
        "F015", "F018", "F019",
    }
    assert len({observation.experiment_id for observation in time_series_rows}) == 10
    assert {observation.admission.status.value for observation in time_series_rows} == {
        "rejected"
    }
    extract = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/norris-2016-trace-volatility-thesis.yaml")
        .read_text(encoding="utf-8")
    )
    pinned_measurements: dict[str, dict[str, Decimal]] = {}
    for pin in extract["fidelity_samples"]:
        match = re.fullmatch(
            r"species\.[A-Z][a-z]?\.observations\[([^\]]+)\]\."
            r"values\.residue_ppm",
            pin.get("path", ""),
        )
        if match is None or "norris_2016_table5_6_" not in match.group(1):
            continue
        pinned_measurements[match.group(1)] = {
            "residue_ppm": Decimal(str(pin["value"])),
            "sigma": Decimal(str(pin["uncertainty_value_as_published"])),
        }
    assert len(pinned_measurements) == 160
    assert all(
        set(pins) == {"residue_ppm", "sigma"}
        for pins in pinned_measurements.values()
    )
    refusal_reason = (
        "Measured concentrations are retained as data but not scored until the "
        "stirred-crucible boundary is defined."
    )
    assert {observation.admission.reason for observation in time_series_rows} == {
        refusal_reason
    }
    for observation in time_series_rows:
        pin_id = observation.observation_id.split("::", 1)[-1]
        pins = pinned_measurements[pin_id]
        assert observation.value.kind is ValueKind.POINT
        assert observation.value.point == pins["residue_ppm"]
        assert observation.uncertainty.kind is UncertaintyKind.PRINTED
        assert observation.uncertainty.verbatim == {
            "kind": "standard_deviation",
            "value": str(pins["sigma"]),
            "units": "µg.g−1",
            "verbatim": str(pins["sigma"]),
            "confidence_level": "not_stated",
            "basis": (
                "Table 5.6 labels the adjacent sigma column σ; "
                "confidence level is not stated."
            ),
        }
    # Independently transcribed from the rendered Table 5.7, physical p.232 /
    # folio 202: pairs are FM, printed sigma, in log fO2 order -7,-9,-11,-13.
    printed = {
        "Ag": "0.646 0.117 0.198 0.017 0.127 0.007 0.022 0.019",
        "Bi": "0.227 0.080 0.170 0.078 0.074 0.007 0.008 0.007",
        "Cd": "0.228 0.057 0.071 0.014 0.019 0.003 0.019 0.009",
        "Cr": "1.021 0.179 1.192 0.179 0.998 0.150 1.171 0.265",
        "Cu": "0.618 0.072 0.331 0.030 0.367 0.030 0.176 0.138",
        "Ga": "1.454 0.432 1.217 0.361 1.314 0.388 0.669 0.380",
        "Ge": "0.315 0.090 0.168 0.050 0.045 0.013 0.014 0.005",
        "In": "0.816 0.095 0.622 0.074 0.621 0.068 0.192 0.142",
        "Mo": "1.260 0.144 1.168 0.125 1.130 0.120 0.624 0.349",
        "Pb": "1.030 0.087 0.646 0.069 0.365 0.022 0.116 0.099",
        "Sb": "0.457 0.084 0.210 0.071 0.012 0.001 0.002 0.001",
        "Sn": "0.471 0.031 0.194 0.017 0.201 0.009 0.038 0.035",
        "Tl": "0.525 0.052 0.397 0.040 0.125 0.007 0.069 0.057",
        "V": "1.219 0.141 1.226 0.139 1.179 0.134 1.112 0.125",
        "W": "2.508 0.416 2.347 0.383 2.223 0.365 1.975 0.405",
        "Zn": "1.038 0.069 0.617 0.053 0.488 0.021 0.130 0.087",
    }
    # Table 5.2, physical p.220 / folio 190. Use the existing conversion
    # owner to bind the complete nine-oxide initial charge, without a second
    # wt%-to-mole implementation in this regression.
    charge = wt_pct_to_mole_fraction({
        name: Decimal(amount) for name, amount in {
            "SiO2": "50.66", "TiO2": "0.96", "Al2O3": "15.11",
            "FeO": "9.69", "MnO": "0.20", "MgO": "8.90",
            "CaO": "12.28", "Na2O": "1.96", "K2O": "0.07",
        }.items()
    })
    log_fO2s = ("-7", "-9", "-11", "-13")
    expected = {
        (element, log_fO2): (Decimal(cells[2 * index]), cells[2 * index + 1])
        for element, printed_row in printed.items()
        for cells in [printed_row.split()]
        for index, log_fO2 in enumerate(log_fO2s)
    }
    assert len(rows) == len(expected) == 64
    assert not result.validation.hard_issues
    assert rail_for_quantity(Quantity.ELEMENT_RETENTION_RATIO) is Rail.RESIDUE_COMPOSITION
    seen = set()
    for observation in rows:
        element = observation.identity.species.formula
        row_id = observation.observation_id.split("::")[1]
        log_fO2 = "-" + row_id.rsplit("_neg", 1)[1]
        assert row_id == f"norris_2016_table5_7_{element.lower()}_logfo2_neg{log_fO2[1:]}"
        key = (element, log_fO2)
        assert key not in seen
        seen.add(key)
        fm, sigma = expected[key]
        assert (observation.locator.page, observation.locator.published_page) == (232, 202)
        assert quantity_token(observation.identity) is Quantity.ELEMENT_RETENTION_RATIO
        assert observation.value.kind is ValueKind.POINT
        assert observation.value.point == fm
        assert observation.uncertainty.kind is UncertaintyKind.PRINTED
        assert observation.uncertainty.verbatim == {
            "kind": "standard_deviation", "value": sigma,
            "units": "dimensionless", "verbatim": sigma,
            "confidence_level": "not_stated",
            "basis": "Table 5.7 labels the adjacent sigma column σ; confidence level is not stated.",
        }
        assert observation.identity.subtype == State.of("concentration_retention")
        assert observation.identity.temperature_K == State.of(Decimal("1573.15"))
        assert observation.identity.composition.value.components == charge.components
        assert observation.identity.composition.value.amount_basis == charge.amount_basis
        assert observation.experiment_id.endswith(f"::volatile-loss-logfo2-neg{log_fO2[1:]}")
        conditions = observation.point_conditions
        assert conditions is not None
        assert conditions["temperature_K"].state.value == Decimal("1573.15")
        assert conditions["fO2_log"].state.value.point == Decimal(log_fO2)
        assert (conditions["fO2_log"].locator.page, conditions["fO2_log"].locator.table) == (232, "5.7")
        assert conditions["composition"].state.value.components == charge.components
        assert conditions["composition"].locator.table == "5.2"
        assert conditions["composition"].locator.page == 220
        experiment = result.experiments[observation.experiment_id]
        assert experiment.sample.initial_composition.state.value.components == charge.components
        assert experiment.thermal_schedule.total_duration_s.state.value.point == Decimal("3600")
        located = conditions["fm_definition"]
        definition, record = _printed_fm_definition(located)
        assert definition == "concentration_retention"
        assert record["concentration_basis"] == "mole_fraction_single_cation_oxide"
        assert record["quote"] == (
            "ratio of the measured final trace-element concentration to its starting value"
        )
        assert record["page"] == 201
        assert (located.locator.page, located.locator.published_page) == (231, 201)
        assert record["concentration_basis_quote"] == (
            "mole fractions of oxides with one cation per formula unit"
        )
        assert record["concentration_basis_locator"] == {
            "page": 232, "pdf_page_index": 231, "published_page": 202, "equation": "5.1",
        }
    assert seen == set(expected)


def test_identity_equal_transition_temperature_conflict_and_green_unknown(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import Identity
    from simulator.battery.records import Species

    identity = Identity(
        quantity=Quantity.TRANSITION_TEMPERATURE,
        species=Species("Na", Phase.CR, polymorph=State.of("bcc")),
        subtype=State.of("melting"),
        total_pressure_Pa=State.of(Decimal("101325")),
        composition=State.not_applicable("pure Na melting"),
        fO2_Pa=State.not_applicable("not redox"),
        temperature_K=State.not_applicable("T is the result"),
        per=State.not_applicable("temperature quantity"),
        standard_pressure_Pa=State.not_applicable("not a thermo table"),
        reaction=State.not_applicable("not formation"),
        formation_elements=State.not_applicable("not formation"),
        reference_state=State.not_applicable("not activity"),
        reservoir=State.not_applicable("not vapour"),
        sweep_gas=State.not_applicable("not kinetic"),
        exposure=State.not_applicable("not kinetic"),
        sample_mass_kg=State.not_applicable("not extensive"),
        wall=State.not_applicable("not deposit"),
    )
    assert identity_equal(identity, identity).kind is IdentityEqualKind.EQUAL

    def pair_report(right_value: Decimal):
        observations = {
            observation_id: F.observation(
                observation_id,
                "missing-experiment",
                identity,
                value,
                source_id="fixture-source",
            )
            for observation_id, value in (
                ("transition-left", Decimal("1200")),
                ("transition-right", right_value),
            )
        }
        return validate_corpus({}, {}, observations)

    unequal = pair_report(Decimal("1201"))
    collision = [
        issue
        for issue in unequal.hard_issues
        if issue.path == "observation[transition-left,transition-right]"
    ]
    assert len(collision) == 1
    assert all(
        observation_id in collision[0].detail
        for observation_id in ("transition-left", "transition-right")
    )
    equal = pair_report(Decimal("1200"))
    assert not any(
        issue.path == "observation[transition-left,transition-right]"
        for issue in equal.hard_issues
    )

    green = _migrate_real_extract(
        tmp_path / "green",
        "green-1971-apollo12-basalt-petrology.yaml",
    )
    green_pair = [
        observation
        for observation in green.observations.values()
        if observation.observation_id.endswith(
            (
                "green1971_12022_pigeonite_in",
                "green1971_12022_ilmenite_plagioclase_in",
            )
        )
    ]
    assert len(green_pair) == 2
    assert identity_equal(green_pair[0].identity, green_pair[1].identity).kind is (
        IdentityEqualKind.IDENTITY_UNKNOWN
    )
    assert not any(
        issue.path.startswith("observation[")
        and all(
            token in issue.detail
            for token in (
                "green1971_12022_pigeonite_in",
                "green1971_12022_ilmenite_plagioclase_in",
            )
        )
        for issue in green.validation.hard_issues
    )


def test_extract_source_method_uncertainty_migrates_on_its_work(
    tmp_path: Path,
) -> None:
    name = "kems-014-drowart-2005.yaml"
    source_path = REPO_ROOT / "data" / "literature" / "extracts" / name
    original_doc = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    baseline = _migrate_real_extract(
        tmp_path / "without-method-uncertainty", name, extract_doc=original_doc
    )
    doc = deepcopy(original_doc)
    source_id = str(doc["source_id"])
    doc["source"]["method_uncertainty"] = {
        "value": "0.10",
        "meaning": "one_sigma",
        "quantity": "activity",
        "basis": "log10_dex",
        "quantity_basis": "log10 activity in dex",
        "locator": {
            "page": 7,
            "note": "The standard deviation of log10(a) is 0.10.",
        },
    }

    result = _migrate_real_extract(
        tmp_path / "with-method-uncertainty", name, extract_doc=doc
    )
    assert {
        observation_id: to_plain(observation)
        for observation_id, observation in baseline.observations.items()
    } == {
        observation_id: to_plain(observation)
        for observation_id, observation in result.observations.items()
    }
    baseline_work = next(
        work for work in baseline.works.values() if source_id in work.source_ids
    )
    assert "source_method_uncertainties" not in to_plain(baseline_work)
    work = next(work for work in result.works.values() if source_id in work.source_ids)
    uncertainty = work.source_method_uncertainties[source_id]

    assert uncertainty.value == Decimal("0.10")
    assert uncertainty.meaning == "one_sigma"
    assert uncertainty.quantity is Quantity.ACTIVITY
    assert uncertainty.basis == "log10_dex"
    assert uncertainty.quantity_basis == "log10 activity in dex"
    assert uncertainty.locator.page == 7
    assert uncertainty.locator.note == doc["source"]["method_uncertainty"]["locator"]["note"]
    assert result.validation is not None
    assert not any(
        issue.path.startswith("work.source_method_uncertainties")
        for issue in result.validation.issues
    )
    plain_work = to_plain(work)
    assert plain_work["source_method_uncertainties"][source_id]["locator"] == {
        "page": 7,
        "note": "The standard deviation of log10(a) is 0.10.",
    }


@pytest.mark.parametrize(
    "payload",
    (
        {
            "value": "0.10",
            "meaning": "one_sigma",
            "basis": "log10_dex",
            "quantity_basis": "log10 activity in dex",
            "locator": {"page": 7, "note": "Printed method uncertainty."},
        },
        {
            "value": "0.10",
            "meaning": "one_sigma",
            "quantity": "not_a_quantity",
            "basis": "log10_dex",
            "quantity_basis": "log10 activity in dex",
            "locator": {"page": 7, "note": "Printed method uncertainty."},
        },
    ),
    ids=("missing-quantity", "invalid-quantity"),
)
def test_source_method_uncertainty_requires_quantity_enum(payload) -> None:
    with pytest.raises(ValueError):
        _source_method_uncertainty_from_plain(payload)


def test_source_method_uncertainty_rejects_zero_value() -> None:
    from simulator.battery.records import SourceMethodUncertainty
    from simulator.battery.validate import validate_work
    from tests.battery import factories as F

    uncertainty = SourceMethodUncertainty(
        value=Decimal("0"),
        meaning="one_sigma",
        quantity=Quantity.ACTIVITY,
        basis="log10_dex",
        quantity_basis="log10 activity in dex",
        locator=F.loc(page=7, note="The standard deviation is zero."),
    )
    work = replace(
        F.work(),
        source_method_uncertainties={"work-1": uncertainty},
    )

    assert any(
        issue.path.endswith(".value")
        and "finite positive value" in issue.detail
        for issue in validate_work(work)
    )

    invalid_basis = replace(
        uncertainty, value=Decimal("0.10"), basis="not_a_basis"
    )
    invalid_basis_work = replace(
        work,
        source_method_uncertainties={"work-1": invalid_basis},
    )
    assert any(
        issue.path.endswith(".basis") for issue in validate_work(invalid_basis_work)
    )


def test_tachibana_approximate_author_estimate_reaches_residual_stratum(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
        ScoreContext,
        compile_residual,
        flagged_strata,
    )

    result = _migrate_real_extract(
        tmp_path, "tachibana-tsuchiyama-1998-forsterite-dust-lpsc.yaml"
    )
    assert len(result.observations) == 6
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith(
            "tachibana_1998_forsterite_hbd_alpha_assumption"
        )
    )
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == Decimal("0.1")
    assert observation.value.approximate is True

    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        extract_review={observation.source_id or "": "reviewed"},
    )
    residual, _ = compile_residual(
        observation, Engine.INTERNAL_ANALYTICAL, context=context
    )
    assert residual.status is ResidualStatus.REFUSED
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
    )


def test_flemetakis_approximate_sample_mass_reaches_value_without_row_growth(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "ta-flemetakis-2024.yaml")

    assert len(result.observations) == 72
    sample_masses = [
        experiment.sample.mass_kg.state.value
        for experiment in result.experiments.values()
        if experiment.sample is not None
        and experiment.sample.mass_kg is not None
        and experiment.sample.mass_kg.state.is_value
        and experiment.sample.mass_kg.state.value.kind is ValueKind.POINT
        and experiment.sample.mass_kg.state.value.point == Decimal("0.00004")
    ]
    assert len(sample_masses) == 1
    assert sample_masses[0].approximate is True


def test_chang_off_1600_activity_flag_reaches_migration_notice(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        flagged_strata,
    )

    result = _migrate_real_extract(
        tmp_path, "chang-derge-1947-trans-aime-172-90-cao-sio2-emf.yaml"
    )
    flagged = [
        row
        for row in result.observations.values()
        if any(
            notice.reason
            == "source_flagged_less_reliable: flag=activity_reference_temperature_assumed"
            for notice in row.notices
        )
    ]
    assert len(flagged) == 15
    assert all(row.value.point is not None for row in flagged)
    assert FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE in flagged_strata(
        flagged[0].notices
    )


def test_source_value_flags_reuse_existing_notice_stratum() -> None:
    from simulator.battery.migrate import _source_value_flag_notices
    from simulator.battery.score import (
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        flagged_strata,
    )

    direct_notices = _source_value_flag_notices(
        {
            "flag": "synthetic_activity_flag",
            "post_quench_flag": True,
            "measurement_stage": "post-quench glass",
            "quench_provenance": "preservation is not explicitly asserted",
            "marker_reading_notes": {
                "overlap_unresolved": [{"flag": "overlap_unresolved"}]
            },
        },
        quantity=Quantity.ACTIVITY,
        origin="synthetic-flagged-activity",
    )
    chromium_notices = tuple(
        notice
        for marker in (
            "** samples containing Cr6+",
            "†† samples containing Cr-spinel",
        )
        for notice in _source_value_flag_notices(
            {
                "table3_flag": marker,
                "fit_status_as_printed": (
                    "excluded from authors’ fit because spectra indicate this marker"
                ),
            },
            quantity=Quantity.VALENCE_RATIO,
            origin=f"synthetic-{marker}",
        )
    )
    composition_gap_notices = _source_value_flag_notices(
        {
            "table3_flag": "‡‡ intermediate composition between AD and AD + 15% Mg2SiO4",
            "fit_status_as_printed": (
                "composition differs from the named series; kept as an "
                "unknown-composition measurement"
            ),
        },
        quantity=Quantity.VALENCE_RATIO,
        origin="synthetic-unknown-composition",
    )
    parent_series_notices = _source_value_flag_notices(
        {
            "post_quench_flag": True,
            "points": [
                {
                    "table3_flag": "** samples containing Cr6+",
                    "fit_status_as_printed": "excluded from authors’ fit because spectra indicate Cr6+",
                }
            ],
        },
        quantity=Quantity.VALENCE_RATIO,
        origin="synthetic-parent-series",
    )
    notices = direct_notices + chromium_notices
    assert len(direct_notices) == 1
    assert len(chromium_notices) == 2
    assert composition_gap_notices == ()
    assert parent_series_notices == ()
    reasons = {notice.reason for notice in notices}
    assert "source_flagged_less_reliable: flag=synthetic_activity_flag" in reasons
    assert {
        "source_flagged_less_reliable: table3_flag=** samples containing Cr6+",
        "source_flagged_less_reliable: table3_flag=†† samples containing Cr-spinel",
    } <= reasons
    assert all(
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE in flagged_strata((notice,))
        for notice in notices
    )


def test_ueshima_quoted_fe_activity_migrates_with_attribution_and_coordinates(
    tmp_path: Path,
) -> None:
    name = "kems-120-ueshima-1984.yaml"
    source_path = REPO_ROOT / "data" / "literature" / "extracts" / name
    source_doc = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    quoted = next(
        observation
        for observation in source_doc["species"]["Fe"]["observations"]
        if observation.get("observation_id") == "ueshima_1984_quoted_nesmeyanov_a_Fe"
    )
    source_doc["species"] = {"Fe": {"observations": [quoted]}}
    source_doc["fidelity_samples"] = []
    result = _migrate_real_extract(tmp_path, name, extract_doc=source_doc)
    rows = [
        observation
        for observation in result.observations.values()
        if "::ueshima_1984_quoted_nesmeyanov_a_Fe" in observation.observation_id
    ]

    assert len(rows) == 1
    observation = rows[0]
    assert observation.identity.quantity.value is Quantity.ACTIVITY
    assert observation.identity.species.formula == "Fe"
    assert observation.identity.temperature_K.value == Decimal("1500.0")
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == Decimal("0.865")
    assert observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    assert observation.evidence.attribution == (
        "A. N. Nesmeyanov and G. Trapp, Russ. Journal of Phys. Chem., "
        "39 (1965) 2, p. 183 (ref 1)"
    )
    conditions = observation.point_conditions
    assert conditions is not None
    assert conditions["temperature_K"].state.value == Decimal("1500.0")
    assert conditions["temperature_K"].locator.page == 7
    assert conditions["temperature_K"].locator.pdf_page_index == 6
    assert conditions["W_at_percent"].state.value == Decimal("0.345")
    assert conditions["W_at_percent"].locator.page == 7
    assert conditions["W_at_percent"].locator.pdf_page_index == 6
    assert observation.locator is not None
    assert observation.locator.page == 7
    assert observation.locator.pdf_page_index == 6
    assert result.validation is not None
    assert not result.validation.hard_issues


def test_sossi_table4_successors_supersede_predecessors_in_full_extract(
    tmp_path: Path,
) -> None:
    name = "kems-012-sossi-2019.yaml"
    source_id = "kems-012-sossi-2019"
    predecessors = {
        "LiO0.5": "sossi_2019_li_table4_gamma_this_work",
        "RbO0.5": "sossi_2019_rb_table4_gamma_this_work",
        "CuO0.5": "sossi_2019_cu_table4_gamma_this_work",
        "AgO0.5": "sossi_2019_ag_table4_gamma_this_work",
        "ZnO": "sossi_2019_zn_table4_gamma_this_work",
        "GeO2": "sossi_2019_ge_table4_gamma_this_work",
        "CdO": "sossi_2019_cd_table4_gamma_this_work",
        "PbO": "sossi_2019_pb_table4_gamma_this_work",
    }
    result = _migrate_real_extract(
        tmp_path,
        name,
        use_repository_index_row=True,
    )
    all_observations = list(result.observations.values())

    def observations_for(local_id: str):
        prefix = f"{source_id}::{local_id}"
        return [
            observation
            for observation in all_observations
            if observation.observation_id == prefix
            or observation.observation_id.startswith(prefix + "::")
        ]

    for formula, predecessor_id in predecessors.items():
        rows = observations_for(predecessor_id)
        assert len(rows) == 1
        assert rows[0].identity.species.formula == formula
        assert rows[0].admission.status is AdmissionStatus.SUPERSEDED

    successors = {
        formula: [f"{predecessor_id}_quoted_20260906"]
        for formula, predecessor_id in predecessors.items()
    }
    successors["PbO"].append(
        "sossi_2019_pb_table4_gamma_this_work_quoted_20260906_pbo_hash"
    )
    successor_ids = {
        successor_id
        for local_ids in successors.values()
        for successor_id in local_ids
    }
    target_ids = set(predecessors.values()) | successor_ids
    oxide_points = [
        observation
        for observation in all_observations
        if any(
            observation.observation_id.startswith(f"{source_id}::{successor_id}::")
            for successor_id in successor_ids
        )
        and observation.value.kind is ValueKind.POINT
    ]

    expected = {
        ("LiO0.5", "1673.15", "15.4", "LiO0.5 (-8)"),
        ("RbO0.5", "1673.15", "0.00013", "RbO0.5"),
        ("RbO0.5", "1773.15", "0.000074", "RbO0.5"),
        ("RbO0.5", "1823.15", "0.00009", "RbO0.5"),
        ("CuO0.5", "1573.15", "24.0", "CuO0.5"),
        ("CuO0.5", "1673.15", "11.8", "CuO0.5"),
        ("CuO0.5", "1773.15", "8.5", "CuO0.5"),
        ("CuO0.5", "1823.15", "6.4", "CuO0.5"),
        ("CuO0.5", "1923.15", "4.2", "CuO0.5"),
        ("AgO0.5", "1673.15", "0.67", "AgO0.5"),
        ("ZnO", "1573.15", "0.24", "ZnO"),
        ("ZnO", "1673.15", "0.51", "ZnO"),
        ("ZnO", "1773.15", "0.97", "ZnO"),
        ("ZnO", "1823.15", "1.01", "ZnO"),
        ("GeO2", "1573.15", "0.04", "GeO2"),
        ("GeO2", "1673.15", "0.11", "GeO2"),
        ("GeO2", "1773.15", "0.18", "GeO2"),
        ("GeO2", "1823.15", "0.19", "GeO2"),
        ("CdO", "1673.15", "0.15", "CdO"),
        ("PbO", "1573.15", "0.06", "PbO^"),
        ("PbO", "1673.15", "0.17", "PbO^"),
        ("PbO", "1573.15", "0.21", "PbO#"),
        ("PbO", "1673.15", "0.38", "PbO#"),
    }
    actual = set()
    for observation in oxide_points:
        assert observation.identity.quantity.value is Quantity.ACTIVITY_COEFFICIENT
        assert observation.value.kind is ValueKind.POINT
        assert observation.admission.status is AdmissionStatus.ADMITTED
        assert observation.evidence.class_.value is EvidenceClass.MODEL_DERIVED
        conditions = observation.point_conditions
        assert conditions is not None
        assert (
            conditions["temperature_K"].state.value
            == observation.identity.temperature_K.value
        )
        assert conditions["temperature_K"].locator.page == 57
        assert conditions["temperature_K"].locator.pdf_page_index == 56
        assert observation.locator is not None
        assert observation.locator.page == 57
        assert observation.locator.pdf_page_index == 56
        locator_note = observation.locator.note or ""
        assert "printed cell:" in locator_note
        channel = next(
            (
                label
                for label in ("LiO0.5 (-8)", "PbO^", "PbO#")
                if label in locator_note
            ),
            observation.identity.species.formula,
        )
        actual.add(
            (
                observation.identity.species.formula,
                str(observation.identity.temperature_K.value),
                str(observation.value.point),
                channel,
            )
        )

    assert len(oxide_points) == 23
    assert actual == expected

    element_species = {"Li", "Rb", "Cu", "Ag", "Zn", "Ge", "Cd", "Pb"}
    element_keyed_gamma = [
        observation
        for observation in all_observations
        if observation.identity.species.formula in element_species
        and observation.identity.quantity.value is Quantity.ACTIVITY_COEFFICIENT
        and any(
            observation.observation_id.startswith(f"{source_id}::{target_id}")
            for target_id in target_ids
        )
    ]
    assert not any(
        observation.admission.status is AdmissionStatus.ADMITTED
        for observation in element_keyed_gamma
    )

    for formula, successor_id, value in (
        ("Na", "sossi_2019_na_table4_gamma_this_work_quoted_20260906", "0.001"),
        ("K", "sossi_2019_k_table4_gamma_this_work_quoted_20260906", "0.00022"),
    ):
        rows = observations_for(successor_id)
        assert len(rows) == 1
        assert rows[0].identity.species.formula == formula
        assert rows[0].identity.temperature_K.value == Decimal("1673.15")
        assert rows[0].value.point == Decimal(value)
        assert rows[0].admission.status is AdmissionStatus.ADMITTED

    source_path = REPO_ROOT / "data" / "literature" / "extracts" / name
    source_doc = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    source_rows = [
        row
        for species_doc in source_doc["species"].values()
        for row in species_doc.get("observations", [])
    ]
    source_rows_by_id = {
        str(row.get("observation_id")): row for row in source_rows
    }
    parent_ids = set()
    for row in source_rows:
        if row.get("observation_id") not in target_ids:
            continue
        values = row.get("values") or {}
        raw_parents = values.get("derived_from", row.get("derived_from", ()))
        if raw_parents is None:
            continue
        if isinstance(raw_parents, str):
            raw_parents = (raw_parents,)
        for parent in raw_parents:
            local_id = str(parent).removeprefix(f"{source_id}::")
            if local_id in source_rows_by_id:
                parent_ids.add(local_id)
    isolated_ids = target_ids | parent_ids
    isolated_species = {}
    for formula, species_doc in source_doc["species"].items():
        selected = [
            deepcopy(row)
            for row in species_doc.get("observations", [])
            if row.get("observation_id") in isolated_ids
        ]
        if selected:
            isolated_species[formula] = {"observations": selected}
    source_doc["species"] = isolated_species
    source_doc["fidelity_samples"] = []
    isolated_result = _migrate_real_extract(
        tmp_path / "isolated",
        name,
        extract_doc=source_doc,
        use_repository_index_row=True,
    )
    assert isolated_result.validation is not None
    assert not isolated_result.validation.hard_issues
    isolated_observations = list(isolated_result.observations.values())
    target_observations = [
        observation
        for observation in isolated_observations
        if observation.observation_id.split("::", 1)[-1].split("::T=", 1)[0]
        in target_ids
    ]
    assert len(target_observations) == 31
    assert {
        observation.observation_id.split("::", 1)[-1].split("::T=", 1)[0]
        for observation in isolated_observations
    } >= parent_ids
    for formula, predecessor_id in predecessors.items():
        rows = [
            observation
            for observation in isolated_observations
            if observation.observation_id == f"{source_id}::{predecessor_id}"
        ]
        assert len(rows) == 1
        assert rows[0].identity.species.formula == formula
        assert rows[0].admission.status is AdmissionStatus.SUPERSEDED
    isolated_successor_points = [
        observation
        for observation in isolated_observations
        if any(
            observation.observation_id.startswith(f"{source_id}::{successor_id}::")
            for successor_id in successor_ids
        )
    ]
    assert len(isolated_successor_points) == 23
    isolated_actual = set()
    for observation in isolated_successor_points:
        assert observation.value.kind is ValueKind.POINT
        temperature = observation.identity.temperature_K
        assert temperature is not None and temperature.is_value
        conditions = observation.point_conditions
        assert conditions is not None
        assert conditions["temperature_K"].state.value == temperature.value
        assert conditions["temperature_K"].locator.page == 57
        assert conditions["temperature_K"].locator.pdf_page_index == 56
        assert observation.admission.status is AdmissionStatus.ADMITTED
        isolated_actual.add(
            (
                observation.identity.species.formula,
                str(temperature.value),
                str(observation.value.point),
            )
        )
    assert isolated_actual == {
        (formula, temperature, value)
        for formula, temperature, value, _channel in expected
    }


def test_holzheid_1997_typed_wustite_reference_and_table2_compositions(
    tmp_path: Path,
) -> None:
    name = "holzheid-1997-feo-nio-coo-activity-metal-saturated.yaml"
    result = _migrate_real_extract(tmp_path / "baseline", name)
    table2_ids = (
        "holzheid_1997_table2_page23_feo",
        "holzheid_1997_table2_page24_feo",
        "holzheid_1997_table2_page25_feo",
    )
    table3_ids = (
        "holzheid_1997_table3_pages27_bk_feo",
        *(f"holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_{i}" for i in range(1, 8)),
    )

    def rows_for(ids: tuple[str, ...]):
        return [
            observation
            for observation in result.observations.values()
            if any(f"::{identifier}::" in observation.observation_id for identifier in ids)
        ]

    table2 = rows_for(table2_ids)
    table3 = rows_for(table3_ids)
    all_rows = [*table2, *table3]
    assert (len(table2), len(table3), len(all_rows)) == (57, 15, 72)

    source_path = REPO_ROOT / "data" / "literature" / "extracts" / name
    source_doc = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    activity_sources = [
        observation
        for observation in source_doc["species"]["FeO"]["observations"]
        if observation.get("type") == "activity_coefficient"
    ]
    assert len(activity_sources) == 11
    for source_observation in activity_sources:
        standard_state = source_observation["standard_state"]
        assert standard_state["locator"] == {
            "published_page": 31,
            "section": "4.1 Activity coefficients",
        }
        assert (
            'For FeO we have chosen an "FeO"-wüstite(l) standard state.'
            in standard_state["note"]
        )

    for observation in all_rows:
        standard_state = observation.identity.reference_state
        assert standard_state.is_value
        reference = standard_state.value
        assert reference.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
        assert reference.endmember.formula == "Fe(1-x)O"
        assert reference.endmember.phase.value is Phase.L
        assert reference.endmember.charge.is_value
        assert reference.endmember.charge.value == 0
        assert observation.identity.species.phase.is_value
        assert observation.identity.species.phase.value is Phase.L
        assert reference.component_basis == "Fe(1-x)O"
        assert reference.reference_pressure_bar == Decimal("1.01325")
    for observation in table2:
        assert identity_equal(observation.identity, observation.identity).kind is (
            IdentityEqualKind.EQUAL
        )
    for observation in table3:
        outcome = identity_equal(observation.identity, observation.identity)
        assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
        assert "composition" in outcome.fields

    assert all(observation.identity.composition.is_value for observation in table2)
    assert all(observation.identity.composition.is_unknown for observation in table3)
    for observation in table2:
        temperature = observation.point_conditions["temperature_K"]
        composition = observation.point_conditions["composition"]
        assert temperature.state.is_value and temperature.locator is not None
        assert composition.state.is_value and composition.locator is not None
        assert composition.state.value == observation.identity.composition.value
        assert composition.inference is not None
        assert len(composition.inference.inputs) == 3
        assert "Table 1" in composition.inference.inputs[0]
        assert "Table 2 run" in composition.inference.inputs[1]
        assert "other oxide ratios assumed to persist" in composition.inference.inputs[2]
        assert "not a renormalisation of a partial analysis (d-131)" in (
            composition.inference.inputs[2]
        )
        assert abs(
            sum(
                (value for _, value in composition.state.value.components),
                Decimal("0"),
            )
            - 1
        ) < Decimal("1e-24")
    assert result.validation is not None
    # d-351 accepts this source's supplied lineage as recorded; unlike the old
    # unconditional conditional-field expectation, this extraction is clean.
    assert result.validation.hard_issues == ()

    expected = {
        "::T=1677:row=ad-10:": {
            "SiO2": "0.4735",
            "CaO": "0.2482",
            "MgO": "0.1442",
            "Al2O3": "0.0757",
            "FeO": "0.0556",
            "NiO": "0.0003",
            "CoO": "0.0025",
        },
        "::T=1672:row=bk-59-a:": {
            "SiO2": "0.4686",
            "CaO": "0.1963",
            "MgO": "0.1508",
            "Al2O3": "0.0793",
            "FeO": "0.0437",
            "NiO": "0.0000",
            "CoO": "0.0612",
        },
        "::T=1672:row=bk-59-b:": {
            "SiO2": "0.4990",
            "CaO": "0.2091",
            "MgO": "0.1606",
            "Al2O3": "0.0844",
            "FeO": "0.0407",
            "NiO": "0.0062",
            "CoO": "0.0000",
        },
    }
    for key_fragment, expected_components in expected.items():
        observation = next(row for row in table2 if key_fragment in row.observation_id)
        composition = observation.identity.composition.value
        assert {
            name: f"{value:.4f}" for name, value in composition.components
        } == expected_components
        condition = observation.point_conditions["composition"]
        assert condition.inference.relation == (
            "calculated_table1_starting_bulk_with_table2_run_FeO_NiO_CoO_mole_fractions_and_remaining_oxide_ratios"
        )

    # Five rows pinned to the 300 dpi render of journal pages 23, 24, 25, 26
    # and 27. The numbers are the printed cells.
    rendered = (
        {
            "parent": "holzheid_1997_table2_page23_feo",
            "run": "AD 10",
            "slug": "ad-10",
            "T_K": "1677",
            "log_fO2": "-10.31",
            "gamma": "1.62",
            "melt_Fe": ("XFeO_mol_pct", "5.56"),
        },
        {
            "parent": "holzheid_1997_table2_page24_feo",
            "run": "AD 45",
            "slug": "ad-45",
            "T_K": "1872",
            "log_fO2": "-9.73",
            "gamma": "2.02",
            "melt_Fe": ("XFeO_mol_pct", "3.34"),
        },
        {
            "parent": "holzheid_1997_table2_page25_feo",
            "run": "BK 50 a",
            "slug": "bk-50-a",
            "T_K": "1578",
            "log_fO2": "-12.54",
            "gamma": "1.39",
            "melt_Fe": ("XFeO_mol_pct", "0.91"),
        },
        {
            "parent": "holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_1",
            "run": "V 69",
            "slug": "v-69",
            "T_K": "1673",
            "log_fO2": "-9.63",
            "gamma": "1.72",
            "melt_Fe": ("FeO_wt_pct", "26.0"),
            "metal_Fe": ("alloy_Fe_wt_pct", "41.9"),
        },
        {
            "parent": "holzheid_1997_table3_pages27_bk_feo",
            "run": "V 67",
            "slug": "v-67",
            "T_K": "1667",
            "log_fO2": "-9.79",
            "gamma": "3.99",
            "melt_Fe": ("FeO_wt_pct", "0.975"),
            "metal_Fe": ("metal_Fe_wt_pct", "6.84"),
        },
    )
    source_by_id = {row["observation_id"]: row for row in activity_sources}
    for pin in rendered:
        source_row = next(
            item
            for item in source_by_id[pin["parent"]]["values"]["series"]
            if item["run"] == pin["run"]
            and Decimal(str(item["T_K"])) == Decimal(pin["T_K"])
            and Decimal(str(item["gamma"])) == Decimal(pin["gamma"])
        )
        assert Decimal(str(source_row["log_fO2"])) == Decimal(pin["log_fO2"])
        melt_key, melt_value = pin["melt_Fe"]
        assert Decimal(str(source_row[melt_key])) == Decimal(melt_value)
        if "metal_Fe" in pin:
            metal_key, metal_value = pin["metal_Fe"]
            assert Decimal(str(source_row[metal_key])) == Decimal(metal_value)
        migrated_row = next(
            observation
            for observation in all_rows
            if f"::{pin['parent']}::" in observation.observation_id
            and f"row={pin['slug']}:" in observation.observation_id
            and observation.value.point == Decimal(pin["gamma"])
        )
        assert migrated_row.identity.temperature_K is not None
        assert migrated_row.identity.temperature_K.is_value
        assert migrated_row.identity.temperature_K.value == Decimal(pin["T_K"])
        assert migrated_row.point_conditions["fO2_log"].state.is_value
        assert migrated_row.point_conditions["fO2_log"].state.value == Decimal(
            pin["log_fO2"]
        )

    # Journal page 26 Table 3(b) MgO s.d. (%) column, 300 dpi render.
    # Five cells were stored as 5; the page prints 1. The last two rows
    # print 5 and 7 and were already stored correctly.
    corrected_mgo_sd = (
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_1", "1"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_2", "1"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_3", "1"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_4", "1"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_5", "1"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_6", "5"),
        ("holzheid_1997_table3b_ad_fe_nico_variable_mgo_1_7", "7"),
    )
    for parent_id, printed_sd in corrected_mgo_sd:
        item = source_by_id[parent_id]["values"]["series"][0]
        assert Decimal(str(item["MgO_sd_pct"])) == Decimal(printed_sd)

    # Temperature and the printed absolute log fO2 reach every FeO activity row.
    for observation in all_rows:
        assert observation.identity.temperature_K is not None
        assert observation.identity.temperature_K.is_value
        logged = observation.point_conditions["fO2_log"]
        assert logged.state.is_value
        assert logged.state.value < 0

    stoichiometry = source_doc["source_tables"]["activity_calculation"][
        "wustite_stoichiometry"
    ]
    assert stoichiometry["state"] == {"tag": "unknown", "reason": "not_published"}
    assert "Fe0.947O" in stoichiometry["note"]
    assert "1.94 at 1400" in stoichiometry["note"]
    for parent_id in (
        "holzheid_1997_table2_page23_feo",
        "holzheid_1997_table2_page24_feo",
        "holzheid_1997_table2_page25_feo",
    ):
        metal = source_by_id[parent_id]["values"]["metal_Fe_wt_pct"]
        assert metal["state"] == {"tag": "unknown", "reason": "not_published"}

    # Mutating a persisted run composition must fail the three-run expected-value pin.
    mutated_doc = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    mutated_doc["species"]["FeO"]["observations"][0]["values"]["series"][0][
        "composition_mol"
    ]["SiO2"] = "0.9999"
    mutated = _migrate_real_extract(
        tmp_path / "mutation", name, extract_doc=mutated_doc
    )
    mutated_row = next(
        observation
        for observation in mutated.observations.values()
        if "::holzheid_1997_table2_page23_feo::T=1677:row=ad-10:" in observation.observation_id
    )
    assert mutated_row.identity.composition.value.components[0][1] == Decimal("0.9999")
    assert f"{mutated_row.identity.composition.value.components[0][1]:.4f}" != expected[
        "::T=1677:row=ad-10:"
    ]["SiO2"]


def _extract_observations(name: str) -> list[dict]:
    src = REPO_ROOT / "data" / "literature" / "extracts" / name
    doc = yaml.safe_load(src.read_text(encoding="utf-8"))
    found: list[dict] = []
    species = doc.get("species") if isinstance(doc, dict) else None
    if not isinstance(species, dict):
        return found
    for block in species.values():
        rows = block.get("observations") if isinstance(block, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                found.append(row)
    return found


def _raw_inputs_extract(
    method_class: str,
    *,
    include_locator: bool = True,
    include_method: bool = False,
) -> dict:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    observation = extract["species"]["Na"]["observations"][0]
    observation["values"]["method_class"] = method_class
    raw_inputs = {"state": {"tag": "value", "value": "not_printed"}}
    if include_locator:
        raw_inputs["locator"] = {"page": 2, "section": "3.3"}
    derivation = {
        "relation": "calculated from measured quantities",
        "output_unit": "Pa",
        "raw_inputs": raw_inputs,
    }
    if include_method:
        derivation["method"] = {
            "state": {
                "tag": "value",
                "value": "printed equation using Gurvich K°(T) and Mann cross-sections",
            },
            "locator": {"page": 2, "equation": "7"},
        }
        derivation["references"] = ["Gurvich K°(T)", "Mann cross-sections"]
    observation["values"]["derivation"] = derivation
    return extract


def test_production_migration_keeps_located_unprinted_raw_input_declaration(
    tmp_path: Path,
) -> None:
    result = migrate(
        _write_min_tree(tmp_path, _raw_inputs_extract("measured_reduced")),
        write=False,
    )
    observation = next(iter(result.observations.values()))

    assert observation.derivation is not None
    assert observation.derivation.inputs == ()
    assert observation.derivation.raw_inputs is not None
    assert observation.derivation.raw_inputs.state.value.value == "not_printed"
    assert observation.derivation.raw_inputs.locator is not None
    assert result.validation.hard_issues == ()
    assert result.queue == []

    reloaded = observation_from_plain(
        yaml.safe_load(yaml.safe_dump(to_plain(observation)))
    )
    assert reloaded.derivation == observation.derivation


def test_null_derivation_inputs_are_invalid_even_with_raw_input_declaration(
    tmp_path: Path,
) -> None:
    extract = _raw_inputs_extract("measured_reduced")
    extract["species"]["Na"]["observations"][0]["values"]["derivation"][
        "inputs"
    ] = None

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert any(
        issue.path.endswith(".values.derivation")
        and issue.reason is RefusalReason.INVALID_SOURCE
        and "Derivation.inputs" in issue.detail
        for issue in result.validation.hard_issues
    )


def test_production_migration_rejects_unlocated_unprinted_raw_input_declaration(
    tmp_path: Path,
) -> None:
    result = migrate(
        _write_min_tree(
            tmp_path, _raw_inputs_extract("measured_reduced", include_locator=False)
        ),
        write=False,
    )
    assert any(
        issue.path.endswith(".derived_from")
        and issue.detail == "derived observation requires derived_from"
        for issue in result.validation.hard_issues
    )


def test_plante_1992_table2_activities_migrate_with_table1_ancestry(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "kems-021-plante-1992-feo.yaml", write=False
    )
    activities = {
        str(observation.identity.composition.value.components[0][1]): observation
        for observation in result.observations.values()
        if observation.source_id == "kems-021-plante-1992-feo"
        and observation.identity.quantity.value is Quantity.ACTIVITY
    }

    # Table 2, p. 1278: these three printed a(FeO) values provide independent
    # pins against the source page; each was obtained by integrating Eq. (4)
    # from the measured Table 1 ion-intensity ratios.
    expected = {"0.1": "0.404", "0.2": "0.604", "0.3": "0.699"}
    for x_feo, activity in expected.items():
        observation = activities[x_feo]
        assert observation.value.point == Decimal(activity)
        assert observation.identity.temperature_K.value == Decimal("1973")
        assert observation.identity.species.phase.value is Phase.L
        assert len(observation.derived_from or ()) == 14
        assert observation.derivation is not None
        assert "analytical integration" in observation.derivation.relation
        assert all(parent in result.observations for parent in observation.derived_from)

    scored = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "kems-021-plante-1992-feo"
        and observation.value.kind is ValueKind.POINT
    ]
    assert len(scored) == 23
    for observation in scored:
        temperature = observation.point_conditions["temperature_K"]
        assert temperature.state.value == Decimal("1973")
        # t-1353 stores the physical PDF page on locator.page. Table 2 is
        # printed on folio 1278, which is PDF page 3.
        assert temperature.locator.page == 3
        assert temperature.locator.published_page == 1278
        assert temperature.locator.pdf_page_index == 2
    ratios = [
        observation
        for observation in scored
        if observation.identity.quantity.value is Quantity.ION_INTENSITY_RATIO
    ]
    assert len(ratios) == 14
    assert all(observation.identity.species.phase.value is Phase.L for observation in ratios)

    assert result.validation is not None
    assert result.validation.hard_issues == ()


def test_guo_2021_unregistered_reduction_inputs_stay_in_context(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "guo-2021-mgo-activity-cmas-slag.yaml",
        write=False,
        use_repository_index_row=True,
    )
    observations = [
        observation
        for observation in result.observations.values()
        if "guo_2021_table5_mgo_activities_1873k" in observation.observation_id
    ]
    assert len(observations) == 8
    assert all(observation.identity.species.phase.value is Phase.L for observation in observations)
    assert all(
        result.experiments[observation.experiment_id].method.value
        is MethodToken.QUENCH_EQUILIBRATION
        for observation in observations
    )
    assert all(
        observation.derived_from == ("tables:guo-2021-mgo-activity-cmas-slag",)
        for observation in observations
    )
    contexts = [
        context
        for rows in result.context_by_work.values()
        for context in rows
        if context.get("source_id") == "guo-2021-mgo-activity-cmas-slag"
    ]
    table6 = next(
        context for context in contexts
        if context["observation_id"] == "guo_2021_table6_mg_activity_coefficients_1873k"
    )
    assert table6["type"] == "model_output"
    assert table6["values"]["points"][0]["gamma"] == "3.1713"
    assert result.validation is not None
    assert result.validation.hard_issues == ()


def test_shornikov_2021_model_results_are_context_not_observations(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "shornikov-2021-mgo-feo-silicate.yaml", write=False
    )
    assert result.observations == {}
    contexts = [
        context
        for rows in result.context_by_work.values()
        for context in rows
        if context.get("source_id") == "shornikov-2021-mgo-feo-silicate"
    ]
    study = next(
        context for context in contexts
        if context["observation_id"] == "shornikov_2021_study_aim_and_temperature"
    )
    assert study["values"]["study_kind_as_reported"] == "theoretical calculations"
    assert study["values"]["model_as_reported"] == "semi-empirical model (Shornikov, 2019)"
    assert result.validation is not None
    assert result.validation.hard_issues == ()


def test_stolyarova_1992_untyped_bulk_thermodynamics_stays_in_context(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "kems-016-stolyarova-1992.yaml", write=False
    )
    assert result.observations == {}
    contexts = {
        context["observation_id"]: context
        for rows in result.context_by_work.values()
        for context in rows
        if context.get("source_id") == "kems-016-stolyarova-1992"
    }
    table1 = contexts["stolyarova_1992_gibbs_cas_and_fcm_table1"]["values"]["points"]
    table3 = contexts["stolyarova_1992_na2o_k2o_sio2_gibbs_table3"]["values"]["points"]
    table4 = contexts["stolyarova_1992_na2o_chemical_potential_nbs_table4"]["values"]["points"]

    # Physical PDF p. 2 (Table 1) and p. 3 (Tables 3-4). These are printed
    # bulk Gibbs energies and a component chemical potential, for which this
    # schema has no matching quantity token; keep the numbers in context.
    assert table1[0]["minus_delta_G_exp_kcal_mol"] == 8.3
    assert table1[0]["minus_delta_G_kohler"] == 8.4
    assert table1[0]["minus_delta_G_wilson"] == 7.4
    cms = next(point for point in table1 if point["system"] == "SiO2:CaO:MgO")
    # Printed p. 186. Third field is 25, not 0.25. Do not repair it into x.
    assert cms["x_as_printed"] == "0.50:0.25:25"
    assert cms["x"] is None
    assert cms["T_K"] == 1833.0
    assert "0.50:0.25:0.25" not in cms["note"]
    mg = contexts["stolyarova_1992_mg_bearing_melt_activity_context"]["values"]
    assert mg["numeric_activity_published"] is False
    assert "0.50:0.25:25" in mg["numeric_activity_note"]
    assert "0.50:0.25:0.25" not in mg["numeric_activity_note"]
    assert table3[0]["minus_delta_G_exp_kcal_mol"] == 8.4
    assert table4[0]["mu_Na2O_exp_kcal_mol"] == 56.0
    assert result.validation is not None
    assert result.validation.hard_issues == ()


@pytest.mark.parametrize(
    ("inputs", "raw_inputs", "expected_path", "expected_detail"),
    [
        (
            ["pdf:fixture-source"],
            {"state": {"tag": "value", "value": "not_printed"}},
            ".derivation.raw_inputs",
            "requires a locator",
        ),
        (
            [],
            {"state": {"tag": "value", "value": "not_printed"}},
            ".derivation.raw_inputs",
            "requires a locator",
        ),
        (
            ["pdf:fixture-source"],
            {
                "state": {"tag": "unknown", "reason": "not known"},
                "locator": {"page": 2},
            },
            ".derivation.raw_inputs",
            "must be not_printed",
        ),
        (
            None,
            {"state": {"tag": "value", "value": "not_printed"}},
            ".derivation.raw_inputs",
            "requires a locator",
        ),
    ],
    ids=["unlocated-pdf-input", "unlocated-empty", "located-unknown", "omitted-input"],
)
def test_invalid_raw_input_declarations_return_typed_issues(
    tmp_path: Path,
    inputs: object,
    raw_inputs: dict,
    expected_path: str,
    expected_detail: str,
) -> None:
    extract = _raw_inputs_extract("measured_reduced", include_locator=False)
    annotation = extract["species"]["Na"]["observations"][0]["values"][
        "derivation"
    ]
    if inputs is not None:
        annotation["inputs"] = inputs
    annotation["raw_inputs"] = raw_inputs

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert result.validation.hard_issues
    assert any(
        issue.path.endswith(expected_path) and expected_detail in issue.detail
        for issue in result.validation.hard_issues
    )


@pytest.mark.parametrize("location", ["values.derivation", "derivation"])
@pytest.mark.parametrize(
    ("raw_inputs", "detail"),
    [
        (
            {"state": {"tag": "value", "value": "printed"}, "locator": {"page": 2}},
            "printed",
        ),
        (
            {"state": {"tag": "value", "value": 7}, "locator": {"page": 2}},
            "RawInputStatus",
        ),
        ({"locator": {"page": 2}}, "contain a state"),
    ],
    ids=["unknown-literal", "wrong-type", "missing-state"],
)
def test_invalid_raw_input_parse_is_a_typed_issue_at_each_annotation_location(
    tmp_path: Path, location: str, raw_inputs: dict, detail: str
) -> None:
    extract = _raw_inputs_extract("measured_reduced")
    observation = extract["species"]["Na"]["observations"][0]
    if location == "values.derivation":
        annotation = observation["values"]["derivation"]
    else:
        annotation = dict(observation["values"]["derivation"])
        observation["derivation"] = annotation
    annotation["raw_inputs"] = raw_inputs

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert any(
        issue.reason is RefusalReason.INVALID_SOURCE
        and issue.path.endswith(f".{location}")
        and detail in issue.detail
        for issue in result.registry_issues
    )


def _malformed_derivation_annotation(shape: str) -> object:
    annotation: dict = {
        "relation": "author_calculation",
        "inputs": ["pdf:fixture-source"],
        "output_unit": "Pa",
    }
    valid_raw_inputs = {
        "state": {"tag": "value", "value": "not_printed"},
        "locator": {"page": 2},
    }
    malformed_raw_inputs = {
        "state-tag": {
            "state": {"tag": "printed", "value": "not_printed"},
            "locator": {"page": 2},
        },
        "empty-locator": {
            "state": {"tag": "value", "value": "not_printed"},
            "locator": {"page": ""},
        },
        "enum-literal": {
            "state": {"tag": "value", "value": "printed"},
            "locator": {"page": 2},
        },
        "missing-state": {"locator": {"page": 2}},
        "missing-value": {
            "state": {"tag": "value"},
            "locator": {"page": 2},
        },
        "missing-reason": {
            "state": {"tag": "unknown"},
            "locator": {"page": 2},
        },
    }
    if shape in malformed_raw_inputs:
        annotation["raw_inputs"] = malformed_raw_inputs[shape]
        if shape == "empty-locator":
            annotation["inputs"] = []
        return annotation
    if shape.startswith("state-type-"):
        annotation["raw_inputs"] = {
            "state": {"int": 7, "list": [], "none": None}[shape.removeprefix("state-type-")],
            "locator": {"page": 2},
        }
        return annotation
    if shape.startswith("locator-type-"):
        annotation["raw_inputs"] = {
            "state": valid_raw_inputs["state"],
            "locator": {"int": 7, "list": [], "none": None}[shape.removeprefix("locator-type-")],
        }
        return annotation
    if shape.startswith("value-type-"):
        annotation["raw_inputs"] = {
            "state": {
                "tag": "value",
                "value": {"int": 7, "list": [], "none": None}[shape.removeprefix("value-type-")],
            },
            "locator": {"page": 2},
        }
        return annotation
    if shape.startswith("tag-type-"):
        annotation["raw_inputs"] = {
            "state": {
                "tag": {"int": 7, "list": [], "none": None}[shape.removeprefix("tag-type-")],
                "value": "not_printed",
            },
            "locator": {"page": 2},
        }
        return annotation
    if shape.startswith("reason-type-"):
        annotation["raw_inputs"] = {
            "state": {
                "tag": "unknown",
                "reason": {"int": 7, "list": [], "none": None}[shape.removeprefix("reason-type-")],
            },
            "locator": {"page": 2},
        }
        return annotation
    if shape in {"inputs-int", "inputs-list", "inputs-none", "inputs-mapping"}:
        annotation["inputs"] = {
            "inputs-int": 7,
            "inputs-list": [7],
            "inputs-none": None,
            "inputs-mapping": {"source": "pdf:fixture-source"},
        }[shape]
        return annotation
    if shape in {"parameters-int", "parameters-list", "parameters-none"}:
        annotation["parameters"] = {
            "parameters-int": 7,
            "parameters-list": ["not-a-pair"],
            "parameters-none": None,
        }[shape]
        return annotation
    if shape in {"relation-int", "relation-list", "relation-none"}:
        annotation["relation"] = {
            "relation-int": 7,
            "relation-list": [],
            "relation-none": None,
        }[shape]
        return annotation
    if shape in {"output-unit-int", "output-unit-list", "output-unit-none"}:
        annotation["output_unit"] = {
            "output-unit-int": 7,
            "output-unit-list": [],
            "output-unit-none": None,
        }[shape]
        return annotation
    if shape in {"pure-reference-int", "pure-reference-list"}:
        annotation["pure_substance_reference"] = {
            "pure-reference-int": 7,
            "pure-reference-list": [],
        }[shape]
        return annotation
    if shape == "missing-inputs":
        annotation.pop("inputs")
        return annotation
    if shape in {"annotation-int", "annotation-list", "annotation-none", "annotation-string"}:
        return {
            "annotation-int": 7,
            "annotation-list": [],
            "annotation-none": None,
            "annotation-string": "not a mapping",
        }[shape]
    raise AssertionError(shape)


def _fixture_registry_experiment(inference: object) -> dict:
    return {
        "experiment_id": "fixture-experiment",
        "sample": {
            "initial_composition": {
                "state": {
                    "tag": "value",
                    "value": {
                        "basis": "printed_oxides",
                        "amount_basis": "mole_fraction",
                        "components": [["SiO2", "1"]],
                    },
                },
                "locator": {"page": 2},
                "inference": inference,
            }
        },
    }


_MALFORMED_ANNOTATION_SHAPES = [
    "state-tag",
    "empty-locator",
    "enum-literal",
    "state-type-int",
    "state-type-list",
    "state-type-none",
    "locator-type-int",
    "locator-type-list",
    "locator-type-none",
    "tag-type-int",
    "tag-type-list",
    "tag-type-none",
    "value-type-int",
    "value-type-list",
    "value-type-none",
    "reason-type-int",
    "reason-type-list",
    "reason-type-none",
    "missing-state",
    "missing-value",
    "missing-reason",
    "inputs-int",
    "inputs-list",
    "inputs-none",
    "inputs-mapping",
    "parameters-int",
    "parameters-list",
    "parameters-none",
    "relation-int",
    "relation-list",
    "relation-none",
    "output-unit-int",
    "output-unit-list",
    "output-unit-none",
    "pure-reference-int",
    "pure-reference-list",
    "missing-inputs",
    "annotation-int",
    "annotation-list",
    "annotation-none",
    "annotation-string",
]


def test_production_annotation_boundary_reports_malformed_shapes(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row_template = extract["species"]["Na"]["observations"][0]
    locations = (
        "values.derivation",
        "derivation",
        "values.inference",
        "inference",
        "registry.inference",
    )
    expected_paths = []
    observation_rows = []
    registry_experiments = []
    ordinal = 0
    for location in locations:
        for shape in _MALFORMED_ANNOTATION_SHAPES:
            annotation = _malformed_derivation_annotation(shape)
            if location == "registry.inference":
                experiment = _fixture_registry_experiment(annotation)
                local_experiment_id = f"fixture-experiment-{ordinal}"
                experiment["experiment_id"] = local_experiment_id
                expected_paths.append(
                    (
                        location,
                        shape,
                        f"::experiment::{local_experiment_id}].sample.initial_composition",
                    )
                )
                registry_experiments.append(experiment)
            else:
                row = deepcopy(row_template)
                observation_id = f"annotation-{ordinal}"
                row["observation_id"] = observation_id
                field = location.rsplit(".", 1)[-1]
                target = row["values"] if location.startswith("values.") else row
                target[field] = annotation
                expected_paths.append(
                    (
                        location,
                        shape,
                        f"observations.fixture-source::{observation_id}.{location}",
                    )
                )
                observation_rows.append(row)
            ordinal += 1

    extract["species"]["Na"]["observations"] = observation_rows
    extract["experiments"] = registry_experiments

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    issues = [*result.registry_issues, *result.validation.hard_issues]
    for location, shape, expected_path in expected_paths:
        matching = [
            issue
            for issue in issues
            if (
                issue.path.endswith(expected_path)
                if location == "registry.inference"
                else issue.path == expected_path
            )
            and issue.reason is RefusalReason.INVALID_SOURCE
        ]
        assert matching, (location, shape)
        if shape == "state-tag":
            assert any("not a valid StateTag" in issue.detail for issue in matching)
        if shape == "empty-locator":
            assert any(
                "Locator requires at least one nonempty location key" in issue.detail
                for issue in matching
            )
        if shape == "enum-literal":
            assert any(
                "not a valid RawInputStatus" in issue.detail for issue in matching
            )
        if location == "registry.inference":
            local_experiment_id = expected_path.split("::experiment::", 1)[1].split("]", 1)[0]
            experiment_id = next(
                identifier
                for identifier in result.experiments
                if identifier.endswith(f"::experiment::{local_experiment_id}")
            )
            sample = result.experiments[experiment_id].sample
            assert sample.initial_composition is not None
            assert sample.initial_composition.state.is_value
        else:
            assert result.observations


@pytest.mark.parametrize("location", ["values.derivation", "registry.inference"])
def test_string_derivation_inputs_keep_their_existing_meaning(
    tmp_path: Path, location: str
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    annotation = {
        "relation": "author_calculation",
        "inputs": "pdf:fixture-source",
        "output_unit": "Pa",
    }
    if location == "registry.inference":
        extract["experiments"] = [_fixture_registry_experiment(annotation)]
        expected_path = "experiment[fixture-experiment].sample.initial_composition"
    else:
        extract["species"]["Na"]["observations"][0]["values"]["derivation"] = annotation
        expected_path = "observations.fixture-source::na_psat.values.derivation"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert not any(
        issue.path == expected_path and issue.reason is RefusalReason.INVALID_SOURCE
        for issue in [*result.registry_issues, *result.validation.hard_issues]
    )


def test_not_printed_declaration_conflicts_with_listed_inputs_and_preserves_them(
    tmp_path: Path,
) -> None:
    extract = _raw_inputs_extract("measured_reduced")
    row = extract["species"]["Na"]["observations"][0]
    row["values"]["derivation"]["inputs"] = ["pdf:fixture-source"]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(iter(result.observations.values()))
    assert observation.derivation is not None
    assert observation.derivation.inputs == ("pdf:fixture-source",)
    assert any(
        issue.path.endswith(".derivation.raw_inputs")
        and "conflicts with listed derivation inputs" in issue.detail
        for issue in result.validation.hard_issues
    )


def test_registry_composition_accepts_existing_mapping_inference_inputs() -> None:
    from simulator.battery.migrate import _experiment_from_plain

    extract_path = (
        Path(__file__).parents[2]
        / "data/literature/extracts/ta-badro-2021.yaml"
    )
    extract = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    registry_experiment = extract["experiments"][0]
    experiment = _experiment_from_plain(
        registry_experiment, registry_issues=[]
    )

    assert experiment.sample.initial_composition is not None
    assert experiment.sample.initial_composition.inference is not None
    assert experiment.sample.initial_composition.inference.inputs[0] == str(
        extract["experiments"][0]["sample"]["initial_composition"]["inference"][
            "inputs"
        ][0]
    )


def test_fo2_gas_ratio_round_trips_as_a_located_printed_value() -> None:
    from simulator.battery.migrate import _experiment_from_plain, to_plain

    extract_path = Path(__file__).parents[2] / "data/literature/extracts/ta-badro-2021.yaml"
    extract = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    raw = extract["experiments"][0]
    raw["fO2_control"] = {
        "channel": {"tag": "value", "value": "gas_mix"},
        "gas_ratio": {
            "numerator_species": "CO2",
            "denominator_species": "CO",
            "value": {
                "state": {"tag": "value", "value": 1.4},
                "locator": {"published_page": 800, "table": "I"},
            },
            "basis": "partial_pressure",
        },
    }

    experiment = _experiment_from_plain(raw, registry_issues=[])
    serialized = to_plain(experiment)

    ratio = serialized["fO2_control"]["gas_ratio"]
    assert ratio["numerator_species"] == "CO2"
    assert ratio["denominator_species"] == "CO"
    assert ratio["basis"] == "partial_pressure"
    assert ratio["value"]["state"]["value"]["point"] == "1.4"
    assert ratio["value"]["locator"] == {"published_page": 800, "table": "I"}


def test_aithala_s5_regression_summaries_migrate_as_typed_quantity_gaps() -> None:
    extract = (
        REPO_ROOT
        / "data/literature/extracts/aithala-2026-magmatic-iron-redox-to-2100c.yaml"
    )
    source = yaml.safe_load(extract.read_text(encoding="utf-8"))
    source_rows = {
        row["observation_id"]: row
        for row in source["species"]["Fe"]["observations"]
        if row.get("observation_id", "").startswith("aithala_2026_s5_")
    }
    migrator = Migrator(root=REPO_ROOT, index=None, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()

    rows = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "aithala-2026-magmatic-iron-redox-to-2100c"
        and observation.observation_id.rsplit("::", 1)[-1].startswith(
            "aithala_2026_s5_"
        )
    }
    assert len(rows) == 61
    summary_experiments = {
        key.rsplit("::", 1)[-1]: experiment
        for key, experiment in migrator.result.experiments.items()
        if key.rsplit("::", 1)[-1].startswith("aithala-2026-s5-")
    }
    assert len(summary_experiments) == 61
    for observation_id, observation in rows.items():
        source_row = source_rows[observation.observation_id.rsplit("::", 1)[-1]]
        experiment = migrator.result.experiments[observation.experiment_id]
        source_values = source_row["values"]
        assert experiment.locator is not None
        assert experiment.locator.table == "S-5"
        assert experiment.locator.note.startswith(
            f"Table S-5 series regression summary over n={source_values['n']} experiments;"
        )
        assert f"temperature-series label: {source_values['series_name']}" in experiment.locator.note
        composition = source_values["composition_context_as_printed"]
        assert f"SiO2 {composition['SiO2_wt_pct']} wt.%" in experiment.locator.note
        assert f"FeO* {composition['FeO_star_wt_pct']} wt.%" in experiment.locator.note
        assert len(experiment.conditions) == 1
        temperature = experiment.conditions["temperature_K"].state.value
        source_range = source_values["temperature_range_C"]
        assert temperature.kind is ValueKind.INTERVAL
        assert temperature.interval_low == convert_temperature_to_k(
            source_range["min"], "C"
        )[0]
        assert temperature.interval_high == convert_temperature_to_k(
            source_range["max"], "C"
        )[0]
    assert len({row.provenance["series_id"] for row in rows.values()}) == 61
    assert all(row.identity.quantity.is_unknown for row in rows.values())
    assert all(
        "unsupported quantity" in row.identity.quantity.reason
        for row in rows.values()
    )
    assert all(row.value.kind is ValueKind.UNAVAILABLE for row in rows.values())
    assert all(row.admission.status is AdmissionStatus.PENDING for row in rows.values())
    assert all(row.admission.reason for row in rows.values())

    nmf = rows["aithala_2026_s5_nmf"]
    assert nmf.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    assert nmf.evidence.attribution == "compiled from Kennedy (1948)"
    assert nmf.identity.quantity.reason == (
        "unsupported quantity 'regressed_log10_fe3_fe2_vs_inverse_temperature_slope'"
    )

    present = rows["aithala_2026_s5_humphrey"]
    assert present.evidence.class_.value is EvidenceClass.AUTHOR_ESTIMATE
    assert "n=10" in migrator.result.experiments[present.experiment_id].locator.note
    assert "12 overlapping Aithala runs" in migrator.result.experiments[
        present.experiment_id
    ].locator.note

    missing_experiment_id = present.experiment_id
    experiments_without_summary = dict(migrator.result.experiments)
    del experiments_without_summary[missing_experiment_id]
    context_rows = {
        str(row["context_id"]): row
        for work_rows in migrator.result.context_by_work.values()
        for row in work_rows
    }
    mutated = validate_corpus(
        migrator.result.works,
        experiments_without_summary,
        migrator.result.observations,
        residuals=None,
        benches=migrator.result.benches,
        context_rows=context_rows,
    )
    assert any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
        and issue.path.endswith(".experiment_id")
        and missing_experiment_id in issue.detail
        for issue in mutated.hard_issues
    )


def test_darken_gurry_equilibrium_compositions_migrate_with_conditions() -> None:
    extract = REPO_ROOT / "data/literature/extracts/darken-gurry-1946-iron-oxygen-ii.yaml"
    migrator = Migrator(root=REPO_ROOT, index=None, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()

    observations = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "darken-gurry-1946-iron-oxygen-ii"
    }
    assert len(observations) == 92
    assert not migrator.result.validation.hard_issues
    assert all(
        observation.identity.temperature_K.is_value
        for observation in observations.values()
    )
    assert all(observation.point_conditions for observation in observations.values())

    table_i = observations["dg46_t1_a_1383_wustite"]
    assert table_i.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    assert table_i.identity.subtype.value == "r=(Fe++ + Fe+++)/Fe++ as printed"
    assert table_i.value.point == Decimal("1.096")
    assert table_i.identity.temperature_K.value == Decimal("1656.15")
    assert "starting_material" in table_i.point_conditions
    control = migrator.result.experiments[table_i.experiment_id].fO2_control
    assert control is not None and control.gas_ratio is not None
    assert control.gas_ratio.numerator_species == "CO2"
    assert control.gas_ratio.denominator_species == "CO"
    assert control.gas_ratio.basis == "partial_pressure"
    assert control.gas_ratio.value.state.value.point == Decimal("0.376")

    table_iii_a = observations["dg46_t3a_1390_fe2o3"]
    assert table_iii_a.value.point == Decimal("1.081")
    assert "equilibrium_boundary" in table_iii_a.point_conditions
    assert observations["dg46_t3a_1455_iron"].value.point == Decimal("1.067")

    assert [
        observations[row_id].value.point
        for row_id in (
            "dg46_t1_j_1605_fe2o3_a",
            "dg46_t1_j_1605_fe2o3_b",
        )
    ] == [Decimal("2.824"), Decimal("2.850")]

    for row_id, temperature, value, starting_material in (
        ("dg46_t1_l_1596_fe2o3", "1596", "4.067", "Fe2O3"),
        ("dg46_t1_l_1615_fe2o3", "1615", "3.881", "Fe2O3"),
        ("dg46_t1_l_1632_fe2o3", "1632", "4.033", "Fe2O3"),
        ("dg46_t1_l_1632_wustite", "1632", "3.958", "Wustite"),
        ("dg46_t1_l_1636_fe2o3", "1636", "3.998", "Fe2O3"),
    ):
        observation = observations[row_id]
        assert observation.identity.temperature_K.value == (
            Decimal(temperature) + Decimal("273.15")
        )
        assert observation.value.point == Decimal(value)
        assert (
            observation.point_conditions["starting_material"].state.value
            == starting_material
        )

    condensed_rows = [
        observation
        for observation in observations.values()
        if observation.identity.species.formula == "Fe(1-x)O"
    ]
    assert len(condensed_rows) == 89
    assert Counter(
        (
            row.identity.species.formula,
            row.identity.species.phase.value.value,
            row.identity.species.charge.value,
        )
        for row in condensed_rows
    ) == {("Fe(1-x)O", "l", 0): 89}
    assert all(
        row.identity.subtype.value == "r=(Fe++ + Fe+++)/Fe++ as printed"
        for row in condensed_rows
    )

    table_iii_b = observations["dg46_t3b_1436"]
    assert (
        table_iii_b.identity.quantity.value
        is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    )
    assert table_iii_b.identity.species.phase.value is Phase.G
    assert table_iii_b.identity.subtype.value == "pCO2/pCO"
    assert table_iii_b.value.point == Decimal("0.233")
    assert "equilibrium_boundary" in table_iii_b.point_conditions

    oxygen_run = observations["dg46_t1_l_1589_fe2o3"]
    oxygen_control = migrator.result.experiments[
        oxygen_run.experiment_id
    ].fO2_control
    assert oxygen_control is not None
    assert oxygen_control.oxygen_partial_pressure_Pa is not None
    assert oxygen_control.oxygen_partial_pressure_Pa.state.value.point == Decimal(
        "101325"
    )
    for row_id, observation in observations.items():
        if row_id.startswith("dg46_t1_l_"):
            assert observation.experiment_id == oxygen_run.experiment_id
            assert migrator.result.experiments[
                observation.experiment_id
            ].fO2_control.oxygen_partial_pressure_Pa.state.value.point == Decimal(
                "101325"
            )


def test_malformed_registry_inference_records_issue_without_dropping_value() -> None:
    from simulator.battery.migrate import _experiment_from_plain

    extract_path = (
        Path(__file__).parents[2]
        / "data/literature/extracts/ta-badro-2021.yaml"
    )
    extract = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    registry_experiment = extract["experiments"][0]
    registry_experiment["sample"]["initial_composition"]["inference"][
        "inputs"
    ] = 42
    issues = []
    experiment = _experiment_from_plain(
        registry_experiment, registry_issues=issues
    )

    assert experiment.sample.initial_composition is not None
    assert experiment.sample.initial_composition.state.is_value
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.INVALID_SOURCE
    assert issues[0].path == (
        "experiment[vp-series].sample.initial_composition"
    )


def test_production_migration_rejects_model_derived_raw_input_declaration(
    tmp_path: Path,
) -> None:
    result = migrate(
        _write_min_tree(tmp_path, _raw_inputs_extract("model_derived")),
        write=False,
    )
    assert any(
        issue.path.endswith(".derivation.raw_inputs")
        and "invalid for model_derived" in issue.detail
        for issue in result.validation.hard_issues
    )


def test_production_migration_accepts_model_derived_raw_input_method(
    tmp_path: Path,
) -> None:
    result = migrate(
        _write_min_tree(
            tmp_path,
            _raw_inputs_extract("model_derived", include_method=True),
        ),
        write=False,
    )
    observation = next(iter(result.observations.values()))
    assert observation.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert observation.derivation is not None
    assert observation.derivation.method is not None
    assert observation.derivation.method.state.value == (
        "printed equation using Gurvich K°(T) and Mann cross-sections"
    )
    assert observation.derivation.method.locator is not None
    assert observation.derivation.references == (
        "Gurvich K°(T)",
        "Mann cross-sections",
    )
    assert result.validation.hard_issues == ()
    reloaded = observation_from_plain(
        yaml.safe_load(yaml.safe_dump(to_plain(observation)))
    )
    assert reloaded.derivation == observation.derivation


def test_shornikov_2015_extract_migrates_model_derived_provenance(
    tmp_path: Path,
) -> None:
    source_id = "shornikov-2015-cai-vaporization-coefficients"
    result = _migrate_real_extract(
        tmp_path, f"{source_id}.yaml", write=False
    )
    model_rows = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
        if observation.source_id == source_id
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    }
    assert set(model_rows) == {
        "shornikov_2015_cai_vaporization_coefficients_p003_t01_r02_c04",
        "shornikov_2015_cai_vaporization_coefficients_p003_t01_r03_c04",
        "shornikov_2015_cai_vaporization_coefficients_p003_t02_r09_c04",
    }

    for observation in model_rows.values():
        assert observation.derivation is not None
        raw_inputs = observation.derivation.raw_inputs
        assert raw_inputs is not None
        assert raw_inputs.state.is_value
        assert raw_inputs.state.value is RawInputStatus.NOT_PRINTED
        assert raw_inputs.locator is not None
        method = observation.derivation.method
        assert method is not None and method.state.is_value
        assert method.locator is not None
        assert observation.derivation.references

    assert result.validation is not None
    assert not any(
        issue.path.startswith(f"observation[{source_id}::")
        and issue.path.endswith(".derivation.raw_inputs")
        for issue in result.validation.hard_issues
    )


@pytest.mark.parametrize(
    "method", [0, {"nonsense": True}], ids=["numeric", "object"]
)
def test_model_derived_raw_input_method_rejects_non_string_values(
    tmp_path: Path, method: object
) -> None:
    extract = _raw_inputs_extract("model_derived", include_method=True)
    extract["species"]["Na"]["observations"][0]["values"]["derivation"][
        "method"
    ] = method

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert any(
        issue.reason is RefusalReason.INVALID_SOURCE
        and issue.path.endswith(".values.derivation")
        and "Derivation.method" in issue.detail
        and "must be a string" in issue.detail
        for issue in result.registry_issues
    )


def test_hastie_initial_charges_use_flagged_proxies_for_figure_points(
    tmp_path: Path,
) -> None:
    import simulator.battery.fo2_ladder as ladder

    from simulator.battery.fo2_ladder import resolve_row_fo2

    result = _migrate_real_extract(tmp_path, "kems-020-hastie-1981-nbsir.yaml")
    expected_counts = {
        "fig4_illite_K_SiO_digitized": 6,
        "fig5_glass_Na_this_work_digitized": 6,
        # The Figure 11 caption moves one point to TMS: 19 - 1 = 18 KMS.
        "fig11_k1_slag_k2o_gamma_digitized": 18,
    }
    for series in expected_counts:
        rows = [
            observation
            for observation in result.observations.values()
            if series in observation.observation_id
            and observation.identity.quantity.is_value
            and observation.identity.quantity.value
            in {Quantity.P_PARTIAL, Quantity.ACTIVITY_COEFFICIENT}
        ]
        assert len(rows) == expected_counts[series]
        if series == "fig5_glass_Na_this_work_digitized":
            assert all(
                observation.evidence.class_.is_value
                and observation.evidence.class_.value is EvidenceClass.FIGURE_ONLY
                for observation in rows
            )
        for observation in rows:
            composition = observation.identity.composition
            assert composition is not None and composition.is_value
            assert composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
            point_composition = (observation.point_conditions or {}).get(
                "composition"
            )
            assert point_composition is not None
            assert point_composition.state.is_value
            assert point_composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG


            role_notices = [
                notice
                for notice in observation.notices
                if INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
            ]
            assert len(role_notices) == 1
            assert role_notices[0].kind is NoticeKind.SOURCE_DISAGREEMENT

    k1 = next(
        row
        for row in _extract_observations("kems-020-hastie-1981-nbsir.yaml")
        if row.get("observation_id") == "hastie_1981_fig11_k1_slag_k2o_gamma_digitized"
    )
    k1_experiment = result.experiments[
        next(
            observation.experiment_id
            for observation in result.observations.values()
            if "::hastie_1981_fig11_k1_slag_k2o_gamma_digitized::T="
            in observation.observation_id
        )
    ]
    assert k1["experiment"] == "hastie-1981-k1-kms"
    assert k1_experiment.experiment_id.endswith("::experiment::hastie-1981-k1-kms")
    assert k1_experiment.bench_id is None
    assert k1_experiment.apparatus is None
    assert k1_experiment.locator is not None
    assert k1_experiment.locator.page == 10
    assert k1_experiment.locator.section == "6.2 Partial Pressure Determination"

    k2_experiment = next(
        experiment
        for experiment in result.experiments.values()
        if experiment.experiment_id.endswith("::experiment::hastie-1981-pt-kms")
    )
    assert k2_experiment.apparatus is not None
    assert k2_experiment.apparatus.calibration is not None
    k2_calibration = k2_experiment.apparatus.calibration["pressure_method"]
    assert k2_calibration.locator is not None
    assert k2_calibration.locator.page == 32
    assert k2_calibration.locator.section == "discussion of Figure 12 KMS data"
    assert k2_experiment.bench_id is not None
    k2_bench = result.benches[k2_experiment.bench_id]
    assert k2_bench.cell_material_and_liner is not None
    assert k2_bench.cell_material_and_liner.state.is_value
    assert k2_bench.cell_material_and_liner.state.value == "platinum KMS cell"

    moved = next(
        row
        for row in _extract_observations("kems-020-hastie-1981-nbsir.yaml")
        if row.get("observation_id")
        == "hastie_1981_fig11_k1_slag_k2o_gamma_tms_open_square"
    )
    (moved_point,) = moved["values"]["points"]
    assert moved["experiment"] == "hastie-1981-pt-tms"
    assert moved["regime"] == "transpiration_mass_spectrometry"
    assert moved_point["run"] == 1
    assert moved_point["T_K"] == 1575.0
    assert "Digitization read 1559.9 K" in moved_point["note"]
    assert "caption prints 1575 K" in moved_point["note"]
    moved_migrated = [
        observation
        for observation in result.observations.values()
        if "::hastie_1981_fig11_k1_slag_k2o_gamma_tms_open_square::T=1575.0:"
        in observation.observation_id
    ]
    assert len(moved_migrated) == 1
    moved_observation = moved_migrated[0]
    assert result.experiments[moved_observation.experiment_id].experiment_id.endswith(
        "::experiment::hastie-1981-pt-tms"
    )
    assert moved_observation.identity.temperature_K.is_value
    assert moved_observation.identity.temperature_K.value == Decimal("1575.0")
    moved_composition = moved_observation.identity.composition
    assert moved_composition is not None and moved_composition.is_value
    assert moved_composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    moved_notices = [
        notice
        for notice in moved_observation.notices
        if INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
    ]
    assert len(moved_notices) == 1
    assert moved_notices[0].kind is NoticeKind.SOURCE_DISAGREEMENT
    moved_experiment = result.experiments[moved_observation.experiment_id]
    assert moved_experiment.method.is_value
    assert moved_experiment.method.value is MethodToken.TRANSPIRATION
    assert not ladder._is_knudsen(moved_experiment)
    assert not ladder._waypoints._is_vacuum_study(
        moved_experiment, None, moved_observation
    )
    moved_fo2 = resolve_row_fo2(
        moved_experiment,
        None,
        moved_observation,
        quantity=Quantity.ACTIVITY_COEFFICIENT,
    )
    assert moved_fo2 is not None
    # DP-010 (owner 2026-11-27): absent a mentioned vacuum, use ambient air.
    # An owner question is pending on whether the printed O-free carrier (N2
    # or Ar at 0.2–1.0 atm; physical p. 15 / printed p. 9) should instead use
    # intrinsic fO2.
    assert moved_fo2.route == "ambient_air_default"
    assert moved_fo2.tier == 4
    assert not moved_fo2.borrowed
    assert not moved_fo2.closure
    moved_prediction = predict_with_engine(
        Engine.OPENIMCC,
        moved_observation,
        experiment=moved_experiment,
    )
    assert moved_prediction.value is None
    assert moved_prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert (
        moved_prediction.refusal_detail["reason"]
        == "species_unmatched_in_engine_output"
    )
    assert moved_prediction.refusal_detail["formula"] == "K2O"

    na_kms = next(
        row
        for row in _extract_observations("kems-020-hastie-1981-nbsir.yaml")
        if row.get("observation_id") == "hastie_1981_fig5_glass_Na_this_work_digitized"
    )
    assert na_kms["experiment"] == "hastie-1981-measured-soda-lime-glass-kms"
    assert na_kms["phase"] == "gas"
    assert [point["series"] for point in na_kms["values"]["points"]] == [
        "KMS_1",
        "KMS_1",
        "KMS_3",
    ]
    assert [point["T_K"] for point in na_kms["values"]["points"]] == [
        1488.8,
        1333.3,
        1428.6,
    ]
    na_kms_migrated = [
        observation
        for observation in result.observations.values()
        if "::hastie_1981_fig5_glass_Na_this_work_digitized::T="
        in observation.observation_id
        and result.experiments[observation.experiment_id].experiment_id.endswith(
            "::experiment::hastie-1981-measured-soda-lime-glass-kms"
        )
    ]
    assert len(na_kms_migrated) == 3
    assert {
        observation.identity.temperature_K.value
        for observation in na_kms_migrated
    } == {Decimal("1488.8"), Decimal("1333.3"), Decimal("1428.6")}
    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.G
        for observation in na_kms_migrated
    )


def test_unknown_printed_kems_method_blocks_ambient_fo2_and_mutation_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.waypoints as waypoints
    from simulator.battery.fo2_ladder import resolve_row_fo2

    result = _migrate_real_extract(
        tmp_path, "shornikov-2000-na-zno-phosphate-vaporization.yaml"
    )
    observation = next(
        row
        for row in result.observations.values()
        if row.source_id == "shornikov-2000-na-zno-phosphate-vaporization"
        and row.experiment_id.endswith("::experiment::shornikov-2000-fig1c")
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.ACTIVITY
    )
    experiment = result.experiments[observation.experiment_id]
    assert experiment.method.is_unknown
    assert "Knudsen effusion mass spectrometry" in experiment.method.reason
    assert experiment.method.reason.startswith("regime ")
    assert " is not a closed method token " in experiment.method.reason

    resolved = resolve_row_fo2(
        experiment,
        None,
        observation,
        quantity=Quantity.ACTIVITY,
    )
    assert resolved is not None
    assert resolved.route != "ambient_air_default"

    # Muting only method-evidence classification reproduces the regression;
    # generic vacuum, pump, and evacuation text remains detectable.
    with monkeypatch.context() as mutation:
        has_vacuum_text = waypoints._has_unnegated_vacuum_text
        mutation.setattr(
            waypoints,
            "_has_unnegated_vacuum_text",
            lambda text, *, method_evidence=False: has_vacuum_text(
                text, method_evidence=False
            ),
        )
        mutated = resolve_row_fo2(
            experiment,
            None,
            observation,
            quantity=Quantity.ACTIVITY,
        )
        assert mutated is not None
        assert mutated.route == "ambient_air_default"


@pytest.mark.parametrize(
    "name",
    [
        "kems-020-hastie-1981-nbsir.yaml",
        "kang-2007-sio2-activity-cas-low-silica.yaml",
    ],
)
def test_empirical_composition_locators_survive_migration(
    tmp_path: Path, name: str
) -> None:
    result = _migrate_real_extract(tmp_path, name)

    missing_locator_issues = [
        issue
        for issue in result.validation.issues
        if issue.detail == "empirical Located value requires a locator"
        and (
            issue.path.endswith(".initial_composition")
            or ".initial_composition.inference.parameters[" in issue.path
            or issue.path.endswith(".printed_composition")
        )
    ]
    assert not missing_locator_issues, "\n".join(
        f"{issue.path}: {issue.detail}" for issue in missing_locator_issues
    )


def test_repaired_figure_read_sources_keep_figure_only_evidence(
    tmp_path: Path,
) -> None:
    cases = (
        (
            "kems-025-markova-1983.yaml",
            (
                "markova_1983_fe_psat_figs",
                "markova_1983_mg_psat_figs",
                "markova_1983_feo_psat_figs",
            ),
        ),
        (
            "stolyarova-1996-cao-alumina-silica-kems.yaml",
            (
                "stolyarova_1996_fig1_sio2_activity_figure_only",
                "stolyarova_1996_fig2_sio2_activity_figure_only",
                "stolyarova_1996_fig1_cao_activity_figure_only",
                "stolyarova_1996_fig2_cao_activity_figure_only",
                "stolyarova_1996_fig1_al2o3_activity_figure_only",
                "stolyarova_1996_fig2_al2o3_activity_figure_only",
            ),
        ),
        (
            "kems-035-sauerborn-2005.yaml",
            (
                "sauerborn_2005_jsc1_composition_figure_only_blocked_deep2",
                "sauerborn_2005_fig523_ms1_epma_glass_deep2",
                "sauerborn_2005_fig532_rfa_oxide_ratio_deep2",
                "sauerborn_2005_qms_traces_figure_only_blocked_deep2",
                "sauerborn_2005_fig555_o2_reference_normalized_deep2",
                "sauerborn_2005_fig556_o2_vs_T_normalized_deep2",
            ),
        ),
    )
    for name, identifiers in cases:
        migrated = _migrate_real_extract(tmp_path / name, name)
        for identifier in identifiers:
            matching = [
                observation
                for observation in migrated.observations.values()
                if f"::{identifier}" in observation.observation_id
            ]
            assert matching, (name, identifier)
            assert all(
                observation.evidence.class_.is_value
                and observation.evidence.class_.value is EvidenceClass.FIGURE_ONLY
                for observation in matching
            ), (name, identifier)


def test_printed_value_exclusions_keep_their_migrated_refusals(
    tmp_path: Path,
) -> None:
    tsukihashi = _migrate_real_extract(tmp_path / "ts1985", "ts1985.yaml")
    coefficients = [
        observation
        for observation in tsukihashi.observations.values()
        if "::ts1985_na2o_table2_log10_a_AT_B::" in observation.observation_id
    ]
    assert len(coefficients) == 4
    assert all(
        observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        for observation in coefficients
    )

    mendybaev = _migrate_real_extract(
        tmp_path / "mendybaev",
        "mendybaev-2021-cai-low-pressure-h2-evap.yaml",
    )
    rates = [
        observation
        for observation in mendybaev.observations.values()
        if "::mendybaev_2021_weight_loss_rates_by_arm" in observation.observation_id
    ]
    assert len(rates) == 1
    assert rates[0].evidence.class_.is_unknown
    assert rates[0].value.kind is ValueKind.UNAVAILABLE


def _run_migrate_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        args,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_kor_sulfur_tables_are_typed_refusals_and_keep_24_hour_footnote() -> None:
    extract = REPO_ROOT / "data/literature/extracts/kor-1967-thesis-sulphur-oxides-slags.yaml"
    tables = {
        row["observation_id"]: row
        for row in _extract_observations(extract.name)
        if row["observation_id"] in {
            "kor_1967_table_xxii_sulphur_melt_values",
            "kor_1967_table_xxiii_sulphur_melt_values",
            "kor_1967_table_xxv_sulphur_solid_aluminates",
        }
    }
    expected_rows = {
        "kor_1967_table_xxii_sulphur_melt_values": 12,
        "kor_1967_table_xxiii_sulphur_melt_values": 24,
        "kor_1967_table_xxv_sulphur_solid_aluminates": 18,
    }
    assert set(tables) == set(expected_rows)
    for observation_id, row_count in expected_rows.items():
        table = tables[observation_id]
        assert table["type"] == "sulfur_solubility_and_sulfate_capacity_series"
        assert table["values"]["quantity"] == "sulfur_solubility_wt_percent"
        assert len(table["values"]["rows"]) == row_count

    xxii = tables["kor_1967_table_xxii_sulphur_melt_values"]["values"]
    average_row = next(row for row in xxii["rows"] if row[0] == "150")
    assert average_row[3] == "0.268"

    xxiii = tables["kor_1967_table_xxiii_sulphur_melt_values"]["values"]
    assert xxiii["columns"][-1] == "treatment_time_hours"
    assert xxiii["rows"][-1][0] == "8800^2"
    assert xxiii["rows"][-1][-1] == 24

    migrator = F.migrate_one_extract(REPO_ROOT, extract, index=None, aliases={})
    migrator.finalize()
    observations = migrator.result.observations.values()
    table_rows = [obs for obs in observations if "::rows:" in obs.observation_id]
    assert len(table_rows) == 54
    assert all(
        obs.identity.quantity.is_unknown and obs.value.kind is ValueKind.UNAVAILABLE
        for obs in table_rows
    )
    activities = [
        obs
        for obs in observations
        if obs.identity.quantity.is_value
        and obs.identity.quantity.value is Quantity.ACTIVITY
    ]
    assert len(activities) == 2
    assert all(obs.admission.status is AdmissionStatus.ADMITTED for obs in activities)
    assert migrator.result.validation is not None
    activity_ids = {
        "kor-1967-thesis-sulphur-oxides-slags::"
        "kor_1967_table_xxiv_cas_sat_lime_activities::T=1773:"
        f"{suffix}"
        for suffix in ("h=496a7a098edd", "h=b5bde09ebf68")
    }
    migrated_activity_ids = {obs.observation_id for obs in activities}
    assert migrated_activity_ids == activity_ids
    expected = set()
    assert {
        (issue.path, issue.reason, issue.detail)
        for issue in migrator.result.validation.hard_issues
    } == expected


def test_identity_complete_compilation_cells_are_admitted_at_source_level() -> None:
    migrator = Migrator()
    source = "data/literature/compilations/janaf/tables/O-029.yaml"
    point = F.observation(
        "compiled-point",
        "compiled-work",
        F.o2_identity(),
        "0",
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
    )
    migrator._add_observation(point, source)
    assert (
        migrator.result.observations["compiled-point"].admission.status
        is AdmissionStatus.ADMITTED
    )
    assert (
        migrator.result.observations["compiled-point"].evidence.class_.value
        is EvidenceClass.COMPILATION_ASSESSED
    )
    assert (
        migrator.result.observations["compiled-point"].admission.decided_by.evidence
        == point.locator
    )

    series_identity = replace(
        F.o2_identity(),
        temperature_K=State.unknown("temperature is carried by the series T coordinate"),
    )
    series = replace(
        F.observation(
            "compiled-series",
            "compiled-work",
            series_identity,
            "0",
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            admission=AdmissionStatus.PENDING,
        ),
        value=Value(
            ValueKind.SERIES,
            series=((Decimal("298.15"), Decimal("0")),),
        ),
        point_conditions=None,
    )
    migrator._add_observation(series, source)
    assert (
        migrator.result.observations["compiled-series"].admission.status
        is AdmissionStatus.ADMITTED
    )

    incomplete = replace(
        point,
        observation_id="compiled-incomplete",
        identity=replace(
            point.identity,
            formation_elements=State.unknown("reference phase not printed"),
        ),
    )
    migrator._add_observation(incomplete, source)
    assert (
        migrator.result.observations["compiled-incomplete"].admission.status
        is AdmissionStatus.PENDING
    )

    outside_compilation = replace(point, observation_id="extract-point")
    migrator._add_observation(
        outside_compilation, "data/literature/extracts/fixture.yaml"
    )
    assert (
        migrator.result.observations["extract-point"].admission.status
        is AdmissionStatus.PENDING
    )


def test_module_form_is_not_a_silent_success(tmp_path: Path) -> None:
    """python -m simulator.battery.migrate must actually run the lift.

    The unguarded module used to import and exit 0 with empty stdout, which
    made ``git status`` after a no-op look like a current store.
    """

    root = _write_min_tree(tmp_path)
    module = _run_migrate_cli(
        [
            sys.executable,
            "-m",
            "simulator.battery.migrate",
            "--dry-run",
            "--root",
            str(root),
        ]
    )
    script = _run_migrate_cli(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "battery_migrate.py"),
            "--dry-run",
            "--root",
            str(root),
        ]
    )
    assert "rows_in=" in module.stdout, (
        "module form must run the lift (or fail loud); "
        f"stdout={module.stdout!r} stderr={module.stderr!r} rc={module.returncode}"
    )
    assert module.stdout == script.stdout
    assert module.returncode == script.returncode
    assert not (root / "data" / "literature" / "observations-v2").exists()
    assert not (root / "data" / "literature" / "works").exists()


def test_citation_hash_nfc_and_whitespace() -> None:
    a = "Cafe\u0301  source"
    b = "Caf\u00e9   source"
    assert unicodedata.normalize("NFC", a) != a
    assert citation_hash(a) == citation_hash(b)
    assert citation_hash("exactly this") == hashlib.sha256(
        unicodedata.normalize("NFC", "exactly this").encode("utf-8")
    ).hexdigest()
    # Exact original is not hashed; extra inner space collapses.
    assert citation_hash("a  b") == citation_hash("a b")
    assert citation_hash("a b") != citation_hash("ab")


def test_h12_costa_2015_reviewed_alias_collapses_three_ids() -> None:
    from simulator.battery.migrate import REVIEWED_ALIASES

    sources = [
        (
            "costa-jacobson-2015",
            "Costa, G. C. C. & Jacobson, N. S. (2015), Vaporization Studies of Olivine via Knudsen Effusion Mass Spectrometry, NASA NTRS 20150002321",
        ),
        (
            "kems-007-costa-2015",
            'Costa, G. C. C. & Jacobson, N. S. (2015), "Vaporization Studies of Olivine via Knudsen Effusion Mass Spectrometry", NASA NTRS 20150002321',
        ),
        (
            "REF-016",
            "Costa & Jacobson (2015), Vaporization Studies of Olivine via Knudsen Effusion Mass Spectrometry, NASA NTRS 20150002321",
        ),
    ]
    without = {
        work_id_for(citation=c, doi=None, source_id=s, aliases={})[0] for s, c in sources
    }
    assert len(without) == 3
    with_alias = {
        work_id_for(citation=c, doi=None, source_id=s, aliases=REVIEWED_ALIASES)[0]
        for s, c in sources
    }
    assert len(with_alias) == 1
    steurer_85, _ = work_id_for(
        citation="Lunar Oxygen Production by Vapor Phase Pyrolysis",
        doi=None,
        source_id="steurer-1985",
        aliases=REVIEWED_ALIASES,
    )
    steurer_92, _ = work_id_for(
        citation="Vapor Phase Pyrolysis",
        doi=None,
        source_id="steurer-1992",
        aliases=REVIEWED_ALIASES,
    )
    assert steurer_85 != steurer_92


def test_costa_2015_fo93fa7_composition_reaches_migrated_observations(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-007-costa-2015.yaml")
    expected = {
        "MgO": Decimal("0.62"),
        "FeO": Decimal("0.046666666667"),
        "SiO2": Decimal("0.333333333333"),
    }
    identity_rows = {
        "costa_2015_fe_partial_pressure_ir_digitized",
        "costa_2015_fe_partial_pressure_mo_digitized",
        "costa_2015_fe_vaporization_coefficient_alpha_digitized",
        "costa_2015_mg_partial_pressure_ir_digitized",
        "costa_2015_mg_partial_pressure_mo_digitized",
    }
    mapped = [
        observation
        for observation in result.observations.values()
        if any(f"::{row_id}::" in observation.observation_id for row_id in identity_rows)
    ]
    assert len(mapped) == 23
    for observation in mapped:
        composition = observation.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.basis == "normalized_mole_fraction_from_published_Fo93Fa7"
        assert composition.value.amount_basis.value == "mole_fraction"
        assert dict(composition.value.components) == expected
        assert observation.identity.species.phase.is_value
        assert observation.identity.species.phase.value is Phase.G
        assert observation.identity.temperature_K.is_value
        conditions = observation.point_conditions
        assert conditions is not None
        temperature = conditions["temperature_K"]
        assert temperature.state.is_value
        assert temperature.state.value == observation.identity.temperature_K.value
        assert temperature.inference is None
        located_composition = conditions["composition"]
        assert located_composition.state.is_value
        assert located_composition.state.value == composition.value
        assert located_composition.locator.page == 1
        assert located_composition.locator.pdf_page_index == 0

    first_digitized_point = next(
        observation
        for observation in mapped
        if observation.identity.temperature_K.value == Decimal("2014.83")
    )
    assert first_digitized_point.identity.temperature_K.value == Decimal("2014.83")
    assert first_digitized_point.point_conditions["temperature_K"].state.value == Decimal(
        "2014.83"
    )

    measured_points = [
        observation
        for observation in result.observations.values()
        if observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
    ]
    assert len(measured_points) == 109
    assert all(
        observation.point_conditions is not None
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].state.value
        == observation.identity.temperature_K.value
        for observation in measured_points
    )

    assert sum("costa_2015_mg_partial_pressure_" in row.observation_id for row in mapped) == 9
    fe_rows = [
        row for row in result.observations.values()
        if "costa_2015_fe_partial_pressure_re_piacente_comparator" in row.observation_id
    ]
    assert len(fe_rows) == 10
    assert all(
        row.identity.composition is not None
        and row.identity.composition.is_unknown
        and row.identity.composition.reason == "no composition mapped from source"
        for row in fe_rows
    )

    mg_rows = [
        row for row in result.observations.values()
        if "costa_2015_mg_partial_pressure_re_piacente_comparator" in row.observation_id
    ]
    assert len(mg_rows) == 20
    # Piacente p. 289 prints 10% fayalite. Fo90Fa10 gives 1.8 MgO,
    # 0.2 FeO and 1 SiO2 per formula unit under the mol% assumption.
    for row in mg_rows:
        composition = row.identity.composition
        assert composition.is_value
        assert composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert composition.value.amount_basis.value == "mole_fraction"
        assert dict(composition.value.components) == {
            "MgO": Decimal("0.60"),
            "FeO": Decimal("0.066666666667"),
            "SiO2": Decimal("0.333333333333"),
        }
        assert row.point_conditions["composition"].state.value == composition.value
        assert any(
            notice.kind is NoticeKind.SOURCE_DISAGREEMENT
            and "Assume mol%" in notice.reason
            and "Solid olivine starting charge" in notice.reason
            for notice in row.notices
        )

    closed_cell_pressure_rows = [
        observation
        for observation in result.observations.values()
        if any(
            f"::{row_id}::" in observation.observation_id
            for row_id in {
                "costa_2015_fe_partial_pressure_ir_digitized",
                "costa_2015_fe_partial_pressure_mo_digitized",
                "costa_2015_mg_partial_pressure_ir_digitized",
                "costa_2015_mg_partial_pressure_mo_digitized",
            }
        )
    ]
    assert len(closed_cell_pressure_rows) == 18
    assert all(observation.identity.fO2_Pa.is_unknown for observation in closed_cell_pressure_rows)
    assert all(
        observation.identity.total_pressure_Pa.is_unknown
        and observation.identity.total_pressure_Pa.reason == "in_cell_total_pressure_not_derivable"
        for observation in closed_cell_pressure_rows
    )

    ion_current_rows = [
        observation
        for observation in result.observations.values()
        if any(
            f"::{row_id}::" in observation.observation_id
            for row_id in {
                "costa_2015_fe_time_equilibrium_mo_1669",
                "costa_2015_fe_time_equilibrium_ir_1851",
                "costa_2015_fe_siO_ion_intensity_ratio_digitized",
                "costa_2015_mg_time_equilibrium_mo_1669",
                "costa_2015_mg_time_equilibrium_ir_1851",
                "costa_2015_mg_siO_ion_intensity_ratio_digitized",
            }
        )
    ]
    assert len(ion_current_rows) == 56
    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.G
        for observation in ion_current_rows
    )

    placeholders = {
        "costa_2015_fe_olivine_kems_alpha_multicell",
        "costa_2015_fe_olivine_class_and_motzfeldt_absence_b1",
        "costa_2015_sio_olivine_kems_alpha_multicell",
        "costa_2015_sio_olivine_class_and_motzfeldt_absence_b1",
    }
    for row_id in placeholders:
        observation = next(
            item
            for item in result.observations.values()
            if item.observation_id.endswith(f"::{row_id}")
        )
        assert quantity_token(observation.identity) is Quantity.EVAPORATION_COEFFICIENT_ALPHA
        assert observation.value.kind is ValueKind.UNAVAILABLE
        assert observation.value.unavailable_reason == "figure_not_digitized"
        assert observation.value.point is None
        assert observation.value.series is None
        assert observation.admission.status is AdmissionStatus.REJECTED
        assert observation.evidence.class_.is_value
        assert observation.evidence.class_.value is EvidenceClass.FIGURE_ONLY
        assert observation.identity.species.phase.is_value
        assert observation.identity.species.phase.value is Phase.G
        assert observation.identity.temperature_K.is_unknown
        assert observation.identity.composition is not None
        assert observation.identity.composition.is_value
        assert dict(observation.identity.composition.value.components) == expected


def test_costa_pressure_rows_from_real_extract_resolve_solid_sample_notice(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-007-costa-2015.yaml")
    pressure_record_ids = {
        "costa_2015_fe_partial_pressure_ir_digitized",
        "costa_2015_fe_partial_pressure_mo_digitized",
        "costa_2015_mg_partial_pressure_ir_digitized",
        "costa_2015_mg_partial_pressure_mo_digitized",
    }
    pressure_rows = [
        observation
        for observation in result.observations.values()
        if any(
            f"::{record_id}::" in observation.observation_id
            for record_id in pressure_record_ids
        )
    ]

    assert len(pressure_rows) == 18
    for observation in pressure_rows:
        measured_form = (observation.provenance or {}).get(
            "measured_condensed_form"
        )
        assert measured_form["state"] == "crystalline"
        experiment = result.experiments[observation.experiment_id]
        notice = liquid_model_subsolidus_sample_notice(
            observation.identity,
            engine=Engine.INTERNAL_ANALYTICAL,
            experiment=experiment,
            measured_condensed_form=measured_form,
            measured_sample_phase=(observation.provenance or {}).get(
                "measured_sample_phase"
            ),
            origin=observation.observation_id,
        )
        assert notice is not None
        assert notice.reason == "liquid_model_vs_subsolidus_sample"


def test_doi_canonicalisation_and_alias_registry() -> None:
    assert canonicalize_doi("https://doi.org/10.1063/1.555991") == "10.1063/1.555991"
    assert canonicalize_doi("DOI: 10.1063/1.555991") == "10.1063/1.555991"
    assert canonicalize_doi("10.1063/1.555991") == "10.1063/1.555991"
    aliases = {"old-id": "10.1234/x", "10.1234/x": "10.1234/x"}
    work_id, doi = work_id_for(
        citation="Anything",
        doi="https://dx.doi.org/10.1234/X",
        source_id="old-id",
        aliases=aliases,
    )
    assert work_id == "10.1234/x"
    assert doi == "10.1234/x"
    hashed, missing = work_id_for(
        citation="No DOI here",
        doi=None,
        source_id="other",
        aliases={},
    )
    assert missing is None
    assert hashed == citation_hash("No DOI here")


def test_unknown_rail_spelling_raises() -> None:
    from simulator.battery.migrate import RAIL_MAP

    assert canonicalize_rail("melt activities") is Rail.MELT_ACTIVITY
    assert canonicalize_rail("SiO_evolution") is Rail.SIO_EVOLUTION
    assert canonicalize_rail("integrated_bench") is Rail.PYROLYSIS_YIELD
    assert RAIL_MAP.get("vapour") is Rail.VAPOUR
    assert canonicalize_rail("vapour") is Rail.VAPOUR
    with pytest.raises(UnknownRailSpellingError):
        canonicalize_rail("gibbs_thermochemistry")


def test_j05_vapour_spec_spelling_is_in_rail_map() -> None:
    from simulator.battery.migrate import RAIL_MAP

    assert "vapour" in RAIL_MAP
    assert RAIL_MAP["vapour"] is Rail.VAPOUR
    assert canonicalize_rail("vapour") is Rail.VAPOUR


def test_h11_missing_extraction_date_is_unspecified(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["extraction"].pop("date", None)
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    decided = obs.admission.decided_by
    assert decided is not None
    assert decided.date != "1970-01-01"
    assert decided.date in {"unspecified", "unknown"}


def test_h10_migrate_has_no_validation_bypass() -> None:
    import inspect

    assert "validate" not in inspect.signature(migrate).parameters
    assert "validate" not in inspect.signature(Migrator.run).parameters
    assert "validate" not in inspect.signature(Migrator.finalize).parameters


def test_h06_ledger_unknown_rail_spelling_raises(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "points": [
                    {
                        "key": "gibbs-rail-probe",
                        "source_id": "janaf",
                        "species": "Na",
                        "comparison_quantity": "delta_fG",
                        "temperature_K": 298.15,
                        "table_kJ_mol": 0.0,
                        "rail": "gibbs_thermochemistry",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(UnknownRailSpellingError):
        migrate(root, write=False)


def test_g13_unknown_rail_spelling_raises_during_migrate(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["rail"] = "gibbs_thermochemistry"
    root = _write_min_tree(tmp_path, extract)
    with pytest.raises(UnknownRailSpellingError):
        migrate(root, write=False)


def _write_janaf_table_compilation(
    root: Path,
    *,
    doc_rail: str | None = None,
    table_rail: str | None = None,
    row_rail: str | None = None,
) -> Path:
    dest = root / "data" / "literature" / "compilations" / "janaf-fixture"
    dest.mkdir(parents=True, exist_ok=True)
    row: dict = {
        "temperature": {"value": 298.15},
        "formation_gibbs_energy": {"value": 0.0},
        "log10_formation_equilibrium_constant": {"value": 0.0},
    }
    if row_rail is not None:
        row["rail"] = row_rail
    table: dict = {
        "table_id": "Na-001",
        "index_entry": {"formula": "Na", "state": "g"},
        "standard_state_as_published": "p° = 0.1 MPa",
        "values": [row],
    }
    if table_rail is not None:
        table["rail"] = table_rail
    doc: dict = {
        "schema_version": "literature_compilation.v1",
        "source_id": "janaf-fixture",
        "source": {"citation": "JANAF fixture"},
        "table": table,
    }
    if doc_rail is not None:
        doc["rail"] = doc_rail
    (dest / "Na-001.yaml").write_text(
        yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
    )
    return root


def test_j03_compilation_document_unknown_rail_raises(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _write_janaf_table_compilation(root, doc_rail="gibbs_thermochemistry")
    with pytest.raises(UnknownRailSpellingError):
        migrate(root, write=False)


def test_j03_compilation_table_unknown_rail_raises(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _write_janaf_table_compilation(root, table_rail="gibbs_thermochemistry")
    with pytest.raises(UnknownRailSpellingError):
        migrate(root, write=False)


def test_j03_compilation_nested_row_unknown_rail_still_raises(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _write_janaf_table_compilation(root, row_rail="gibbs_thermochemistry")
    with pytest.raises(UnknownRailSpellingError):
        migrate(root, write=False)


def test_j04_named_source_fallthrough_includes_unmapped_token(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "points": [
                    {
                        "key": "named-source-fallthrough",
                        "source_id": "janaf",
                        "species": "Na",
                        "comparison_quantity": "delta_fG",
                        "temperature_K": 298.15,
                        "table_kJ_mol": 0.0,
                        "method_class": "independent_tabulation",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["named-source-fallthrough"]
    from simulator.battery.enums import EvidenceClass

    assert obs.evidence.class_.is_value
    assert obs.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED
    assert obs.evidence.original_method_class == "independent_tabulation"


def test_series_explosion_keeps_conversion_trail(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    result = migrate(root, write=True)
    points = [
        o
        for o in result.observations.values()
        if o.observation_id.startswith("fixture-source::na_psat")
    ]
    assert len(points) == 2
    values = sorted(p.value.point for p in points)
    assert values[0] == atm_to_pa("1")
    assert values[1] == atm_to_pa("2")
    assert all(
        p.derivation is not None and "atm_to_Pa" in p.derivation.relation
        for p in points
    )
    assert all(p.derivation.output_unit == "Pa" for p in points)


def test_near_complete_phase_sample_composition_round_trips_as_value(
    tmp_path: Path,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "partial-phase",
            "sample": {
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": {
                            "basis": "oxide_weight_percent_as_published",
                            "amount_basis": "mass_percent",
                            "components": [["SiO2", "70"], ["MgO", "27.55"]],
                        },
                    },
                    "locator": {"table": "1", "row": "4"},
                }
            },
        }
    ]
    extract["species"] = {
        "SiO2": {
            "observations": [
                {
                    "observation_id": "partial-phase-silica",
                    "experiment": "partial-phase",
                    "type": "composition_series",
                    "units": "wt_percent",
                    "phase": "melt",
                    "values": {
                        "quantity": "equilibrium_phase_composition",
                        "formula": "SiO2",
                        "phase_label": "melt",
                        "basis": "wt_percent",
                        "component_amount": "70",
                        "admission_status": "admitted",
                    },
                }
            ]
        }
    }

    root = _write_min_tree(tmp_path, extract)
    migrate(root, write=True)
    _works, _experiments, observations = load_migrated_store(root)

    composition = observations[
        "fixture-source::partial-phase-silica"
    ].identity.composition
    assert composition is not None
    # The source assay is 70.00 + 27.55 = 97.55 wt%, above b-704's 95 wt% floor.
    assert composition.is_value

    for case, initial_row in (
        (
            "flagged-initial-charge",
            {
                "T_C": 0,
                "T_C_is_initial_composition": True,
                "SiO2_wt_pct": 70,
                "MgO_wt_pct": 27.55,
                "component_amount": 70,
            },
        ),
        (
            "zero-loss-initial-charge",
            {
                "T_C": 0,
                "mass_loss_pct": 0,
                "SiO2_wt_pct": 70,
                "MgO_wt_pct": 27.55,
                "component_amount": 70,
            },
        ),
    ):
        initial_extract = _scalar_extract(
            quantity="equilibrium_phase_composition",
            units="wt percent",
            obs_type="composition_series",
            values={
                "quantity": "equilibrium_phase_composition",
                "method_class": "measured_direct",
                "admission_status": "admitted",
                "phase_label": "melt",
                "basis": "wt_percent",
                "points": [initial_row, {"T_C": 1300, "component_amount": 70}],
            },
        )
        initial_extract["species"]["Na"]["observations"][0]["observation_id"] = case
        initial_root = _write_min_tree(tmp_path / case, initial_extract)
        migrate(initial_root, write=True)
        _works, initial_experiments, initial_observations = load_migrated_store(
            initial_root
        )

        migrated_rows = [
            observation
            for observation_id, observation in initial_observations.items()
            if observation_id.startswith(f"fixture-source::{case}")
        ]
        assert migrated_rows
        assert any(
            observation.identity.composition is not None
            and observation.identity.composition.is_value
            for observation in migrated_rows
        )
        experiment = initial_experiments[migrated_rows[0].experiment_id]
        assert experiment.sample.initial_composition is not None
        assert experiment.sample.initial_composition.state.is_value


def test_series_explosion_keeps_parent_confidence_level(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["uncertainty"] = {
        "note": "Table I standard deviation",
        "confidence_level": "one_sigma",
    }
    for point in row["values"]["series"]:
        point["sigma"] = 0.1

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    points = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith("fixture-source::na_psat")
    ]

    assert len(points) == 2
    assert all(
        observation.uncertainty.verbatim["confidence_level"] == "one_sigma"
        for observation in points
    )


@pytest.mark.parametrize("phase", ["", "not_a_phase", "condensed_solid"])
def test_pressure_phase_provenance_matches_resulting_phase(
    tmp_path: Path, phase: str
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["phase"] = phase
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    points = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith("fixture-source::na_psat")
    ]

    assert len(points) == 2
    assert all(
        "species.phase=gas"
        not in (point.derivation.relation if point.derivation else "")
        for point in points
    )
    if phase == "condensed_solid":
        assert all(point.identity.species.phase.value is Phase.CR for point in points)
    else:
        assert all(point.identity.species.phase.is_unknown for point in points)


def test_series_row_point_conditions_preserve_pressure_interval(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["values"]["series"][0][
        "point_conditions"
    ] = {
        "total_pressure_Pa": {
            "state": {
                "tag": "value",
                "value": {
                    "kind": "interval",
                    "interval_low": "10",
                    "interval_high": "20",
                },
            }
        }
    }
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
        and observation.identity.temperature_K.value == as_decimal("1200")
    )
    pressure = point.point_conditions["total_pressure_Pa"]
    assert pressure.state.is_value
    assert pressure.state.value.kind is ValueKind.INTERVAL
    assert pressure.state.value.interval_low == as_decimal("10")
    assert pressure.state.value.interval_high == as_decimal("20")


def test_non_phase_row_point_pressure_is_identity_and_overrides_parent_default(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["type"] = "gibbs_table"
    row["phase"] = "liquid"
    row["units"] = "kJ/mol"
    row["values"].pop("series")
    row["values"].update(
        quantity="partial_molar_enthalpy",
        points=[
            {
                "T_K": 1200,
                "partial_molar_enthalpy_as_printed": {
                    "value": "-4",
                    "units": "kJ/mol",
                    "as_printed": "-4 kJ/mol",
                },
                "point_conditions": {
                    "total_pressure_Pa": {
                        "state": {
                            "tag": "value",
                            "value": {"kind": "point", "point": "80000"},
                        },
                        "locator": {"table": "I", "page": 3},
                    }
                },
            }
        ],
        composition_wt_pct={"Na2O": 50, "SiO2": 50},
    )
    row["point_conditions"] = {
        "total_pressure_Pa": {
            "state": {"tag": "value", "value": "100000"},
            "locator": {"table": "I", "page": 2},
        }
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.total_pressure_Pa == State.of(as_decimal("80000"))
    assert observation.point_conditions["total_pressure_Pa"].locator.page == 3


def test_non_phase_row_parent_only_pressure_remains_default(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["type"] = "gibbs_table"
    row["phase"] = "liquid"
    row["units"] = "kJ/mol"
    row["values"].pop("series")
    row["values"].update(
        quantity="partial_molar_enthalpy",
        points=[
            {
                "T_K": 1200,
                "partial_molar_enthalpy_as_printed": {
                    "value": "-4",
                    "units": "kJ/mol",
                    "as_printed": "-4 kJ/mol",
                },
            }
        ],
        composition_wt_pct={"Na2O": 50, "SiO2": 50},
    )
    row["values"]["point_conditions"] = {
        "total_pressure_Pa": {
            "state": {"tag": "value", "value": "90000"},
            "locator": {"table": "I", "page": 2},
        }
    }
    row["point_conditions"] = {
        "total_pressure_Pa": {
            "state": {"tag": "value", "value": "100000"},
            "locator": {"table": "I", "page": 1},
        }
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.total_pressure_Pa.is_unknown
    assert observation.point_conditions["total_pressure_Pa"].locator.page == 1


def test_non_phase_scalar_point_pressure_is_identity(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series")
    row["values"].update(
        quantity="partial_molar_enthalpy",
        T_K=1200,
        composition_wt_pct={"Na2O": 50, "SiO2": 50},
        partial_molar_enthalpy_as_printed={
            "value": "-4",
            "units": "kJ/mol",
            "as_printed": "-4 kJ/mol",
        },
    )
    row["values"]["point_conditions"] = {
        "total_pressure_Pa": {
            "state": {"tag": "value", "value": "80000"},
            "locator": {"table": "I", "page": 3},
        }
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.total_pressure_Pa == State.of(as_decimal("80000"))


def test_simeonov_gamma_printed_uncompared_pressure_is_identity(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "simeonov-sano-1985-na-bearing-mno-activities.yaml"
    )
    observation = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.endswith(
            "::simeonov_sano_1985_gamma_mn_carbon_saturated_iron"
        )
    )

    assert observation.identity.total_pressure_Pa == State.of(Decimal("101325"))


def test_non_phase_uncompared_explicit_unknown_pressure_stays_unknown(
    tmp_path: Path,
) -> None:
    extract_path = (
        REPO_ROOT
        / "data"
        / "literature"
        / "extracts"
        / "simeonov-sano-1985-na-bearing-mno-activities.yaml"
    )
    extract = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    gamma = next(
        observation
        for observation in extract["species"]["Mn"]["observations"]
        if observation["observation_id"]
        == "simeonov_sano_1985_gamma_mn_carbon_saturated_iron"
    )
    gamma["point_conditions"]["total_pressure_Pa"]["state"] = {
        "tag": "unknown",
        "reason": "pressure not stated for this run",
    }
    result = _migrate_real_extract(
        tmp_path,
        "simeonov-sano-1985-na-bearing-mno-activities.yaml",
        extract_doc=extract,
    )
    observation = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.endswith(
            "::simeonov_sano_1985_gamma_mn_carbon_saturated_iron"
        )
    )

    assert observation.identity.total_pressure_Pa == State.unknown(
        "pressure not stated for this run"
    )


def test_missing_admission_status_defaults_with_notice_even_when_class_unknown(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["values"].pop("admission_status")
    extract["species"]["Na"]["observations"][0]["values"].pop("method_class")
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert obs.admission.status is AdmissionStatus.ADMITTED
    admission_notice = next(
        notice
        for notice in obs.notices
        if notice.kind is NoticeKind.ADMISSION_DEFAULTED
    )
    assert "not a reviewer decision" in admission_notice.reason
    assert admission_notice.origin == obs.observation_id
    assert obs.evidence.class_.tag is StateTag.UNKNOWN
    # Phase was stated as gas — that is a lift, not a default.
    assert obs.identity.species.phase.is_value
    assert obs.identity.species.phase.value is Phase.G


def test_to_plain_state_serialization_omits_absent_keys() -> None:
    from simulator.battery.records import State

    unknown_bytes = json.dumps(
        to_plain(State.unknown("not recorded")),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    value_bytes = json.dumps(
        to_plain(State.of("fixture")),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()

    assert unknown_bytes == b'{"reason":"not recorded","tag":"unknown"}'
    assert value_bytes == b'{"tag":"value","value":"fixture"}'


def test_polymorph_rejection_kind_round_trips_and_loads_legacy_states() -> None:
    from simulator.battery.migrate import _species_from_plain
    from simulator.battery.records import Species, State

    rejected = Species(
        "MgO",
        State.of(Phase.CR),
        State.unknown(
            "unrecognised polymorph 'not-a-form' is not a closed Polymorph token",
            rejection_kind=PolymorphRejectionKind.UNRECOGNISED,
        ),
    )
    payload = to_plain(rejected)
    assert payload["polymorph"]["rejection_kind"] == "unrecognised"
    assert _species_from_plain(payload) == rejected

    for reason, expected in (
        ("source does not state polymorph", PolymorphRejectionKind.OMITTED),
        (
            "unrecognised polymorph 'not-a-form' is not a closed Polymorph token",
            PolymorphRejectionKind.UNRECOGNISED,
        ),
        (
            "polymorph clinoenstatite does not denote formula MgO",
            PolymorphRejectionKind.CONTRADICTS_FORMULA,
        ),
    ):
        legacy = {
            "formula": "MgO",
            "phase": {"tag": "value", "value": "cr"},
            "polymorph": {"tag": "unknown", "reason": reason},
        }
        assert _species_from_plain(legacy).polymorph.rejection_kind is expected


@pytest.mark.parametrize(
    ("value_payload", "expected_status"),
    [
        ({"kind": "point", "point": "0"}, AdmissionStatus.ADMITTED),
        ({"kind": "series", "series": [["1", "0"]]}, AdmissionStatus.ADMITTED),
        ({"kind": "bound", "bound_operator": "<", "bound_value": "0"}, AdmissionStatus.ADMITTED),
        ({"kind": "interval", "interval_low": "0", "interval_high": "1"}, AdmissionStatus.ADMITTED),
        ({"kind": "relative_series", "relative_series": [["1", "0"]], "relative_normalization": "initial"}, AdmissionStatus.ADMITTED),
        ({"kind": "ordering", "ordering": ["a", "b"]}, AdmissionStatus.PENDING),
        ({"kind": "categorical", "categorical": "present"}, AdmissionStatus.PENDING),
        ({"kind": "expression", "expression_text": "x"}, AdmissionStatus.PENDING),
        ({"kind": "unavailable", "unavailable_reason": "not reported"}, AdmissionStatus.PENDING),
    ],
)
def test_numeric_value_kind_plain_admission_pin(
    tmp_path: Path,
    value_payload: dict[str, object],
    expected_status: AdmissionStatus,
) -> None:
    observation = next(iter(migrate(_write_min_tree(tmp_path), write=False).observations.values()))
    payload = to_plain(observation)
    payload["value"] = value_payload
    payload["admission"] = {"status": "pending"}

    decoded = observation_from_plain(payload)

    assert decoded.value.kind.value == value_payload["kind"]
    assert to_plain(decoded)["value"] == {**value_payload, "approximate": False}
    assert decoded.admission.status is expected_status
    assert any(notice.kind is NoticeKind.ADMISSION_DEFAULTED for notice in decoded.notices) is (
        expected_status is AdmissionStatus.ADMITTED
    )


def test_observation_plain_round_trip_preserves_production_payload() -> None:
    observation = F.observation(
        "perf-c-round-trip",
        "perf-c-experiment",
        F.psat_identity("SiO2"),
        Decimal("-250.125"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="perf-c-source",
    )
    payload = to_plain(observation)

    assert to_plain(observation_from_plain(payload)) == payload


def test_observation_plain_identity_refusal_precedes_malformed_value() -> None:
    observation = F.observation(
        "perf-c-exception-order",
        "perf-c-experiment",
        F.psat_identity("SiO2"),
        Decimal("-250.125"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="perf-c-source",
    )
    payload = to_plain(observation)
    payload["identity"]["quantity"] = {"tag": "bad-state-tag", "value": "bad"}
    payload["value"] = {"kind": "bad-value-kind"}

    with pytest.raises(ValueError) as error:
        observation_from_plain(payload)

    assert str(error.value) == "'bad-state-tag' is not a valid StateTag"


def test_missing_admission_status_keeps_unmeasured_row_pending(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    values = extract["species"]["Na"]["observations"][0]["values"]
    values.pop("admission_status")
    values.pop("series")
    values["method_class"] = "figure_only"
    root = _write_min_tree(tmp_path, extract)

    observation = next(iter(migrate(root, write=False).observations.values()))

    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert observation.admission.status is AdmissionStatus.PENDING
    assert not any(
        notice.kind is NoticeKind.ADMISSION_DEFAULTED
        for notice in observation.notices
    )


@pytest.mark.parametrize(
    ("source_status", "expected_status", "defaulted"),
    [
        ("pending", AdmissionStatus.ADMITTED, True),
        ("pending_validation", AdmissionStatus.ADMITTED, True),
        ("figure_only", AdmissionStatus.ADMITTED, False),
        ("model_output_not_measurement", AdmissionStatus.ADMITTED, False),
        (
            "rejected_model_output_not_measurement",
            AdmissionStatus.REJECTED,
            False,
        ),
        ("admitted", AdmissionStatus.ADMITTED, False),
    ],
)
def test_source_admission_default_scope(
    tmp_path: Path,
    source_status: str,
    expected_status: AdmissionStatus,
    defaulted: bool,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["values"][
        "admission_status"
    ] = source_status
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))

    assert obs.admission.status is expected_status
    assert any(
        notice.kind is NoticeKind.ADMISSION_DEFAULTED for notice in obs.notices
    ) is defaulted


def _legacy_token_observation(
    tmp_path: Path,
    token: str,
    *,
    method_class: str | None | object = "KEEP",
    locator_figure: str | None = None,
    provenance: dict | None = None,
    drop_regime: bool = False,
):
    """One migrated fixture row whose admission_status is ``token``."""

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    values = row["values"]
    values.pop("series", None)
    values["admission_status"] = token
    if method_class is None:
        values.pop("method_class", None)
    elif method_class != "KEEP":
        values["method_class"] = method_class
    if drop_regime:
        row.pop("regime", None)
    if locator_figure is not None:
        row["locator"]["figure"] = locator_figure
    if provenance is not None:
        values["provenance"] = provenance
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    assert len(result.observations) == 1
    return next(iter(result.observations.values()))


def _legacy_notice(observation, token: str):
    matches = [
        notice
        for notice in observation.notices
        if notice.kind is NoticeKind.ADMISSION_FROM_LEGACY_TOKEN
        and notice.reason == f"admission_from_legacy_token:{token}"
    ]
    assert len(matches) == 1
    return matches[0]


def test_legacy_admission_evidence_labels_are_admitted(tmp_path: Path) -> None:
    """Class (a): evidence labels are admitted; an existing class is kept."""

    missing = _legacy_token_observation(
        tmp_path / "figure-missing",
        "figure_only",
        method_class=None,
        drop_regime=True,
        locator_figure="7 caption",
        provenance={"digitized_from_figure": True, "reader": "kept"},
    )
    assert missing.admission.status is AdmissionStatus.ADMITTED
    assert missing.admission.reason == "admission_from_legacy_token:figure_only"
    assert missing.admission.decided_by is None
    assert missing.evidence.class_.is_value
    assert missing.evidence.class_.value is EvidenceClass.FIGURE_ONLY
    assert missing.locator is not None and missing.locator.figure == "7 caption"
    assert missing.provenance is not None
    assert missing.provenance["digitized_from_figure"] is True
    assert missing.provenance["reader"] == "kept"
    notice = _legacy_notice(missing, "figure_only")
    assert notice.affected_quantities
    assert not any(
        item.kind is NoticeKind.ADMISSION_DEFAULTED for item in missing.notices
    )

    kept = _legacy_token_observation(
        tmp_path / "figure-kept",
        "figure_only",
        method_class="measured_direct",
    )
    assert kept.admission.status is AdmissionStatus.ADMITTED
    assert kept.admission.reason == "admission_from_legacy_token:figure_only"
    assert kept.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    assert kept.evidence.original_method_class == "measured_direct"
    _legacy_notice(kept, "figure_only")

    quoted = _legacy_token_observation(
        tmp_path / "quoted",
        "quoted_attributed",
        method_class="measured_direct",
    )
    assert quoted.admission.status is AdmissionStatus.ADMITTED
    assert quoted.admission.reason == "admission_from_legacy_token:quoted_attributed"
    assert quoted.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    assert quoted.evidence.original_method_class == "measured_direct"
    _legacy_notice(quoted, "quoted_attributed")

    model = _legacy_token_observation(
        tmp_path / "model",
        "model_output_not_measurement",
        method_class="quoted_attributed",
    )
    assert model.admission.status is AdmissionStatus.ADMITTED
    assert (
        model.admission.reason
        == "admission_from_legacy_token:model_output_not_measurement"
    )
    assert model.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    assert model.evidence.original_method_class == "quoted_attributed"
    assert model.evidence.model is None
    _legacy_notice(model, "model_output_not_measurement")

    model_missing = _legacy_token_observation(
        tmp_path / "model-missing",
        "model_output_not_measurement",
        method_class=None,
        drop_regime=True,
    )
    assert model_missing.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert model_missing.evidence.model == "model_output_not_measurement"
    assert model_missing.admission.status is AdmissionStatus.ADMITTED


def test_legacy_admission_rejection_tokens_are_rejected(tmp_path: Path) -> None:
    """Class (b): explicit rejection tokens stay rejected and keep their reason."""

    tokens = (
        "rejected_no_figure_reading",
        "rejected_no_complete_figure_digitization",
        "rejected_model_output_not_measurement",
        "authors_rejected",
        "authors_rejected_in_favour_of_ion_intensity_ratio_method",
    )
    for token in tokens:
        observation = _legacy_token_observation(tmp_path / token, token)
        assert observation.admission.status is AdmissionStatus.REJECTED
        assert observation.admission.reason == f"source admission_status={token}"
        assert not any(
            notice.kind is NoticeKind.ADMISSION_FROM_LEGACY_TOKEN
            for notice in observation.notices
        )


def test_legacy_admission_holds_stay_pending(tmp_path: Path) -> None:
    """Class (c): parked rows and the named holds stay pending with their reason."""

    from simulator.battery.migrate import _yield_point_admission, admission_for
    from simulator.battery.records import Evidence

    for token in ("parked", "preserved_unscored"):
        observation = _legacy_token_observation(tmp_path / token, token)
        assert observation.admission.status is AdmissionStatus.PENDING
        assert observation.admission.reason == (
            f"source admission_status={token} is not a closed v2.1 token"
        )
        assert not any(
            notice.kind is NoticeKind.ADMISSION_FROM_LEGACY_TOKEN
            for notice in observation.notices
        )

    parent = admission_for(
        "figure_only",
        superseded_by=None,
        extraction={"worker": "pytest", "date": "2026-10-30"},
        locator=Locator(page=12, table="1"),
    )
    assert parent.status is AdmissionStatus.ADMITTED
    assert parent.reason == "admission_from_legacy_token:figure_only"
    evidence = Evidence(
        class_=State.of(EvidenceClass.MEASURED_DIRECT),
        original_method_class="measured_direct",
    )
    locator = Locator(page=12, table="1")
    extraction = {"worker": "pytest", "date": "2026-10-30"}
    initial = _yield_point_admission(
        item={"T_C_is_initial_composition": True, "test": "1"},
        parent_values={},
        evidence=evidence,
        locator=locator,
        extraction=extraction,
        t_is_point=True,
        parent_admission=parent,
    )
    assert initial.status is AdmissionStatus.PENDING
    assert (
        initial.reason
        == "initial composition is not a run-temperature mass-loss measurement"
    )
    for test_id in ("2b", "3"):
        disagreed = _yield_point_admission(
            item={"test": test_id},
            parent_values={
                "contradiction_vs_matchett_2006_table3": {"kept": "as_printed"}
            },
            evidence=evidence,
            locator=locator,
            extraction=extraction,
            t_is_point=True,
            parent_admission=parent,
        )
        assert disagreed.status is AdmissionStatus.PENDING
        assert "16.00/37.00" in disagreed.reason
        assert "0.16/0.37" in disagreed.reason


def test_unlisted_admission_token_falls_through(tmp_path: Path) -> None:
    """An unlisted non-closed token keeps the pre-existing pending fallthrough."""

    token = "qualitative_not_numeric"
    observation = _legacy_token_observation(tmp_path / token, token)
    assert observation.admission.status is AdmissionStatus.PENDING
    assert observation.admission.reason == (
        f"source admission_status={token} is not a closed v2.1 token"
    )
    assert observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    assert not any(
        notice.kind is NoticeKind.ADMISSION_FROM_LEGACY_TOKEN
        for notice in observation.notices
    )


def test_plain_pending_without_source_decision_defaults_and_adds_notice(
    tmp_path: Path,
) -> None:
    from simulator.battery.migrate import observation_from_plain

    result = migrate(_write_min_tree(tmp_path), write=False)
    observation = next(iter(result.observations.values()))
    payload = to_plain(observation)
    payload["admission"] = {"reason": "no observation admission_status mapped from source"}
    payload["notices"] = []

    decoded = observation_from_plain(payload)

    assert decoded.admission.status is AdmissionStatus.ADMITTED
    assert any(
        notice.kind is NoticeKind.ADMISSION_DEFAULTED for notice in decoded.notices
    )


def test_h07_write_outputs_prunes_stale_work_files(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    works_dir = root / "data" / "literature" / "works"
    stale = works_dir / "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef.yaml"
    stale.write_text(
        "schema_version: battery_work.v2.1\nwork:\n  citation: stale\n  source_ids: [stale]\n",
        encoding="utf-8",
    )
    aliases_path = works_dir / "ALIASES.yaml"
    doc = yaml.safe_load(aliases_path.read_text(encoding="utf-8"))
    doc["aliases"]["stale-source"] = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    aliases_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    migrate(root, write=True)
    assert not stale.is_file()
    aliases = yaml.safe_load(aliases_path.read_text(encoding="utf-8"))["aliases"]
    assert "stale-source" not in aliases


def test_row_conservation_and_idempotency(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    first = migrate(root, write=True)
    extract_rows = 1
    assert first.source_counts["data/literature/extracts/fixture-source.yaml"].rows_in == extract_rows
    assert first.source_counts["data/literature/extracts/fixture-source.yaml"].observations_out >= extract_rows
    first_bytes = {
        p.relative_to(root): p.read_bytes()
        for p in (root / "data").rglob("*")
        if p.is_file() and "extracts/fixture-source.yaml" not in p.as_posix()
    }
    migrate(root, write=True)
    second_bytes = {
        p.relative_to(root): p.read_bytes()
        for p in (root / "data").rglob("*")
        if p.is_file() and "extracts/fixture-source.yaml" not in p.as_posix()
    }
    assert first_bytes.keys() == second_bytes.keys()
    for key in first_bytes:
        assert first_bytes[key] == second_bytes[key], key
    original = (root / "data" / "literature" / "extracts" / "fixture-source.yaml").read_bytes()
    migrate(root, write=True)
    assert (root / "data" / "literature" / "extracts" / "fixture-source.yaml").read_bytes() == original
    assert (root / "data" / "literature" / "works" / "ALIASES.yaml").is_file()


def test_merge_located_mapping_order_is_hash_seed_stable() -> None:
    """b-549: set(old) | set(new) leaked PYTHONHASHSEED-dependent key order
    into serialized output (dump_yaml writes with sort_keys=False). The merge
    must be insertion-ordered: existing keys keep position, new keys append.
    Subprocesses are required — the hash seed is fixed at interpreter start.
    """

    probe = (
        "from simulator.battery.migrate import _merge_located_mapping\n"
        "from simulator.battery.records import Located, State\n"
        "old = {k: Located(State.of(k)) for k in ('alpha', 'beta', 'gamma')}\n"
        "new = {k: Located(State.of(k)) for k in ('delta', 'epsilon', 'zeta')}\n"
        "print(','.join(_merge_located_mapping(old, new).keys()))\n"
    )
    orders = set()
    for seed in ("0", "1", "2", "42"):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(REPO_ROOT)
        out = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout.strip()
        orders.add(out)
    assert orders == {"alpha,beta,gamma,delta,epsilon,zeta"}


def test_lineage_parents_from_source_never_invents_pointer() -> None:
    """b-549 / b-979: a printed string is prose, not a parent. Prefixing it
    would mint an id the source did not write, and storing it would dangle.
    """

    printed = "author geometric calculation from assumed cube dimensions"
    parents, prose = lineage_parents_from_source(
        {"derived_from": printed},
        {},
        "src",
        set(),
    )
    assert parents == ()
    assert prose == (printed,)

    parents, prose = lineage_parents_from_source(
        {"derived_from": ["local_a", "other::obs", "prose note", "src::local_b"]},
        {},
        "src",
        {"local_a", "local_b"},
    )
    assert parents == ("src::local_a", "other::obs", "src::local_b")
    assert prose == ("prose note",)

    parents, prose = lineage_parents_from_source(
        {"derived_from": ["tables:src", "tables:src/t2.csv"]},
        {},
        "src",
        set(),
    )
    assert parents == ("tables:src", "tables:src/t2.csv")
    assert prose == ()

    parents, prose = lineage_parents_from_source(
        {"derived_from": ["tables:src/t2.csv"]},
        {},
        "src",
        set(),
        asset_ids={"tables:src/t2.csv"},
    )
    assert parents == ("tables:src/t2.csv",)
    assert prose == ()

    assert lineage_parents_from_source({}, {}, "src", {"local_a"}) == ((), ())


def test_whitespace_qualified_token_is_prose_and_keeps_derivation(
    tmp_path: Path,
) -> None:
    """b-979: a colon token with whitespace is printed prose. The derivation
    stays, and the verbatim text is a conditional_field plus a queue entry.
    """

    text = "not a citation::not a record"
    parents, prose = lineage_parents_from_source(
        {"derived_from": text}, {}, "src", set()
    )
    assert parents == ()
    assert prose == (text,)

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    _model_derived_child(
        extract,
        "child_spaced_ref",
        derived_from=text,
        derivation={
            "relation": "substitution of printed equilibrium relations",
            "inputs": text,
            "output_unit": "dimensionless",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = _rows_for(result, "child_spaced_ref")
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derivation.inputs == ()
        assert text not in (obs.derived_from or ())
    _assert_printed_lineage_flagged(result, text, "derived_from")
    _assert_printed_lineage_flagged(result, text, "derivation.inputs")
    assert sum(
        1 for entry in result.queue if entry.why == _printed_lineage_detail(text)
    ) == 1


_PRINTED_CITATION = (
    "Knacke et al. thermochemical data and prior Mg, Ca and Al "
    "deoxidation-equilibrium data cited by the authors"
)
_PRINTED_NON_CITATION = (
    "present 1873 K equilibrium observations plus prior Mg, Ca and Al "
    "deoxidation-equilibrium parameters"
)


def _model_derived_child(extract: dict, observation_id: str, **fields: object) -> dict:
    parent = extract["species"]["Na"]["observations"][0]
    child = yaml.safe_load(yaml.safe_dump(parent))
    child["observation_id"] = observation_id
    child["values"]["method_class"] = "model_derived"
    child.update(fields)
    extract["species"]["Na"]["observations"].append(child)
    return child


def _rows_for(result, observation_id: str) -> list:
    return [
        obs
        for obs in result.observations.values()
        if observation_id in obs.observation_id
    ]


def _issue_pairs(result, observation) -> set[tuple[str, str]]:
    prefix = f"observation[{observation.observation_id}]."
    return {
        (issue.path[len(prefix):], issue.reason.value)
        for issue in result.validation.hard_issues
        if issue.path.startswith(prefix)
    }


def _printed_lineage_detail(text: str) -> str:
    return (
        f"derived_from {text!r} is prose, not a resolvable "
        "observation id; retained here, never minted as a pointer"
    )


def _assert_printed_lineage_flagged(result, text: str, field: str) -> None:
    """Printed text stays off pointer fields and is flagged, not dropped."""

    assert any(
        issue.reason is RefusalReason.CONDITIONAL_FIELD
        and issue.path.endswith(f".{field}")
        and issue.detail == _printed_lineage_detail(text)
        for issue in result.validation.hard_issues
    )
    assert any(entry.why == _printed_lineage_detail(text) for entry in result.queue)
    assert not any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY and text in issue.detail
        for issue in result.validation.hard_issues
    )
    for obs in result.observations.values():
        assert text not in (obs.derived_from or ())
        if obs.derivation is not None:
            assert text not in obs.derivation.inputs


def test_printed_derived_from_is_kept_and_flagged(tmp_path: Path) -> None:
    """b-979: a printed derived_from is not stored as a pointer. It is a hard
    conditional_field and a page-grounding queue entry, both with the
    verbatim text. referential_integrity stays clear.
    """

    printed = "author estimate from assumed grain population"
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    values = extract["species"]["Na"]["observations"][0]["values"]
    values["method_class"] = "model_derived"
    values["derived_from"] = printed
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = _rows_for(result, "na_psat")
    assert rows
    for obs in rows:
        assert obs.derived_from is None
    _assert_printed_lineage_flagged(result, printed, "derived_from")
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert not any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY for issue in report.hard_issues
    )


def test_citation_parent_model_derived_keeps_typed_lineage(tmp_path: Path) -> None:
    """b-979: a printed citation does not enter derivation.inputs. The
    derivation is not nulled, and the citation is a conditional_field.
    """

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    _model_derived_child(
        extract,
        "child_citation",
        derived_from="parent_meas",
        derivation={
            "relation": "substitution of printed equilibrium relations",
            "inputs": _PRINTED_CITATION,
            "output_unit": "dimensionless",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = _rows_for(result, "child_citation")
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derivation.inputs == ()
        assert obs.derived_from
        assert all(
            "parent_meas" in parent and " " not in parent for parent in obs.derived_from
        )
    _assert_printed_lineage_flagged(result, _PRINTED_CITATION, "derivation.inputs")


def test_observation_id_derivation_parent_is_unchanged(tmp_path: Path) -> None:
    """An observation-id parent stays a qualified observation id and does not
    raise referential_integrity.
    """

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    _model_derived_child(
        extract,
        "child_observed",
        derived_from=["parent_meas"],
        derivation={
            "relation": "taken from the paired observation",
            "inputs": ["parent_meas"],
            "output_unit": "Pa",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = _rows_for(result, "child_observed")
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derived_from
        assert obs.derivation.inputs == obs.derived_from
        assert all(
            parent.startswith("fixture-source::parent_meas::") for parent in obs.derived_from
        )
        assert _issue_pairs(result, obs) == set()


def test_restoring_the_printed_lineage_drop_fails(tmp_path: Path) -> None:
    """b-979 mutant: nulling the derivation, or storing the printed string, fails.

    A derivation whose only input is printed text stays, with empty pointer
    inputs. A printed input beside a resolvable observation id stays off
    inputs. Both strings are conditional_field plus a queue entry. No year
    or 'et al' test. referential_integrity stays clear.
    """

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    _model_derived_child(
        extract,
        "child_prose_only",
        derived_from="parent_meas",
        derivation={
            "relation": "fit from the present observations",
            "inputs": _PRINTED_NON_CITATION,
            "output_unit": "dimensionless",
        },
    )
    _model_derived_child(
        extract,
        "child_mixed",
        derived_from=["parent_meas"],
        derivation={
            "relation": "Gibbs-energy minimization using thermodynamic data [19]",
            "inputs": ["parent_meas", "thermodynamic data cited as [19]"],
            "output_unit": "Pa",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    prose_only = _rows_for(result, "child_prose_only")
    assert prose_only
    for obs in prose_only:
        assert obs.derivation is not None
        assert obs.derivation.inputs == ()
    _assert_printed_lineage_flagged(result, _PRINTED_NON_CITATION, "derivation.inputs")

    cited = "thermodynamic data cited as [19]"
    mixed = _rows_for(result, "child_mixed")
    assert mixed
    for obs in mixed:
        assert obs.derivation is not None
        assert obs.derivation.inputs == obs.derived_from
        assert obs.derived_from
        assert all(
            parent.startswith("fixture-source::parent_meas::") for parent in obs.derived_from
        )
    _assert_printed_lineage_flagged(result, cited, "derivation.inputs")


def test_all_prose_derivation_inputs_are_located_printed_unresolved(
    tmp_path: Path,
) -> None:
    """b-979: every printed input becomes a located printed_unresolved.
    The text stays a conditional_field and a queue entry, and the store
    loader accepts the empty inputs.
    """

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    _model_derived_child(
        extract,
        "child_prose_inputs",
        derivation={
            "relation": "fit from the present observations",
            "inputs": _PRINTED_NON_CITATION,
            "output_unit": "dimensionless",
        },
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=True)
    rows = _rows_for(result, "child_prose_inputs")
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derivation.inputs == ()
        assert obs.derivation.has_located_unresolved_printed_inputs
        assert (
            obs.derivation.raw_inputs.state.value
            is RawInputStatus.PRINTED_UNRESOLVED
        )
        assert obs.derivation.raw_inputs.locator == obs.locator
    _assert_printed_lineage_flagged(
        result, _PRINTED_NON_CITATION, "derivation.inputs"
    )
    _loaded_works, _loaded_experiments, loaded = load_migrated_store(root)
    reloaded = [
        obs
        for obs in loaded.values()
        if "child_prose_inputs" in obs.observation_id
    ]
    assert reloaded
    for obs in reloaded:
        assert obs.derivation is not None
        assert obs.derivation.inputs == ()
        assert (
            obs.derivation.raw_inputs.state.value
            is RawInputStatus.PRINTED_UNRESOLVED
        )
        assert obs.derivation.raw_inputs.locator is not None


def test_mixed_resolved_inputs_leave_raw_inputs_absent(tmp_path: Path) -> None:
    """b-979: a resolved input stays on the derivation. raw_inputs stays absent."""

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    _model_derived_child(
        extract,
        "child_mixed_raw",
        derived_from=["parent_meas"],
        derivation={
            "relation": "Gibbs-energy minimization using thermodynamic data [19]",
            "inputs": ["parent_meas", "thermodynamic data cited as [19]"],
            "output_unit": "Pa",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = _rows_for(result, "child_mixed_raw")
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derivation.inputs == obs.derived_from
        assert obs.derivation.raw_inputs is None
    _assert_printed_lineage_flagged(
        result, "thermodynamic data cited as [19]", "derivation.inputs"
    )


def test_unlocated_printed_unresolved_requires_a_locator() -> None:
    """b-979: an unlocated printed_unresolved does not satisfy empty inputs."""

    bare = Derivation(
        relation="author calculation",
        inputs=(),
        parameters=(),
        output_unit="Pa",
        raw_inputs=Located(State.of(RawInputStatus.PRINTED_UNRESOLVED)),
    )
    assert _derivation_inputs_requirement_error(bare) == (
        "raw_inputs printed_unresolved declaration requires a locator"
    )
    located = replace(
        bare,
        raw_inputs=Located(
            State.of(RawInputStatus.PRINTED_UNRESOLVED),
            locator=Locator(page=2),
        ),
    )
    assert _derivation_inputs_requirement_error(located) is None


def _assert_reloaded_printed_unresolved(
    root: Path, marker: str, *, resolved_parent: str
) -> None:
    works, experiments, loaded = load_migrated_store(root)
    report = validate_corpus(works, experiments, loaded, residuals=None)
    asset_ids = _asset_ids(works)
    rows = [obs for obs in loaded.values() if marker in obs.observation_id]
    assert rows
    for obs in rows:
        assert obs.derivation is not None
        assert obs.derivation.declares_unresolved_printed_inputs
        locator = obs.derivation.raw_inputs.locator
        assert any(
            issue.reason is RefusalReason.CONDITIONAL_FIELD
            and issue.path == f"observation[{obs.observation_id}].derivation"
            and issue.detail
            == f"printed derivation inputs do not resolve; locator {locator!r}"
            for issue in report.hard_issues
        )
        assert (
            _observation_lineage(
                obs.observation_id, loaded, set(), asset_ids=asset_ids
            ).failure
            is AncestryFailure.PRINTED_UNRESOLVED
        )
    parents = [
        obs for obs in loaded.values() if resolved_parent in obs.observation_id
    ]
    assert parents
    for obs in parents:
        assert obs.derivation is None or not obs.derivation.declares_unresolved_printed_inputs
        walked = _observation_lineage(
            obs.observation_id, loaded, set(), asset_ids=asset_ids
        )
        assert walked.complete and walked.ids == frozenset({obs.observation_id})


def test_printed_unresolved_stays_flagged_after_reload(tmp_path: Path) -> None:
    """b-979: a resolved derived_from does not clear printed inputs after load."""

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    _model_derived_child(
        extract,
        "child_citation",
        derived_from="parent_meas",
        derivation={
            "relation": "substitution of printed equilibrium relations",
            "inputs": _PRINTED_CITATION,
            "output_unit": "dimensionless",
        },
    )
    root = _write_min_tree(tmp_path, extract)
    migrate(root, write=True)
    _assert_reloaded_printed_unresolved(
        root, "child_citation", resolved_parent="parent_meas"
    )


def test_measured_reduced_printed_unresolved_stays_flagged_after_reload(
    tmp_path: Path,
) -> None:
    """b-979: measured_reduced keeps the same loaded flag and incomplete ancestry."""

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["observation_id"] = "parent_meas"
    child = _model_derived_child(
        extract,
        "child_reduced",
        derived_from="parent_meas",
        derivation={
            "relation": "author reduction of the paired measurement",
            "inputs": _PRINTED_NON_CITATION,
            "output_unit": "dimensionless",
        },
    )
    child["values"]["method_class"] = "measured_reduced"
    root = _write_min_tree(tmp_path, extract)
    migrate(root, write=True)
    _assert_reloaded_printed_unresolved(
        root, "child_reduced", resolved_parent="parent_meas"
    )


def test_validate_corpus_zero_hard_issues_on_fixture(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    result = migrate(root, write=True)
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert report.hard_issues == ()
    assert result.validation is not None
    assert result.validation.hard_issues == ()


def test_validate_corpus_zero_hard_issues_on_migrated_store() -> None:
    report_path = REPO_ROOT / "data" / "battery" / "store-validation.json"
    refresh = "run scripts/battery_validate_store.py after a scratch migrate"
    assert report_path.is_file(), f"missing store validation record; {refresh}"
    record = json.loads(report_path.read_text(encoding="utf-8"))
    from simulator.battery.store_validation import _migrated_store_content_sha256

    assert record.get("store_content_sha256") == _migrated_store_content_sha256(
        REPO_ROOT
    ), (
        f"stale store validation record; {refresh}"
    )
    assert record.get("forbidden_shape_count") == 0, record


def test_battery_validate_store_script_is_deterministic_and_detects_forbidden_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    store_path = next((root / "data" / "literature" / "extracts-v2").glob("*.yaml"))
    store = yaml.safe_load(store_path.read_text(encoding="utf-8"))
    observations = store["observations"]
    observations[0]["observation_id"] = (
        "1997jonesthermo::jones_1997_imcc_mgo_activity_comparison"
    )
    observations[0]["admission"] = {"status": "pending", "reason": "fixture pending"}
    observations[0]["notices"] = []
    store_path.write_text(yaml.safe_dump(store, sort_keys=False), encoding="utf-8")

    git = ["git", "-C", str(root)]
    subprocess.run([*git, "init"], check=True, capture_output=True, text=True)
    subprocess.run(
        [*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "add", "-A"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.org",
            "commit",
            "-m",
            "fixture store",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    command = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "battery_validate_store.py"),
        "--root",
        str(root),
    ]

    def run_script() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )

    first = run_script()
    assert first.returncode == 0, first.stderr
    output_path = root / "data" / "battery" / "store-validation.json"
    first_bytes = output_path.read_bytes()
    assert first_bytes.endswith(b"\n")
    first_record = json.loads(first_bytes)
    assert set(first_record) == {
        "store_content_sha256",
        "hard_issue_counts_by_shape",
        "forbidden_shape_count",
    }
    assert list(first_record["hard_issue_counts_by_shape"]) == sorted(
        first_record["hard_issue_counts_by_shape"]
    )
    assert first_bytes == (
        json.dumps(
            first_record,
            ensure_ascii=False,
            allow_nan=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    assert "HEAD sha:" in first.stdout
    assert "wall seconds:" in first.stdout
    assert "process CPU seconds:" in first.stdout

    second = run_script()
    assert second.returncode == 0, second.stderr
    assert output_path.read_bytes() == first_bytes

    # Generate the record from new store bytes, then commit those same bytes.
    # The committed record must stay fresh and remain a fixed point.
    store_path.write_bytes(store_path.read_bytes() + b"\n# committed fixture edit\n")
    edited = run_script()
    assert edited.returncode == 0, edited.stderr
    committed_bytes = output_path.read_bytes()
    assert committed_bytes != first_bytes
    subprocess.run(
        [*git, "add", str(store_path.relative_to(root))],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.org",
            "commit",
            "-m",
            "commit validated store content",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.setitem(globals(), "REPO_ROOT", root)
    test_validate_corpus_zero_hard_issues_on_migrated_store()
    committed = run_script()
    assert committed.returncode == 0, committed.stderr
    assert output_path.read_bytes() == committed_bytes

    aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    assert aliases_path.is_file()
    aliases_path.write_bytes(
        aliases_path.read_bytes() + b"\n# changed without regenerating validation\n"
    )
    with pytest.raises(AssertionError, match="stale store validation record"):
        test_validate_corpus_zero_hard_issues_on_migrated_store()
    alias_refresh = run_script()
    assert alias_refresh.returncode == 0, alias_refresh.stderr
    test_validate_corpus_zero_hard_issues_on_migrated_store()

    # A content edit without regenerating the record must make the cheap
    # migrated-store check report stale data.
    observations[1]["experiment_id"] = "missing-fixture-experiment"
    store_path.write_text(yaml.safe_dump(store, sort_keys=False), encoding="utf-8")
    with pytest.raises(AssertionError, match="stale store validation record"):
        test_validate_corpus_zero_hard_issues_on_migrated_store()

    mutated = run_script()
    assert mutated.returncode == 1, mutated.stderr
    mutated_record = json.loads(output_path.read_text(encoding="utf-8"))
    assert mutated_record["forbidden_shape_count"] > 0
    assert list(mutated_record["hard_issue_counts_by_shape"]) == sorted(
        mutated_record["hard_issue_counts_by_shape"]
    )


def test_h05_corrupted_extracts_v2_yaml_fails_store_load(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    works, experiments, observations = load_migrated_store(root)
    report = validate_corpus(works, experiments, observations, residuals=None)
    assert report.hard_issues == ()
    dest = next((root / "data" / "literature" / "extracts-v2").glob("*.yaml"))
    dest.write_text("invalid: [yaml\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        load_migrated_store(root)


def _phase_state(obs):
    return obs.identity.species.phase


@pytest.mark.parametrize(
    ("spelling", "printed_name", "expected"),
    (
        (" CLINOENSTATITE ", "clinoenstatite", Polymorph.CLINOENSTATITE),
        ("  Diopside  ", "Diopside", Polymorph.DIOPSIDE),
        ("High   albite", "High albite", Polymorph.ALBITE_HIGH),
        ("HIGH SANIDINE", "High sanidine", Polymorph.SANIDINE_HIGH),
    ),
)
def test_extract_named_polymorphs_are_formula_scoped(
    spelling: str, printed_name: str, expected: Polymorph
) -> None:
    from simulator.battery.migrate import polymorph_from_extract

    source_path = (
        REPO_ROOT
        / "data/literature/extracts/richet-bottinga-1986-silicate-thermochemistry.yaml"
    )
    source = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    matching_formulas = {
        formula
        for formula, body in source["species"].items()
        for row in body.get("observations", ())
        if row.get("condensed_form", {}).get("polymorph") == printed_name
    }
    assert len(matching_formulas) == 1
    formula = matching_formulas.pop()
    unrelated_formula = next(
        candidate for candidate in source["species"] if candidate != formula
    )

    observation = {"condensed_form": {"polymorph": spelling}}
    resolved = polymorph_from_extract(observation, formula)
    assert resolved is not None and resolved.is_value
    assert resolved.value is expected

    typed = polymorph_from_extract(
        {"condensed_form": {"polymorph": {"tag": "value", "value": spelling}}},
        formula,
    )
    assert typed is not None and typed.is_value
    assert typed.value is expected

    unrelated = polymorph_from_extract(observation, unrelated_formula)
    assert unrelated is not None and unrelated.is_unknown
    assert unrelated_formula in (unrelated.reason or "")


def test_unqualified_cristobalite_is_not_assigned_a_structural_state() -> None:
    from simulator.battery.migrate import make_species, polymorph_from_extract

    raw = polymorph_from_extract(
        {"condensed_form": {"polymorph": "Cristobalite"}}, "SiO2"
    )
    assert raw is not None and raw.is_value
    assert raw.value == "Cristobalite"
    species = make_species("SiO2", Phase.CR, polymorph=raw)
    assert species.polymorph is not None and species.polymorph.is_unknown


def test_unrecognised_polymorph_is_counted_and_queued(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    observations = extract["species"]["Na"]["observations"]
    observations[0]["phase"] = "condensed_solid"
    observations[0]["condensed_form"] = {"polymorph": "not-a-real-form"}
    observations[0]["values"]["series"] = [{"T_K": 1200.0, "pressure_atm": 1.0}]
    observations.append(
        {
            "observation_id": "na_kyanite",
            "type": "psat_series",
            "locator": {"table": "I", "page": 3},
            "phase": "condensed_solid",
            "condensed_form": {"polymorph": "Kyanite"},
            "regime": "knudsen_effusion",
            "units": "atm",
            "values": {
                "quantity": "pure_Psat",
                "method_class": "measured_direct",
                "admission_status": "admitted",
                "series": [{"T_K": 1400.0, "pressure_atm": 3.0}],
            },
        }
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=True)
    unknown_rows = [
        o
        for o in result.observations.values()
        if "na_psat" in o.observation_id
    ]
    known_rows = [
        o
        for o in result.observations.values()
        if "na_kyanite" in o.observation_id
    ]
    assert unknown_rows
    assert known_rows
    for row in unknown_rows:
        assert row.identity.species.polymorph.is_unknown
        assert "not-a-real-form" in (row.identity.species.polymorph.reason or "")
    for row in known_rows:
        assert row.identity.species.polymorph.is_value
        assert row.identity.species.polymorph.value is Polymorph.KYANITE
    assert result.unrecognised_polymorphs == {"not-a-real-form": len(unknown_rows)}
    queued = [
        e
        for e in result.queue
        if e.observation_id is not None
        and "na_psat" in e.observation_id
        and "species.polymorph" in (e.axes or ())
    ]
    assert len(queued) == len(unknown_rows)
    assert all("not-a-real-form" in e.why for e in queued)
    report = (root / "data" / "battery" / "migration-report.md").read_text(encoding="utf-8")
    assert "## Unrecognised polymorph tokens" in report
    assert f"degradations: {len(unknown_rows)}" in report
    assert "`not-a-real-form`" in report
    known_queued = [
        e
        for e in result.queue
        if e.observation_id is not None
        and "na_kyanite" in e.observation_id
        and "species.polymorph" in (e.axes or ())
    ]
    assert known_queued == []


def test_g01_blank_phase_is_unknown_not_gas(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["phase"] = ""
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    phase = _phase_state(obs)
    assert phase.is_unknown, phase
    assert phase.value is None
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert report.hard_issues == ()


def test_g01_unmapped_and_sidecar_phases_are_unknown(tmp_path: Path) -> None:
    """Grok P0-1 table: unmapped/missing source phases must not become g."""

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    rows = extract["species"]["Na"]["observations"]
    base = rows[0]
    mislifts = [
        ("solid_arsenolite", {"condensed_form": {"polymorph": "arsenolite"}}),
        ("silicate_melt", {}),
        ("liquid_Fe_Mn_alloy", {}),
        ("solid_metal", {}),
        ("liquid_H2O_to_H2O_g", {}),
        ("solid_O2_to_O2_g", {}),
        ("", {}),
        ("steelmaking_silicate_slag", {}),
        ("graphite", {}),
        ("ref", {}),
        ("cr,l", {}),
    ]
    rows.clear()
    for i, (phase, extra) in enumerate(mislifts):
        row = yaml.safe_load(yaml.safe_dump(base))
        row["observation_id"] = f"mislift_{i}"
        row["phase"] = phase
        row.update(extra)
        rows.append(row)
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)

    def by_prefix(suffix: str):
        matches = [o for o in result.observations.values() if suffix in o.observation_id]
        assert matches, sorted(result.observations)
        return matches[0]

    arsenolite = by_prefix("mislift_0")
    assert arsenolite.identity.species.phase.is_value
    assert arsenolite.identity.species.phase.value is Phase.CR
    assert arsenolite.identity.species.polymorph is not None
    assert arsenolite.identity.species.polymorph.is_value
    assert arsenolite.identity.species.polymorph.value == "arsenolite"
    for i, (phase, _extra) in enumerate(mislifts[1:], start=1):
        obs = by_prefix(f"mislift_{i}")
        stored = _phase_state(obs)
        assert stored.is_unknown, (phase, stored)
        assert stored.value is not Phase.G
        assert stored.value is not Phase.CR


def test_g01_sidecar_without_phase_is_unknown(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    lit = root / "data" / "literature"
    (lit / "kems_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "sources": {
                    "kems-src": {
                        "citation": "KEMS sidecar fixture",
                        "doi": "10.1234/KEMS",
                    }
                },
                "cases": {
                    "case": {
                        "source_id": "kems-src",
                        "points": [
                            {
                                "observable_id": "kems_no_phase",
                                "species": "Ca",
                                "coordinate": {"temperature_K": 2000.0},
                                "partial_pressure_pa": 1.0,
                                "source_locator": {"figure": 1},
                            }
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    kems = result.observations["kems_no_phase"]
    assert kems.identity.species.phase.is_unknown


def test_pressure_observation_celsius_conversion_keeps_exact_kelvin_value() -> None:
    temperature = _pressure_observation_temperature_K(
        {}, {"points": [{"T_C": Decimal("0")}]}
    )

    assert temperature == Decimal("273.15")


def test_effusion_pressure_reservoir_requires_stated_phase_and_pressure() -> None:
    from simulator.battery.enums import AmountBasis
    from simulator.battery.records import Composition, Located, Sample

    composition = Composition(
        basis="mole_fraction",
        components=(("Fe", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    mixed_composition = Composition(
        basis="mole_fraction",
        components=(("Fe", Decimal("0.5")), ("Ni", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    mismatched_composition = Composition(
        basis="mole_fraction",
        components=(("Ni", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    cases = (
        ("condensed_solid", composition, Quantity.P_SAT, Phase.CR),
        (None, composition, Quantity.P_SAT, None),
        ("condensed_solid", composition, Quantity.EVAPORATION_RATE, None),
        (
            "condensed_solid",
            composition,
            Quantity.EVAPORATION_COEFFICIENT_ALPHA,
            Phase.CR,
        ),
        ("condensed_solid", mixed_composition, Quantity.P_SAT, None),
        ("condensed_solid", mismatched_composition, Quantity.P_SAT, None),
        (
            "condensed_solid",
            Located(State.unknown("purity not reported")),
            Quantity.P_SAT,
            None,
        ),
    )
    for index, (form, initial_composition, quantity, expected_phase) in enumerate(cases):
        experiment = F.kems_experiment(experiment_id=f"effusion-{index}")
        experiment = replace(
            experiment,
            sample=Sample(
                form=F.located(form) if form is not None else None,
                initial_composition=(
                    initial_composition
                    if isinstance(initial_composition, Located)
                    else F.located(initial_composition)
                ),
            ),
        )
        migrator = Migrator()
        migrator.result.experiments[experiment.experiment_id] = experiment
        missing_reservoir = State.unknown("source condensed reservoir not grounded")
        inferred, _ = migrator._experiment_identity_fields(
            experiment.experiment_id,
            {"reservoir": missing_reservoir},
            method=experiment.method,
            quantity=quantity,
            species_formula="Fe",
        )

        identity = replace(
            F.psat_identity("Fe"),
            reservoir=missing_reservoir,
        )
        if "reservoir" in inferred:
            identity = replace(identity, reservoir=inferred["reservoir"])
        if expected_phase is None:
            assert identity.reservoir.is_unknown
        else:
            assert identity.reservoir.is_value
            assert identity.reservoir.value.phase.is_value
            assert identity.reservoir.value.phase.value is expected_phase


def _ferguson_effusion_extract(points):
    return {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Ferguson et al. (2004), iron vapor pressure",
            "doi": "10.1234/FIXTURE",
        },
        "species": {
            "Fe": {
                "observations": [
                    {
                        "observation_id": "ferguson_2004_table1_iron_vapor_pressure",
                        "type": "psat_series",
                        "regime": "knudsen_effusion",
                        "units": "Pa",
                        "locator": {"table": "1", "page": 3},
                        "values": {
                            "quantity": "vapor_pressure",
                            "method_class": "measured_tabulated",
                            "gas_species": "Fe(g)",
                            "phase_assignment_note": (
                                "phase_as_published is inferred from each row's "
                                "temperature and the accepted iron melting point."
                            ),
                            "points": points,
                        },
                    }
                ]
            }
        },
    }


def _typed_point_composition(components):
    return {
        "state": {
            "tag": "value",
            "value": {
                "basis": "mole_fraction",
                "components": [[element, fraction] for element, fraction in components],
                "amount_basis": "mole_fraction",
            },
        }
    }


@pytest.mark.parametrize(
    ("starting_composition", "expected_phase"),
    (
        (_typed_point_composition((("Fe", "1"),)), Phase.L),
        (
            {"state": {"tag": "unknown", "reason": "purity not reported"}},
            None,
        ),
        (_typed_point_composition((("Fe", "0.5"), ("Ni", "0.5"))), None),
        (
            {
                "state": {
                    "tag": "value",
                    "value": {
                        "kind": "categorical",
                        "categorical": "99.99% purity iron",
                    },
                }
            },
            None,
        ),
        (_typed_point_composition((("Ni", "1"),)), None),
    ),
)
def test_effusion_point_reservoir_requires_typed_matching_composition(
    tmp_path: Path, starting_composition, expected_phase
) -> None:
    point = {
        "T_C": 1600,
        "P_Pa": 0.1,
        "phase_as_published": "Fe(l)",
        "locator": {"table": "1", "row": 1, "page": 3},
        "point_conditions": {"starting_composition": starting_composition},
    }
    root = _write_min_tree(tmp_path, _ferguson_effusion_extract([point]))
    result = migrate(root, write=False)
    row = next(
        observation
        for observation in result.observations.values()
        if "ferguson_2004_table1_iron_vapor_pressure"
        in observation.observation_id
    )

    if expected_phase is None:
        assert row.identity.reservoir.is_unknown
    else:
        assert row.identity.reservoir.is_value
        assert row.identity.reservoir.value.formula == "Fe"
        assert row.identity.reservoir.value.phase.is_value
        assert row.identity.reservoir.value.phase.value is expected_phase
    point_starting_composition = row.point_conditions["starting_composition"]
    if starting_composition["state"]["tag"] == "unknown":
        assert point_starting_composition.state.is_unknown
        assert point_starting_composition.state.reason == "purity not reported"
    elif starting_composition["state"]["value"].get("kind") == "categorical":
        assert point_starting_composition.state.is_value
        assert (
            point_starting_composition.state.value.categorical
            == "99.99% purity iron"
        )


def test_ferguson_effusion_pressure_migrates_point_phase_reservoirs(
    tmp_path: Path,
) -> None:
    phase_labels = ["Fe(s)"] * 18 + ["Fe(l)"] * 26 + ["Fe(s)/Fe(l)"]
    points = []
    expected_temperatures = []
    for index, phase_as_published in enumerate(phase_labels):
        temperature_C = (
            Decimal("1300") + index
            if index < 18
            else Decimal("1550") + index - 18
            if index < 44
            else Decimal("1537.85")
        )
        expected_temperatures.append(temperature_C + Decimal("273.15"))
        points.append(
            {
                "T_C": float(temperature_C),
                "P_Pa": float(Decimal("0.1") + Decimal(index) / Decimal("100")),
                "phase_as_published": phase_as_published,
                "locator": {"table": "1", "row": index + 1, "page": 3},
                "point_conditions": {
                    "starting_composition": {
                        "state": {
                            "tag": "value",
                            "value": {
                                "kind": "categorical",
                                "categorical": "99.97% purity iron",
                            },
                        },
                        "locator": {"page": 2, "section": "Experimental Procedure"},
                    }
                },
            }
        )

    extract = _ferguson_effusion_extract(points)
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    rows = [
        observation
        for observation in result.observations.values()
        if "ferguson_2004_table1_iron_vapor_pressure"
        in observation.observation_id
    ]

    assert len(rows) == 45
    assert all(row.identity.species.phase.is_value for row in rows)
    assert all(row.identity.species.phase.value is Phase.G for row in rows)
    assert all(row.identity.reservoir.is_unknown for row in rows)
    assert all(
        identity_equal(row.identity, row.identity).kind
        is IdentityEqualKind.IDENTITY_UNKNOWN
        for row in rows
    )
    for index, row in enumerate(rows):
        assert row.identity.temperature_K.is_value
        assert row.identity.temperature_K.value == expected_temperatures[index]
        starting_composition = (row.point_conditions or {}).get(
            "starting_composition"
        )
        assert starting_composition is not None
        assert starting_composition.state.is_value
        assert starting_composition.state.value.categorical == (
            "99.97% purity iron"
        )
        assert starting_composition.locator is not None


def test_ferguson_unknown_composition_never_builds_pure_engine_pot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery.enums import CellMaterial
    from tests.battery.test_silent_fills import (
        _capture_cell,
        _cell_material_bench,
    )

    point = {
        "T_C": 1600,
        "P_Pa": 0.1,
        "phase_as_published": "Fe(l)",
        "locator": {"table": "1", "row": 1, "page": 3},
        "point_conditions": {
            "starting_composition": {
                "state": {"tag": "unknown", "reason": "purity not reported"},
                "locator": {"page": 2, "section": "Experimental Procedure"},
            }
        },
    }
    result = migrate(
        _write_min_tree(tmp_path, _ferguson_effusion_extract([point])),
        write=False,
    )
    observation = next(iter(result.observations.values()))
    seen = _capture_cell(monkeypatch)
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        observation,
        experiment=result.experiments[observation.experiment_id],
        bench=_cell_material_bench((CellMaterial.PT,)),
        isolated=False,
    )

    assert seen.get("wt") != {"Fe": 100.0}
    assert observation.identity.reservoir.is_unknown
    starting_composition = observation.point_conditions["starting_composition"]
    assert starting_composition.state.is_unknown
    assert starting_composition.state.reason == "purity not reported"
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert (
        prediction.refusal_detail["reason"]
        == "composition_not_stated_pure_reservoir"
    )


@pytest.mark.parametrize(
    ("starting_composition", "expected_phase"),
    (
        (
            {
                "state": {
                    "tag": "value",
                    "value": {
                        "kind": "categorical",
                        "categorical": "Fe-Ni alloy",
                    },
                }
            },
            None,
        ),
        (
            {"state": {"tag": "unknown", "reason": "purity not reported"}},
            None,
        ),
        (_typed_point_composition((("Fe", "1"),)), Phase.L),
        (None, Phase.L),
    ),
    ids=(
        "categorical-overrides-parent",
        "unknown-overrides-parent",
        "typed-pure",
        "absent-uses-parent",
    ),
)
def test_point_composition_is_the_purity_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    starting_composition,
    expected_phase,
) -> None:
    from simulator.battery.enums import AmountBasis, CellMaterial
    from simulator.battery.records import Composition
    from tests.battery.test_silent_fills import _capture_cell, _cell_material_bench

    experiment = F.kems_experiment(experiment_id="pure-parent")
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample,
            initial_composition=F.located(
                Composition(
                    basis="mole_fraction",
                    components=(("Fe", Decimal("1")),),
                    amount_basis=AmountBasis.MOLE_FRACTION,
                )
            ),
        ),
    )
    point = {
        "T_C": 1600,
        "P_Pa": 0.1,
        "phase_as_published": "Fe(l)",
        "locator": {"table": "1", "row": 1, "page": 3},
    }
    if starting_composition is not None:
        point["point_conditions"] = {"starting_composition": starting_composition}
    extract = _ferguson_effusion_extract([point])
    extract["experiments"] = [to_plain(experiment)]
    extract["species"]["Fe"]["observations"][0]["experiment"] = "pure-parent"
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    if expected_phase is None:
        assert observation.identity.reservoir.is_unknown
    else:
        assert observation.identity.reservoir.is_value
        assert observation.identity.reservoir.value.phase.value is expected_phase

    if (
        starting_composition is not None
        and starting_composition["state"].get("value", {}).get("kind")
        == "categorical"
    ):
        seen = _capture_cell(monkeypatch)
        prediction = predict_with_engine(
            Engine.OPENIMCC,
            observation,
            experiment=result.experiments[observation.experiment_id],
            bench=_cell_material_bench((CellMaterial.PT,)),
            isolated=False,
        )
        assert seen.get("wt") != {"Fe": 100.0}
        assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
        assert (
            prediction.refusal_detail["reason"]
            == "composition_not_stated_pure_reservoir"
        )


def test_h09_quantity_not_applicable_is_not_unknown() -> None:
    from dataclasses import replace

    known = F.psat_identity("Na")
    na = replace(known, quantity=State.not_applicable("test"))
    both_na = identity_equal(na, na)
    assert both_na.kind is IdentityEqualKind.INVALID_IDENTITY
    vs_known = identity_equal(known, na)
    assert vs_known.kind is IdentityEqualKind.IDENTITY_MISMATCH
    unk = replace(known, quantity=State.unknown("missing quantity"))
    assert identity_equal(unk, unk).kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert identity_equal(known, unk).kind is IdentityEqualKind.IDENTITY_UNKNOWN
    exp = F.tabulation_experiment()
    report = validate_corpus(
        [F.work()],
        [exp],
        [F.observation("na-qty", exp.experiment_id, na, 1)],
    )
    assert any(i.reason.value == "invalid_identity" for i in report.hard_issues)


def test_g01_identity_unknown_phase_never_equals() -> None:
    from dataclasses import replace

    known = F.psat_identity("Na")
    unknown_species = Species(
        "Na",
        State.unknown("source does not state phase"),
        polymorph=State.unknown("phase unknown"),
    )
    unknown = replace(known, species=unknown_species)
    outcome = identity_equal(known, unknown)
    assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "species.phase" in outcome.fields
    both_unknown = identity_equal(unknown, unknown)
    assert both_unknown.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    exp = F.tabulation_experiment()
    report = validate_corpus(
        [F.work()],
        [exp],
        [F.observation("unk-phase", exp.experiment_id, unknown, 1)],
    )
    assert report.hard_issues == ()


def test_g02_iron_olivine_kems_is_knudsen_not_langmuir(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "langmuir_knudsen_flux_validation.v1",
                "measurements": {
                    "iron_olivine_kems": {
                        "species": "Fe",
                        "material": "Fo93Fa7_olivine",
                        "regime": "knudsen_effusion_mass_spectrometry",
                        "temperature_range_k": [1700, 1800],
                        "measured_langmuir_to_effusion_flux_ratio": {"range": [0.011, 0.020]},
                        "source": {
                            "citation_id": "REF-016",
                            "citation": "Costa & Jacobson (2015)",
                        },
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["iron_olivine_kems"]
    exp = result.experiments[obs.experiment_id]
    assert exp.method.is_value
    assert exp.method.value is MethodToken.KNUDSEN_EFFUSION
    assert exp.method.value is not MethodToken.LANGMUIR_FREE_EVAPORATION
    assert obs.evidence.class_.is_unknown
    assert obs.evidence.class_.value is not EvidenceClass.MEASURED_DIRECT


def test_g02_langmuir_ledger_keeps_qualified_derived_from(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    parent = "10.1016/j.gca.2005.08.014::kems-005-fedkin-2006::fedkin_2006_k_yu_langmuir"
    (root / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "measurements": {
                    "potassium_silicate_vacuum": {
                        "species": "K",
                        "temperature_range_k": [1723.15, 1723.15],
                        "measured_langmuir_to_effusion_flux_ratio": {"value": 0.13},
                        "derived_from": [parent],
                        "source": {
                            "citation_id": "REF-014",
                            "citation": "Fedkin et al. (2006), DOI 10.1016/j.gca.2005.08.014",
                            "doi": "10.1016/j.gca.2005.08.014",
                        },
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    observation = migrate(root, write=False).observations["potassium_silicate_vacuum"]
    assert observation.derived_from == (parent,)


def test_langmuir_migrated_rows_keep_qualified_derived_from() -> None:
    """b-979: the real Langmuir ledger's qualified parents, pinned before
    that parser joins ``lineage_parents_from_source``.
    """

    migrator = Migrator(REPO_ROOT)
    migrator._migrate_extract(
        REPO_ROOT / "data" / "literature" / "extracts" / "kems-005-fedkin-2006.yaml"
    )
    migrator._migrate_langmuir(
        REPO_ROOT / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml"
    )
    migrator.finalize()
    observations = migrator.result.observations
    assert observations["chromium_solid_langmuir_knudsen"].derived_from == (
        "kems-003-pound-1972::pound_1972_cr_solid_alpha_mccabe",
    )
    fedkin_k = next(
        observation_id
        for observation_id in observations
        if observation_id.startswith(
            "kems-005-fedkin-2006::fedkin_2006_k_yu_langmuir"
        )
    )
    assert observations["potassium_silicate_vacuum"].derived_from == (
        fedkin_k,
    )
    assert observations["iron_olivine_kems"].derived_from is None


def test_langmuir_printed_derived_from_is_flagged_verbatim(tmp_path: Path) -> None:
    """b-979: Langmuir printed derived_from is not stripped into a pointer.
    The source states no derivation, so none is invented.
    """

    printed = "  author estimate  "
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "measurements": {
                    "potassium_silicate_vacuum": {
                        "species": "K",
                        "temperature_range_k": [1723.15, 1723.15],
                        "measured_langmuir_to_effusion_flux_ratio": {"value": 0.13},
                        "derived_from": printed,
                        "source": {
                            "citation_id": "REF-014",
                            "citation": "Fedkin et al. (2006)",
                        },
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    observation = result.observations["potassium_silicate_vacuum"]
    assert observation.derived_from is None
    assert observation.derivation is None
    assert observation.value.kind is ValueKind.POINT
    _assert_printed_lineage_flagged(result, printed, "derived_from")


def test_g02_kems_row_without_method_is_unknown(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "kems_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "sources": {"kems-src": {"citation": "KEMS sidecar fixture"}},
                "cases": {
                    "case": {
                        "source_id": "kems-src",
                        "points": [
                            {
                                "observable_id": "kems_no_method",
                                "species": "Ca",
                                "status": "absent",
                                "coordinate": {"temperature_K": 2000.0},
                                "partial_pressure_pa": None,
                                "source_locator": {"figure": 1},
                            }
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["kems_no_method"]
    exp = result.experiments[obs.experiment_id]
    assert exp.method.is_unknown
    assert obs.evidence.class_.is_unknown
    assert obs.evidence.class_.value is not EvidenceClass.FIGURE_ONLY


def test_g09_queue_ids_resolve_in_store(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["phase"] = "silicate_melt"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    for entry in result.queue:
        assert entry.work_id in result.works, entry
        if entry.observation_id is not None:
            assert entry.observation_id in result.observations, entry


def test_g10_kems_uncertainty_is_retained(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "kems_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "sources": {"kems-src": {"citation": "KEMS sidecar fixture"}},
                "cases": {
                    "case": {
                        "source_id": "kems-src",
                        "points": [
                            {
                                "observable_id": "cao_p_ca_isothermal",
                                "species": "Ca",
                                "coordinate": {"temperature_K": 2077.0},
                                "partial_pressure_pa": None,
                                "uncertainty": {"temperature_K": 5, "observable_status": "not_reported"},
                                "source_locator": {"figure": 7},
                            }
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["cao_p_ca_isothermal"]
    assert obs.uncertainty.kind.value == "printed"
    assert obs.uncertainty.verbatim is not None


_WIMPENNY_EXTRACT = (
    REPO_ROOT
    / "data"
    / "literature"
    / "extracts"
    / "wimpenny-2019-zn-isotope-evaporation-extreme-t.yaml"
)


def test_wimpenny_arkose_row_keeps_printed_two_sigma_uncertainty() -> None:
    migrator = F.migrate_one_extract(REPO_ROOT, _WIMPENNY_EXTRACT)
    observation = next(
        observation
        for observation_id, observation in migrator.result.observations.items()
        if ":rows:row=arkose-soil:" in observation_id
    )

    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal("0.22")
    assert observation.locator is not None
    assert observation.locator.published_page == 33
    assert observation.uncertainty.kind is UncertaintyKind.PRINTED
    assert observation.uncertainty.value == as_decimal("0.02")
    assert observation.uncertainty.basis == "2sigma"
    assert observation.uncertainty.verbatim is not None
    assert (
        as_decimal(observation.uncertainty.verbatim["sigma"]) == as_decimal("0.02")
    )
    assert observation.uncertainty.verbatim["k"] == 2


def test_wimpenny_unknown_uncertainty_column_is_not_guessed(tmp_path: Path) -> None:
    doc = yaml.safe_load(_WIMPENNY_EXTRACT.read_text(encoding="utf-8"))
    row = next(
        row
        for species in doc["species"].values()
        for observation in species.get("observations", [])
        for row in observation.get("values", {}).get("rows", [])
        if row.get("sample") == "Arkose soil"
    )
    row["delta66Zn_1sigma_permil"] = row.pop("delta66Zn_2sigma_permil")
    doc["source_id"] = "fixture-source"

    result = migrate(_write_min_tree(tmp_path, doc), write=False)
    observation = next(
        observation
        for observation_id, observation in result.observations.items()
        if ":rows:row=arkose-soil:" in observation_id
    )
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal("0.22")
    assert observation.uncertainty.value is None
    assert observation.uncertainty.basis is None
    assert "delta66Zn_1sigma_permil" not in str(observation.uncertainty.verbatim)


def test_h04_ocr_locator_does_not_fall_through_to_pdf(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["locator"] = {
        "source_path": "ocr/missing.md",
        "table": "I",
    }
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert not str(obs.read_from).startswith("pdf:")
    assert "unknown" in str(obs.read_from)
    assert any("ocr" in (e.why or "").lower() or "source_path" in (e.why or "")
               for e in result.queue)
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert report.hard_issues == ()


def test_g11_read_from_is_unknown_without_index_asset(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    root = _write_min_tree(tmp_path, extract)
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_index.v1",
                "sources": [
                    {
                        "source_id": "fixture-source",
                        "citation": "Fixture, A. (2026), Test Journal 1:1",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert not str(obs.read_from).startswith("pdf:")
    assert "unknown" in str(obs.read_from)


def test_g12_metadata_files_are_not_observation_rows(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    comp = root / "data" / "literature" / "compilations" / "janaf-4th"
    comp.mkdir(parents=True)
    (comp / "manifest.yaml").write_text(
        yaml.safe_dump({"source_id": "janaf-4th", "source": {"citation": "JANAF"}}, sort_keys=False),
        encoding="utf-8",
    )
    (comp / "sidecar.yaml").write_text("schema_version: sidecar\n", encoding="utf-8")
    result = migrate(root, write=False)
    manifest = result.source_counts["data/literature/compilations/janaf-4th/manifest.yaml"]
    sidecar = result.source_counts["data/literature/compilations/janaf-4th/sidecar.yaml"]
    assert manifest.metadata_in == 1
    assert manifest.rows_in == 0
    assert sidecar.metadata_in == 1
    assert sidecar.rows_in == 0
    index = result.source_counts["data/literature/INDEX.yaml"]
    assert index.index_works_in >= 1
    assert index.rows_in == 0


def test_g08_model_derived_keeps_table_destination(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["values"]["method_class"] = "model_derived"
    extract["species"]["Na"]["observations"][0]["values"].pop("series", None)
    extract["species"]["Na"]["observations"][0]["values"]["quantity"] = "pure_Psat"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert obs.evidence.class_.is_value
    assert obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert not obs.derived_from


def _model_derived_density_without_derivation() -> dict:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["type"] = "density"
    row["units"] = "kg/m3"
    row["values"] = {
        "quantity": "density",
        "method_class": "model_derived",
        "density_kg_m3": 1.0,
        "admission_status": "typed_refusal",
    }
    return extract


def test_model_derived_without_derivation_is_a_counted_notice(tmp_path: Path) -> None:
    extract = _model_derived_density_without_derivation()
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert obs.value.kind is ValueKind.POINT
    assert obs.admission.status is AdmissionStatus.REJECTED
    assert not obs.derived_from
    assert obs.derivation is None
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert not any(
        issue.path.endswith((".derivation.method", ".derivation.references"))
        for issue in report.hard_issues
    )
    assert [(notice.code, notice.source_id, notice.count) for notice in report.notices] == [
        ("model_derived_provenance_unrecorded", "fixture-source", 1)
    ]
    assert sum(notice.count for notice in report.notices) == 1
    assert result.validation is not None
    assert result.validation.notices == report.notices
    assert any(
        "derivation" in (e.axes or ())
        for e in result.queue
    )


def test_model_derived_derivation_missing_method_and_references_is_counted(
    tmp_path: Path,
) -> None:
    extract = _model_derived_density_without_derivation()
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("admission_status", None)
    row["values"]["derivation"] = {
        "relation": "density model output",
        "inputs": ["pdf:fixture-source"],
        "output_unit": "kg_per_m3",
    }
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))
    assert observation.derivation is not None
    assert result.validation is not None
    assert not any(
        issue.path.endswith((".derivation.method", ".derivation.references"))
        and issue.path.startswith(f"observation[{observation.observation_id}].")
        for issue in result.validation.hard_issues
    )
    assert [
        (notice.code, notice.source_id, notice.count)
        for notice in result.validation.notices
    ] == [("model_derived_provenance_unrecorded", "fixture-source", 1)]
    assert sum(notice.count for notice in result.validation.notices) == 1


def test_grounded_model_derived_methods_survive_extract_migration() -> None:
    source_ids = (
        "arxiv-2509-sio-flame-nucleation",
        "kems-184-behrens-1979",
        "sublimation-kinetics-2023-minerals",
        "ts1985",
    )
    migrator = Migrator(root=REPO_ROOT, index=None, aliases={})
    for source_id in source_ids:
        migrator._migrate_extract(
            REPO_ROOT / "data" / "literature" / "extracts" / f"{source_id}.yaml"
        )
    migrator.finalize()

    source_observation_ids = {
        "arxiv-2509-sio-flame-nucleation": {"haugen_2025_sio2_particle_density"},
        "kems-184-behrens-1979": {
            "behrens_1979_table2_si_this_work",
            "behrens_1979_table2_si_reference_10",
            "behrens_1979_table2_si2c_this_work",
            "behrens_1979_table2_si2c_reference_10",
            "behrens_1979_table2_sic2_this_work",
            "behrens_1979_table2_sic2_reference_10",
        },
        "sublimation-kinetics-2023-minerals": {
            "shaw_2023_table2_fe_psat_factsage_feo",
            "shaw_2023_table2_k_psat_factsage_al2o3_k2o",
            "shaw_2023_table2_na_psat_factsage_al2o3_cao_na2o",
        },
        "ts1985": {"ts1985_sio2_gibbs_duhem_1200C_X0500"},
    }
    grounded = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id in source_observation_ids
        and any(
            observation.observation_id.split("::", 1)[-1] == source_id
            or observation.observation_id.split("::", 1)[-1].startswith(
                f"{source_id}::"
            )
            for source_id in source_observation_ids[observation.source_id]
        )
    ]
    assert len(grounded) == 41
    citations = {
        source_id: yaml.safe_load(
            (
                REPO_ROOT
                / "data"
                / "literature"
                / "extracts"
                / f"{source_id}.yaml"
            ).read_text(encoding="utf-8")
        )["source"]["citation"]
        for source_id in source_ids
    }
    for observation in grounded:
        assert observation.derivation is not None
        assert observation.derivation.has_located_method
        assert observation.derivation.has_named_references
        assert observation.derivation.references == (citations[observation.source_id],)
    assert migrator.result.validation is not None
    grounded_ids = {observation.observation_id for observation in grounded}
    assert not any(
        issue.path.endswith((".derivation.method", ".derivation.references"))
        and any(
            f"observation[{observation_id}]" in issue.path
            for observation_id in grounded_ids
        )
        for issue in migrator.result.validation.hard_issues
    )


def test_unavailable_model_derived_value_keeps_supplied_derivation_references(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    values = row["values"]
    row["type"] = "rate_series"
    row["units"] = "mol/s/m2 as printed"
    values.pop("series", None)
    values.update(
        {
            "quantity": "evaporation_rate",
            "method_class": "model_derived",
            "evaporation_rate": "4.6e-06",
            "derivation": {
                "relation": "explicit source calculation",
                "inputs": ["pdf:missing-model-output"],
                "parameters": [],
                "output_unit": "kg/s",
            },
        }
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert observation.derivation is not None
    assert observation.derivation.relation == "explicit source calculation"
    assert observation.derivation.inputs == ("pdf:missing-model-output",)
    assert result.validation is not None
    assert any(
        issue.path == f"observation[{observation.observation_id}].derivation.inputs"
        and issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
        for issue in result.validation.hard_issues
    )


@pytest.mark.parametrize(
    ("source_status", "has_value", "categorical", "expects_lineage_issue"),
    [
        ("figure_only", False, False, False),
        ("figure_only", False, True, False),
        ("figure_only", True, False, True),
        # Admission metadata alone does not create a numeric value with lineage.
        ("admitted", False, False, False),
    ],
)
def test_b879_caption_only_figure_model_lineage_requirement(
    tmp_path: Path,
    source_status: str,
    has_value: bool,
    categorical: bool,
    expects_lineage_issue: bool,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    values = extract["species"]["Na"]["observations"][0]["values"]
    values["method_class"] = "model_derived"
    values["admission_status"] = source_status
    if categorical:
        values["semantics"] = "bound_not_point_ordering"
    if not has_value:
        values.pop("series", None)
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    observation = next(iter(result.observations.values()))
    assert observation.value.kind is (
        ValueKind.POINT
        if has_value
        else ValueKind.CATEGORICAL
        if categorical
        else ValueKind.UNAVAILABLE
    )
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    lineage_issues = [
        issue
        for issue in report.hard_issues
        if issue.path.endswith((".derived_from", ".derivation"))
    ]
    assert bool(lineage_issues) is expects_lineage_issue
    assert all(
        issue.reason is RefusalReason.CONDITIONAL_FIELD for issue in lineage_issues
    )


def test_dump_hard_issues_writes_complete_source_labeled_census(tmp_path: Path) -> None:
    from simulator.battery.validate import observation_issue_location
    from tools.dump_hard_issues import dump_hard_issues

    extract = _model_derived_density_without_derivation()
    row = extract["species"]["Na"]["observations"][0]
    row["values"]["derivation"] = {
        "relation": "density model output",
        "inputs": ["printed model inputs"],
        "output_unit": "kg_per_m3",
    }
    root = _write_min_tree(tmp_path / "tree", extract)
    result = migrate(root, write=False)
    out = tmp_path / "issues.tsv"
    assert result.validation is not None
    grouped_issues = result.validation.hard_issues_by_observation
    assert sum(len(issues) for issues in grouped_issues.values()) == len(
        result.validation.hard_issues
    )

    written = dump_hard_issues(root, out)
    with out.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))

    assert written == len(rows) == len(result.validation.hard_issues)
    assert [
        (notice.code, notice.source_id, notice.count)
        for notice in result.validation.notices
    ] == [("model_derived_provenance_unrecorded", "fixture-source", 1)]
    expected_rows = {
        (
            "fixture-source",
            observation_id,
            field,
            issue.reason.value,
            issue.detail,
        )
        for issue in result.validation.hard_issues
        if (location := observation_issue_location(issue.path)) is not None
        for observation_id, field in (location,)
    }
    actual_rows = {
        (
            row["source_id"],
            row["observation_id"],
            row["field"],
            row["issue_code"],
            row["message"],
        )
        for row in rows
    }
    assert actual_rows == expected_rows
    assert {
        row["field"] for row in rows if row["source_id"] == "fixture-source"
    } == {
        "derived_from",
        "derivation",
        "derivation.inputs",
        "derivation.raw_inputs",
    }

    filtered = tmp_path / "filtered.tsv"
    assert dump_hard_issues(root, filtered, "fixture-source") == len(rows)
    assert dump_hard_issues(root, tmp_path / "empty.tsv", "other-source") == 0


def test_dump_hard_issues_preserves_indexed_notice_path(tmp_path: Path) -> None:
    from unittest.mock import patch

    import tools.dump_hard_issues as exporter

    root = _write_min_tree(tmp_path / "tree")
    result = migrate(root, write=False)
    observation_id = "fixture-source::na_psat::T=1200.0:h=8f69f8b68978"
    observation = result.observations[observation_id]
    result.observations[observation_id] = replace(
        observation,
        notices=(
            Notice(
                kind=NoticeKind.FALLBACK,
                affected_quantities=(Quantity.P_SAT,),
                reason="validator regression fixture",
                origin=observation_id,
            ),
        ),
    )
    result.validation = validate_corpus(
        result.works,
        result.experiments,
        result.observations,
        benches=result.benches,
    )
    assert any(
        issue.path == f"observation[{observation_id}].notices[0]"
        for issue in result.validation.hard_issues
    )

    out = tmp_path / "indexed-issues.tsv"
    with patch.object(exporter, "migrate", return_value=result):
        assert exporter.dump_hard_issues(root, out, "fixture-source") == 1
    with out.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))

    assert rows == [
        {
            "source_id": "fixture-source",
            "observation_id": observation_id,
            "field": "notices[0]",
            "issue_code": "conditional_field",
            "message": "fallback notice requires from/to",
            "evidence_class": "measured_direct",
            "method_class": "measured_direct",
            "quantity": "p_sat",
        }
    ]


def test_j02_source_stated_derived_from_is_stored(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    parent = yaml.safe_load(yaml.safe_dump(extract["species"]["Na"]["observations"][0]))
    parent["observation_id"] = "raw_parent"
    parent["values"]["method_class"] = "measured_direct"
    parent["values"].pop("series", None)
    child = yaml.safe_load(yaml.safe_dump(parent))
    child["observation_id"] = "derived_child"
    child["values"]["method_class"] = "model_derived"
    child["values"]["derived_from"] = "raw_parent"
    extract["species"]["Na"]["observations"] = [parent, child]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    child_obs = next(
        o for o in result.observations.values() if "derived_child" in o.observation_id
    )
    assert child_obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    assert child_obs.derived_from == ("fixture-source::raw_parent",)


@pytest.mark.parametrize("annotation", ["derivation", "inference"])
@pytest.mark.parametrize("location", ["values", "observation"])
@pytest.mark.parametrize(
    ("inputs", "invalid"),
    [([], True), (None, True), (7, True), (["source measurement"], False)],
)
def test_source_derivation_and_inference_inputs_are_validated(
    tmp_path: Path,
    annotation: str,
    location: str,
    inputs: object,
    invalid: bool,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    target = row["values"] if location == "values" else row
    field = "values." + annotation if location == "values" else annotation
    target[annotation] = {
        "relation": "author_calculation",
        "inputs": inputs,
        "output_unit": "Pa",
    }
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)

    path = f"observations.fixture-source::na_psat.{field}"
    issues = [issue for issue in result.validation.hard_issues if issue.path == path]
    if invalid:
        assert len(issues) == 1
        assert issues[0].reason is RefusalReason.INVALID_SOURCE
        assert "Derivation.inputs" in issues[0].detail
    else:
        assert not issues


def test_source_derivation_reports_relation_and_inputs_independently() -> None:
    _, missing_both = source_derivation_from_source(
        {}, {"derivation": {"output_unit": "Pa"}}
    )
    assert {detail for _, detail in missing_both} == {
        "Derivation.inputs is required unless raw_inputs is located not_printed",
        "derivation relation (author method) is required",
    }

    _, missing_relation = source_derivation_from_source(
        {}, {"derivation": {"inputs": ["pdf:fixture"], "output_unit": "Pa"}}
    )
    assert [detail for _, detail in missing_relation] == [
        "derivation relation (author method) is required"
    ]

    _, missing_inputs = source_derivation_from_source(
        {},
        {
            "derivation": {
                "relation": "author calculation",
                "output_unit": "Pa",
            }
        },
    )
    assert [detail for _, detail in missing_inputs] == [
        "Derivation.inputs is required unless raw_inputs is located not_printed"
    ]

    accepted_with_lineage, no_lineage_errors = source_derivation_from_source(
        {
            "derivation": {
                "relation": "author calculation",
                "output_unit": "Pa",
            }
        },
        {},
        has_resolved_lineage=True,
    )
    assert accepted_with_lineage is not None
    assert accepted_with_lineage.inputs == ()
    assert no_lineage_errors == ()


@pytest.mark.parametrize(
    ("extract_name", "observation_id", "expected_details"),
    [
        (
            "shornikov-1994-mullite-kems.yaml",
            "shornikov_1994_al2o3_activity_1833k",
            (),
        ),
        (
            "wimpenny-2019-zn-isotope-evaporation-extreme-t.yaml",
            "wimpenny_2019_zn_fractionation_summary",
            (),
        ),
        (
            "no27-fegley-cameron-1987-epsl.yaml",
            "fegley_cameron_1987_model_setup_initial_oxide_magma",
            (),
        ),
        (
            "synthetic-offer7-derivation.yaml",
            "sossi_2019_k_table5_experimental",
            (
                "invalid derivation annotation: derivation relation (author method) is required",
                "invalid derivation annotation: Derivation.inputs is required unless raw_inputs is located not_printed",
            ),
        ),
        (
            "synthetic-offer7-derivation.yaml",
            "ms2000_044_sio2_activity_na_system_xsio2_0805_t1473_class_quote_r2",
            (
                "invalid derivation annotation: derivation relation (author method) is required",
                "invalid derivation annotation: Derivation.inputs is required unless raw_inputs is located not_printed",
            ),
        ),
        (
            "synthetic-offer7-derivation.yaml",
            "okazaki_2022_fragmentation_assumptions_and_model_output",
            (
                "invalid derivation annotation: derivation relation (author method) is required",
                "invalid derivation annotation: Derivation.inputs is required unless raw_inputs is located not_printed",
            ),
        ),
        (
            "synthetic-offer7-derivation.yaml",
            "busemann_2024_preliminary_ryugu_exposure_ages",
            (
                "invalid derivation annotation: Derivation.inputs is required unless raw_inputs is located not_printed",
            ),
        ),
    ],
)
def test_offer7_derivation_issue_classification_is_pinned(
    tmp_path: Path,
    extract_name: str,
    observation_id: str,
    expected_details: tuple[str, ...],
) -> None:
    if extract_name == "synthetic-offer7-derivation.yaml":
        extract = _raw_inputs_extract("calculated")
        child = extract["species"]["Na"]["observations"][0]
        child["observation_id"] = observation_id
        child["values"].pop("series", None)
        child["values"]["pressure_atm"] = 1.0
        derivation = child["values"].pop("derivation")
        derivation.pop("raw_inputs")
        if len(expected_details) == 1:
            derivation["relation"] = "author calculation"
        else:
            derivation.pop("relation")
            derivation.pop("inputs", None)
        child["values"]["derivation"] = derivation
        result = migrate(_write_min_tree(tmp_path, extract), write=False)
        source_id = "fixture-source"
    else:
        result = _migrate_real_extract(tmp_path, extract_name)
        source_id = extract_name.removesuffix(".yaml")
    path_prefix = f"observations.{source_id}::{observation_id}."
    details = tuple(
        issue.detail
        for issue in result.validation.hard_issues
        if issue.path.startswith(path_prefix)
        and issue.reason is RefusalReason.INVALID_SOURCE
    )

    assert details == expected_details


def test_t1235_real_derivation_rows_are_valid_after_repair(tmp_path: Path) -> None:
    target_rows = {
        "kems-012-sossi-2019": {
            "sossi_2019_k_table5_experimental",
            "sossi_2019_mn_table5_pure_system_not_experimental",
            "sossi_2019_mn_table6_te1_pure_system_derived",
            "sossi_2019_li_logKstar_table3_Li_g",
            "sossi_2019_li_logKstar_table3_LiO_g",
            "sossi_2019_li_table4_gamma_this_work",
            "sossi_2019_li_table5_experimental_Li_g",
            "sossi_2019_rb_logKstar_table3",
            "sossi_2019_rb_table4_gamma_this_work",
            "sossi_2019_rb_table5_experimental",
            "sossi_2019_cu_logKstar_table3",
            "sossi_2019_cu_table4_gamma_this_work",
            "sossi_2019_cu_table5_experimental",
            "sossi_2019_ag_logKstar_table3",
            "sossi_2019_ag_table4_gamma_this_work",
            "sossi_2019_zn_logKstar_table3",
            "sossi_2019_zn_table4_gamma_this_work",
            "sossi_2019_zn_table5_experimental",
            "sossi_2019_ge_logKstar_table3",
            "sossi_2019_ge_table4_gamma_this_work",
            "sossi_2019_ge_table5_experimental",
            "sossi_2019_cd_logKstar_table3",
            "sossi_2019_cd_table4_gamma_this_work",
            "sossi_2019_ga_logKstar_table3_Ga_g",
            "sossi_2019_ga_logKstar_table3_GaO_g",
            "sossi_2019_ga_table5_experimental_Ga_g",
            "sossi_2019_pb_logKstar_table3_PbO_g",
            "sossi_2019_pb_logKstar_table3_Pb_g",
            "sossi_2019_pb_table4_gamma_this_work",
            "sossi_2019_pb_table5_experimental_PbO_g",
            "sossi_2019_mo_logKstar_table3_MoO3_congruent",
            "sossi_2019_mo_logKstar_table3_MoO2_ox",
            "sossi_2019_mo_table5_experimental_MoO3",
            "sossi_2019_cr_logKstar_table3_CrO_ox",
            "sossi_2019_cr_table5_experimental_CrO_ox",
        },
        "kems-ms2000-044": {
            "ms2000_044_sio2_activity_na_system_xsio2_0805_t1473_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0753_t1273_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0709_t1673_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0671_t1173_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0625_t1573_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0573_t1473_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0524_t1573_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0477_t1373_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0430_t1473_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0405_t1423_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0382_t1383_class_quote_r2",
            "ms2000_044_sio2_activity_na_system_xsio2_0349_t1373_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0892_t1723_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0848_t1573_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0811_t1173_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0770_t1073_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0722_t1323_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0722_t1673_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0674_t1373_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0630_t1323_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0630_t1523_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0591_t1323_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0543_t1473_class_quote_r2",
            "ms2000_044_sio2_activity_k_system_xsio2_0500_t1473_class_quote_r2",
        },
        "okazaki-2022-ryugu-gas-treasure-box": {
            "okazaki_2022_fragmentation_assumptions_and_model_output",
            "okazaki_2022_surface_pulverization_model",
        },
        "busemann-2024-noble-gases-ryugu-bennu": {
            "busemann_2024_preliminary_ryugu_exposure_ages",
        },
    }
    assert sum(map(len, target_rows.values())) == 62

    extract_dir = REPO_ROOT / "data" / "literature" / "extracts"
    root = tmp_path / "t1235-real-index"
    copied_extracts = root / "data" / "literature" / "extracts"
    copied_extracts.mkdir(parents=True)
    (root / "data" / "literature" / "compilations").mkdir()
    index_path = REPO_ROOT / "data" / "literature" / "INDEX.yaml"
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        index_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    index_doc = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index_rows = {row["source_id"]: row for row in index_doc["sources"]}
    source_rows: dict[str, dict[str, dict]] = {}
    for source_id in target_rows:
        path = extract_dir / f"{source_id}.yaml"
        (copied_extracts / path.name).write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8"
        )
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        source_rows[source_id] = {
            row["observation_id"]: row
            for block in document["species"].values()
            for row in block.get("observations", [])
        }
        assert target_rows[source_id] <= source_rows[source_id].keys()

    def assert_registered_assets(rows: list[tuple[str, dict]]) -> None:
        for source_id, row in rows:
            values = row.get("values") or {}
            for payload in (row, values):
                derivation = payload.get("derivation") or {}
                refs = payload.get("derived_from") or ()
                if isinstance(refs, str):
                    refs = (refs,)
                refs = (*refs, *(derivation.get("inputs") or ()))
                for ref in refs:
                    if not isinstance(ref, str) or ":" not in ref:
                        continue
                    asset_kind, asset_source = ref.split(":", 1)
                    if asset_kind not in {"pdf", "tables"}:
                        continue
                    asset_index = index_rows.get(asset_source) or {}
                    corpus = asset_index.get("corpus") or {}
                    if asset_kind == "pdf":
                        assert (corpus.get("raw") or {}).get("path") or asset_index.get(
                            "pdf_path"
                        ), (source_id, row["observation_id"], ref)
                    else:
                        # source_files_for may register a table path despite exists=false.
                        table_asset = corpus.get("tables") or {}
                        assert table_asset.get("exists") is True and int(
                            table_asset.get("file_count") or 0
                        ) > 0, (source_id, row["observation_id"], ref)

    def assert_target_rows_clean(issues: tuple) -> None:
        qualified_ids = {
            f"{source_id}::{observation_id}"
            for source_id, observation_ids in target_rows.items()
            for observation_id in observation_ids
        }
        failures = []
        for issue in issues:
            if not any(
                f"{qualified_id}]" in issue.path
                or f"{qualified_id}." in issue.path
                for qualified_id in qualified_ids
            ):
                continue
            if issue.reason in {
                RefusalReason.INVALID_SOURCE,
                RefusalReason.REFERENTIAL_INTEGRITY,
            } or (
                issue.reason is RefusalReason.CONDITIONAL_FIELD
                and (".derived_from" in issue.path or ".derivation" in issue.path)
            ):
                failures.append(issue)
        assert failures == [], failures

    rows_to_check = [
        (source_id, source_rows[source_id][observation_id])
        for source_id, observation_ids in target_rows.items()
        for observation_id in observation_ids
    ]
    assert_registered_assets(rows_to_check)

    sossi_observation_parents = {
        "sossi_2019_k_table5_experimental": ("sossi_2019_k_logKstar_table3",),
        "sossi_2019_mn_table6_te1_pure_system_derived": (
            "sossi_2019_mn_table5_pure_system_not_experimental",
        ),
        "sossi_2019_li_table4_gamma_this_work": (
            "sossi_2019_li_logKstar_table3_Li_g",
        ),
        "sossi_2019_li_table5_experimental_Li_g": (
            "sossi_2019_li_logKstar_table3_Li_g",
        ),
        "sossi_2019_rb_table4_gamma_this_work": (
            "sossi_2019_rb_logKstar_table3",
        ),
        "sossi_2019_rb_table5_experimental": (
            "sossi_2019_rb_logKstar_table3",
        ),
        "sossi_2019_cu_table4_gamma_this_work": (
            "sossi_2019_cu_logKstar_table3",
        ),
        "sossi_2019_cu_table5_experimental": (
            "sossi_2019_cu_logKstar_table3",
        ),
        "sossi_2019_ag_table4_gamma_this_work": (
            "sossi_2019_ag_logKstar_table3",
        ),
        "sossi_2019_zn_table4_gamma_this_work": (
            "sossi_2019_zn_logKstar_table3",
        ),
        "sossi_2019_zn_table5_experimental": (
            "sossi_2019_zn_logKstar_table3",
        ),
        "sossi_2019_ge_table4_gamma_this_work": (
            "sossi_2019_ge_logKstar_table3",
        ),
        "sossi_2019_ge_table5_experimental": (
            "sossi_2019_ge_logKstar_table3",
        ),
        "sossi_2019_cd_table4_gamma_this_work": (
            "sossi_2019_cd_logKstar_table3",
        ),
        "sossi_2019_ga_table5_experimental_Ga_g": (
            "sossi_2019_ga_logKstar_table3_Ga_g",
        ),
        "sossi_2019_pb_table4_gamma_this_work": (
            "sossi_2019_pb_logKstar_table3_Pb_g",
        ),
        "sossi_2019_pb_table5_experimental_PbO_g": (
            "sossi_2019_pb_logKstar_table3_PbO_g",
        ),
        "sossi_2019_mo_table5_experimental_MoO3": (
            "sossi_2019_mo_logKstar_table3_MoO3_congruent",
        ),
        "sossi_2019_cr_table5_experimental_CrO_ox": (
            "sossi_2019_cr_logKstar_table3_CrO_ox",
        ),
    }
    sossi_footnote = (
        "* denotes elements for which logK* was measured at only 1 temperature, "
        "∆S* and ∆H* determined by assuming γi remains constant over all temperatures."
    )
    for observation_id in (
        "sossi_2019_k_table5_experimental",
        "sossi_2019_li_table5_experimental_Li_g",
        "sossi_2019_mo_table5_experimental_MoO3",
        "sossi_2019_cr_table5_experimental_CrO_ox",
    ):
        row = source_rows["kems-012-sossi-2019"][observation_id]
        derivation = row["values"]["derivation"]
        assert derivation["relation"] == sossi_footnote
        assert row["locator"]["table"] == "5"
        assert row["locator"]["line_range"] == "1121-1127"

    for observation_id in target_rows["kems-ms2000-044"]:
        row = source_rows["kems-ms2000-044"][observation_id]
        assert row["derived_from"] == ["tables:kems-ms2000-044"]
        assert row["derivation"]["inputs"] == ["tables:kems-ms2000-044"]
    okazaki_id = "okazaki-2022-ryugu-gas-treasure-box"
    assert source_rows[okazaki_id][
        "okazaki_2022_fragmentation_assumptions_and_model_output"
    ]["derived_from"] == ["pdf:okazaki-2022-ryugu-gas-treasure-box"]
    assert source_rows[okazaki_id]["okazaki_2022_surface_pulverization_model"][
        "derived_from"
    ] == [
        "pdf:okazaki-2022-ryugu-gas-treasure-box",
        "okazaki_2022_solar_wind_helium_abundance",
    ]
    busemann_id = "busemann-2024-noble-gases-ryugu-bennu"
    assert source_rows[busemann_id][
        "busemann_2024_preliminary_ryugu_exposure_ages"
    ]["derived_from"] == ["pdf:busemann-2024-noble-gases-ryugu-bennu"]

    result = migrate(root, write=False)
    assert result.validation is not None
    assert_target_rows_clean(result.validation.hard_issues)
    sossi_source_id = "kems-012-sossi-2019"
    for observation_id, expected_parents in sossi_observation_parents.items():
        observation = result.observations[f"{sossi_source_id}::{observation_id}"]
        qualified_parents = (
            f"tables:{sossi_source_id}",
            *(f"{sossi_source_id}::{parent_id}" for parent_id in expected_parents),
        )
        assert observation.derived_from == qualified_parents
        assert observation.derivation is not None
        assert observation.derivation.inputs == qualified_parents

    fragmentation = result.observations[
        f"{okazaki_id}::okazaki_2022_fragmentation_assumptions_and_model_output"
    ]
    assert fragmentation.derived_from == (
        f"pdf:{okazaki_id}",
    )
    pulverization = result.observations[
        f"{okazaki_id}::okazaki_2022_surface_pulverization_model"
    ]
    assert pulverization.derived_from == (
        f"pdf:{okazaki_id}",
        f"{okazaki_id}::okazaki_2022_solar_wind_helium_abundance",
    )
    exposure_ages = result.observations[
        f"{busemann_id}::busemann_2024_preliminary_ryugu_exposure_ages"
    ]
    assert exposure_ages.derived_from == (
        f"pdf:{busemann_id}",
    )

    from simulator.battery.validate import validate_corpus

    mutated_observations = dict(result.observations)
    mutated_id = (
        "busemann-2024-noble-gases-ryugu-bennu::"
        "busemann_2024_preliminary_ryugu_exposure_ages"
    )
    mutated_observations[mutated_id] = replace(
        mutated_observations[mutated_id], derived_from=("pdf:not-registered",)
    )
    mutated_report = validate_corpus(
        result.works, result.experiments, mutated_observations
    )
    assert any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
        and mutated_id in issue.path
        for issue in mutated_report.hard_issues
    )
    with pytest.raises(AssertionError):
        assert_target_rows_clean(mutated_report.hard_issues)

    mutant_row = deepcopy(
        source_rows[busemann_id]["busemann_2024_preliminary_ryugu_exposure_ages"]
    )
    mutant_row["derived_from"] = ["tables:not-registered"]
    with pytest.raises(AssertionError):
        assert_registered_assets([(busemann_id, mutant_row)])


@pytest.mark.parametrize("location", ["values", "observation"])
@pytest.mark.parametrize("relation", ["missing", None, ""])
def test_calculated_child_without_author_relation_stays_unknown(
    tmp_path: Path, location: str, relation: object
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    template = extract["species"]["Na"]["observations"][0]
    parent = yaml.safe_load(yaml.safe_dump(template))
    parent["observation_id"] = "measured_parent"
    parent["values"]["pressure_atm"] = 1.0
    parent["values"]["method_class"] = "measured_direct"
    parent["values"].pop("series", None)

    child = yaml.safe_load(yaml.safe_dump(template))
    child["observation_id"] = "calculated_child"
    child["values"]["method_class"] = "calculated"
    child["values"]["derived_from"] = "measured_parent"
    child["values"].pop("series", None)
    child["values"]["pressure_atm"] = 1.0
    derivation = {
        "inputs": ["measured_parent"],
        "output_unit": "Pa",
    }
    if relation != "missing":
        derivation["relation"] = relation
    target = child["values"] if location == "values" else child
    target["derivation"] = derivation
    extract["species"]["Na"]["observations"] = [parent, child]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = result.observations["fixture-source::calculated_child"]
    assert observation.evidence.class_.is_unknown
    path = (
        "observations.fixture-source::calculated_child."
        + ("values.derivation" if location == "values" else "derivation")
    )
    issues = [issue for issue in result.validation.hard_issues if issue.path == path]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.INVALID_SOURCE
    assert issues[0].detail.endswith(
        "derivation relation (author method) is required"
    )


@pytest.mark.parametrize("location", ["values", "observation"])
def test_located_not_printed_does_not_replace_author_relation(
    tmp_path: Path, location: str
) -> None:
    extract = _raw_inputs_extract("calculated")
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series", None)
    row["values"]["pressure_atm"] = 1.0
    derivation = row["values"].pop("derivation")
    derivation.pop("relation")
    derivation["inputs"] = []
    target = row["values"] if location == "values" else row
    target["derivation"] = derivation

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = result.observations["fixture-source::na_psat"]
    assert observation.evidence.class_.is_unknown
    path = (
        "observations.fixture-source::na_psat."
        + ("values.derivation" if location == "values" else "derivation")
    )
    issues = [issue for issue in result.validation.hard_issues if issue.path == path]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.INVALID_SOURCE
    assert issues[0].detail.endswith(
        "derivation relation (author method) is required"
    )


def test_calculated_composition_requires_measured_lineage(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]

    measured = yaml.safe_load(yaml.safe_dump(base))
    measured["observation_id"] = "measured_parent"
    measured["values"].pop("series", None)
    measured["values"]["method_class"] = "measured_direct"
    measured["values"]["pressure_atm"] = 1.0

    recipe = yaml.safe_load(yaml.safe_dump(measured))
    recipe["observation_id"] = "recipe_composition"
    recipe["values"]["method_class"] = "calculated"
    recipe["values"]["derived_from"] = "measured_parent"
    recipe["values"]["composition_wt_pct"] = {"SiO2": 60.0, "MgO": 40.0}
    recipe["values"]["inference"] = {
        "relation": "recipe_to_mole_fraction",
        "inputs": ["measured_parent"],
        "output_unit": "mole_fraction",
    }

    author = yaml.safe_load(yaml.safe_dump(measured))
    author["observation_id"] = "author_calculation"
    author["values"]["method_class"] = "calculated"
    author["values"]["derived_from"] = "measured_parent"
    author["values"]["composition_wt_pct"] = {"SiO2": 60.0, "MgO": 40.0}
    author["values"]["derivation"] = {
        "relation": "author_mass_balance_reduction",
        "inputs": ["measured_parent"],
        "output_unit": "Pa",
    }

    extract["species"]["Na"]["observations"] = [measured, recipe, author]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)

    recipe_obs = result.observations["fixture-source::recipe_composition"]
    author_obs = result.observations["fixture-source::author_calculation"]
    assert recipe_obs.evidence.class_.is_unknown
    assert author_obs.evidence.class_.is_value
    assert author_obs.evidence.class_.value is EvidenceClass.MEASURED_REDUCED


def test_calculated_regime_fallback_still_requires_lineage(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["regime"] = "calculated"
    row["values"].pop("method_class", None)
    row["values"].pop("series", None)
    row["values"]["pressure_atm"] = 1.0
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    observation = next(iter(result.observations.values()))

    assert observation.evidence.class_.is_unknown
    assert not any(
        issue.reason is RefusalReason.CONDITIONAL_FIELD
        for issue in result.validation.hard_issues
    )


def test_calculated_rejected_parent_cannot_be_measured_ancestry(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]
    parent = yaml.safe_load(yaml.safe_dump(base))
    parent["observation_id"] = "rejected_parent"
    parent["values"].pop("series", None)
    parent["values"]["method_class"] = "measured_direct"
    parent["values"]["admission_status"] = "typed_refusal"
    parent["values"]["reason"] = "input measurement invalid: calibration failed"
    child = yaml.safe_load(yaml.safe_dump(parent))
    child["observation_id"] = "calculated_child"
    child["values"]["method_class"] = "calculated"
    child["values"]["admission_status"] = "admitted"
    child["values"]["derived_from"] = "rejected_parent"
    child["values"]["derivation"] = {
        "relation": "author_mass_balance_reduction",
        "inputs": ["rejected_parent"],
        "output_unit": "Pa",
    }
    extract["species"]["Na"]["observations"] = [parent, child]
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    parent_obs = result.observations["fixture-source::rejected_parent"]
    child_obs = result.observations["fixture-source::calculated_child"]

    assert parent_obs.admission.status is AdmissionStatus.REJECTED
    assert child_obs.evidence.class_.is_unknown
    assert not any(
        issue.reason is RefusalReason.CONDITIONAL_FIELD
        for issue in result.validation.hard_issues
    )


def test_calculated_series_conversion_is_not_author_derivation(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]
    parent = yaml.safe_load(yaml.safe_dump(base))
    parent["observation_id"] = "measured_parent"
    parent["values"].pop("series", None)
    parent["values"]["method_class"] = "measured_direct"
    parent["values"]["pressure_atm"] = 1.0
    child = yaml.safe_load(yaml.safe_dump(parent))
    child["observation_id"] = "calculated_series"
    child["values"]["method_class"] = "calculated"
    child["values"]["derived_from"] = "measured_parent"
    child["values"].pop("pressure_atm", None)
    child["values"]["series"] = [{"T_K": 1200.0, "pressure_atm": 1.0}]
    extract["species"]["Na"]["observations"] = [parent, child]
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    points = [
        observation
        for observation in result.observations.values()
        if "calculated_series" in observation.observation_id
    ]

    assert len(points) == 1
    assert points[0].derivation is not None
    assert points[0].derivation.relation == (
        "atm_to_Pa; species.phase=gas derived from quantity=p_sat "
        "(p_sat identity names the gas species)"
    )
    assert points[0].evidence.class_.is_unknown


def test_calculated_series_as_published_is_not_author_derivation(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]
    parent = yaml.safe_load(yaml.safe_dump(base))
    parent["observation_id"] = "measured_parent"
    parent["values"] = {
        "quantity": "activity_coefficient",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "gamma": 0.8,
    }
    child = yaml.safe_load(yaml.safe_dump(base))
    child.update({"observation_id": "calculated_as_published", "type": "activity_coefficient"})
    child["values"] = {
        "quantity": "activity_coefficient",
        "method_class": "calculated",
        "admission_status": "admitted",
        "derived_from": ["measured_parent"],
        "series": [{"T_K": 1200.0, "gamma": 0.5}],
    }
    extract["species"]["Na"]["observations"] = [parent, child]
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    points = [
        observation
        for observation in result.observations.values()
        if "calculated_as_published" in observation.observation_id
    ]

    assert len(points) == 1
    assert points[0].derivation is not None
    assert points[0].derivation.relation == "as_published"
    assert points[0].evidence.class_.is_unknown


def test_calculated_areal_conversion_keeps_author_derivation(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_areal_density",
        units="mg/cm2",
        values={
            "quantity": "mass_loss_areal_density",
            "method_class": "calculated",
            "admission_status": "admitted",
            "derived_from": ["measured_parent"],
            "derivation": {
                "relation": "author_mass_balance_reduction",
                "inputs": ["measured_parent"],
                "output_unit": "kg_per_m2",
            },
            "delta_q": "5.55184",
        },
        obs_type="mass_loss",
    )
    parent = yaml.safe_load(yaml.safe_dump(extract["species"]["Na"]["observations"][0]))
    parent["observation_id"] = "measured_parent"
    parent["values"] = {
        "quantity": "mass_loss_areal_density",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "delta_q": "1.0",
    }
    extract["species"]["Na"]["observations"].insert(0, parent)
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    observation = result.observations["fixture-source::na_psat"]

    assert observation.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
    assert observation.derivation is not None
    assert observation.derivation.relation == "author_mass_balance_reduction"
    assert observation.derivation.output_unit == "kg_per_m2"
    assert not result.validation.hard_issues


def test_calculated_lineage_closes_independent_of_row_order(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]

    def derived_row(observation_id: str, parent_id: str) -> dict:
        row = yaml.safe_load(yaml.safe_dump(base))
        row["observation_id"] = observation_id
        row["values"].pop("series", None)
        row["values"]["method_class"] = "calculated"
        row["values"]["derived_from"] = parent_id
        row["values"]["derivation"] = {
            "relation": "author_mass_balance_reduction",
            "inputs": [parent_id],
            "output_unit": "Pa",
        }
        return row

    parent = yaml.safe_load(yaml.safe_dump(base))
    parent["observation_id"] = "measured_parent"
    parent["values"].pop("series", None)
    parent["values"]["method_class"] = "measured_direct"
    middle = derived_row("calculated_middle", "measured_parent")
    child = derived_row("calculated_child", "calculated_middle")
    extract["species"]["Na"]["observations"] = [child, middle, parent]
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)

    for observation_id in ("calculated_middle", "calculated_child"):
        observation = result.observations[f"fixture-source::{observation_id}"]
        assert observation.evidence.class_.value is EvidenceClass.MEASURED_REDUCED


def test_typed_refusal_preserves_admission_reason(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series", None)
    row["values"]["admission_status"] = "typed_refusal"
    row["values"]["reason"] = "curves have no printed numeric table"
    root = _write_min_tree(tmp_path, extract)

    observation = next(iter(migrate(root, write=False).observations.values()))

    assert observation.admission.status is AdmissionStatus.REJECTED
    assert observation.admission.reason == "curves have no printed numeric table"


def test_typed_refusal_preserves_refusal_reason_field(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series", None)
    row["values"]["admission_status"] = "typed_refusal"
    row["values"]["refusal_reason"] = "LiquidFractionInvalidError"
    root = _write_min_tree(tmp_path, extract)

    observation = next(iter(migrate(root, write=False).observations.values()))

    assert observation.admission.status is AdmissionStatus.REJECTED
    assert observation.admission.reason == "LiquidFractionInvalidError"


def test_bare_typed_refusal_method_is_rejected(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series", None)
    row["values"].pop("admission_status", None)
    row["values"]["method_class"] = "typed_refusal"
    row["values"]["reason"] = "no printed numeric value"
    root = _write_min_tree(tmp_path, extract)

    observation = next(iter(migrate(root, write=False).observations.values()))

    assert observation.admission.status is AdmissionStatus.REJECTED
    assert observation.admission.reason == "no printed numeric value"


def test_h08_fourteen_token_table_destinations_are_stored(tmp_path: Path) -> None:
    from simulator.battery.migrate import METHOD_CLASS_MAP, evidence_for

    tokens = [
        "model_derived",
        "model_derived_inverse_fit",
        "model_derived_from_Kstar_and_external_gamma",
        "model_derived_from_Kstar_with_alpha_e_adopted_unity",
        "model_derived_assumption",
        "model",
        "derived_from_measured_kems_hertz_knudsen",
        "derived_third_law_from_measured_kems_and_janaf_fef",
        "derived_least_squares",
        "derived_gibbs_duhem_integration",
        "authors_preferred_average_of_kems_derived_gammas",
        "directly_reduced_measurement",
        "model_derived_second_law_fit",
        "derived_gibbs_duhem",
    ]
    assert len(tokens) == 14
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]
    rows = []
    for i, token in enumerate(tokens):
        row = yaml.safe_load(yaml.safe_dump(base))
        row["observation_id"] = f"token_{i}"
        row["values"]["method_class"] = token
        row["values"].pop("series", None)
        rows.append(row)
    extract["species"]["Na"]["observations"] = rows
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    for i, token in enumerate(tokens):
        dest = METHOD_CLASS_MAP[token]
        helper, _reason = evidence_for(token)
        assert helper.class_.is_value, token
        assert helper.class_.value is dest, token
        matches = [o for o in result.observations.values() if f"token_{i}" in o.observation_id]
        assert matches, token
        assert matches[0].evidence.class_.is_value, token
        assert matches[0].evidence.class_.value is dest, token


@pytest.mark.parametrize(
    ("method_class", "expected_evidence"),
    (
        ("measured_direct", "measured_direct"),
        ("measured_tabulated", "measured_tabulated"),
        ("measured_reduced", "measured_reduced"),
        ("quoted_attributed", "quoted_attributed"),
        ("quoted_unattributed", "quoted_unattributed"),
        ("model_derived", "model_derived"),
        ("author_estimate", "author_estimate"),
        ("figure_only", "figure_only"),
        ("compilation_assessed", "compilation_assessed"),
        ("engine_prediction", "engine_prediction"),
    ),
)
def test_canonical_evidence_method_class_mapping(
    method_class: str, expected_evidence: str
) -> None:
    from simulator.battery.migrate import evidence_for

    evidence, _reason = evidence_for(method_class)

    actual = (
        evidence.class_.value.value
        if evidence.class_.is_value
        else f"unknown: {evidence.class_.reason}"
    )
    assert actual == expected_evidence


def test_g07_unsupported_quantity_is_unknown_not_relabeled(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "mre_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "mre_measurements.v1",
                "measurements": {
                    "yu_2025_hollow_anode_measurements": {
                        "paper_citation": {"title": "MRE fixture", "doi": "10.1234/MRE"},
                        "cases": {
                            "one_hour": {
                                "comparison_points": [
                                    {
                                        "observable_id": "mre_applied_charge_C",
                                        "expected_value": 1800.0,
                                        "units": "C",
                                        "source_locator": {"section": "2.2.2"},
                                    }
                                ]
                            }
                        },
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "points": [
                    {
                        "key": "janaf::Mg-nbp-sanity:T=1363::vapour_rail_psat::log10_Psat_over_P0",
                        "source_id": "janaf",
                        "species": "Mg",
                        "comparison_quantity": "log10_Psat_over_P0",
                        "temperature_K": 1363,
                        "table_kJ_mol": 0.0,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    charge = result.observations[
        "yu_2025_hollow_anode_measurements:one_hour:mre_applied_charge_C"
    ]
    assert charge.identity.quantity.is_unknown
    assert quantity_token(charge.identity) is not Quantity.MASS_LOSS_FRACTION
    psat = result.observations[
        "janaf::Mg-nbp-sanity:T=1363::vapour_rail_psat::log10_Psat_over_P0"
    ]
    assert psat.identity.quantity.is_unknown
    assert quantity_token(psat.identity) is not Quantity.DELTA_FG
    assert quantity_token(psat.identity) is not Quantity.P_SAT
    assert (psat.identity.quantity.reason or "") == (
        "the table value is the Gibbs energy of the vaporization "
        "reaction and the reaction identity is not lifted"
    )


def test_g06_p_atm_and_unliftable_series_explode(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = [
        {
            "observation_id": "behrens_p_atm",
            "type": "psat_series",
            "locator": {"table": "2"},
            "phase": "gas",
            "units": "atm",
            "values": {
                "quantity": "pure_Psat",
                "method_class": "measured_direct",
                "series": [
                    {"T_K": 1200.0, "p_atm": 1.0},
                    {"T_K": 1300.0, "p_atm": 2.0},
                ],
            },
        },
        {
            "observation_id": "unliftable_row",
            "type": "psat_series",
            "locator": {"table": "3"},
            "phase": "gas",
            "values": {
                "quantity": "pure_Psat",
                "series": [{"quote": "text only", "locator": {"line_range": "4-5"}}],
            },
        },
    ]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    atm_points = [
        o
        for o in result.observations.values()
        if "behrens_p_atm" in o.observation_id
    ]
    assert len(atm_points) == 2
    assert all(
        p.derivation is not None
        and p.derivation.relation == (
            "atm_to_Pa; species.phase=gas derived from quantity=p_sat "
            "(p_sat identity names the gas species)"
        )
        for p in atm_points
    )
    unlift = [
        o
        for o in result.observations.values()
        if "unliftable_row" in o.observation_id
    ]
    assert len(unlift) == 1
    assert unlift[0].value.kind.value == "unavailable"
    assert unlift[0].derivation is None
    assert result.measured.series == 2
    assert result.measured.tabulated_lists == 0


def test_g05_identical_duplicate_keys_are_aliased(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    point = {
        "key": "pankratz-dup::T=336.35::delta_fG_kJ_mol",
        "source_id": "pankratz-1987-usbm-b689",
        "species": "AgS",
        "temperature_K": 336.35,
        "table_kJ_mol": 1.0,
    }
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "points": [point, dict(point)]}, sort_keys=False),
        encoding="utf-8",
    )
    result = migrate(root, write=True)
    oid = point["key"]
    assert oid in result.observations
    assert len(result.observations) == 3  # fixture extract 2 points + 1 unique ledger
    aliases = [a for a in result.dedupe_aliases if a.observation_id == oid]
    assert aliases
    assert aliases[0].row_indices == (0, 1)
    ledger_count = result.source_counts["data/literature/gibbs_battery_residual_ledger.yaml"]
    assert ledger_count.rows_in == 2
    assert ledger_count.observations_out == 1
    store_obs = sum(c.observations_out for c in result.source_counts.values())
    assert store_obs == len(result.observations)


def test_g05_conflicting_duplicate_key_is_hard_error(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    a = {
        "key": "conflict-key",
        "source_id": "pankratz-1987-usbm-b689",
        "species": "AgS",
        "temperature_K": 300,
        "table_kJ_mol": 1.0,
    }
    b = dict(a)
    b["table_kJ_mol"] = 2.0
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "points": [a, b]}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(DuplicateObservationIdError):
        migrate(root, write=False)


def test_g04_supersedes_marks_the_old_row(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = [
        {
            "observation_id": "homma_1966_mn_olette_alpha_exp_table1",
            "type": "alpha",
            "locator": {"table": "1"},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "method_class": "measured_direct",
                "admission_status": "admitted",
            },
        },
        {
            "observation_id": "homma_1966_mn_olette_experimental_quoted_deep",
            "supersedes": "homma_1966_mn_olette_alpha_exp_table1",
            "type": "alpha",
            "locator": {"table": "1", "page": 517},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "method_class": "measured_direct",
                "admission_status": "admitted",
            },
        },
        {
            "observation_id": "newer_list",
            "supersedes": [
                "homma_1966_mn_olette_experimental_quoted_deep",
                "missing_target",
            ],
            "type": "alpha",
            "locator": {"table": "2"},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "admission_status": "admitted",
            },
        },
    ]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    old = result.observations["fixture-source::homma_1966_mn_olette_alpha_exp_table1"]
    new = result.observations["fixture-source::homma_1966_mn_olette_experimental_quoted_deep"]
    newer = result.observations["fixture-source::newer_list"]
    assert old.admission.status is AdmissionStatus.SUPERSEDED
    assert old.admission.superseded_by == newer.observation_id
    assert new.admission.status is AdmissionStatus.SUPERSEDED
    assert new.admission.superseded_by == newer.observation_id
    assert newer.admission.status is AdmissionStatus.ADMITTED
    assert newer.admission.superseded_by is None
    assert any("missing_target" in (e.why or "") for e in result.queue)


def _migrate_supersedes_rows(
    tmp_path: Path, rows: list[tuple[str, str | None, str]]
) -> MigrationResult:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = []
    for observation_id, supersedes, status in rows:
        row = {
            "observation_id": observation_id,
            "type": "alpha",
            "locator": {"table": "1"},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "method_class": "measured_direct",
                "admission_status": status,
            },
        }
        if supersedes is not None:
            row["supersedes"] = supersedes
        extract["species"]["Na"]["observations"].append(row)
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    _assert_superseded_targets_are_live(result)
    return result


def assert_extract_source_mutation_fails(
    extract_path: Path,
    old: str,
    new: str,
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    assertion,
) -> None:
    """Run an extract assertion against a temporary file with one source cell changed."""
    source = extract_path.read_text(encoding="utf-8")
    assert source.count(old) == 1
    mutated_path = tmp_path / extract_path.name
    mutated_path.write_text(source.replace(old, new, 1), encoding="utf-8")
    module = sys.modules[assertion.__module__]
    monkeypatch.setattr(module, "EXTRACT", mutated_path)
    with pytest.raises(AssertionError):
        assertion()


def _assert_superseded_targets_are_live(result: MigrationResult) -> None:
    observations = result.observations
    for observation in observations.values():
        target_id = observation.admission.superseded_by
        if target_id is None:
            continue
        assert target_id in observations
        assert observations[target_id].admission.status in {
            AdmissionStatus.ADMITTED, AdmissionStatus.PENDING
        }


@pytest.mark.parametrize("order", list(itertools.permutations(("A", "B", "C"))))
def test_g04_supersedes_chain_is_order_independent_and_flattened(
    tmp_path: Path, order: tuple[str, ...]
) -> None:
    specs = {
        "A": (None, "admitted"),
        "B": ("A", "admitted"),
        "C": ("B", "admitted"),
    }
    result = _migrate_supersedes_rows(
        tmp_path, [(name, *specs[name]) for name in order]
    )
    assert (
        result.observations["fixture-source::A"].admission.superseded_by
        == "fixture-source::C"
    )
    assert (
        result.observations["fixture-source::B"].admission.superseded_by
        == "fixture-source::C"
    )
    assert (
        result.observations["fixture-source::C"].admission.status
        is AdmissionStatus.ADMITTED
    )


def test_g04_supersedes_cycle_keeps_rows_live_and_emits_hard_issue(
    tmp_path: Path,
) -> None:
    result = _migrate_supersedes_rows(
        tmp_path, [("A", "B", "admitted"), ("B", "A", "admitted")]
    )
    for name in ("A", "B"):
        row = result.observations[f"fixture-source::{name}"]
        assert row.admission.status is AdmissionStatus.ADMITTED
        assert row.admission.superseded_by is None
    assert any(
        issue.reason is RefusalReason.INVALID_SOURCE
        and "supersedes_cycle" in issue.detail
        and "fixture-source::A" in issue.detail
        and "fixture-source::B" in issue.detail
        for issue in result.validation.hard_issues
    )


def test_g04_competing_superseders_keep_green_precedence(tmp_path: Path) -> None:
    result = _migrate_supersedes_rows(
        tmp_path,
        [("A", None, "admitted"), ("B", "A", "admitted"), ("C", "A", "admitted")],
    )
    assert (
        result.observations["fixture-source::A"].admission.superseded_by
        == "fixture-source::C"
    )
    assert (
        result.observations["fixture-source::B"].admission.status
        is AdmissionStatus.ADMITTED
    )
    assert (
        result.observations["fixture-source::C"].admission.status
        is AdmissionStatus.ADMITTED
    )


def _stage_keyed_children(
    tmp_path: Path,
    specs: list[tuple[str, str, str | None]],
) -> Migrator:
    """Build admitted rows, then give each a temperature and a ``:row=`` id.

    ``specs`` entries are ``(stored_id, row_label, temperature_K or None)``.
    """

    from simulator.battery.records import State

    result = _migrate_supersedes_rows(
        tmp_path, [(stored_id, None, "admitted") for stored_id, _row, _temp in specs]
    )
    staged = {}
    for stored_id, row_label, temperature in specs:
        observation = result.observations.pop(f"fixture-source::{stored_id}")
        identity = observation.identity
        if temperature is None:
            identity = replace(identity, temperature_K=None)
        else:
            identity = replace(identity, temperature_K=State.of(Decimal(temperature)))
        observation_id = f"fixture-source::{stored_id}::T={temperature}:row={row_label}"
        staged[observation_id] = replace(
            observation, observation_id=observation_id, identity=identity
        )
    result.observations = staged
    migrator = Migrator(tmp_path)
    migrator.result = result
    return migrator


def test_g04_singleton_explosion_requires_same_measurement_key(tmp_path: Path) -> None:
    migrator = _stage_keyed_children(
        tmp_path,
        [("A-child", "a", "1000"), ("B-child", "b", "2000")],
    )
    parent_a = "fixture-source::A"
    parent_b = "fixture-source::B"
    child_a = "fixture-source::A-child::T=1000:row=a"
    child_b = "fixture-source::B-child::T=2000:row=b"
    migrator._exploded_children = {parent_a: [child_a], parent_b: [child_b]}
    sample = migrator.result.observations[child_a]
    migrator._pending_supersedes = [
        (parent_a, parent_b, sample.experiment_id, sample.locator, "fixture-source.yaml")
    ]

    migrator._apply_supersedes()

    kept = migrator.result.observations[child_a]
    assert kept.admission.status is AdmissionStatus.ADMITTED
    assert kept.admission.superseded_by is None
    assert any(
        "no unique matching row" in (entry.why or "") and "row left live" in (entry.why or "")
        for entry in migrator.result.queue
    )
    _assert_superseded_targets_are_live(migrator.result)


def test_g04_exploded_row_without_correspondence_stays_live(tmp_path: Path) -> None:
    migrator = _stage_keyed_children(
        tmp_path,
        [("A-a", "a", "1000"), ("A-b", "b", "2000"), ("B-a", "a", "1000")],
    )
    parent_a = "fixture-source::A"
    parent_b = "fixture-source::B"
    row_a = "fixture-source::A-a::T=1000:row=a"
    row_b = "fixture-source::A-b::T=2000:row=b"
    successor = "fixture-source::B-a::T=1000:row=a"
    migrator._exploded_children = {
        parent_a: [row_a, row_b],
        parent_b: [successor],
    }
    sample = migrator.result.observations[row_a]
    migrator._pending_supersedes = [
        (parent_a, parent_b, sample.experiment_id, sample.locator, "fixture-source.yaml")
    ]

    migrator._apply_supersedes()

    matched = migrator.result.observations[row_a]
    unmatched = migrator.result.observations[row_b]
    assert matched.admission.status is AdmissionStatus.SUPERSEDED
    assert matched.admission.superseded_by == successor
    assert unmatched.admission.status is AdmissionStatus.ADMITTED
    assert unmatched.admission.superseded_by is None
    assert any(
        row_b in (entry.why or "") and "row left live" in (entry.why or "")
        for entry in migrator.result.queue
    )
    _assert_superseded_targets_are_live(migrator.result)


def test_g04_unexpanded_shell_without_key_follows_exploded_series(
    tmp_path: Path,
) -> None:
    migrator = _stage_keyed_children(
        tmp_path,
        [("shell", "shell", None), ("B-b", "b", "2000"), ("B-a", "a", "1000")],
    )
    shell_id = "fixture-source::shell::T=None:row=shell"
    child_a = "fixture-source::B-a::T=1000:row=a"
    child_b = "fixture-source::B-b::T=2000:row=b"
    parent_b = "fixture-source::B"
    migrator._exploded_children = {parent_b: [child_b, child_a]}
    sample = migrator.result.observations[shell_id]
    migrator._pending_supersedes = [
        (shell_id, parent_b, sample.experiment_id, sample.locator, "fixture-source.yaml")
    ]

    migrator._apply_supersedes()

    shell = migrator.result.observations[shell_id]
    assert shell.admission.status is AdmissionStatus.SUPERSEDED
    assert shell.admission.superseded_by == min(child_a, child_b)
    _assert_superseded_targets_are_live(migrator.result)


@pytest.mark.parametrize("temperature_kind", ["absent", "unknown"])
def test_g04_numeric_row_without_temperature_stays_live(
    tmp_path: Path, temperature_kind: str
) -> None:
    from types import SimpleNamespace

    from simulator.battery.score import comparison_candidates

    migrator = _stage_keyed_children(
        tmp_path,
        [("A", "a", None), ("B-a", "a", "1000"), ("B-b", "b", "2000")],
    )
    staged_id = "fixture-source::A::T=None:row=a"
    old = migrator.result.observations.pop(staged_id)
    temperature = (
        None if temperature_kind == "absent" else State.unknown("not printed")
    )
    old = replace(
        old,
        observation_id="fixture-source::A",
        identity=replace(old.identity, temperature_K=temperature),
        value=Value(ValueKind.POINT, point=Decimal("0.7")),
    )
    migrator.result.observations[old.observation_id] = old
    children = sorted(
        oid for oid in migrator.result.observations if oid != old.observation_id
    )
    for child_id in children:
        migrator.result.observations[child_id] = replace(
            migrator.result.observations[child_id],
            value=Value(ValueKind.POINT, point=Decimal("0.8")),
        )
    migrator._exploded_children = {"fixture-source::B": children}
    migrator._pending_supersedes = [
        (
            old.observation_id,
            "fixture-source::B",
            old.experiment_id,
            old.locator,
            "fixture-source.yaml",
        )
    ]
    before = comparison_candidates(
        SimpleNamespace(observations=migrator.result.observations)
    )

    migrator._apply_supersedes()

    kept = migrator.result.observations[old.observation_id]
    after = comparison_candidates(
        SimpleNamespace(observations=migrator.result.observations)
    )
    diagnostics = [
        entry
        for entry in migrator.result.queue
        if entry.why
        and "no unique matching row" in entry.why
        and "row left live" in entry.why
    ]
    assert kept.admission.status is AdmissionStatus.ADMITTED
    assert kept.admission.superseded_by is None
    assert [row.observation_id for row in after] == [
        row.observation_id for row in before
    ]
    assert len(diagnostics) == 1
    assert old.observation_id in (diagnostics[0].why or "")
    _assert_superseded_targets_are_live(migrator.result)


def test_g04_correspondence_diagnostic_follows_the_final_successor_set(
    tmp_path: Path,
) -> None:
    migrator = _stage_keyed_children(
        tmp_path,
        [
            ("A-a", "a", "1000"),
            ("A-b", "b", "2000"),
            ("A-c", "c", "1800"),
            ("E-b", "b", "2000"),
            ("B-a", "a", "1000"),
            ("C-x", "x", "1500"),
            ("D-a", "a", "1000"),
        ],
    )
    ids = {
        "A-a": "fixture-source::A-a::T=1000:row=a",
        "A-b": "fixture-source::A-b::T=2000:row=b",
        "A-c": "fixture-source::A-c::T=1800:row=c",
        "E-b": "fixture-source::E-b::T=2000:row=b",
        "B-a": "fixture-source::B-a::T=1000:row=a",
        "C-x": "fixture-source::C-x::T=1500:row=x",
        "D-a": "fixture-source::D-a::T=1000:row=a",
    }
    migrator._exploded_children = {
        "fixture-source::A": [ids["A-a"], ids["A-b"], ids["A-c"]],
        "fixture-source::E": [ids["E-b"]],
        "fixture-source::B": [ids["B-a"]],
        "fixture-source::C": [ids["C-x"]],
        "fixture-source::D": [ids["D-a"]],
    }
    sample = migrator.result.observations[ids["A-a"]]
    migrator._pending_supersedes = [
        (
            "fixture-source::A",
            successor,
            sample.experiment_id,
            sample.locator,
            "fixture-source.yaml",
        )
        for successor in (
            "fixture-source::E",
            "fixture-source::B",
            "fixture-source::C",
            "fixture-source::D",
        )
    ]

    migrator._apply_supersedes()

    matched_later = migrator.result.observations[ids["A-a"]]
    matched_earlier = migrator.result.observations[ids["A-b"]]
    unmatched = migrator.result.observations[ids["A-c"]]
    assert matched_later.admission.status is AdmissionStatus.SUPERSEDED
    assert matched_later.admission.superseded_by == ids["D-a"]
    assert matched_earlier.admission.status is AdmissionStatus.SUPERSEDED
    assert matched_earlier.admission.superseded_by == ids["E-b"]
    assert unmatched.admission.status is AdmissionStatus.ADMITTED
    assert unmatched.admission.superseded_by is None
    live_notes = [
        entry
        for entry in migrator.result.queue
        if entry.why and "row left live" in entry.why
    ]
    assert len(live_notes) == 1
    assert ids["A-c"] in (live_notes[0].why or "")
    assert ids["A-a"] not in (live_notes[0].why or "")
    assert ids["A-b"] not in (live_notes[0].why or "")
    _assert_superseded_targets_are_live(migrator.result)


def test_g04_rejected_superseder_does_not_supersede_measured_row(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = [
        {
            "observation_id": "measured_row",
            "type": "alpha",
            "locator": {"table": "1"},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "method_class": "measured_direct",
                "admission_status": "admitted",
            },
        },
        {
            "observation_id": "rejected_figure_row",
            "supersedes": "measured_row",
            "type": "alpha",
            "locator": {"figure": "1"},
            "phase": "gas",
            "values": {
                "quantity": "unknown_figure_quantity",
                "method_class": "figure_only",
                "admission_status": "rejected",
                "reason": "figure digitisation has no numeric point",
            },
        },
    ]
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)

    measured = result.observations["fixture-source::measured_row"]
    assert measured.admission.status in {
        AdmissionStatus.ADMITTED,
        AdmissionStatus.PENDING,
    }
    assert measured.admission.superseded_by is None


def test_g04_dangling_superseder_chain_keeps_measured_row_live(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = [
        {
            "observation_id": "measured_row",
            "type": "alpha",
            "locator": {"table": "1"},
            "phase": "gas",
            "values": {
                "quantity": "literature_vaporization_coefficient",
                "method_class": "measured_direct",
                "admission_status": "admitted",
            },
        }
    ]
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    measured = result.observations["fixture-source::measured_row"]
    dangling = replace(
        measured,
        observation_id="fixture-source::dangling_intermediate",
        admission=replace(
            measured.admission,
            status=AdmissionStatus.SUPERSEDED,
            reason="superseded test fixture",
            superseded_by="fixture-source::missing_terminal",
        ),
    )
    result.observations[dangling.observation_id] = dangling
    migrator = Migrator(tmp_path)
    migrator.result = result
    migrator._pending_supersedes = [
        (
            measured.observation_id,
            dangling.observation_id,
            measured.experiment_id,
            measured.locator,
            "data/literature/extracts/fixture-source.yaml",
        )
    ]

    migrator._apply_supersedes()

    assert measured.admission.status is AdmissionStatus.ADMITTED
    assert measured.admission.superseded_by is None


def test_h03_pressure_conversion_keeps_derivation_trail() -> None:
    env = pressure_from_equipment(
        {"chamber_pressure": {"value": 1, "units": "Torr", "locator": {"table": "1"}}}
    )
    located = env.total_pressure_Pa
    assert located.state.is_value
    assert located.inference is not None
    assert located.inference.relation == "Torr_to_Pa"
    joined = " ".join(located.inference.inputs)
    assert "101325" in joined and "760" in joined
    params = dict(located.inference.parameters)
    assert "factor" in params
    assert params["factor"].state.is_value
    tiny = pressure_from_equipment(
        {
            "chamber_pressure": {
                "value": "1.0e-05",
                "units": "Torr",
                "locator": {"figure": "8"},
            }
        }
    )
    assert tiny.total_pressure_Pa.inference is not None
    assert tiny.total_pressure_Pa.inference.relation == "Torr_to_Pa"
    assert tiny.total_pressure_Pa.state.value.point == as_decimal("1.0e-05") * as_decimal(
        "101325"
    ) / as_decimal("760")


def test_g03_blank_pressure_unit_is_unknown() -> None:
    pa, why = convert_pressure_to_pa(1, "")
    assert pa is None
    assert why is not None and "unit" in why.lower()
    env = pressure_from_equipment(
        {"chamber_pressure": {"value": 1, "units": "", "locator": {"table": "1"}}}
    )
    assert env.total_pressure_Pa.state.is_unknown
    pa_ok, trail = convert_pressure_to_pa(1, "Pa")
    assert pa_ok == 1
    assert trail == "identity:Pa"
    pressure_kbar, kbar_trail = convert_pressure_to_pa("0.001", "kbar")
    assert pressure_kbar == Decimal("100000")
    assert kbar_trail == "kbar_to_Pa"
    t, why_t = convert_temperature_to_k(1200, "")
    assert t is None
    assert why_t is not None and "unit" in why_t.lower()
    area, why_a = convert_area_to_m2(1, "")
    assert area is None and why_a is not None
    mass, why_m = convert_mass_to_kg(1, "")
    assert mass is None and why_m is not None


def test_temperature_conversion_accepts_strict_thousands_grouping() -> None:
    _assert_ma_grouped_kelvin_pins(convert_temperature_to_k)

    for token in ("1 10", "12 3456", "1  723", "1,693"):
        temperature, reason = convert_temperature_to_k(token, "K")
        assert temperature is None
        assert reason == "temperature value is not numeric"


def _assert_ma_grouped_kelvin_pins(converter) -> None:
    for token, expected_kelvin in (
        ("1 673", "1673"),
        ("1 693", "1693"),
        ("1 703", "1703"),
        ("1 723", "1723"),
        ("1 733", "1733"),
        ("1 743", "1743"),
        ("1 753", "1753"),
        ("1 773", "1773"),
    ):
        temperature, trail = converter(token, "K")
        assert temperature == Decimal(expected_kelvin)
        assert trail == "identity:K"


def _assert_ma_grouped_bench_temperature() -> None:
    from simulator.battery.migrate import bench_from_plain

    extract = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/ma-wang-wu-zhu-zhao-2015-cmas-liquidus-13.yaml").read_text()
    )
    # Ma's grouped temperature is an observation/fidelity sample, not an
    # existing bench fact. Feed its exact printed scalar through the registry
    # state reader that previously crashed on grouped numbers.
    sample = extract["fidelity_samples"][0]
    assert sample["value"] == "1 693"
    payload = extract["benches"][0]
    bench = bench_from_plain(dict(
        payload,
        work_id=extract["source"]["doi"],
        other_facts=[*payload["other_facts"], {
            "name": "temperature", "unit": "K",
            "value": {"state": {"tag": "value", "value": sample["value"]},
                      "locator": sample["locator"]},
        }],
    ))
    assert bench.other_facts[-1].value.state.value.point == Decimal("1693")


def test_ma_grouped_bench_temperature() -> None:
    _assert_ma_grouped_bench_temperature()


def test_ma_grouped_temperature_pins_fail_without_shared_parser(monkeypatch) -> None:
    from decimal import InvalidOperation
    from simulator.battery import records

    monkeypatch.setattr(records, "_decimal_from_scalar", Decimal)
    with pytest.raises(InvalidOperation):
        _assert_ma_grouped_bench_temperature()
    with pytest.raises(AssertionError):
        _assert_ma_grouped_kelvin_pins(convert_temperature_to_k)


@pytest.mark.parametrize(("token", "expected"), [
    ("1 693", "1693"), ("+12 345.60", "12345.60"),
    ("-123\u2009456", "-123456"), ("1\u202f234\u00a0567.8", "1234567.8"),
    ("1\u00a0693", "1693"), ("1693.50", "1693.50"), ("1e3", "1000"),
])
def test_grouped_decimal_accepts(token, expected) -> None:
    from simulator.battery.records import as_decimal

    assert as_decimal(token) == Decimal(expected)
    assert convert_temperature_to_k(token, "K") == (Decimal(expected), "identity:K")


@pytest.mark.parametrize("token", [
    "1 69", "16 93", "1  693", "1,693", "1234 567", "1 2345",
    "1\t693", "1 693.", "1 693e2", "1 693.4 5", "1 693_000",
])
def test_grouped_decimal_rejects(token) -> None:
    from decimal import InvalidOperation
    from simulator.battery.records import as_decimal

    with pytest.raises(InvalidOperation):
        as_decimal(token)
    assert convert_temperature_to_k(token, "K") == (None, "temperature value is not numeric")


def test_density_unit_conversion_and_declared_field_fallback() -> None:
    for units in ("g/cm3", "g/cm3 as printed", "g cm^-3", "g cm-3"):
        converted, trail = convert_density_to_kg_per_m3(Decimal("2"), units)
        assert converted == Decimal("2000")
        assert trail == "g_per_cm3_to_kg_per_m3"

    for units in ("kg/m3", "kg/m^3", "kg/m³", "kg_per_m3"):
        converted, trail = convert_density_to_kg_per_m3(Decimal("2500"), units)
        assert converted == Decimal("2500")
        assert trail == "as_published"

    converted, reason = convert_density_to_kg_per_m3(Decimal("2"), "stones/litre")
    assert converted is None
    assert reason == "unmapped density unit 'stones/litre'"

    fallback = select_declared_source(
        Quantity.DENSITY,
        "unknown density unit",
        {
            "density_g_cm3": "3.03",
            "density_kg_m3_also_printed": "3030",
        },
    )
    assert fallback.available
    assert fallback.amount == Decimal("3030")
    assert fallback.field_name == "density_kg_m3_also_printed"
    assert fallback.unit_trail == "as_published"

    decorated = select_declared_source(
        Quantity.DENSITY,
        "g/cm3",
        {"density_other": "3"},
    )
    assert decorated.available
    assert decorated.amount == Decimal("3000")
    assert decorated.unit_trail == "g_per_cm3_to_kg_per_m3"


def test_shaw_quoted_density_migrates_with_canonical_unit_derivation() -> None:
    # b-985 moved shaw_2023_lms1_quoted_spec_density onto the extract context
    # row. The g/cm3 derivation that used to ride on the observation remains
    # the production conversion: 3.03 g/cm3 -> 3030 kg/m3.
    from simulator.battery.migrate import conversion_derivation

    selection = select_declared_source(
        Quantity.DENSITY,
        "g/cm3 as printed",
        {"density_g_cm3": "3.03"},
    )
    assert selection.value.kind is ValueKind.POINT
    assert selection.amount == Decimal("3030")
    derivation = conversion_derivation(selection.unit_trail, "3.03", None)
    assert derivation is not None
    assert derivation.output_unit == "kg_per_m3"
    assert derivation.relation == "g_per_cm3_to_kg_per_m3"
    parameters = dict(derivation.parameters)
    assert parameters["original"].state.value == Decimal("3.03")
    assert parameters["factor"].state.value == Decimal("1000")


def test_h13_canonical_phase_tokens_are_reviewed_identity() -> None:
    from simulator.battery.migrate import PHASE_MAP

    for spelling, token in (
        ("aq", Phase.AQ),
        ("glass", Phase.GLASS),
        ("quenched silicate glass", Phase.GLASS),
        ("quenched synthetic Martian basalt glass", Phase.GLASS),
        ("quenched peridotite glass", Phase.GLASS),
        ("supercooled_l", Phase.SUPERCOOLED_L),
        ("g", Phase.G),
        ("cr", Phase.CR),
        ("l", Phase.L),
    ):
        assert PHASE_MAP[spelling] is token
        mapped, why = map_phase(spelling)
        assert mapped.is_value and mapped.value is token and why is None
    mapped, why = map_phase("silicate_melt")
    assert mapped.is_unknown and why is not None

    for spelling in (
        "c",
        "quenched_silicate_glass",
        "quenched silicate glass; recalculated",
    ):
        assert spelling not in PHASE_MAP
        mapped, why = map_phase(spelling)
        assert mapped.is_unknown and why is not None


def test_g01_map_phase_refuses_heuristics() -> None:
    mapped, why = map_phase("gas")
    assert mapped.is_value and mapped.value is Phase.G and why is None
    mapped, why = map_phase("condensed_solid")
    assert mapped.is_value and mapped.value is Phase.CR and why is None
    mapped, why = map_phase("")
    assert mapped.is_unknown and why is not None
    mapped, why = map_phase("ref")
    assert mapped.is_unknown
    mapped, why = map_phase("cr,l")
    assert mapped.is_unknown
    mapped, why = map_phase("silicate_melt")
    assert mapped.is_unknown


def test_t1569_distin_liquid_slag_phase_is_reviewed_identity() -> None:
    mapped, why = map_phase("liquid FeO-SiO2 slag")
    assert mapped.is_value and mapped.value is Phase.L and why is None


def test_t998_alkali_source_tokens_are_closed() -> None:
    from simulator.battery.enums import METHOD_TOKEN_ALIASES
    from simulator.battery.migrate import PHASE_MAP

    assert (
        QUANTITY_ALIASES["evaporation_coefficient_gamma_equals_alpha"]
        is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    )
    assert QUANTITY_ALIASES["log10_K_star_equilibrium_fit"] is Quantity.LOG10_K_STAR
    assert PHASE_MAP["basaltic_silicate_melt"] is Phase.L
    assert PHASE_MAP["silicate_melt_ferrobasalt_FCMAS"] is Phase.L
    assert (
        METHOD_TOKEN_ALIASES["langmuir_free_evaporation"]
        is MethodToken.LANGMUIR_FREE_EVAPORATION
    )
    assert (
        METHOD_TOKEN_ALIASES["open_furnace_apparent"]
        is MethodToken.LANGMUIR_FREE_EVAPORATION
    )


def test_t998_admitted_source_rows_survive_migration(tmp_path: Path) -> None:
    zhang = _migrate_real_extract(tmp_path / "zhang", "kems-006-zhang-2021.yaml")
    zhang_rows = [
        observation
        for observation in zhang.observations.values()
        if "zhang_2021_table4_" in observation.observation_id
    ]
    products = sorted(
        (str(observation.identity.species.formula), str(observation.identity.temperature_K.value), str(observation.value.point))
        for observation in zhang_rows
        if observation.value.kind is ValueKind.POINT
    )
    assert products == [
        ("K", "1473.15", "6.9E-8"),
        ("K", "1673.15", "0.00000111"),
        ("Na", "1473.15", "0.0000032"),
        ("Na", "1673.15", "0.0000262"),
    ]
    assert {row.provenance["scoring"]["oxide_formula"] for row in zhang_rows} == {
        "K2O",
        "Na2O",
    }
    assert {row.provenance["scoring"]["gamma_basis"] for row in zhang_rows} == {
        "single_cation",
    }
    assert {
        row.provenance["scoring"]["gamma_basis_quote"] for row in zhang_rows
    } == {
        "Table 4 p. 74: ΓNaO0.5",
        "Table 4 p. 74: ΓKO0.5",
    }

    sossi = _migrate_real_extract(tmp_path / "sossi", "kems-012-sossi-2019.yaml")
    target = [
        observation
        for observation in sossi.observations.values()
        if observation.observation_id.split("::", 1)[-1].split("::T=", 1)[0]
        in {
            "sossi_2019_na_logKstar_table3_quoted_20260906",
            "sossi_2019_k_logKstar_table3_quoted_20260906",
            "sossi_2019_na_table4_gamma_this_work_quoted_20260906",
            "sossi_2019_k_table4_gamma_this_work_quoted_20260906",
        }
    ]
    assert len(target) == 4
    assert {row.admission.status for row in target} == {AdmissionStatus.ADMITTED}
    assert {
        (
            row.identity.species.formula,
            quantity_token(row.identity),
            str(row.value.point),
        )
        for row in target
    } == {
        ("Na", Quantity.LOG10_K_STAR, "-4.25"),
        ("K", Quantity.LOG10_K_STAR, "-3.95"),
        ("Na", Quantity.ACTIVITY_COEFFICIENT, "0.001"),
        ("K", Quantity.ACTIVITY_COEFFICIENT, "0.00022"),
    }
    assert {quantity_token(row.identity) for row in target} == {
        Quantity.LOG10_K_STAR,
        Quantity.ACTIVITY_COEFFICIENT,
    }
    assert all(row.derived_from == ("tables:kems-012-sossi-2019",) for row in target)
    assert {row.derivation.relation for row in target if row.derivation} == {
        "nonlinear_least_squares_K_star_fit",
        "K_star_over_alpha_e_and_pure_system_equilibrium_constant",
    }


def test_t998_plante_reduced_derivation_keeps_registered_table_input(
    tmp_path: Path,
) -> None:
    plante = _migrate_real_extract(
        tmp_path / "plante",
        "kems-042-plante-1979.yaml",
        use_repository_index_row=True,
    )
    row = plante.observations[
        "kems-042-plante-1979::plante1979_table2_k2o_s1104_000_1302K"
    ]

    assert row.evidence.original_method_class == "directly_reduced_measurement"
    assert row.derivation is not None
    assert row.derivation.relation.startswith("Plante eq. (2)")
    assert "eq. (3)" in row.derivation.relation
    assert "eq. (5)" in row.derivation.relation
    assert row.derivation.inputs == ("tables:kems-042-plante-1979",)

    work = plante.works[plante.experiments[row.experiment_id].work_id]
    assert row.derivation.inputs[0] in {
        asset.asset_id for asset in work.source_files.files
    }


def test_g2_paren_phase_aliases_map_gas_and_condensed() -> None:
    mapped, why = map_phase("(g)")
    assert mapped.is_value and mapped.value is Phase.G and why is None
    mapped, why = map_phase("(c)")
    assert mapped.is_value and mapped.value is Phase.CR and why is None
    # Multi-phase spans stay unknown in this lane.
    mapped, why = map_phase("(c,l)")
    assert mapped.is_unknown and why == "(c,l)"
    mapped, why = map_phase("(c, l)")
    assert mapped.is_unknown and why == "(c, l)"


def test_g2_paren_phase_alias_mutation_proof() -> None:
    from simulator.battery import migrate as migrate_mod

    live_g, _ = map_phase("(g)")
    live_c, _ = map_phase("(c)")
    assert live_g.is_value and live_g.value is Phase.G
    assert live_c.is_value and live_c.value is Phase.CR

    saved_g = migrate_mod.PHASE_MAP.pop("(g)", None)
    saved_c = migrate_mod.PHASE_MAP.pop("(c)", None)
    try:
        mutant_g, why_g = map_phase("(g)")
        mutant_c, why_c = map_phase("(c)")
        assert mutant_g.is_unknown and "not in the closed automatic map" in (mutant_g.reason or "")
        assert mutant_c.is_unknown and "not in the closed automatic map" in (mutant_c.reason or "")
        assert why_g == "(g)" and why_c == "(c)"
    finally:
        if saved_g is not None:
            migrate_mod.PHASE_MAP["(g)"] = saved_g
        if saved_c is not None:
            migrate_mod.PHASE_MAP["(c)"] = saved_c

    restored_g, _ = map_phase("(g)")
    restored_c, _ = map_phase("(c)")
    assert restored_g.is_value and restored_g.value is Phase.G
    assert restored_c.is_value and restored_c.value is Phase.CR


def test_g2_paren_phase_migrate_kelley_record(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, "kelley-1960-usbm-b584", "table-332.json")
    result = migrate(root, write=False)
    obs_list = [
        obs
        for oid, obs in result.observations.items()
        if "table-332" in oid or "kelley-1960-usbm-b584" in oid
    ]
    assert obs_list
    phases = [obs.identity.species.phase for obs in obs_list]
    assert all(phase.is_value and phase.value is Phase.G for phase in phases)
    assert all(
        "not in the closed automatic map" not in (phase.reason or "")
        for phase in phases
    )


def test_h01_bare_series_T_P_without_units_stay_unknown(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["units"] = ""
    row["values"]["series"] = [{"T": 1200, "P": 1}]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    temp = obs.identity.temperature_K
    assert temp is not None and temp.is_unknown, temp
    assert temp.value != 1200
    assert obs.value.kind is not ValueKind.POINT or obs.value.point != 1
    assert obs.value.kind.value in {"unavailable", "unknown"} or (
        obs.value.kind is ValueKind.POINT and obs.derivation is None
    )
    assert obs.value.kind is ValueKind.UNAVAILABLE
    axes = {(e.observation_id, tuple(e.axes), e.why) for e in result.queue}
    assert any("temperature" in (why or "").lower() or "temperature_K" in axes_
               for _oid, axes_, why in axes)
    assert any("value" in axes_ or "unit" in (why or "").lower()
               for _oid, axes_, why in axes)


def test_h01_explicit_T_K_pressure_atm_still_converts(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    result = migrate(root, write=False)
    points = [
        o
        for o in result.observations.values()
        if o.observation_id.startswith("fixture-source::na_psat")
    ]
    assert len(points) == 2
    assert all(p.identity.temperature_K is not None and p.identity.temperature_K.is_value
               for p in points)
    assert {p.identity.temperature_K.value for p in points} == {1200, 1300} or (
        {float(p.identity.temperature_K.value) for p in points} == {1200.0, 1300.0}
    )
    assert all(p.value.kind is ValueKind.POINT for p in points)
    assert all(
        p.derivation is not None
        and p.derivation.relation == (
            "atm_to_Pa; species.phase=gas derived from quantity=p_sat "
            "(p_sat identity names the gas species)"
        )
        for p in points
    )


def test_point_selection_preserves_approximate_flag(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["values"].pop("series")
    row["values"].update(
        {"T_K": 1200, "pressure_atm": 1.0, "approximate": True}
    )

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    obs = result.observations["fixture-source::na_psat"]

    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == 101325
    assert obs.value.approximate is True
    assert obs.identity.temperature_K is not None
    assert obs.identity.temperature_K.is_value
    assert obs.identity.temperature_K.value == 1200


def test_h01_blank_sample_area_units_queued_and_sample_transferred(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["equipment"] = {
        "sample_surface_area": {"value": 1, "units": "", "locator": {"table": "I"}},
        "sample": {
            "mass": {"value": 10, "units": "g", "locator": {"table": "I"}},
            "form": "powder",
        },
    }
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    exp = result.experiments[obs.experiment_id]
    area = exp.apparatus.geometry.exposed_area_m2 if exp.apparatus and exp.apparatus.geometry else None
    assert area is not None and area.state.is_unknown
    assert any(
        "exposed_area" in (e.axes or ()) or "area" in (e.why or "").lower()
        for e in result.queue
    )
    assert exp.sample.mass_kg is not None
    assert exp.sample.mass_kg.state.is_value
    assert exp.sample.form is not None
    assert exp.sample.form.state.is_value
    assert exp.sample.form.state.value == "powder"


def test_h01_sample_volume_cm3_is_stored_as_m3(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["equipment"] = {
        "sample_volume_cm3": {"value": 0.25, "locator": {"table": "2"}},
    }
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    volume = result.experiments[obs.experiment_id].sample.volume_m3
    assert volume is not None and volume.state.is_value
    assert volume.state.value.kind is ValueKind.POINT
    assert volume.state.value.point == as_decimal("0.00000025")
    assert volume.inference is not None
    assert volume.inference.relation == "cm3_to_m3"
    assert volume.locator is not None and volume.locator.table == "2"


def test_takeda_single_printed_gamma_values_migrate_as_points(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path, "takeda-1990-sn-slag-matertrans.yaml"
    )
    expected = {
        "takeda_1990_table1_gamma_10": Decimal("1.8"),
        "takeda_1990_table1_gamma_13": Decimal("1.7"),
        "takeda_1990_table1_gamma_14": Decimal("0.9"),
    }

    assert result.validation is not None
    assert result.validation.hard_issues == ()
    for observation_id, gamma in expected.items():
        matches = [
            observation
            for key, observation in result.observations.items()
            if key.endswith(f"::{observation_id}")
        ]
        assert len(matches) == 1, observation_id
        observation = matches[0]
        assert observation.admission.status is AdmissionStatus.ADMITTED
        assert observation.identity.quantity.value is Quantity.ACTIVITY_COEFFICIENT
        assert observation.value.kind is ValueKind.POINT
        assert observation.value.point == gamma


def test_h02_activity_coefficient_uses_gamma_not_pressure(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"] = [
        {
            "observation_id": "gao15_gamma_s1_1low_polytherm",
            "type": "activity_coefficient",
            "locator": {"table": "S1"},
            "phase": "gas",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "series": [
                    {
                        "T_K": 1586.4,
                        "gamma": 0.0632,
                        "gamma_SD": 0.0558,
                        "p_Ga_Pa": 4.04e-05,
                        "p_O2_calc_Pa": 0.000112,
                        "K_Ga": 4.54e-15,
                        "delta_IW": 1.66,
                    }
                ],
            },
        },
        {
            "observation_id": "gao15_gamma_s2_1low_isotherm",
            "type": "activity_coefficient",
            "locator": {"table": "S2"},
            "phase": "gas",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "series": [{"T_K": 1741.9, "gamma": 0.0353, "p_Ga_Pa": 0.000881}],
            },
        },
        {
            "observation_id": "ino15_gamma_s1_1low_polytherm",
            "type": "activity_coefficient",
            "locator": {"table": "S1b"},
            "phase": "gas",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "series": [{"T_K": 1586.4, "gamma": 0.0527, "p_In_Pa": 6.69e-05}],
            },
        },
        {
            "observation_id": "ino15_gamma_s2_1low_isotherm",
            "type": "activity_coefficient",
            "locator": {"table": "S2b"},
            "phase": "gas",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "series": [{"T_K": 1741.9, "gamma": 0.0211, "p_In_Pa": 0.00032}],
            },
        },
    ]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    expected = {
        "gao15_gamma_s1_1low_polytherm": "0.0632",
        "gao15_gamma_s2_1low_isotherm": "0.0353",
        "ino15_gamma_s1_1low_polytherm": "0.0527",
        "ino15_gamma_s2_1low_isotherm": "0.0211",
    }
    for suffix, gamma in expected.items():
        points = [
            o
            for o in result.observations.values()
            if o.observation_id.startswith(f"fixture-source::{suffix}::")
        ]
        assert len(points) == 1, suffix
        obs = points[0]
        assert quantity_token(obs.identity) is Quantity.ACTIVITY_COEFFICIENT
        assert obs.value.kind is ValueKind.POINT
        assert obs.value.point == as_decimal(gamma)
        pressures = []
        # The stored coefficient must not equal a pressure column from its row.
        assert obs.value.point != as_decimal("4.04e-05")
        assert obs.value.point != as_decimal("0.000881")
        assert obs.value.point != as_decimal("6.69e-05")
        assert obs.value.point != as_decimal("0.00032")
        del pressures
    queued_axes = " ".join(e.why or "" for e in result.queue)
    assert "p_Ga_Pa" in queued_axes or "ancillary" in queued_axes.lower()


def test_h02_bischof_stored_gammas_match_source() -> None:
    from decimal import Decimal

    src_path = REPO_ROOT / "data" / "literature" / "extracts" / "kems-137-bischof-2023.yaml"
    store_path = (
        REPO_ROOT / "data" / "literature" / "extracts-v2" / "kems-137-bischof-2023.yaml"
    )
    if not src_path.is_file() or not store_path.is_file():
        pytest.skip("Bischof extract or v2 store not present")
    source = yaml.safe_load(src_path.read_text(encoding="utf-8"))
    stored = yaml.safe_load(store_path.read_text(encoding="utf-8"))
    first = {
        "bischof_2023_gao15_gamma_s1_1low_polytherm": ("1586.4", Decimal("0.0632")),
        "bischof_2023_gao15_gamma_s2_1low_isotherm": ("1741.9", Decimal("0.0353")),
        "bischof_2023_ino15_gamma_s1_1low_polytherm": ("1586.4", Decimal("0.0527")),
        "bischof_2023_ino15_gamma_s2_1low_isotherm": ("1741.9", Decimal("0.0211")),
    }
    by_id = {o["observation_id"]: o for o in stored["observations"]}
    for suffix, (temperature, gamma) in first.items():
        prefix = f"kems-137-bischof-2023::{suffix}::T={temperature}:"
        matches = [
            obs
            for oid, obs in by_id.items()
            if oid.startswith(prefix)
            and (obs.get("identity") or {}).get("quantity", {}).get("value")
            == "activity_coefficient"
            and Decimal(str((obs.get("value") or {}).get("point"))) == gamma
        ]
        assert len(matches) == 1, (suffix, temperature, gamma, matches)
        obs = matches[0]
        q = obs["identity"]["quantity"]
        assert q.get("value") == "activity_coefficient"
        assert Decimal(str(obs["value"]["point"])) == gamma
    source_gammas: list[Decimal] = []
    source_pressures: set[Decimal] = set()
    n_series_gamma = 0
    species = source.get("species") or {}
    for body in species.values():
        if not isinstance(body, dict):
            continue
        for row in body.get("observations") or []:
            values = row.get("values") or {}
            if values.get("quantity") != "activity_coefficient":
                continue
            if "gamma" in values:
                source_gammas.append(Decimal(str(values["gamma"])))
            for item in values.get("series") or []:
                if not isinstance(item, dict):
                    continue
                if "gamma" in item:
                    source_gammas.append(Decimal(str(item["gamma"])))
                    n_series_gamma += 1
                for pk in ("p_Ga_Pa", "p_In_Pa"):
                    if pk in item:
                        source_pressures.add(Decimal(str(item[pk])))
    stored_vals = []
    stored_series = 0
    for obs in stored["observations"]:
        q = obs.get("identity", {}).get("quantity", {})
        if q.get("value") != "activity_coefficient":
            continue
        if obs.get("value", {}).get("kind") != "point":
            continue
        stored_vals.append(Decimal(str(obs["value"]["point"])))
        if "::T=" in str(obs.get("observation_id") or ""):
            stored_series += 1
    assert n_series_gamma == 128
    assert stored_series == 128
    # Two preferred scalar γ averages were previously stored as T_range intervals.
    assert len(stored_vals) == 130
    gamma_set = set(source_gammas)
    for val in stored_vals:
        assert val in gamma_set
        assert val not in source_pressures


def _j01_series_fixture(quantity: str, series: list[dict]) -> dict:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["units"] = ""
    row["values"]["quantity"] = quantity
    row["values"]["series"] = series
    return extract


def test_j01_missing_declared_psat_does_not_take_gamma_or_value(tmp_path: Path) -> None:
    extract = _j01_series_fixture(
        "pure_Psat", [{"T_K": 1200, "gamma": 0.06, "value": 0.7}]
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.P_SAT
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert obs.value.point is None or obs.value.point != as_decimal("0.06")
    assert obs.value.point != as_decimal("0.7")
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_j01_missing_declared_activity_does_not_take_gamma(tmp_path: Path) -> None:
    extract = _j01_series_fixture(
        "activity", [{"T_K": 1200, "gamma": 0.06, "value": 0.7}]
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_j01_missing_declared_alpha_does_not_take_gamma(tmp_path: Path) -> None:
    extract = _j01_series_fixture(
        "evaporation_coefficient_alpha",
        [{"T_K": 1200, "gamma": 0.06, "value": 0.7}],
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_j01_explicit_pressure_atm_control_still_lifts(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    result = migrate(root, write=False)
    points = [
        o
        for o in result.observations.values()
        if o.observation_id.startswith("fixture-source::na_psat")
    ]
    assert len(points) == 2
    assert all(quantity_token(p.identity) is Quantity.P_SAT for p in points)
    assert all(p.value.kind is ValueKind.POINT for p in points)
    values = sorted(p.value.point for p in points)
    assert values[0] == atm_to_pa("1")
    assert values[1] == atm_to_pa("2")


def test_j01_fedkin_alpha_series_not_mass_loss_rate(tmp_path: Path) -> None:
    src = REPO_ROOT / "data" / "literature" / "extracts" / "kems-005-fedkin-2006.yaml"
    extract = load_cached_safe_yaml(src.read_text(encoding="utf-8"))
    root = _write_min_tree(tmp_path, extract)
    (root / "data" / "literature" / "extracts" / "kems-005-fedkin-2006.yaml").write_text(
        src.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / "data" / "literature" / "extracts" / "fixture-source.yaml").unlink()
    result = migrate(root, write=False)
    # 7baaf334b keeps Table 3 fit outputs as context. They are not mass-loss
    # observations, and they are not exploded _table3::T= points.
    assert not any(
        "_table3::T=" in observation.observation_id
        or "sio_hashimoto_table3_complete_b1::T=" in observation.observation_id
        for observation in result.observations.values()
    )
    assert not any(
        quantity_token(observation.identity) is Quantity.MASS_LOSS_RATE
        for observation in result.observations.values()
    )
    table3 = next(
        context
        for records in result.context_by_work.values()
        for context in records
        if context.get("table") == "3"
    )
    assert table3["type"] == "evaporation_coefficient_table_context"
    fe = next(row for row in table3["values"] if row["element"] == "Fe")
    fe_1973 = next(
        item for item in fe["temperature_values"] if item["T_K"] == 1973.0
    )
    assert as_decimal(str(fe_1973["alpha"])) == as_decimal("0.23")
    assert "mass_loss" not in table3["type"]


# Source-contract tables for the series census. Duplicated here on purpose:
# the test must not import the production selector as its expected-value oracle.
_CENSUS_QUANTITY_ALIASES = {
    "pure_Psat": "p_sat",
    "vapor_pressure": "p_sat",
    "partial_pressure": "p_partial",
    "partial_pressure_O2": "p_partial",
    "potassium_partial_pressure_as_published": "p_partial",
    "deltafG": "delta_fG",
    "delta_fG": "delta_fG",
    "delta_fG_kJ_mol": "delta_fG",
    "log10_Ce4plus_over_Ce3plus": "valence_ratio",
    "log10_Kf": "log10_Kf",
    "log10_kf": "log10_Kf",
    "log10_K_star_equilibrium_fit": "log10_K_star",
    "activity": "activity",
    "activity_coefficient": "activity_coefficient",
    "activity_coefficient_this_work": "activity_coefficient",
    "wagner_interaction_parameter": "interaction_parameter",
    "literature_vaporization_coefficient": "evaporation_coefficient_alpha",
    "alpha": "evaporation_coefficient_alpha",
    "evaporation_coefficient_alpha": "evaporation_coefficient_alpha",
    "evaporation_coefficient_gamma_equals_alpha": "evaporation_coefficient_alpha",
    "o2_yield": "o2_yield",
    "mass_loss_fraction": "mass_loss_fraction",
    "bulk_mass_loss_wt_pct": "mass_loss_fraction",
    "non_condensed_mass_loss_fraction": "mass_loss_fraction",
    "ion_current_ratio": "ion_intensity_ratio",
    "ion_intensity_ratio": "ion_intensity_ratio",
    "open_furnace_residue_composition_vs_time": "residue_component_composition",
    "residue_composition_vs_time": "residue_component_composition",
}
_CENSUS_CLOSED_QUANTITIES = {
    "p_sat",
    "p_partial",
    "p_reference",
    "fugacity",
    "log10_Kf",
    "delta_fH",
    "valence_ratio",
    "log10_K_star",
    "activity",
    "activity_coefficient",
    "evaporation_coefficient_alpha",
    "mass_loss_areal_density",
    "mass_loss_fraction",
    "mass_loss_fraction_vs_T",
    "yield_fraction",
    "o2_yield",
    "fe3_fe2_ratio",
    "ion_intensity_ratio",
    "delta_fG",
    "H_minus_H298",
    "partial_molar_enthalpy",
    "enthalpy_of_vaporization_2nd_law",
    "enthalpy_of_vaporization_3rd_law",
    "cp",
    "S",
    "evaporation_rate",
    "mass_loss_rate",
    "wall_deposit_mass",
    "transition_temperature",
    "viscosity",
    "density",
    "electrical_conductivity",
    "isotope_delta",
    "condensate_composition",
    "liquidus_composition",
    "evolved_gas_yield",
    "ion_intensity",
    "interaction_parameter",
    "residue_component_composition",
}
_CENSUS_TYPE_QUANTITY = {
    "psat_series": "p_sat",
    "gibbs_table": "delta_fG",
    "activity_coefficient": "activity_coefficient",
    "alpha": "evaporation_coefficient_alpha",
    "rate_series": "mass_loss_rate",
    "transition_point": "transition_temperature",
}
_CENSUS_UNIT_QUANTITY = {
    "dimensionless alpha vs t_k": "evaporation_coefficient_alpha",
    "dimensionless activity": "activity",
}
_CENSUS_PERCENT_FRACTION_QUANTITIES = {
    "mass_loss_fraction",
    "mass_loss_fraction_vs_T",
    "yield_fraction",
    "o2_yield",
}
_CENSUS_PRESSURE_FIELDS = (
    ("pressure_atm", "atm"),
    ("p_atm", "atm"),
    ("P_atm", "atm"),
    ("pressure_bar", "bar"),
    ("P_bar", "bar"),
    ("p_bar", "bar"),
    ("P_Pa", "Pa"),
    ("pressure_Pa", "Pa"),
    ("p_Pa", "Pa"),
    ("Pb_Torr", "Torr"),
    ("Pbar_Torr", "Torr"),
    ("Po_Torr", "Torr"),
)
_ATM = as_decimal("101325")
_BAR = as_decimal("100000")
_TORR = _ATM / as_decimal("760")


def _census_declared_quantity(obs_type: str | None, values: dict, units: str) -> str | None:
    raw = values.get("quantity") if isinstance(values, Mapping) else None
    if isinstance(raw, str) and raw in _CENSUS_QUANTITY_ALIASES:
        return _CENSUS_QUANTITY_ALIASES[raw]
    if isinstance(raw, str) and raw in _CENSUS_CLOSED_QUANTITIES:
        return raw
    if raw is None or raw == "":
        unit_key = str(units or "").strip().lower()
        if unit_key in _CENSUS_UNIT_QUANTITY:
            return _CENSUS_UNIT_QUANTITY[unit_key]
        if obs_type in _CENSUS_TYPE_QUANTITY:
            return _CENSUS_TYPE_QUANTITY[obs_type]
        return None
    return None


def _census_expected_point(item: dict, q_token: str | None, units: str):
    from decimal import Decimal, InvalidOperation

    def _num(raw):
        if raw is None or raw == "" or isinstance(raw, bool):
            return None
        try:
            return Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            return None

    if q_token is None:
        return None
    if q_token == "cp":
        amount = _num(item.get("cp"))
        if amount is None:
            return None
        # Same heat-capacity tokens as migrate._convert_compilation_amount:
        # whitespace is not part of the unit. J/mol/K (Chen 2019, 07d0feef1)
        # and J/mol K (Klemme 2011, cdad0b3cd) are stored as the printed joule cell.
        unit = (
            "".join(str(units or "").lower().split())
            .replace("·", "")
            .replace(".", "")
            .replace("deg-", "deg")
            .replace("_", "")
        )
        if unit in {
            "cal/mol/k",
            "cal/molk",
            "cal/degmole",
            "calmol^-1k^-1",
            "caldeg^-1gfw^-1",
            "caldeg-1gfw-1",
        }:
            # Beyer RI 8410 Table 1 prints Cp in thermochemical calories per degree-mole.
            return amount * as_decimal("4.184")
        if unit in {
            "j/mol/k",
            "j/molk",
            "j/degmole",
            "jk^-1mol^-1",
            "jmol^-1k^-1",
        }:
            return amount
        return None
    if q_token == "S":
        amount = next(
            (
                parsed
                for key in (
                    "entropy",
                    "entropy_recommended",
                    "entropy_third_law",
                    "entropy_spectrographic_or_molecular_constants",
                    "entropy_other_sources",
                    "value",
                )
                if (parsed := _num(item.get(key))) is not None
            ),
            None,
        )
        if amount is None:
            return None
        unit = (
            "".join(str(units or "").lower().split())
            .replace("·", "")
            .replace(".", "")
            .replace("deg-", "deg")
            .replace("_", "")
        )
        if unit in {
            "cal/mol/k",
            "cal/molk",
            "cal/degmole",
            "calmol^-1k^-1",
            "caldeg^-1gfw^-1",
            "caldeg-1gfw-1",
        }:
            # Beyer RI 8410 Tables 2-4 print S in thermochemical calories per degree-mole.
            return amount * as_decimal("4.184")
        if unit in {
            "j/mol/k",
            "j/molk",
            "j/degmole",
            "jk^-1mol^-1",
            "jmol^-1k^-1",
        }:
            return amount
        return None
    if q_token == "activity_coefficient":
        if "gamma" in item:
            return _num(item.get("gamma"))
        if "activity_coefficient" in item:
            return _num(item.get("activity_coefficient"))
        return None
    if q_token == "activity":
        return _num(item["activity"]) if "activity" in item else None
    if q_token == "evaporation_coefficient_alpha":
        if "alpha" in item:
            return _num(item["alpha"])
        # Zhang Table 4 prints alpha and MELTS Gamma separately; this task
        # admits the measured alpha·Gamma product for implied-alpha scoring.
        if "alpha_times_Gamma" in item:
            return _num(item["alpha_times_Gamma"])
        return None
    if q_token in {"evaporation_rate", "mass_loss_rate"}:
        selection = select_declared_source(
            Quantity(q_token), units or None, item
        )
        return selection.amount if selection.value.kind is ValueKind.POINT else None
    if q_token == "mass_loss_areal_density":
        amount = _num(item.get("mass_loss_areal_density"))
        converted, _relation = convert_areal_mass_to_kg_per_m2(amount, units)
        return converted
    if q_token == "transition_temperature":
        if "T_K" in item:
            return _num(item.get("T_K"))
        if "T_C" in item:
            amount = _num(item.get("T_C"))
            return None if amount is None else amount + as_decimal("273.15")
        return None
    if q_token in _CENSUS_PERCENT_FRACTION_QUANTITIES:
        candidates = [
            (key, value)
            for key, value in item.items()
            if isinstance(key, str)
            and (
                (
                    q_token in {"mass_loss_fraction", "mass_loss_fraction_vs_T"}
                    and "mass_loss" in key.lower()
                )
                or (
                    q_token == "yield_fraction"
                    and key in {"yield_fraction", "mass_yield_percent"}
                )
                or (
                    q_token == "o2_yield"
                    and key in {"o2_yield", "fraction_of_feedstock_oxygen_percent"}
                )
            )
        ]
        if not candidates:
            return None
        key, raw = candidates[0]
        amount = _num(raw)
        if amount is None:
            return None
        key_lower = key.lower()
        unit_lower = str(units or "").strip().lower().replace(" ", "")
        if key_lower.endswith(("_pct", "_percent", "_wt_pct")) or unit_lower in {
            "percent",
            "pct",
            "wt_percent",
            "wt%",
            "wt_pct",
            "%",
        }:
            return amount / as_decimal("100")
        return amount
    if q_token == "H_minus_H298":
        # Heat-content series (first adopter: abdul-2023-cao-sio2-calphad Tables 3-4,
        # printed in J per mol of formula unit). The store keeps H(T)-H(298.15) in kJ/mol
        # (migrate derivation J_to_kJ_exact), so a J/mol cell is divided by exactly 1000:
        # 147,433.0 J/mol / 1000 = 147.433 kJ/mol. Any other unit is not inferred.
        for key in (
            "enthalpy_increment",
            "H_minus_H298",
            "minus_delta_H_cool_kJ_mol-1",
            "value",
        ):
            if key not in item:
                continue
            amount = _num(item.get(key))
            if amount is None:
                return None
            unit = str(units or "").strip().lower().replace(" ", "")
            if unit in {"j/mol", "jmol-1", "jmol^-1", "j_per_mol"}:
                return amount / as_decimal("1000")
            if unit in {"kj/mol", "kjmol-1", "kjmol^-1", "kj_per_mol"}:
                return amount
            if unit in {"cal/mol", "cal/mole"}:
                # Pankratz 1968 prints heat content in thermochemical calories.
                return amount * as_decimal("0.004184")
            if unit in {"kcal/mol", "kcal/mole"}:
                converted = _convert_compilation_amount(
                    amount, Quantity.H_MINUS_H298, units
                )
                return converted[0] if converted is not None else None
            return None
        return None
    if q_token == "delta_fG":
        amount = _num(item.get("delta_fG", item.get("value")))
        if amount is None:
            return None
        if str(units or "").strip().lower() in {"kcal/mol", "kcal/mole"}:
            converted = _convert_compilation_amount(amount, Quantity.DELTA_FG, units)
            return converted[0] if converted is not None else None
        return amount
    if q_token == "delta_fH":
        amount = _num(item.get("delta_fH", item.get("value")))
        if amount is None:
            return None
        if str(units or "").strip().lower() in {"kcal/mol", "kcal/mole"}:
            converted = _convert_compilation_amount(amount, Quantity.DELTA_FH, units)
            return converted[0] if converted is not None else None
        return amount
    if q_token == "log10_Kf":
        return _num(item.get("log10_Kf"))
    if q_token == "fe3_fe2_ratio":
        # Same order as _fe3_fe2_ratio_selection: a printed ratio is the value.
        for key in FE3_FE2_RATIO_PRINTED_FIELDS:
            if key in item:
                return _num(item.get(key))
        ratio = _num(item.get("Fe3_over_FeT"))
        if ratio is not None:
            if str(units or "").strip().lower() == "fraction (fe3+/sumfe)":
                return fe3_fe2_ratio_from_ferric_fraction(ratio)
            return ratio
        # 8cc62e193 prints Fe2O3 and FeO wt% and stores
        # R = 2 (w_Fe2O3/M_Fe2O3)/(w_FeO/M_FeO).
        w3 = _num(item.get("Fe2O3_wt_pct"))
        w2 = _num(item.get("FeO_wt_pct"))
        if w3 is not None and w2 is not None:
            return fe3_fe2_ratio_from_oxide_wt_pct(w3, w2)
        x = _num(item.get("X_Fe2O3_over_X_FeO"))
        if x is not None and x.is_finite() and x > 0:
            # R = 2 n(Fe2O3)/n(FeO); the mole total cancels.
            return 2 * x
        return None
    if q_token == "valence_ratio":
        return _num(item.get("value"))
    if q_token == "fugacity":
        return _num(item.get("fugacity_Pa")) if "fugacity_Pa" in item else None
    if q_token in {"p_sat", "p_partial"}:
        for key, unit in _CENSUS_PRESSURE_FIELDS:
            if key not in item:
                continue
            amount = _num(item.get(key))
            if amount is None:
                return None
            if unit == "atm":
                return amount * _ATM
            if unit == "bar":
                return amount * _BAR
            if unit == "Torr":
                return amount * _TORR
            return amount
        if q_token == "p_partial":
            for key in ("p_Ga_Pa", "p_In_Pa", "p_O2_calc_Pa"):
                if key in item:
                    return _num(item.get(key))
        if "P" in item or "p" in item:
            amount = _num(item.get("P", item.get("p")))
            unit = str(units or "").strip().lower().replace(" ", "")
            if amount is None or not unit:
                return None
            if unit in {"pa", "pascal", "pascals"}:
                return amount
            if unit in {"atm", "atmosphere", "atmospheres"}:
                return amount * _ATM
            if unit in {"bar"}:
                return amount * _BAR
            if unit in {"torr", "mmhg"}:
                return amount * _TORR
            return None
        return None
    try:
        quantity = Quantity(q_token)
    except ValueError:
        return None
    for field in QUANTITY_SOURCE_FIELDS.get(quantity, ()):
        if field in item:
            return _num(item.get(field))
    if q_token == "isotope_delta":
        # 82e127173 stores exactly one "<quantity>_*" column when the canonical
        # field is absent. Neuman 2026 (2751617f2, merge d357e86db) prints
        # isotope_delta_delta41K_NIST_SRM_3141a_permil, and the relative series
        # prints isotope_delta_Delta41K_sample_minus_starting_permil. Two such
        # columns stay unselected, matching select_declared_source.
        decorated = [
            parsed
            for key, value in item.items()
            if isinstance(key, str)
            and key.startswith("isotope_delta_")
            and (parsed := _num(value)) is not None
        ]
        if len(decorated) == 1:
            return decorated[0]
    return None


@pytest.fixture(scope="module")
def _series_census_source_documents() -> dict[str, object]:
    extracts = REPO_ROOT / "data" / "literature" / "extracts"
    extracts_v2 = REPO_ROOT / "data" / "literature" / "extracts-v2"
    source_paths = sorted(
        path
        for path in extracts.glob("*.yaml")
        if (extracts_v2 / path.name).is_file()
    )
    store_paths = [extracts_v2 / path.name for path in source_paths]
    source_documents = {
        path.name: yaml.load(
            path.read_text(encoding="utf-8"), Loader=_FAST_SAFE_YAML_LOADER
        )
        for path in source_paths
    }
    store_documents = {
        path.name: yaml.load(
            path.read_text(encoding="utf-8"), Loader=_FAST_SAFE_YAML_LOADER
        )
        for path in store_paths
    }
    return {
        "source_documents": source_documents,
        "store_documents": store_documents,
        "source_build_count": len(source_paths),
        "store_build_count": len(store_paths),
    }


def _match_census_row_extra(
    stable_points: list[Mapping[str, object]], row_extra: str
) -> Mapping[str, object] | None:
    full_suffix = f":{row_extra}"
    exact_matches = [
        observation
        for observation in stable_points
        if str(observation.get("observation_id") or "").endswith(full_suffix)
    ]
    if exact_matches:
        return exact_matches[0] if len(exact_matches) == 1 else None

    row_label = row_extra.split(":h=", 1)[0]
    if not row_label.startswith("row="):
        return None
    label_suffix = f":{row_label}"
    label_matches = [
        observation
        for observation in stable_points
        if str(observation.get("observation_id") or "")
        .rsplit(":h=", 1)[0]
        .endswith(label_suffix)
    ]
    return label_matches[0] if len(label_matches) == 1 else None


def test_census_row_extra_prefers_live_hash_with_shared_label() -> None:
    live = {"observation_id": "source::series::point:0:row=shared:h=live"}
    other = {"observation_id": "source::series::point:1:row=shared:h=other"}

    assert _match_census_row_extra([live, other], "row=shared:h=live") is live
    assert (
        _match_census_row_extra(
            [{"observation_id": "source::series::point:2:row=unique:h=old"}],
            "row=unique:h=new",
        )
        == {"observation_id": "source::series::point:2:row=unique:h=old"}
    )


def _series_census(
    extracts: Path,
    extracts_v2: Path,
    *,
    source_documents: Mapping[str, object] | None = None,
    store_documents: Mapping[str, object] | None = None,
) -> tuple[dict[str, int], list[str], int, int, dict[str, dict[str, int]]]:
    from decimal import Decimal, InvalidOperation
    from simulator.battery.migrate import _residue_component_field_sets

    census: dict[str, int] = {}
    per_source: dict[str, dict[str, int]] = {}
    mismatches: list[str] = []
    n_numeric = 0
    n_unavailable = 0
    for src_path in sorted(extracts.glob("*.yaml")):
        store_path = extracts_v2 / src_path.name
        if not store_path.is_file():
            continue
        source = (
            source_documents[src_path.name]
            if source_documents is not None
            else yaml.load(
                src_path.read_text(encoding="utf-8"),
                Loader=_FAST_SAFE_YAML_LOADER,
            )
        )
        if not isinstance(source, Mapping):
            continue
        stored = (
            store_documents[src_path.name]
            if store_documents is not None
            else yaml.load(
                store_path.read_text(encoding="utf-8"),
                Loader=_FAST_SAFE_YAML_LOADER,
            )
        )
        stored_observations = [
            o
            for o in (stored.get("observations") or [])
            if isinstance(o, Mapping)
        ]
        by_id = {
            o["observation_id"]: o
            for o in stored_observations
        }
        source_id = str(source.get("source_id") or src_path.stem)
        used_stable_ids: set[str] = set()
        for source_species, body in (source.get("species") or {}).items():
            if not isinstance(body, Mapping):
                continue
            for row in body.get("observations") or []:
                values = row.get("values") or {}
                series = values.get("series") if isinstance(values, Mapping) else None
                if not isinstance(series, (list, tuple)) or not series:
                    continue
                obs_type = row.get("type") if isinstance(row.get("type"), str) else None
                units = str(row.get("units") or "")
                q_token = _census_declared_quantity(obs_type, values, units)
                raw_id = str(row.get("observation_id") or "")
                for index, item in enumerate(series):
                    if not isinstance(item, Mapping):
                        continue
                    oid = f"{source_id}::{raw_id}::point:{index}"
                    if q_token == "residue_component_composition":
                        residue_fields = (
                            "residue_ppm",
                            *_residue_component_field_sets(item)[0],
                        )
                        for field in residue_fields:
                            if field not in item:
                                continue
                            raw_amount = item[field]
                            expected_amount = None
                            if raw_amount is not None and raw_amount != "":
                                try:
                                    expected_amount = Decimal(str(raw_amount))
                                except (InvalidOperation, ValueError, TypeError):
                                    expected_amount = None
                            if expected_amount is None:
                                n_unavailable += 1
                                continue
                            component = (
                                source_species
                                if field == "residue_ppm"
                                else field.removesuffix("_wt_pct")
                            )
                            stable_points = [
                                observation
                                for observation in stored_observations
                                if str(observation.get("observation_id") or "").startswith(
                                    f"{source_id}::{raw_id}::"
                                )
                                and str(observation.get("observation_id") or "")
                                not in used_stable_ids
                                and ((observation.get("identity") or {}).get("quantity") or {}).get(
                                    "value"
                                )
                                == q_token
                                and ((observation.get("identity") or {}).get("species") or {}).get(
                                    "formula"
                                )
                                == component
                            ]
                            stored_obs = next(
                                (
                                    observation
                                    for observation in stable_points
                                    if (observation.get("value") or {}).get("kind")
                                    == "point"
                                    and Decimal(
                                        str((observation.get("value") or {}).get("point"))
                                    )
                                    == expected_amount
                                ),
                                None,
                            )
                            if stored_obs is None:
                                mismatches.append(
                                    f"{oid} source field {field}={expected_amount} "
                                    "has no matching residue component cell"
                                )
                                continue
                            used_stable_ids.add(str(stored_obs["observation_id"]))
                            n_numeric += 1
                            census[q_token] = census.get(q_token, 0) + 1
                            source_census = per_source.setdefault(source_id, {})
                            source_census[q_token] = source_census.get(q_token, 0) + 1
                        continue
                    expected = _census_expected_point(item, q_token, units)
                    stored_obs = by_id.get(oid)
                    if stored_obs is None:
                        if len(series) == 1:
                            stable_id = f"{source_id}::{raw_id}"
                            candidate = by_id.get(stable_id)
                            if candidate is not None and stable_id not in used_stable_ids:
                                stored_obs = candidate
                    if stored_obs is None:
                        stable_points = [
                            observation
                            for observation in stored_observations
                            if str(observation.get("observation_id") or "").startswith(
                                f"{source_id}::{raw_id}::"
                            )
                            and str(observation.get("observation_id") or "")
                            not in used_stable_ids
                        ]
                        if expected is None:
                            row_extra = series_row_extra(item, include_locator=False)
                            if row_extra is not None:
                                row_label = row_extra.split(":h=", 1)[0]
                                if row_label.startswith("row="):
                                    stored_obs = _match_census_row_extra(
                                        stable_points, row_extra
                                    )
                                else:
                                    temperature_value = item.get(
                                        "T_K", item.get("temperature_K")
                                    )
                                    temperature_unit = "K"
                                    if temperature_value is None and "T_C" in item:
                                        temperature_value = item["T_C"]
                                        temperature_unit = "C"
                                    temperature, _ = convert_temperature_to_k(
                                        temperature_value, temperature_unit
                                    )
                                    point_id = (
                                        series_point_id(
                                            f"{source_id}::{raw_id}",
                                            temperature=temperature,
                                            extra=row_extra,
                                        )
                                        if temperature is not None
                                        else None
                                    )
                                    row_matches = (
                                        [by_id[point_id]]
                                        if point_id is not None
                                        and point_id in by_id
                                        and point_id not in used_stable_ids
                                        else []
                                    )
                                    if len(row_matches) == 1:
                                        stored_obs = row_matches[0]
                        else:
                            stored_obs = next(
                                (
                                    observation
                                    for observation in stable_points
                                    if (observation.get("value") or {}).get("kind")
                                    == "point"
                                    and Decimal(
                                        str((observation.get("value") or {}).get("point"))
                                    )
                                    == expected
                                ),
                                None,
                            )
                    if stored_obs is None:
                        mismatches.append(f"missing stored point {oid}")
                        continue
                    used_stable_ids.add(str(stored_obs["observation_id"]))
                    stored_q = (stored_obs.get("identity") or {}).get("quantity") or {}
                    stored_val = stored_obs.get("value") or {}
                    if expected is None:
                        n_unavailable += 1
                        if stored_val.get("kind") == "point":
                            mismatches.append(
                                f"{oid} stored numeric {stored_val.get('point')} "
                                f"but declared quantity {q_token} has no source field"
                            )
                        continue
                    n_numeric += 1
                    label = q_token if q_token is not None else "unknown"
                    census[label] = census.get(label, 0) + 1
                    source_census = per_source.setdefault(source_id, {})
                    source_census[label] = source_census.get(label, 0) + 1
                    if stored_q.get("value") != label:
                        mismatches.append(
                            f"{oid} stored quantity {stored_q.get('value')!r} != declared {label}"
                        )
                    if stored_val.get("kind") != "point":
                        mismatches.append(
                            f"{oid} declared field present but stored {stored_val.get('kind')}"
                        )
                        continue
                    got = Decimal(str(stored_val.get("point")))
                    if got != expected:
                        mismatches.append(f"{oid} stored {got} != source {expected} for {label}")
    return census, mismatches, n_numeric, n_unavailable, per_source


@pytest.mark.parametrize(
    "source, count",
    [
        ("shornikov-2016-cao-mgo-silicate", 25),
        ("kems-007-costa-2015", 20),
        ("kems-022-demaria-1971", 8),
    ],
)
def test_only_located_legacy_points_need_id_continuity(tmp_path, monkeypatch, source, count):
    from simulator.battery import stable_ids

    table = stable_ids._LOCATED_POINT_CONTINUITY
    assert sum(map(len, table.values())) == 53
    legacy = {
        stable_ids.series_point_id(parent, temperature=t, extra=f"h={suffix}")
        for parent, entries in table.items() if parent.startswith(source + "::")
        for (t, _), suffix in entries.items()
    }
    assert len(legacy) == count

    def ids(directory):
        result = _migrate_real_extract(
            tmp_path / directory, source + ".yaml", use_repository_index_row=True,
        )
        return set(result.observations)

    current = ids("current")
    monkeypatch.setattr(stable_ids, "_LOCATED_POINT_CONTINUITY", {})
    ordinary = ids("ordinary")
    assert current - ordinary == legacy
    assert len(ordinary - current) == count


def test_costa_distinct_located_points_keep_distinct_ids():
    from simulator.battery import migrate, stable_ids

    source = "kems-007-costa-2015"
    name = "costa_2015_mg_partial_pressure_re_piacente_comparator"
    path = REPO_ROOT / "data" / "literature" / "extracts" / (source + ".yaml")
    doc = yaml.safe_load(path.read_text())
    obs = next(
        row for _, row in migrate.iter_extract_observations(doc)
        if row.get("observation_id") == name
    )
    original = obs["values"]["points"][0]
    for parent in (source + "::" + name, "new-source::mg-series"):
        for temperature in (original["T_K"], 1920):
            row = dict(original, T_K=temperature)
            vector = deepcopy(row)
            vector["point_conditions"]["composition"]["state"]["value"]["components"] = [
                ["MgO", "0.59"], ["FeO", "0.07"], ["SiO2", "0.34"],
            ]
            relocated = deepcopy(row)
            relocated["point_conditions"]["composition"]["locator"]["table"] = "B"
            flagged = dict(row, flag="independent flag")
            ids = {
                stable_ids.series_point_id(
                    parent, temperature=temperature,
                    extra=stable_ids.series_row_extra(point, parent_id=parent),
                )
                for point in (row, vector, relocated, flagged)
            }
            assert len(ids) == 4


def test_candidate_migration_preserves_green_ids_for_related_sources(
    tmp_path: Path,
) -> None:
    """Candidate migration retains green IDs across shared extraction paths."""
    composition_bindings = (
        "kang-2007-sio2-activity-cas-low-silica.yaml",
        "shornikov-2016-cao-mgo-silicate.yaml",
        "kems-007-costa-2015.yaml",
        "kems-022-demaria-1971.yaml",
    )
    filenames = (
        *composition_bindings,
        "kems-023-demaria-1973.yaml",
        "smales-1971-lpsc-12022.yaml",
        "inoue-suito-1982-na-silicate-sulfur-partitions.yaml",
    )
    for index, filename in enumerate(filenames):
        result = _migrate_real_extract(
            tmp_path / str(index),
            filename,
            use_repository_index_row=True,
        )
        candidate_ids = {
            observation.observation_id
            for observation in result.observations.values()
            if observation.source_id == Path(filename).stem
        }
        green_store = yaml.load(
            (REPO_ROOT / "data" / "literature" / "extracts-v2" / filename)
            .read_text(encoding="utf-8"),
            Loader=_FAST_SAFE_YAML_LOADER,
        )
        assert isinstance(green_store, Mapping)
        green_ids = {
            str(observation["observation_id"])
            for observation in green_store.get("observations") or ()
            if isinstance(observation, Mapping) and observation.get("observation_id")
        }
        if filename in composition_bindings:
            assert candidate_ids == green_ids, filename
        assert green_ids <= candidate_ids, (
            f"{filename}: candidate migration renamed or dropped green IDs: "
            f"{sorted(green_ids - candidate_ids)}"
        )


def test_demaria_1973_reuses_smales_12022_alternate_assay_map() -> None:
    source_text = (
        REPO_ROOT
        / "data"
        / "literature"
        / "extracts"
        / "kems-023-demaria-1973.yaml"
    ).read_text(encoding="utf-8")
    alternate_assay_anchor = "smales_12022_alternate_alkali_assay_wt_pct"
    assert source_text.count(f"&{alternate_assay_anchor}") == 1
    anchor_offset = source_text.index(f"&{alternate_assay_anchor}")
    value_offset = source_text.index("Na2O: 0.23", anchor_offset)
    mutated_source_text = (
        source_text[:value_offset]
        + source_text[value_offset:].replace("Na2O: 0.23", "Na2O: 0.24", 1)
    )
    for document_text, expected_alkalis in (
        (source_text, {"Na2O": 0.23, "K2O": 0.061}),
        (mutated_source_text, {"Na2O": 0.24, "K2O": 0.061}),
    ):
        extract = yaml.safe_load(document_text)
        quoted_na = next(
            observation
            for observation in extract["species"]["Na"]["observations"]
            if observation.get("observation_id")
            == "demaria_1973_na_psat_table1_quoted_demaria_1971"
        )
        points = [
            point
            for point in quoted_na["values"]["series"]
            if point.get("sample") == "12022"
            and point.get("T_K") in (1300.0, 1400.0)
        ]
        assert len(points) == 2
        base_assays = [
            point["sample_oxide_composition_wt_pct"] for point in points
        ]
        alternate_assays = [
            point["point_conditions"]["composition_interlab_spread"]["state"][
                "value"
            ]["alternate_wt_pct"]
            for point in points
        ]
        assert base_assays[0] is base_assays[1]
        assert alternate_assays[0] is alternate_assays[1]
        assert all(
            {oxide: assay[oxide] for oxide in expected_alkalis} == expected_alkalis
            for assay in base_assays + alternate_assays
        )


@pytest.mark.xdist_group("migration-series-census")
def test_j01_store_census_series_numeric_matches_declared_field(
    tmp_path: Path,
    _series_census_source_documents: dict[str, object],
) -> None:
    extracts = REPO_ROOT / "data" / "literature" / "extracts"
    extracts_v2 = REPO_ROOT / "data" / "literature" / "extracts-v2"
    if not extracts_v2.is_dir():
        pytest.skip("migrated store not generated yet")
    source_documents = deepcopy(_series_census_source_documents)
    assert source_documents["source_build_count"] == sum(
        (extracts_v2 / path.name).is_file() for path in extracts.glob("*.yaml")
    )
    assert source_documents["store_build_count"] == sum(
        (extracts / path.name).is_file() for path in extracts_v2.glob("*.yaml")
    )
    census, mismatches, n_numeric, n_unavailable, per_source = _series_census(
        extracts,
        extracts_v2,
        source_documents=source_documents["source_documents"],
        store_documents=source_documents["store_documents"],
    )
    sato = _migrate_real_extract(
        tmp_path,
        "sato-1976-lunar-fo2-apollo-17.yaml",
        write=True,
    )
    sato_literature = tmp_path / "tree" / "data" / "literature"
    (
        sato_census,
        sato_mismatches,
        sato_numeric,
        _sato_unavailable,
        sato_per_source,
    ) = _series_census(
        sato_literature / "extracts",
        sato_literature / "extracts-v2",
        source_documents=source_documents["source_documents"],
    )
    assert len(sato.observations) == 115
    assert sato_census == {"activity": 54, "fugacity": 55}
    assert sato_numeric == 109
    assert _sato_unavailable == 6
    assert sato_mismatches == []
    assert sato_per_source == {
        "sato-1976-lunar-fo2-apollo-17": {"activity": 54, "fugacity": 55}
    }
    assert n_numeric == sum(census.values())
    assert per_source.get("sato-1976-lunar-fo2-apollo-17") == sato_per_source[
        "sato-1976-lunar-fo2-apollo-17"
    ]
    assert not mismatches, mismatches[:20]


    # Re-pinned for the reviewed Holzheid 1997 correction: its 33 Table 3 gamma cells
    # now migrate as model_derived numeric activity_coefficient series (author
    # calculations, not measurements). Per-source delta: holzheid-1997 0->33;
    # activity_coefficient 128->161, n_numeric 356->389. This census counts printed
    # cells that survive migration regardless of evidence class (as for Ueshima
    # model_derived above) - mismatches stays 0.
    # Re-pinned for the O'Neill & Eggins 2002 extract (Chem. Geol. 186, Table 7): 91 printed
    # gamma cells for FeO, NiO, CoO, MoO2, MoO3 in CMAS melts at 1400 C. Per-source delta:
    # oneill-2002-feo-activity-coefficients-cmas 0->91; activity_coefficient 161->252.
    # The count moved because data became visible, not because a check was relaxed -
    # mismatches stays 0.
    # Offer 7 adds 65 printed Holzheid gamma points to the 33 already present:
    # the source now contributes 98 points and the store count moves 252->317.
    assert per_source.get("holzheid-1997-feo-nio-coo-activity-metal-saturated") == {
        "activity_coefficient": 98
    }
    assert census.get("activity_coefficient") == 317
    # Re-pinned with data/literature/extracts/pahlevan-2026-protolunar-volatile-outflows.yaml
    # (51 p_partial points, 2026-09-24): p_partial 18->69 and n_numeric 223->274.
    # The counts moved because data became visible, not because a check was relaxed - mismatches stays 0.
    # Re-pinned once on this tree with _series_census (mismatches 0) against
    # 7923cfb59. Numeric series counts moved only for:
    #   jaggi-2021-mercury-atmosphere p_partial +6
    #   ta-shirai-2000-lpsc evaporation_coefficient_alpha +6
    #   kems-005-fedkin-2006 evaporation_coefficient_alpha +12
    # p_partial 69->75, evaporation_coefficient_alpha 12->30, n_numeric 274->298.
    # The lunar DeMaria 1973 merge adds its 61 Table I p_partial cells as
    # run-labelled series: p_partial 75->136 and n_numeric 356->417.
    # Suzuki 2026 adds 13 printed oxygen partial-pressure points via the
    # independent partial_pressure_O2 alias: p_partial 136->149.
    # Re-pinned for t998: Zhang Table 4 Na/K alpha points add four printed
    # cells, evaporation_coefficient_alpha 30->34 and n_numeric 450->454.
    assert census.get("p_partial") == 149
    assert census.get("p_sat") == 21
    # Sato (1976) contributes 54 numeric Table 2/3 activity cells and 55 numeric
    # Table 1 oxygen-fugacity cells (109 total), already included by the fresh store.
    assert census.get("fugacity") == 55
    # Car keeps Fedkin Table 3 as context and the two Yu Na/K points
    # (per-source alpha 2, store alpha 12). Green b-985 refuses area-normalized
    # and unstated rates, so the car's 67 evaporation-rate cells leave the
    # numeric census. Measured on the merged regeneration.
    assert per_source.get("kems-005-fedkin-2006") == {
        "evaporation_coefficient_alpha": 2
    }
    assert census.get("evaporation_coefficient_alpha") == 12
    assert census.get("evaporation_rate", 0) == 0
    # Re-pinned after the loader-survival regeneration: Richter +50 measured
    # mass_loss_pct / 100 singleton series; mismatches remains 0.
    # Ozawa 2012 Table 1 rows are flat observations after e0f1d52a7;
    # _series_census counts only values.series, leaving the three series sources at 69.
    assert census.get("mass_loss_fraction") == 69
    assert census.get("mass_loss_rate", 0) == 0
    # Re-pinned once for the reviewed Ueshima replacement: its Fe-Mo Table 4
    # adds 58 printed T_C points, routed as transition_temperature. The
    # Ueshima per-source delta is numeric 0->58 and model_derived 0->58;
    # mismatches remains 0.
    assert census.get("transition_temperature") == 58
    assert per_source.get("ueshima-1982-fe-mo-thermal") == {
        "transition_temperature": 58
    }
    # The reviewed residue-composition rail adds 516 Sossi ppm and 648 Hashimoto
    # oxide cells. t-1152 adds 110 printed Markova 1984 Table 2 residue cells.
    # The independent source census validates each typed component against its
    # own printed field; the seven all-null Hashimoto rows stay absent.
    # t-1122 adds four 14163 1050°C residue-ppm cells each for K and Na from
    # Gibson & Hubbard (1972), Table 2: K 4220/3027/1437/88 and Na
    # 4660/4110/3140/1730. These are residual component abundances, so all eight
    # are residue_component_composition points.
    # Ivanova (2018), Table 1, p. 1 adds 32 printed residue oxide-abundance
    # cells: four components across eight evaporated samples. The count moved
    # because the data was added, not because a check was relaxed; mismatches
    # stays 0.
    # kems-010 adds 51 rows × 4 residue cells = 204; every cell matches.
    # Wang 2001 (d2143313b, same F22 merge) adds 432 printed residue cells: 1518->1950.
    # Neuman 2026 (2751617f2, merge d357e86db) adds 2160 printed residue cells: 1950->4110.
    # F15 merge 2544107c9 adds Mendybaev 2013 (4e07bd649, 96), Florin 2025
    # (0f4e598e4, 50), Renggli 2022 (7a90bab6a, 36), and Lu 2024 (21d1ee8d7, 27):
    # 4110->4319.
    # Yakovlev 2017 (fc7c11533, merge F20 23a54e9b3) adds 34 printed residue
    # cells: 4319->4353.
    # Data offers 3+4 add Su & Zhang (2023)'s 2,570 Table S2 + 61 Table S3 +
    # 804 Table S4 numeric residue cells and Richter et al. (2011)'s 324 numeric
    # Table 1 oxide cells. Its 325th printed oxide cell is <0.01 Na2O and remains
    # typed-refused. The count moved because these data became visible, not
    # because a check was relaxed; mismatches stay 0.
    # Provisional: fam13/Floss adds 225 Cohen and 623 Floss residue cells to
    # b268r2's 8112. The base Su & Zhang retyped cells remain excluded from the
    # numeric census; controller confirms totals with scratch regen + j01.
    # Sossi Table 2 adds 13 glass concentrations for each of 43 runs.
    assert census.get("residue_component_composition") == 9519
    assert per_source.get("su-zhang-2023-lunar-orange-glass-na-k-cu-degassing") == {
        "residue_component_composition": 3435
    }
    assert per_source.get("cohen-2006-iron-silicate-reduction-isotopes") == {
        "isotope_delta": 49,
        "residue_component_composition": 225,
    }
    assert per_source.get(
        "floss-1998-corundum-hibonite-evaporation-residues"
    ) == {"residue_component_composition": 623}
    assert per_source.get(
        "navrotsky-koryttseva-2023-oxide-acid-base-calorimetry"
    ) == {"H_minus_H298": 95}
    assert per_source.get("smythe-2013-cerium-thesis") == {"valence_ratio": 46}
    assert per_source.get(
        "richter-mendybaev-christensen-etal-2011-olivine-chondrule-evaporation"
    ) == {"isotope_delta": 21, "residue_component_composition": 324}
    assert per_source.get("kems-012-sossi-2019") == {"residue_component_composition": 1075}
    assert per_source.get("kems-015-hashimoto-1983") == {"residue_component_composition": 648}
    assert per_source.get("kems-024-gibson-hubbard-1972") == {
        "residue_component_composition": 8
    }
    assert per_source.get("kems-026-markova-1984") == {
        "residue_component_composition": 110
    }
    assert per_source.get("ivanova-2018-spinel-rich-cai-evaporation") == {
        "residue_component_composition": 32
    }
    # Current total includes the 110 Markova 1984 residue components and omits
    # the 12 duplicate Fedkin mirror cells (b677: the pre-item24 total 1877->1865).
    # The 13 Suzuki pO2 points now join p_partial, moving 1878->1891.
    # Item 24 adds 13 Abdul 2023 H_minus_H298 cells (Table 3 rankinite 7 + Table 4
    # belite 6); Sugawara & Akaogi adds six measured heat-content cells, including
    # the Table 1 series. Per-source deltas: Abdul 0->13, Sugawara 0->6.
    # The independent census checks all six source cells; mismatches stay 0.
    # Beyer adds 117 printed kcal heat-content cells now checked after conversion.
    # Schumm (1981) adds 123 temperature rows each for cp, H-H298, delta_fH,
    # and delta_fG, plus eight printed entropy points; mismatches stay 0.
    # Pankratz (1968) adds 71 measured and 47 smoothed H-H298 cells. Its
    # relative entropy increments remain typed refusals; it prints no Cp or
    # absolute S cells. H-H298 259->377 and n_numeric 8700->8818.
    # A fresh migration adds Fredrickson & Chasanov's 74 H_minus_H298 and 12 cp
    # points: H_minus_H298 377->451 and cp 1752->1764. Before the current
    # offers, series census was 8904 - 86 flat Ozawa rows - 93 Beyer schema-gap
    # rows = 8725. Offers 3+4 add 3,780 numeric points (3,759 residue
    # components plus 21 isotope deltas), moving n_numeric to 12,505. They also
    # add 60 null Su & Zhang Table S2 cells and Richter's printed <0.01 Na2O
    # cell to the unavailable tally: 949->1,010. These cells are not numeric.
    # The old 8818 total also
    # counted 93 Beyer cells from the Table 6 glass-S and Tables 8/10/12
    # simple-oxide-formation schema-gap rows. SC-475 keeps those rows typed
    # unavailable; their printed cells remain unchanged and are pinned by
    # test_sc475_incr_frame_extracts. Ozawa's 86 flat Table 1 rows are not
    assert census.get("cp") == 1764
    # Provisional: fam13 adds 95 H_minus_H298 cells to b268r2's 451.
    assert census.get("H_minus_H298") == 546
    assert per_source.get("fredrickson-chasanov-1973-na2o-enthalpy-1300k") == {
        "H_minus_H298": 74,
        "cp": 12,
    }
    assert n_unavailable == 1010
    assert per_source.get("schumm-1981-alkali-aluminosilicate-thermochemical-tables") == {
        "cp": 123,
        "H_minus_H298": 123,
        "delta_fH": 123,
        "delta_fG": 123,
        "S": 8,
    }
    assert per_source.get("pankratz-1968-ri7201-sodium-calcium-silicates") == {
        "H_minus_H298": 118
    }
    assert per_source.get("abdul-2023-cao-sio2-calphad") == {"H_minus_H298": 13}
    assert per_source.get("sugawara-akaogi-2004-liquid-calorimetry") == {
        "H_minus_H298": 6
    }
    # Fresh regeneration restores 33 missing extract siblings (+132); this fix
    # checks all 433 existing converted cells, moving 2681->3114 with no exceptions.
    # Sossi 2020 adds 22 isotope_delta rows under the field shared with the
    # migrator's Quantity.ISOTOPE_DELTA source map. The census falls back to
    # QUANTITY_SOURCE_FIELDS for quantities without a unit-conversion case.
    # Measured on the b146r2 merge regen: isotope_delta 0->22 and n_numeric
    # 3114->3136. mismatches stays 0; the count moved because those rows
    # became visible, not because a check was relaxed.
    # F22 also adds Wang 2001's 90 canonical isotope_delta cells and Ozawa's 6.
    # Sossi remains 22. Neuman's 96 single decorated columns (the oracle above)
    # bring the pin 118->214.
    # Richter et al. (2011), Table 1 adds 21 numeric delta41K cells; its two
    # printed 0.00 starting-material values remain metadata, not observations.
    # The count moved because the cells became visible, not because a check was
    # relaxed; mismatches stay 0.
    # Provisional: Cohen adds 49 isotope_delta cells to b268r2's 235.
    assert census.get("isotope_delta") == 284
    assert per_source.get("sossi-2020-cu-zn-isotope-evap-formalism") == {
        "isotope_delta": 22
    }
    # Provisional: Smythe adds 46 valence_ratio cells to b268r2's 45;
    # controller confirms this total with scratch regen + j01.
    assert census.get("valence_ratio") == 91
    assert per_source.get("kress-carmichael-1991-iron-redox-calibration") == {
        "fe3_fe2_ratio": 13
    }
    assert per_source.get(
        "bonnand-bruand-matzen-et-al-2020-redox-chromium-isotope-magnesiochromite"
    ) == {"fe3_fe2_ratio": 14}
    # Gaillard Table 5 adds 52 ratios, including the two slash rows.
    # Powell and Beyer reclassifications do not enter this series census.
    assert per_source.get("gaillard-2003-hydrous-silicic-melt-activity") == {
        "activity": 82,
        "fe3_fe2_ratio": 52,
    }
    assert census.get("fe3_fe2_ratio") == 117
    assert n_numeric == 14154, (n_numeric, census, n_unavailable)


@pytest.mark.parametrize(
    "printed, expected", [("0.45", "0.90"), ("0.27", "0.54")], ids=["6/11", "6/12"]
)
def test_j01_gaillard_slash_rows(printed: str, expected: str) -> None:
    item = {"X_Fe2O3_over_X_FeO": printed}
    point = _census_expected_point(item, "fe3_fe2_ratio", "dimensionless")
    assert point == Decimal(expected)
    assert select_declared_source(Quantity.FE3_FE2_RATIO, "dimensionless", item).value.point == point


def test_j01_isotope_delta_census_uses_migrator_source_field() -> None:
    fields = QUANTITY_SOURCE_FIELDS[Quantity.ISOTOPE_DELTA]
    assert fields == ("isotope_delta_isotope_delta",)
    item = {fields[0]: "2.15"}
    selected = select_declared_source(Quantity.ISOTOPE_DELTA, "per mil", item)
    assert selected.amount is not None
    assert _census_expected_point(
        item, Quantity.ISOTOPE_DELTA.value, "per mil"
    ) == selected.amount
    # 82e127173: one decorated column is the point. Neuman prints this name.
    printed = {"isotope_delta_delta41K_NIST_SRM_3141a_permil": "-0.49"}
    selected_printed = select_declared_source(
        Quantity.ISOTOPE_DELTA, "per mil", printed
    )
    assert _census_expected_point(
        printed, Quantity.ISOTOPE_DELTA.value, "per mil"
    ) == selected_printed.amount
    both = {
        "isotope_delta_delta66": "5.54",
        "isotope_delta_delta68": "10.79",
    }
    assert select_declared_source(
        Quantity.ISOTOPE_DELTA, "per mil", both
    ).amount is None
    assert _census_expected_point(
        both, Quantity.ISOTOPE_DELTA.value, "per mil"
    ) is None


def test_residue_point_condition_values_keep_their_printed_types() -> None:
    from simulator.battery.migrate import _point_condition_from_plain

    for key, value in (
        ("fO2_control", "none"),
        (
            "atmosphere",
            "No buffer gas or gas mix during the vacuum runs.",
        ),
    ):
        condition = _point_condition_from_plain(
            {"state": {"tag": "value", "value": value}},
            key=key,
        )
        assert condition.state.is_value
        assert condition.state.value == value

    nominal_pressure = {
        "value": "0.00015",
        "units": "Torr",
        "kind": "about_nominal_by_temperature",
        "as_printed": "~1.5 × 10^{-4} Torr",
    }
    condition = _point_condition_from_plain(
        {"state": {"tag": "value", "value": nominal_pressure}},
        key="pressure_on_throw_Torr",
    )
    assert condition.state.value == nominal_pressure


def test_mapping_runtime_checks_accept_mapping_proxy_inputs() -> None:
    from types import MappingProxyType

    from simulator.battery.migrate import _point_condition_from_plain
    from simulator.battery.records import nominal_pressure_pa
    from simulator.battery.validate import _index_unique

    condition = _point_condition_from_plain(
        MappingProxyType(
            {"state": MappingProxyType({"tag": "value", "value": "held"})}
        ),
        key="quench_state",
    )
    assert condition.state.is_value
    assert condition.state.value == "held"

    assert nominal_pressure_pa(
        MappingProxyType({"tag": "value", "value": "100000"})
    ) == Decimal("100000")

    sentinel = object()
    assert _index_unique(
        MappingProxyType({"row": sentinel}), "id", "row", []
    ) == {"row": sentinel}


def test_point_condition_reserved_scalar_reason_is_pinned() -> None:
    from simulator.battery.migrate import _point_condition_from_plain

    condition = _point_condition_from_plain(
        {"state": Decimal("2")}, key="printed_composition"
    )

    assert condition.state.is_unknown
    assert condition.state.reason == (
        "composition map has a scalar value under reserved key 'state'"
    )


def test_as_printed_provenance_echo_conversion_is_pinned() -> None:
    from simulator.battery.migrate import _is_as_printed_provenance_echo

    class EchoName:
        def __str__(self) -> str:
            return "value_as_printed"

    assert _is_as_printed_provenance_echo("value_as_printed")
    assert not _is_as_printed_provenance_echo("value_as_digitized")
    assert _is_as_printed_provenance_echo(EchoName())


def test_observation_point_condition_mapping_order_is_pinned() -> None:
    observation = F.observation(
        "point-condition-order",
        "point-condition-order-experiment",
        F.pref_identity(),
        Decimal("1"),
    )

    decoded = observation_from_plain(to_plain(observation))

    assert tuple(decoded.point_conditions) == tuple(observation.point_conditions)
    assert decoded.point_conditions == observation.point_conditions


def test_j01_declared_quantity_refuses_area_normalized_rate_without_area() -> None:
    selection = select_declared_source(
        Quantity.EVAPORATION_RATE,
        "mol/s/m2 as printed",
        {"evaporation_rate_1200C": "4.6e-06"},
    )
    assert selection.value.kind is ValueKind.UNAVAILABLE
    assert selection.field_name == "evaporation_rate_1200C"
    assert selection.value.unavailable_reason == "sample_area_not_printed"


def test_j01_declared_quantity_refuses_regolith_specific_rate_without_mass() -> None:
    selection = select_declared_source(
        Quantity.EVAPORATION_RATE,
        "g/h/g of regolith as printed",
        {"evaporation_rate": "1.38"},
    )
    assert selection.value.kind is ValueKind.UNAVAILABLE
    assert selection.field_name == "evaporation_rate"
    assert selection.value.unavailable_reason == "sample_mass_not_printed"


def test_rate_census_oracle_uses_production_unit_conversion() -> None:
    assert _census_expected_point(
        {"evaporation_rate": "4.6e-06"},
        "evaporation_rate",
        "mol/s/m2 as printed",
    ) is None
    assert _census_expected_point(
        {"evaporation_rate": "2"}, "evaporation_rate", "kg/s"
    ) == as_decimal("2")
    assert _census_expected_point(
        {"mass_loss_rate": "19"},
        "mass_loss_rate",
        "as printed; Table 2 does not state the rate unit",
    ) is None


@pytest.mark.parametrize(
    ("quantity", "units", "field", "reason"),
    [
        (
            Quantity.EVAPORATION_RATE,
            "mol/s/m2 as printed",
            "evaporation_rate",
            "sample_area_not_printed",
        ),
        (
            Quantity.EVAPORATION_RATE,
            "g/h/g of regolith as printed",
            "evaporation_rate",
            "sample_mass_not_printed",
        ),
        (
            Quantity.EVAPORATION_RATE,
            "mol cm^-2 s^-1",
            "evaporation_rate",
            "exposed_area_not_printed",
        ),
        (
            Quantity.EVAPORATION_RATE,
            "m/sec for evaporation_rate; cm^-2 for densities",
            "evaporation_rate",
            "exposed_area_not_printed",
        ),
        (
            Quantity.MASS_LOSS_RATE,
            "as printed; Table 2 does not state the rate unit",
            "mass_loss_rate",
            "rate_unit_not_stated",
        ),
    ],
)
def test_rate_refusal_reason_names_the_missing_input(
    quantity: Quantity, units: str, field: str, reason: str
) -> None:
    selection = select_declared_source(quantity, units, {field: "1"})

    assert selection.value.kind is ValueKind.UNAVAILABLE
    assert selection.value.unavailable_reason == reason


def test_dacko_mass_loss_rates_without_units_migrate_as_unavailable(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "ta-dacko-conradt-low-p-transpiration.yaml",
        write=False,
    )
    rates = [
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.MASS_LOSS_RATE
    ]
    assert len(rates) == 18
    assert all(rate.value.kind is ValueKind.UNAVAILABLE for rate in rates)
    assert {rate.value.unavailable_reason for rate in rates} == {
        "rate_unit_not_stated"
    }
    assert sum(
        rate.evidence.class_.is_value
        and rate.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        for rate in rates
    ) == 9


def test_area_and_velocity_evaporation_rates_migrate_as_unavailable(
    tmp_path: Path,
) -> None:
    for index, name in enumerate(
        (
            "mendybaev-2018-cmas-evaporation.yaml",
            "nagahara-ozawa-1999-forsterite-surface-microstructures.yaml",
        )
    ):
        result = _migrate_real_extract(tmp_path / str(index), name, write=False)
        rates = [
            observation
            for observation in result.observations.values()
            if quantity_token(observation.identity) is Quantity.EVAPORATION_RATE
        ]
        assert len(rates) == 4, name
        assert all(rate.value.kind is ValueKind.UNAVAILABLE for rate in rates), name
        assert all(
            rate.value.unavailable_reason == "exposed_area_not_printed"
            for rate in rates
        ), name


def test_density_source_converts_g_per_cm3_and_refuses_unknown_unit() -> None:
    from simulator.battery.migrate import conversion_derivation

    selection = select_declared_source(
        Quantity.DENSITY,
        "g/cm3 as printed",
        {"density_g_cm3": "3.03"},
    )
    assert selection.value.kind is ValueKind.POINT
    assert selection.amount == as_decimal("3030")
    assert selection.unit_trail == "g_per_cm3_to_kg_per_m3"
    conversion = conversion_derivation(selection.unit_trail, "3.03", None)
    assert conversion is not None
    assert conversion.output_unit == "kg_per_m3"

    refused = select_declared_source(
        Quantity.DENSITY,
        "lb/ft3 as printed",
        {"density_g_cm3": "3.03"},
    )
    assert refused.value.kind is ValueKind.UNAVAILABLE
    assert refused.field_name == "density_g_cm3"
    assert "unmapped density unit" in (refused.reason or "")


def test_evolved_gas_yield_units_convert_to_mol_per_initial_kg() -> None:
    from simulator.accounting.formulas import parse_formula
    from simulator.battery.migrate import conversion_derivation

    water = select_declared_source(
        Quantity.EVOLVED_GAS_YIELD,
        "wt.% as printed",
        {"evolved_gas_yield_H2O": "2.3"},
    )
    water_molar_mass = as_decimal(
        str(parse_formula("H2O").molar_mass_kg_per_mol())
    )
    assert water.value.kind is ValueKind.POINT
    assert water.amount == as_decimal("0.023") / water_molar_mass
    water_derivation = conversion_derivation(water.unit_trail, "2.3", None)
    assert water_derivation is not None
    assert water_derivation.output_unit == "mol_species_per_initial_kg"

    carbon_dioxide = select_declared_source(
        Quantity.EVOLVED_GAS_YIELD,
        "µg/g as printed",
        {"evolved_gas_yield_CO2": "225"},
    )
    co2_molar_mass = as_decimal(
        str(parse_formula("CO2").molar_mass_kg_per_mol())
    )
    assert carbon_dioxide.value.kind is ValueKind.POINT
    assert carbon_dioxide.amount == as_decimal("0.000225") / co2_molar_mass

    legacy_field = select_declared_source(
        Quantity.EVOLVED_GAS_YIELD,
        "µg/g as printed",
        {"yield_ug_g": "4.98", "gas_species": "H2"},
    )
    h2_molar_mass = as_decimal(
        str(parse_formula("H2").molar_mass_kg_per_mol())
    )
    assert legacy_field.value.kind is ValueKind.POINT
    assert legacy_field.amount == as_decimal("0.00000498") / h2_molar_mass


def test_equal_temperature_range_is_a_point_but_true_range_is_not() -> None:
    point = select_declared_source(
        "temperature_K", None, {"T_range_K": [1673.15, 1673.15]}
    )
    assert point.value.kind is ValueKind.POINT
    assert point.amount == as_decimal("1673.15")
    assert point.field_name == "T_range_K"

    interval = select_declared_source(
        "temperature_K", None, {"T_range_K": [1300, 1800]}
    )
    assert interval.value.kind is ValueKind.UNAVAILABLE
    assert interval.condition_ranges == (("T_range_K", as_decimal("1300"), as_decimal("1800")),)
    assert "temperature domain" in (interval.reason or "")


def test_bencze_2016_reference_temperature_is_bound(tmp_path: Path) -> None:
    result = _migrate_real_extract(tmp_path, "bencze-yazhenskikh-2016.yaml")
    observations = list(result.observations.values())
    assert len(observations) == 70
    assert all(
        observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
        and observation.identity.temperature_K.value == as_decimal("1273")
        for observation in observations
    )


def test_bencze_2016_table_s1_1273k_partial_pressure_is_the_printed_glyph(
    tmp_path: Path,
) -> None:
    """Table S-I prints p(Na) as ``1.70·10-2`` Pa at the parent's 1273 K.

    The sibling activity ``7.57·10-9`` is not this quantity. A caret power
    and a printed ± on the mantissa stay unavailable. A and B are not gridded.
    """

    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/bencze-yazhenskikh-2016.yaml").read_text(
            encoding="utf-8"
        )
    )
    na_rows = source["species"]["Na"]["observations"]
    table_s1 = next(
        row for row in na_rows if row["observation_id"] == "bencze_2016_table_s1_na_all_subsamples"
    )
    printed = table_s1["values"]["rows"][0]
    assert printed["p_Na_at_1273_K_Pa"] == "1.70·10-2"
    assert printed["a_Na2O_at_1273_K"] == "7.57·10-9"
    assert printed["A"] == 45.439
    assert printed["B"] == -63030

    selected = select_declared_source(Quantity.P_PARTIAL, "Pa", printed)
    assert selected.field_name == "p_Na_at_1273_K_Pa"
    assert selected.value.kind is ValueKind.POINT
    assert selected.amount == Decimal("1.70e-2")
    assert selected.unit_trail == "identity:Pa"
    # The printed cell, not exp(A + B/1273). That fit is about 0.01701 Pa.
    fit_pa = Decimal(str(math.exp(45.439 + (-63030) / 1273)))
    assert abs(selected.amount - fit_pa) > Decimal("1e-6")

    activity_only = {
        key: value for key, value in printed.items() if key != "p_Na_at_1273_K_Pa"
    }
    refused_activity = select_declared_source(Quantity.P_PARTIAL, "Pa", activity_only)
    assert refused_activity.value.kind is ValueKind.UNAVAILABLE
    assert "no mapped p_partial" in (refused_activity.reason or "")
    assert refused_activity.amount != Decimal("7.57e-9")
    activity_quantity = select_declared_source(Quantity.ACTIVITY, None, printed)
    assert activity_quantity.value.kind is ValueKind.UNAVAILABLE
    assert activity_quantity.amount != Decimal("7.57e-9")

    caret = dict(printed)
    caret["p_Na_at_1273_K_Pa"] = "1.70·10^-2"
    caret_selection = select_declared_source(Quantity.P_PARTIAL, "Pa", caret)
    assert caret_selection.value.kind is ValueKind.UNAVAILABLE

    table_s2 = next(
        row for row in na_rows if row["observation_id"] == "bencze_2016_table_s2_na_selected_means"
    )
    mean_row = table_s2["values"]["rows"][0]
    assert mean_row["p_Na_at_1273_K_Pa"] == "(5.45±0.61)·10-2"
    mean_selection = select_declared_source(Quantity.P_PARTIAL, "Pa", mean_row)
    assert mean_selection.value.kind is ValueKind.UNAVAILABLE
    assert "not numeric" in (mean_selection.reason or "")
    assert "(5.45±0.61)·10-2" in (mean_selection.reason or "")
    assert mean_selection.amount != Decimal("5.45e-2")

    potassium = yaml.safe_load(
        (
            REPO_ROOT
            / "data/literature/extracts/bencze-yazhenskikh-2016-table-s1-k.yaml"
        ).read_text(encoding="utf-8")
    )["rows"][0]
    assert potassium["p_K_at_1273_K_Pa"] == "5.52·10-4"
    assert potassium["a_K2O_at_1273_K"] == "1.13·10-14"
    potassium_selection = select_declared_source(Quantity.P_PARTIAL, "Pa", potassium)
    assert potassium_selection.field_name == "p_K_at_1273_K_Pa"
    assert potassium_selection.amount == Decimal("5.52e-4")
    assert potassium_selection.amount != Decimal("1.13e-14")

    result = _migrate_real_extract(tmp_path, "bencze-yazhenskikh-2016.yaml")
    assert len(result.observations) == 70
    example = result.observations[
        "bencze-yazhenskikh-2016::bencze_2016_table_s1_na_all_subsamples"
        "::rows:row=1:h=db6e6e110926"
    ]
    assert example.value.kind is ValueKind.POINT
    assert example.value.point == Decimal("1.70e-2")
    assert example.identity.quantity.value is Quantity.P_PARTIAL
    assert example.identity.temperature_K.value == Decimal("1273")
    assert example.identity.species.formula == "Na"
    assert example.value.point != Decimal("7.57e-9")

    points = [
        observation
        for observation in result.observations.values()
        if observation.value.kind is ValueKind.POINT
    ]
    unavailable = [
        observation
        for observation in result.observations.values()
        if observation.value.kind is ValueKind.UNAVAILABLE
    ]
    assert len(points) == 61
    assert {observation.value.point for observation in points} >= {Decimal("1.70e-2")}
    assert Decimal("7.57e-9") not in {observation.value.point for observation in points}
    assert len(unavailable) == 9
    mean = result.observations[
        "bencze-yazhenskikh-2016::bencze_2016_table_s2_na_selected_means"
        "::rows:row=s1-1:h=1d0d1e2bbace"
    ]
    assert mean.value.kind is ValueKind.UNAVAILABLE
    assert "(5.45±0.61)·10-2" in (mean.value.unavailable_reason or "")
    potassium_shell = result.observations[
        "bencze-yazhenskikh-2016::bencze_2016_table_s1_k_all_subsamples"
    ]
    assert potassium_shell.value.kind is ValueKind.UNAVAILABLE
    assert "table_transcription" in (potassium_shell.value.unavailable_reason or "")
    assert "no mapped p_partial" in (potassium_shell.value.unavailable_reason or "")


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({"X_Na2O_as_published": 0.4}, {"Na2O": as_decimal("0.4"), "SiO2": as_decimal("0.6")}),
        (
            {"composition_mol": {"SiO2": 0.79, "Na2O": 0.07, "B2O3": 0.10, "Al2O3": 0.03, "minor constituents": 0.01}},
            {"SiO2": as_decimal("0.79"), "Na2O": as_decimal("0.07"), "B2O3": as_decimal("0.10"), "Al2O3": as_decimal("0.03")},
        ),
    ],
)
def test_printed_mole_fraction_composition_maps_without_wt_conversion(
    tmp_path: Path, extra: dict, expected: dict
) -> None:
    values = {
        "quantity": "activity",
        "activity": 0.2,
        "method_class": "measured_direct",
        **extra,
    }
    root = _write_min_tree(
        tmp_path,
        _scalar_extract(
            quantity="activity",
            units="dimensionless",
            values=values,
            obs_type="activity_coefficient",
        ),
    )
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert obs.identity.composition is not None
    if "minor constituents" in extra.get("composition_mol", {}):
        assert obs.identity.composition.is_unknown
        assert "partial_composition" in (obs.identity.composition.reason or "")
        assert any(
            "minor constituents" in (entry.why or "")
            and "composition" in (entry.axes or [])
            for entry in result.queue
        )
    else:
        assert obs.identity.composition.is_value
        assert obs.identity.composition.value.as_map() == expected


def test_borisov_combined_iron_composition_migrates_without_a_redox_split(
    tmp_path: Path,
) -> None:
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/borisov-2018-compilation.yaml")
        .read_text(encoding="utf-8")
    )
    rows = source["species"]["Fe"]["observations"]
    assert len(rows) == 435
    # Article Table 1 (1175b49fc) prints oxide wt% and an incomplete mole
    # inventory. It has no composition_mol. The 404 quoted Supplementary
    # Table 2 rows keep the combined FeO+FeO1.5 mole map.
    table1_rows = [
        row
        for row in rows
        if str(row.get("observation_id") or "").startswith("borisov_2018_table1_")
    ]
    quoted_rows = [row for row in rows if "composition_mol" in row["values"]]
    assert len(table1_rows) == 31
    assert len(quoted_rows) == 404
    assert {row["observation_id"] for row in table1_rows}.isdisjoint(
        {row["observation_id"] for row in quoted_rows}
    )

    # Bound closure by half a unit of the last printed decimal place for each
    # component, rather than imposing a tolerance unrelated to row precision.
    for row in quoted_rows:
        printed = row["values"]["composition_mol"]
        amounts = [as_decimal(amount) for amount in printed.values()]
        rounding_bound = sum(
            (Decimal("0.5").scaleb(amount.as_tuple().exponent) for amount in amounts),
            Decimal("0"),
        )
        assert abs(
            sum(amounts, Decimal("0")) - Decimal("1")
        ) <= rounding_bound
        converted, omitted = _mole_fraction_composition_from_values(row["values"])
        assert omitted == ()
        assert converted is not None
        assert converted.as_map()["FeO"] == as_decimal(printed["FeO+FeO1.5"])
        assert abs(
            sum(converted.as_map().values(), Decimal("0"))
            - sum(amounts, Decimal("0"))
        ) == 0

    result = _migrate_real_extract(tmp_path, "borisov-2018-compilation.yaml")
    assert len(result.observations) == 435
    for observation in result.observations.values():
        assert observation.identity.temperature_K is not None
        assert observation.identity.temperature_K.is_value
        assert observation.point_conditions is not None
        assert {"temperature_K", "fO2_log"} <= set(observation.point_conditions)
    by_id = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
    }
    for row_id, expected_total_iron, expected_temperature in (
        ("borisov_2018_table2_row_4", "0.0753203", "1775.15"),
        ("borisov_2018_table2_row_438", "0.0342061", "1523.15"),
    ):
        observation = by_id[row_id]
        composition = observation.identity.composition.value
        assert composition.as_map()["FeO"] == as_decimal(expected_total_iron)
        assert observation.identity.species.phase.is_unknown
        assert (
            observation.identity.species.phase.reason
            == "source does not state phase"
        )
        assert observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        assert observation.evidence.original_method_class == "quoted_attributed"
        assert observation.identity.temperature_K.value == as_decimal(expected_temperature)
        assert observation.point_conditions is not None
        assert "fO2_log" in observation.point_conditions
    # Spreadsheet rows 155–185 are this paper's Table 1, not quoted Table 2.
    # Table 1 keeps the wet-chemical ratio and leaves composition incomplete.
    assert "borisov_2018_table2_row_155" not in by_id
    table1 = by_id["borisov_2018_table1_row_1"]
    assert table1.identity.temperature_K.value == as_decimal("1574.15")
    assert table1.identity.composition is not None
    assert not table1.identity.composition.is_value
    assert table1.evidence.class_.value is EvidenceClass.MEASURED_DIRECT


def test_borisov_table2_rows_stay_quoted_attributed() -> None:
    """Table 2 stays quoted_attributed. Table 1 composition stays refused.

    fa656eaf5 (t-1534bor, merged into b162; not b-985) required every row
    measured_reduced, with a recalculated derivation and located unprinted
    reduction inputs. Resolution A keeps the 404 Supplementary Table 2 rows
    quoted_attributed: the printed log10 cells do not store inputs that
    reproduce that derivation. Spreadsheet rows 155-185 are this paper's
    Table 1, so table2_row_155 is absent. Table 1 stays measured_direct
    and its composition stays withheld.
    """
    extract = REPO_ROOT / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = Migrator(root=REPO_ROOT, index=None, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()

    rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "borisov-2018-compilation"
    ]
    assert len(rows) == 435
    assert migrator.result.validation is not None
    assert not [
        issue
        for issue in migrator.result.validation.hard_issues
        if issue.detail == "derived observation requires derived_from"
        and any(observation.observation_id in issue.path for observation in rows)
    ]
    table1 = []
    table2 = []
    for observation in rows:
        stem = observation.observation_id.rsplit("::", 1)[-1]
        if stem.startswith("borisov_2018_table1_"):
            table1.append(observation)
        elif stem.startswith("borisov_2018_table2_"):
            table2.append(observation)
        else:
            raise AssertionError(stem)
    assert len(table1) == 31
    assert len(table2) == 404
    assert not any(
        observation.observation_id.endswith("borisov_2018_table2_row_155")
        for observation in rows
    )
    for observation in table2:
        assert observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        assert observation.locator.table == "Supplementary Table 2"
        derivation = observation.derivation
        if derivation is not None:
            assert "recalculated" not in derivation.relation.lower()
            assert not derivation.has_located_unprinted_raw_inputs
    for observation in table1:
        assert observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        assert observation.locator.table != "Supplementary Table 2"
        assert observation.identity.composition is not None
        assert not observation.identity.composition.is_value


def test_unknown_mole_fraction_component_is_queued_and_withholds_composition() -> None:
    composition, omitted = _mole_fraction_composition_from_values(
        {
            "composition_mol": {
                "SiO2": "0.6",
                "MgO": "0.3",
                "unrecognized oxide": "0.1",
            }
        }
    )
    assert composition is None
    assert omitted == ("unrecognized oxide",)


def test_dacko_partial_composition_is_typed_refusal_not_scored(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path, "ta-dacko-conradt-low-p-transpiration.yaml"
    )
    rows = [
        obs
        for obs in result.observations.values()
        if "table2_activity_" in obs.observation_id
    ]
    assert len(rows) == 6
    for obs in rows:
        composition = obs.identity.composition
        assert composition is not None and composition.is_unknown
        assert "partial_composition" in (composition.reason or "")
        issue_path = f"observations.{obs.observation_id}.values.composition_mol"
        hard = result.validation.hard_issues if result.validation is not None else ()
        assert not any(
            issue.reason is RefusalReason.INVALID_SOURCE and issue.path == issue_path
            for issue in hard
        )
        queue_rows = [
            entry for entry in result.queue
            if entry.observation_id == obs.observation_id
        ]
        assert any(
            entry.why.startswith("unusable composition component(s):")
            for entry in queue_rows
        )
        prediction = predict_with_engine(Engine.OPENIMCC, obs)
        assert prediction.execution.state is ExecutionState.NOT_PROBED
        assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
        assert prediction.requested_composition == composition


@pytest.mark.xdist_group("migration-series-census")
def test_k04_census_goes_red_when_stored_alpha_is_corrupted(
    tmp_path: Path,
    _series_census_source_documents: dict[str, object],
) -> None:
    import shutil
    from decimal import Decimal

    source_documents = deepcopy(_series_census_source_documents)
    extracts = REPO_ROOT / "data" / "literature" / "extracts"
    extracts_v2 = REPO_ROOT / "data" / "literature" / "extracts-v2"
    if not extracts_v2.is_dir():
        pytest.skip("migrated store not generated yet")
    dest = tmp_path / "extracts-v2"
    shutil.copytree(extracts_v2, dest)
    # 7baaf334b keeps Fedkin Table 3 alphas as context, so that store file has
    # no evaporation_coefficient_alpha points to corrupt. Shirai 2000's six
    # printed alpha* cells are still series points the census checks. They sit
    # at 1573.15 K and 1673.15 K, so the old T>1973 Fedkin filter matches none
    # of them.
    shirai = dest / "ta-shirai-2000-lpsc.yaml"
    stored = yaml.safe_load(shirai.read_text(encoding="utf-8"))
    n_mutated = 0
    for obs in stored.get("observations") or []:
        ident = obs.get("identity") or {}
        q = ident.get("quantity") or {}
        if q.get("value") != "evaporation_coefficient_alpha":
            continue
        val = obs.get("value") or {}
        if val.get("kind") != "point":
            continue
        val["point"] = str(Decimal(str(val["point"])) + 1)
        n_mutated += 1
    assert n_mutated == 6, n_mutated
    shirai.write_text(yaml.safe_dump(stored, sort_keys=False), encoding="utf-8")
    changed_store_documents = dict(
        source_documents["store_documents"]
    )
    changed_store_documents[shirai.name] = stored
    _census, mismatches, _n_numeric, _n_unavailable, _per_source = _series_census(
        extracts,
        dest,
        source_documents=source_documents["source_documents"],
        store_documents=changed_store_documents,
    )
    assert mismatches, "census must go red when stored alpha points are corrupted"


def test_j01_census_rejects_numeric_values_for_unavailable_rows(
    tmp_path: Path,
) -> None:
    import shutil

    source_id = "cottrell-2009-iron-xanes"
    extracts = tmp_path / "extracts"
    extracts_v2 = tmp_path / "extracts-v2"
    extracts.mkdir()
    extracts_v2.mkdir()
    shutil.copy2(
        REPO_ROOT / "data" / "literature" / "extracts" / f"{source_id}.yaml",
        extracts / f"{source_id}.yaml",
    )
    store_path = REPO_ROOT / "data" / "literature" / "extracts-v2" / f"{source_id}.yaml"
    mutated_path = extracts_v2 / f"{source_id}.yaml"
    shutil.copy2(store_path, mutated_path)
    store = yaml.safe_load(mutated_path.read_text(encoding="utf-8"))
    mutated_ids = []
    for observation in store.get("observations") or []:
        oid = str(observation.get("observation_id") or "")
        value = observation.get("value") or {}
        if (
            "::cottrell_2009_basalt_mossbauer::" in oid
            and value.get("kind") == "unavailable"
            and str(value.get("unavailable_reason") or "").startswith(
                "printed Fe3+/sum Fe Fe3_over_FeT"
            )
        ):
            observation["value"] = {
                "kind": "point",
                "point": "42",
                "approximate": False,
            }
            mutated_ids.append(oid)
    assert len(mutated_ids) == 3, mutated_ids
    mutated_path.write_text(
        yaml.safe_dump(store, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    _census, mismatches, n_numeric, _n_unavailable, _per_source = _series_census(
        extracts, extracts_v2
    )
    assert n_numeric == 38
    assert sum(
        "::cottrell_2009_basalt_mossbauer::" in mismatch
        and "stored numeric 42" in mismatch
        for mismatch in mismatches
    ) == 3, mismatches


def _scalar_extract(*, quantity: str, units: str, values: dict, obs_type: str = "psat_series") -> dict:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["type"] = obs_type
    row["units"] = units
    row["values"] = values
    return extract


def test_prose_percent_fraction_conversion_keeps_basis_and_semicolon_units(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="S6+/ΣS as printed in percent",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_fraction": "74.5",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == Decimal("0.745")

    semicolon = select_declared_source(
        Quantity.MASS_LOSS_FRACTION,
        "experimental time in hours; evaporated fraction in percent",
        {"mass_loss_fraction": "74.5"},
    )
    assert semicolon.value.point == Decimal("0.745")
    assert semicolon.unit_trail == "percent_to_fraction"

    wt_percent = select_declared_source(
        Quantity.MASS_LOSS_FRACTION,
        "wt%",
        {"mass_loss_fraction": "74.5"},
    )
    assert wt_percent.value.point == Decimal("0.745")
    assert wt_percent.unit_trail == "percent_to_fraction"

    reduced_valence = select_declared_source(
        Quantity.VALENCE_RATIO,
        "% of total Mn",
        {"value": "0.045", "value_as_published": "4.5"},
    )
    assert reduced_valence.value.point == Decimal("0.045")
    assert reduced_valence.unit_trail != "percent_to_fraction"


def test_partial_molar_enthalpy_value_field_migrates_as_numeric_point(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import QUANTITY_UNITS

    printed_value = "12.5"
    values = {
        "quantity": "partial_molar_enthalpy",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "value": printed_value,
    }
    extract = _scalar_extract(
        quantity="partial_molar_enthalpy",
        units="kJ/mol",
        values=values,
        obs_type="gibbs_table",
    )
    extract["species"]["Na"]["observations"][0]["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.PARTIAL_MOLAR_ENTHALPY
    assert QUANTITY_UNITS[observation.identity.quantity.value] == (
        "kJ_per_declared_mol_basis"
    )
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal(values["value"])


def test_sugawara_partial_molar_enthalpy_mol_minus_one_unit_is_identity(
    tmp_path: Path,
) -> None:
    units = "kJ·mol−1"
    values = {
        "quantity": "partial_molar_enthalpy",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "partial_molar_enthalpy_Na2O": "-227",
    }
    selection = select_declared_source(
        Quantity.PARTIAL_MOLAR_ENTHALPY, units, values
    )
    assert selection.field_name == "partial_molar_enthalpy_Na2O"
    assert selection.value.kind is ValueKind.POINT
    assert selection.amount == as_decimal("-227")
    assert selection.unit_trail == "identity:kJ_per_mol"

    extract = _scalar_extract(
        quantity="partial_molar_enthalpy",
        units=units,
        values=values,
        obs_type="gibbs_table",
    )
    extract["species"]["Na"]["observations"][0]["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.PARTIAL_MOLAR_ENTHALPY
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal(
        values["partial_molar_enthalpy_Na2O"]
    )


def test_partial_molar_enthalpy_without_printed_unit_is_typed_unavailable(
    tmp_path: Path,
) -> None:
    values = {
        "quantity": "partial_molar_enthalpy",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "value": "12.5",
    }
    extract = _scalar_extract(
        quantity="partial_molar_enthalpy",
        units="kJ/mol",
        values=values,
        obs_type="gibbs_table",
    )
    row = extract["species"]["Na"]["observations"][0]
    row.pop("units")
    row["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.PARTIAL_MOLAR_ENTHALPY
    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert observation.value.unavailable_reason == (
        "missing printed unit for value; refusing ungrounded numeric value"
    )


def test_partial_molar_enthalpy_without_a_mapped_field_stays_typed_unavailable(
    tmp_path: Path,
) -> None:
    values = {
        "quantity": "partial_molar_enthalpy",
        "method_class": "measured_direct",
        "admission_status": "admitted",
    }
    extract = _scalar_extract(
        quantity="partial_molar_enthalpy",
        units="kJ/mol",
        values=values,
        obs_type="gibbs_table",
    )
    extract["species"]["Na"]["observations"][0]["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.PARTIAL_MOLAR_ENTHALPY
    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert "no mapped partial_molar_enthalpy field selected" in (
        observation.value.unavailable_reason or ""
    )


def test_charles_partial_molar_enthalpy_kcal_row_uses_existing_conversion(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import QUANTITY_UNITS

    # Charles 1967, Table I, 1973 K: value = 0.0038 kcal/mole as printed.
    values = {
        "quantity": "partial_molar_enthalpy",
        "method_class": "model_derived",
        "admission_status": "admitted",
        "value": "0.0038",
        "derivation": {
            "relation": "partial molar heat from log gamma at the liquidus",
            "inputs": ["fixture-source::activity"],
            "output_unit": "kcal/mole",
        },
    }
    extract = _scalar_extract(
        quantity="partial_molar_enthalpy",
        units="kcal/mole",
        values=values,
        obs_type="gibbs_table",
    )
    extract["species"]["Na"]["observations"][0]["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.PARTIAL_MOLAR_ENTHALPY
    assert QUANTITY_UNITS[observation.identity.quantity.value] == (
        "kJ_per_declared_mol_basis"
    )
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal("0.0158992")


@pytest.mark.parametrize(
    ("printed", "operator", "expected"),
    (
        (">77", ">", Decimal("0.77")),
        ("<5", "<", Decimal("0.05")),
        (">77 %", ">", Decimal("0.77")),
    ),
)
def test_named_mass_loss_bounds_migrate_as_typed_values(
    tmp_path: Path, printed: str, operator: str, expected: Decimal
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="%",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_pct": printed,
        },
    )
    extract["species"]["Na"]["observations"][0]["observation_id"] = (
        "na_mass_loss_bound"
    )
    source_root = _write_min_tree(tmp_path, extract)
    result = migrate(source_root, write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    assert observation.value.kind is ValueKind.BOUND
    assert observation.value.bound_operator == operator
    assert observation.value.bound_value == expected
    source_extract = yaml.safe_load(
        (source_root / "data/literature/extracts/fixture-source.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert source_extract["species"]["Na"]["observations"][0]["values"][
        "mass_loss_pct"
    ] == printed


@pytest.mark.parametrize(
    ("printed_bound", "expected"),
    (("77", Decimal("0.77")), ("45", Decimal("0.45"))),
)
def test_structured_named_mass_loss_bounds_migrate_as_typed_values(
    tmp_path: Path, printed_bound: str, expected: Decimal
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="mass pct V2O5 extracted, as printed",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_pct": {
                "kind": "bound",
                "bound_operator": ">",
                "bound_value": printed_bound,
            },
            "value_as_printed": f"more than {printed_bound} mass pct V2O5 extracted",
            "unavailable_reason": (
                "legacy_migrator_does_not_lift_bound_named_mass_loss_field; t-1367 adds shared support"
            ),
        },
    )
    source_root = _write_min_tree(tmp_path, extract)
    result = migrate(source_root, write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.BOUND
    assert observation.value.bound_operator == ">"
    assert observation.value.bound_value == expected
    source_extract = yaml.safe_load(
        (source_root / "data/literature/extracts/fixture-source.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert source_extract["species"]["Na"]["observations"][0]["values"][
        "mass_loss_pct"
    ] == {
        "kind": "bound",
        "bound_operator": ">",
        "bound_value": printed_bound,
    }
    assert source_extract["species"]["Na"]["observations"][0]["values"][
        "value_as_printed"
    ] == f"more than {printed_bound} mass pct V2O5 extracted"


@pytest.mark.parametrize(
    (
        "field_name",
        "units",
        "operator",
        "printed_bound",
        "expected_bound",
        "unit_trail",
    ),
    (
        (
            "remaining_fraction",
            "fraction",
            ">",
            "0.45",
            Decimal("0.45"),
            "identity",
        ),
        (
            "mass_loss_wt_pct",
            "wt_pct",
            "<=",
            "77",
            Decimal("0.77"),
            "percent_to_fraction",
        ),
    ),
)
def test_structured_named_fraction_bound_selection_keeps_metadata(
    field_name: str,
    units: str,
    operator: str,
    printed_bound: str,
    expected_bound: Decimal,
    unit_trail: str,
) -> None:
    condition_ranges = (
        ("T_range_K", Decimal("1000"), Decimal("1200")),
    )
    payload = {
        field_name: {
            "kind": "bound",
            "bound_operator": operator,
            "bound_value": printed_bound,
        },
        "p_Ga_Pa": "unselected pressure",
        "delta_IW": "unselected buffer offset",
    }

    selection = _named_fraction_bound_selection(
        payload, field_name, units, condition_ranges
    )

    assert selection is not None
    assert selection.available
    assert selection.value.kind is ValueKind.BOUND
    assert selection.value.bound_operator == operator
    assert selection.value.bound_value == expected_bound
    assert selection.unit_trail == unit_trail
    assert selection.unused_ancillary == ("p_Ga_Pa", "delta_IW")
    assert selection.condition_ranges == condition_ranges
    assert selection.field_name == field_name


def test_named_mass_loss_percent_point_remains_a_fraction(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="%",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_pct": 77,
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == Decimal("0.77")


def test_named_mass_loss_two_sided_range_keeps_interval_handling(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="%",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "range": [5, 10],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.INTERVAL
    assert observation.value.interval_low == Decimal("5")
    assert observation.value.interval_high == Decimal("10")


def test_named_mass_loss_bound_in_row_migrates_as_typed_value(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="wt_pct",
        obs_type="mass_loss_series",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [{"T_C": 1300, "mass_loss_pct": ">77"}],
        },
    )
    source_root = _write_min_tree(tmp_path, extract)
    result = migrate(source_root, write=False)
    bounded = [
        obs for obs in result.observations.values() if obs.value.kind is ValueKind.BOUND
    ]
    assert len(bounded) == 1, [
        (observation_id, observation.value.kind.value)
        for observation_id, observation in result.observations.items()
    ]
    observation = bounded[0]

    assert observation.value.kind is ValueKind.BOUND
    assert observation.value.bound_operator == ">"
    assert observation.value.bound_value == Decimal("0.77")
    source_extract = yaml.safe_load(
        (source_root / "data/literature/extracts/fixture-source.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert source_extract["species"]["Na"]["observations"][0]["values"]["points"][
        0
    ]["mass_loss_pct"] == ">77"


def test_malformed_named_mass_loss_bound_has_typed_unavailable_reason(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="%",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_pct": ">77 +/- 5",
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert "mass_loss_pct is not a clean one-sided bound" in (
        observation.value.unavailable_reason or ""
    )


def test_malformed_named_mass_loss_bound_falls_through_to_later_field(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="wt_pct",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "mass_loss_fraction": ">77 +/- 5",
            "mass_loss_pct": 77,
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == Decimal("0.77")


def test_located_printed_and_initial_pins_numeric_composition() -> None:
    _printed, initial = _located_printed_and_initial(
        {"SiO2": Decimal("60"), "MgO": Decimal("40")}, None
    )

    assert initial is not None
    assert to_plain(initial.state.value)["components"] == [
        ["SiO2", "0.5015472170832676561113000772"],
        ["MgO", "0.4984527829167323438886999229"],
    ]


@pytest.mark.parametrize("container_name", ("points", "tests"))
def test_b718_partial_pressure_point_composition_stays_on_own_point(
    tmp_path: Path, container_name: str,
) -> None:
    point_composition = {"K2O": 7.4, "Al2O3": 26, "SiO2": 66.6}
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="atm",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            container_name: [
                {
                    "T_K": 1300,
                    "pressure_atm": 1,
                    "locator": {"table": "2", "note": "1"},
                },
                {
                    "T_K": 1400,
                    "pressure_atm": 2,
                    "T_C_is_initial_composition": True,
                    "locator": {"table": "2", "note": "2"},
                    "composition_wt_pct": point_composition,
                },
                {
                    "T_K": 1500,
                    "pressure_atm": 3,
                    "locator": {"table": "2", "note": "3"},
                },
            ],
        },
    )

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    rows = sorted(
        (
            observation
            for observation in result.observations.values()
            if quantity_token(observation.identity) is Quantity.P_PARTIAL
        ),
        key=lambda observation: observation.identity.temperature_K.value,
    )

    assert len(rows) == 3
    sibling_compositions = (
        rows[0].identity.composition,
        rows[2].identity.composition,
    )
    assert all(
        composition is None or not composition.is_value
        for composition in sibling_compositions
    )
    assert rows[1].identity.composition is not None
    assert rows[1].identity.composition.value == wt_pct_to_mole_fraction(
        {name: Decimal(str(value)) for name, value in point_composition.items()}
    )


def test_nonyield_point_without_numeric_value_is_queued_not_emitted(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="atm",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "points": [
                {"T_K": 1300, "pressure_atm": 1},
                {
                    "T_K": 1400,
                    "omitted_reason": "source omitted numeric cell",
                },
            ],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    parent_id = "fixture-source::na_psat"
    points = [
        obs for oid, obs in result.observations.items()
        if oid.startswith(parent_id + "::")
    ]

    assert len(points) == 1
    assert points[0].value.kind is ValueKind.POINT
    assert points[0].value.point == Decimal("101325")
    assert any(
        entry.why == "source omitted numeric cell"
        and entry.observation_id == f"{parent_id}::point:points:1"
        for entry in result.queue
    )


def test_series_unavailable_value_is_queued_once_with_selector_reason(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="atm",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "series": [
                {"T_K": 1300, "pressure_atm": 1},
                {"T_K": 1400},
            ],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    parent_id = "fixture-source::na_psat"
    observations = [
        obs for oid, obs in result.observations.items()
        if oid.startswith(parent_id + "::")
    ]

    assert len(observations) == 2
    available = next(
        obs for obs in observations
        if obs.identity.temperature_K.value == Decimal("1300")
    )
    unavailable = next(
        obs for obs in observations
        if obs.identity.temperature_K.value == Decimal("1400")
    )
    assert available.value.kind is ValueKind.POINT
    assert available.value.point == Decimal("101325")
    assert unavailable.value.kind is ValueKind.UNAVAILABLE
    value_queue = [
        entry
        for entry in result.queue
        if "value" in (entry.axes or ())
    ]
    assert len(value_queue) == 1
    assert not any(
        entry.observation_id == available.observation_id
        and "value" in (entry.axes or ())
        for entry in result.queue
    )
    assert value_queue[0].observation_id == unavailable.observation_id
    assert value_queue[0].why == select_declared_source(
        Quantity.P_PARTIAL, "atm", {"T_K": 1400}
    ).reason


def test_b718_zero_mass_loss_row_is_initial_without_optional_flag(
    tmp_path: Path,
) -> None:
    initial_wt_pct = {"SiO2": 60, "MgO": 40}
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="wt_pct",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "points": [
                {
                    "T_C": 0,
                    "mass_loss_pct": 0,
                    "composition_wt_pct": initial_wt_pct,
                },
                {"T_C": 1300, "mass_loss_pct": 10},
            ],
        },
        obs_type="mass_loss_series",
    )

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))
    sample = result.experiments[observation.experiment_id].sample

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.is_value
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_value
    expected = wt_pct_to_mole_fraction(
        {name: Decimal(str(value)) for name, value in initial_wt_pct.items()}
    )
    assert dict(sample.initial_composition.state.value.components) == dict(
        expected.components
    )


def test_k01_scalar_psat_does_not_take_alpha(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="pure_Psat",
        units="",
        values={"quantity": "pure_Psat", "alpha": 0.23, "method_class": "measured_direct"},
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(o for o in result.observations.values() if "na_psat" in o.observation_id)
    assert quantity_token(obs.identity) is Quantity.P_SAT
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert obs.value.point is None
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_k01_scalar_activity_does_not_take_alpha(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="",
        values={"quantity": "activity", "alpha": 0.23, "method_class": "measured_direct"},
        obs_type="activity_coefficient",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_k01_scalar_alpha_does_not_take_coefficient(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="evaporation_coefficient_alpha",
        units="",
        values={
            "quantity": "evaporation_coefficient_alpha",
            "activity_coefficient": 0.06,
            "method_class": "measured_direct",
        },
        obs_type="alpha",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any("value" in (e.axes or ()) for e in result.queue)


def test_k01_source_activity_is_quantity_activity(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless activity",
        values={"activity": "7.19e-10", "method_class": "measured_direct"},
        obs_type="activity_coefficient",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert quantity_token(obs.identity) is not Quantity.ACTIVITY_COEFFICIENT
    assert obs.identity.per is not None and obs.identity.per.is_value
    assert obs.identity.per.value is PerBasis.DIMENSIONLESS
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("7.19e-10")


@pytest.mark.parametrize(
    ("printed_form", "printed_value", "inverse"),
    [
        ("neg_log10", "2.000", "neg_log10"),
        ("log10", "-2.000", "log10"),
        ("ln", "-4.605170185988091368035982909", "ln"),
    ],
)
def test_scalar_activity_printed_forms_round_trip(
    tmp_path: Path, printed_form: str, printed_value: str, inverse: str
) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless activity",
        values={
            "quantity": "activity",
            "method_class": "measured_direct",
            "points": [
                {
                    "T_K": "1473",
                    "activity": printed_value,
                    "printed_form": printed_form,
                    "locator": {"table": "4", "row": "1", "page": 6},
                }
            ],
        },
        obs_type="activity_coefficient",
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.POINT
    assert abs(observation.value.point - Decimal("0.01")) < Decimal("1e-26")
    if inverse == "neg_log10":
        round_trip = -observation.value.point.log10()
    elif inverse == "log10":
        round_trip = observation.value.point.log10()
    else:
        round_trip = observation.value.point.ln()
    assert abs(round_trip - Decimal(printed_value)) < Decimal("1e-26")
    assert observation.provenance == {
        "printed_value": printed_value,
        "printed_form": printed_form,
        "printed_phase": "gas",
    }


@pytest.mark.parametrize(
    ("printed_form", "sigma", "expected_dex"),
    [
        ("neg_log10", "0.20", Decimal("0.20")),
        ("log10", "0.20", Decimal("0.20")),
        (
            "ln",
            "0.4605170185988091368035982909",
            Decimal("0.20"),
        ),
    ],
)
def test_scalar_activity_log_uncertainty_stays_in_dex(
    tmp_path: Path, printed_form: str, sigma: str, expected_dex: Decimal
) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless activity",
        values={
            "quantity": "activity",
            "method_class": "measured_direct",
            "points": [
                {
                    "T_K": "1473",
                    "activity": "2.000",
                    "printed_form": printed_form,
                    "sigma": sigma,
                }
            ],
        },
        obs_type="activity_coefficient",
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.uncertainty.basis == "log10_dex"
    assert observation.uncertainty.value is not None
    assert abs(observation.uncertainty.value - expected_dex) < Decimal("1e-26")
    assert observation.uncertainty.verbatim["sigma"] == sigma


def test_unknown_scalar_activity_printed_form_is_typed_unavailable(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless activity",
        values={
            "quantity": "activity",
            "method_class": "measured_direct",
            "points": [
                {
                    "T_K": "1473",
                    "activity": "2.000",
                    "printed_form": "log_base_2",
                }
            ],
        },
        obs_type="activity_coefficient",
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.value.kind is ValueKind.UNAVAILABLE
    assert "unknown printed_form 'log_base_2'" in observation.value.unavailable_reason
    assert any("unknown printed_form 'log_base_2'" in entry.why for entry in result.queue)


@pytest.mark.parametrize(
    ("per", "expected", "reason", "invalid"),
    [
        ("mol_species", PerBasis.MOL_SPECIES, None, False),
        (
            {"tag": "unknown", "reason": "basis not printed"},
            None,
            "basis not printed",
            False,
        ),
        ("widgets", None, "unrecognised per basis 'widgets'", True),
    ],
)
def test_extract_nonactivity_per_preserves_typed_state(
    tmp_path: Path,
    per: object,
    expected: PerBasis | None,
    reason: str | None,
    invalid: bool,
) -> None:
    extract = _scalar_extract(
        quantity="delta_fG",
        units="kJ/mol",
        values={
            "quantity": "delta_fG",
            "delta_fG_kJ_mol": -1.2,
            "method_class": "measured_direct",
        },
    )
    extract["species"]["Na"]["observations"][0]["per"] = per

    baseline_extract = _scalar_extract(
        quantity="delta_fG",
        units="kJ/mol",
        values={
            "quantity": "delta_fG",
            "delta_fG_kJ_mol": -1.2,
            "method_class": "measured_direct",
        },
    )
    baseline = migrate(
        _write_min_tree(tmp_path / "before", baseline_extract), write=False
    )
    result = migrate(_write_min_tree(tmp_path / "after", extract), write=False)

    obs = next(iter(result.observations.values()))
    before = next(iter(baseline.observations.values()))
    assert quantity_token(obs.identity) is Quantity.DELTA_FG
    assert obs.identity.per is not None
    assert before.identity.per is not None and before.identity.per.is_unknown
    per_outcome = identity_equal(before.identity, obs.identity)
    assert per_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "per" in per_outcome.fields
    from dataclasses import fields

    changed_axes = [
        field.name
        for field in fields(before.identity)
        if getattr(before.identity, field.name) != getattr(obs.identity, field.name)
    ]
    assert changed_axes == ["per"]
    assert before.value == obs.value
    invalid_per_issues = [
        issue
        for issue in result.validation.issues
        if issue.path == f"observations.{obs.observation_id}.identity.per"
        and issue.reason is RefusalReason.INVALID_IDENTITY
    ]
    assert bool(invalid_per_issues) is invalid
    if expected is not None:
        assert obs.identity.per.is_value
        assert obs.identity.per.value is expected
    else:
        assert obs.identity.per.is_unknown
        assert obs.identity.per.reason == reason


def test_k01_dimensionless_activity_field_without_activity_units(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless",
        values={"activity": 1.0, "method_class": "measured_direct"},
        obs_type="activity_coefficient",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("1")


def test_k01_tsaplin_store_activity_not_coefficient() -> None:
    path = REPO_ROOT / "data" / "literature" / "extracts-v2" / "kems-ms2000-044.yaml"
    if not path.is_file():
        pytest.skip("migrated store not generated yet")
    stored = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    rows = [
        o
        for o in stored.get("observations") or []
        if o.get("observation_id", "").endswith("ms2000_044_na2o_activity_xsio2_0805_t1473")
    ]
    assert len(rows) == 1
    obs = rows[0]
    q = (obs.get("identity") or {}).get("quantity") or {}
    assert q.get("value") == "activity"
    assert obs.get("value", {}).get("kind") == "point"
    assert as_decimal(obs["value"]["point"]) == as_decimal("7.19e-10")


_BOUNDARY_WRAPPERS = frozenset(
    {
        "select_declared_source",
        "empty_value_from_payload",
        "_series_point_value",
        "_selection_from_named_field",
        "_condition_ranges_from_payload",
        "_numeric_field",
        "_unavailable_selection",
        "_point_selection",
        "_interval_selection",
        "_series_selection_from_items",
    }
)
_BOUNDARY_INGEST_CALLERS = frozenset(
    {
        "_migrate_extract_observation",
        "_emit_exploded_point",
        "_migrate_kems",
        "_migrate_mre",
        "_migrate_langmuir",
        "_migrate_refractory",
        "_migrate_vacuum_pyrolysis",
        "_migrate_ledger",
        "_migrate_compilation_file",
    }
)


def test_k01_value_constructions_live_inside_the_boundary() -> None:
    import ast

    src = (REPO_ROOT / "simulator" / "battery" / "migrate.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    allowed_value = {
        "select_declared_source",
        "_unavailable_selection",
        "_point_selection",
        "_interval_selection",
        "_series_selection_from_items",
        "_emit_series_or_point",
        "_value_from_plain",
    }
    func_stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            func_stack.append(node.name)
            self.generic_visit(node)
            func_stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Assign(self, node: ast.Assign) -> None:
            if isinstance(node.value, ast.Name):
                for target in node.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    if node.value.id in {"Value", "select_declared_source"}:
                        assert False, (
                            f"alias {target.id} = {node.value.id} at line {node.lineno}"
                        )
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if isinstance(node.value, ast.Name):
                assert node.value.id not in {"Value", "select_declared_source"}, (
                    f"annotated boundary alias at line {node.lineno}"
                )
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            name = None
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "Value":
                    name = f"Value.{node.func.attr}"
            elif isinstance(node.func, ast.Call):
                inner = node.func
                inner_name = None
                if isinstance(inner.func, ast.Name):
                    inner_name = inner.func.id
                elif isinstance(inner.func, ast.Attribute):
                    inner_name = inner.func.attr
                if inner_name in {"getattr", "globals"}:
                    assert False, (
                        f"getattr/globals constructor bypass at line {node.lineno}"
                    )
                if isinstance(inner.func, ast.Attribute) and inner.func.attr == "get":
                    receiver = inner.func.value
                    assert not (isinstance(receiver, ast.Call)
                                and isinstance(receiver.func, ast.Name)
                                and receiver.func.id == "globals"), (
                        f"globals().get constructor bypass at line {node.lineno}"
                    )
            elif isinstance(node.func, ast.Subscript):
                receiver = node.func.value
                assert not (isinstance(receiver, ast.Call)
                            and isinstance(receiver.func, ast.Name)
                            and receiver.func.id == "globals"), (
                    f"globals subscript constructor bypass at line {node.lineno}"
                )
            owner = func_stack[-1] if func_stack else "<module>"
            if name in {"Value", "point_of", "Value.point_of"}:
                assert owner in allowed_value, (
                    f"Value constructed in {owner}:{node.lineno} outside the boundary"
                )
            if name == "select_declared_source":
                assert (
                    owner in _BOUNDARY_INGEST_CALLERS
                    or owner in _BOUNDARY_WRAPPERS
                ), (
                    f"select_declared_source called from unlisted {owner}:{node.lineno}"
                )
            self.generic_visit(node)

    Visitor().visit(tree)


def test_k01_boundary_migrates_declared_observation(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="pure_Psat",
        units="atm",
        values={
            "quantity": "pure_Psat",
            "series": [{"T_K": 1200, "pressure_atm": 1.0}],
            "method_class": "measured_direct",
        },
    )
    root = _write_min_tree(tmp_path, extract)
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "points": [
                    {
                        "key": "ledger-unknown-phase",
                        "source_id": "fixture-source",
                        "species": "Na",
                        "comparison_quantity": "delta_fG",
                        "temperature_K": 1200,
                        "table_kJ_mol": 1,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "kems_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "sources": {"fixture-source": {"citation": "Fixture"}},
                "cases": {
                    "c1": {
                        "source_id": "fixture-source",
                        "points": [
                            {
                                "species": "Na",
                                "coordinate": {"temperature_K": 1200},
                                "partial_pressure_pa": 1.0,
                            }
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "mre_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "measurements": {
                    "m1": {
                        "paper_citation": {"title": "MRE"},
                        "cases": {
                            "one": {
                                "comparison_points": [
                                    {
                                        "observable_id": "mre_applied_charge_C",
                                        "expected_value": 1.0,
                                        "species": "O2",
                                    }
                                ]
                            }
                        },
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "measurements": {
                    "iron_olivine_kems": {
                        "species": "Fe",
                        "temperature_range_k": [1700, 1800],
                        "measured_langmuir_to_effusion_flux_ratio": {"range": [0.011, 0.02]},
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "vacuum_pyrolysis_measurements.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "vacuum_pyrolysis_measurements.v1",
                "measurements": {
                    "pomeroy_cardiff_2006_measurements": {
                        "evidence_class": "experiment-grade",
                        "paper_citation": {"label": "Pomeroy fixture"},
                        "conditions_reported": {
                            "feedstock": {"species": "MLS-1A"},
                            "peak_hold_temperature_C": {"reported_value": 1400},
                        },
                        "comparison_points": [
                            {
                                "observable_id": "pomeroy_non_condensed_mass_loss_fraction",
                                "expected_value": 0.0117,
                                "units": "mass_fraction",
                                "source_locator": {"source_location": "results"},
                            }
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "data" / "literature" / "refractory_vaporization_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "nist_janaf_named_nodes": {
                    "temperature_K": 1800,
                    "log10_kf": {"Al": {"value": 1.0, "table": "Al-005"}},
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _write_compilation(
        root,
        "janaf-comp",
        "table-1",
        {
            "schema_version": "literature_compilation.v1",
            "source_id": "janaf-comp",
            "record_id": "table-1",
            "table": {
                "table_id": "Al-005",
                "standard_state_as_published": "0.1 MPa",
                "index_entry": {"formula": "Al", "state": "g"},
                "values": [
                    {
                        "temperature": {"value": 298.15},
                        "delta_fG": 0.0,
                        "log10_Kf": 0.0,
                    }
                ],
            },
        },
    )
    _write_compilation(
        root,
        "robie-comp",
        "atomic-weight-001",
        {
            "schema_version": "literature_compilation.v1",
            "source_id": "robie-comp",
            "record_id": "atomic-weight-001",
            "record_kind": "atomic_weight",
            "rows": [{"atomic_weight": {"value": 227}}],
        },
    )
    result = migrate(root, write=False)
    migrated = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith("fixture-source::")
    ]
    assert migrated
    assert any(
        observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_SAT
        and observation.value.kind is ValueKind.POINT
        for observation in migrated
    )


def test_k02_t_range_is_domain_not_value(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="pure_Psat",
        units="",
        values={
            "quantity": "pure_Psat",
            "T_range_K": [1200, 1300],
            "method_class": "measured_direct",
        },
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.P_SAT
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert obs.value.interval_low is None
    reason_blob = " ".join(
        [
            obs.value.unavailable_reason or "",
            getattr(obs.identity.temperature_K, "reason", None) or "",
            " ".join(e.why or "" for e in result.queue),
        ]
    )
    assert "1200" in reason_blob and "1300" in reason_blob
    assert any("value" in (e.axes or ()) for e in result.queue)
    assert any("temperature_K" in (e.axes or ()) for e in result.queue)


def test_k02_zr_th_and_pending_anchors_are_unavailable_domains() -> None:
    cases = [
        ("ref-032-zr.yaml", "anchor_Zr_pure_Psat", "1800", "2500"),
        ("ref-032-th.yaml", "anchor_Th_pure_Psat", "1800", "2500"),
        ("pending-bi2o3-kems.yaml", "anchor_Bi2O3_pure_Psat", "1163", "1400"),
        ("pending-mgcl2-measured-vp.yaml", "anchor_MgCl2_pure_Psat", "1100", "1700"),
        ("pending-dual-primary-oso4.yaml", "anchor_OsO4_pure_Psat", "298", "400"),
        ("pending-teo2-vp.yaml", "anchor_TeO2_pure_Psat", "884", "987"),
    ]
    for fname, local_id, lo, hi in cases:
        path = REPO_ROOT / "data" / "literature" / "extracts-v2" / fname
        if not path.is_file():
            pytest.skip("migrated store not generated yet")
        stored = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        rows = [
            o
            for o in stored.get("observations") or []
            if o.get("observation_id", "").endswith(local_id)
        ]
        assert len(rows) == 1, fname
        obs = rows[0]
        assert obs.get("value", {}).get("kind") == "unavailable", fname
        blob = yaml.safe_dump(obs)
        assert lo in blob and hi in blob, fname


def test_k03_ledger_missing_phase_is_queued(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "points": [
                    {
                        "key": "ledger-unknown-phase",
                        "source_id": "fixture-source",
                        "species": "Na",
                        "comparison_quantity": "delta_fG",
                        "temperature_K": 1200,
                        "table_kJ_mol": 1,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["ledger-unknown-phase"]
    assert obs.identity.species.phase.is_unknown
    phase_entries = [
        e
        for e in result.queue
        if e.observation_id == "ledger-unknown-phase" and "phase" in (e.axes or ())
    ]
    assert phase_entries
    assert any("phase" in (e.why or "").lower() for e in phase_entries)


def _quantity_state(obs) -> tuple[object, str | None]:
    ident = obs.identity
    token = quantity_token(ident)
    reason = None
    q = ident.quantity
    if hasattr(q, "reason"):
        reason = q.reason
    return token, reason


def _queue_blob(result, obs_id: str) -> str:
    return " ".join(
        e.why or ""
        for e in result.queue
        if e.observation_id == obs_id or (e.observation_id or "").endswith(obs_id)
    )


def test_l01_type_does_not_assign_contradicted_alpha(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="dimensionless",
        values={
            "method_class": "model_derived",
            "olette_alpha_theoretical": 1095,
            "not_hkl_langmuir_coefficient": True,
            "note": "Not an experimental HKL coefficient",
        },
        obs_type="alpha",
    )
    extract["species"]["Na"]["observations"][0]["observation_id"] = (
        "homma_1966_mn_olette_theoretical_quoted_deep"
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, reason = _quantity_state(obs)
    assert token is None
    blob = " ".join(filter(None, [reason, _queue_blob(result, obs.observation_id)]))
    assert "not_hkl_langmuir_coefficient" in blob or "HKL" in blob
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_gibbs_type_does_not_assign_dissociation_note(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="kJ/mol and J/(mol·K) for formation; over_R in kK as published",
        values={
            "gas_species": "EuO",
            "note": "dissociation energies of gaseous REE monoxides; numeric D0 not transcribed",
        },
        obs_type="gibbs_table",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, reason = _quantity_state(obs)
    assert token is None
    blob = " ".join(filter(None, [reason, _queue_blob(result, obs.observation_id)]))
    assert "dissociation" in blob.lower()
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_gibbs_type_does_not_assign_vapor_pressure_equations(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="kJ/mol and J/(mol·K) for formation; over_R in kK as published",
        values={
            "note": "equations for partial vapor pressures over VO; numeric A,B not recovered",
        },
        obs_type="gibbs_table",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is None
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_activity_type_does_not_assign_ordering_units(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="dimensionless ordering (not a numeric gamma)",
        values={"semantics": "bound_not_point_ordering", "speciation_note": "VO(g) > V(g)"},
        obs_type="activity_coefficient",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is None
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_rate_type_does_not_assign_partial_pressure_units(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="as published (partial pressure; Fig. 5 lg P scale)",
        values={"gas_species": "SiO(g)", "semantics": "bound_not_point_ordering"},
        obs_type="rate_series",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is None
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_alpha_field_is_not_hkl_when_flagged(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="dimensionless",
        values={
            "alpha": 115,
            "not_hkl_langmuir_coefficient": True,
            "method_class": "measured_direct",
        },
        obs_type="alpha",
    )
    extract["species"]["Na"]["observations"][0]["regime"] = (
        "olette_relative_evaporation_coefficient"
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is None
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any("quantity" in (e.axes or ()) for e in result.queue)


def test_l01_janaf_evaluator_gibbs_table_stays_delta_fg(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="NASA CEA polynomial",
        values={
            "evaluator_family": "nasa_cea_9",
            "reference_pressure_Pa": 100000.0,
            "segments": [{"T_min_K": 300.0, "T_max_K": 1000.0}],
            "method_class": "compilation_calculated_table",
        },
        obs_type="gibbs_table",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is Quantity.DELTA_FG


def test_l01_costa_olivine_alpha_stays_evaporation_coefficient(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="dimensionless",
        values={"alpha": 0.02, "method_class": "measured_direct", "gas_species": "Fe(g)"},
        obs_type="alpha",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    token, _reason = _quantity_state(obs)
    assert token is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("0.02")


def test_l01_map_quantity_direct_witnesses() -> None:
    cases = [
        (
            "alpha",
            {"not_hkl_langmuir_coefficient": True, "note": "Not an experimental HKL coefficient"},
            "dimensionless",
            None,
        ),
        (
            "gibbs_table",
            {"note": "dissociation energies of gaseous REE monoxides including EuO"},
            "kJ/mol and J/(mol·K) for formation; over_R in kK as published",
            None,
        ),
        (
            "gibbs_table",
            {"note": "equations for partial vapor pressures over VO"},
            "kJ/mol and J/(mol·K) for formation; over_R in kK as published",
            None,
        ),
        (
            "activity_coefficient",
            {"semantics": "bound_not_point_ordering"},
            "dimensionless ordering (not a numeric gamma)",
            None,
        ),
        (
            "rate_series",
            {"semantics": "bound_not_point_ordering"},
            "partial pressure; Fig. 5 lg P scale",
            None,
        ),
    ]
    for obs_type, values, units, expected in cases:
        state, reason = map_quantity(obs_type, values, units=units)
        assert not state.is_value, (obs_type, state, reason)
        assert reason

    ok, _reason = map_quantity(
        "gibbs_table",
        {"evaluator_family": "nasa_cea_9", "reference_pressure_Pa": 100000, "segments": [{}]},
        units="NASA CEA polynomial",
    )
    assert ok.is_value and ok.value is Quantity.DELTA_FG
    ok, _reason = map_quantity("alpha", {"alpha": 0.02}, units="dimensionless")
    assert ok.is_value and ok.value is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    bad, reason = map_quantity(
        "alpha",
        {"alpha": 115, "not_hkl_langmuir_coefficient": True},
        units="dimensionless",
        row={"regime": "olette_relative_evaporation_coefficient"},
    )
    assert not bad.is_value
    assert reason and "not_hkl" in reason or "Olette" in (reason or "") or "outside" in (reason or "")


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("pure_vapor_pressure", Quantity.P_SAT),
        ("partial_pressure_overlay_figure_only", Quantity.P_PARTIAL),
        ("partial_pressure_BC_12065", Quantity.P_PARTIAL),
        ("partial_pressure_intermediate_range_reliable", Quantity.P_PARTIAL),
        ("partial_pressure_O2", Quantity.P_PARTIAL),
        ("partial_pressure_CsBO2", Quantity.P_PARTIAL),
        ("partial_pressure_LiBO2", Quantity.P_PARTIAL),
        ("partial_pressure_NaBO2", Quantity.P_PARTIAL),
        ("partial_pressure_Mg", Quantity.P_PARTIAL),
        ("partial_pressure_O", Quantity.P_PARTIAL),
        ("partial_pressure_SiO", Quantity.P_PARTIAL),
        ("partial_pressure_over_illite", Quantity.P_PARTIAL),
        ("partial_pressure_series", Quantity.P_PARTIAL),
        ("partial_pressure_vs_setpoint_T", Quantity.P_PARTIAL),
        ("P_Na_over_soda_lime_glass", Quantity.P_PARTIAL),
        ("undetected_radionuclide_partial_pressure_limit", Quantity.P_PARTIAL),
        ("undetected_radionuclide_simulant_partial_pressure", Quantity.P_PARTIAL),
        ("raoultian_activity", Quantity.ACTIVITY),
        ("apparent_gamma_K2O", Quantity.ACTIVITY_COEFFICIENT),
        ("henrian_activity_coefficient", Quantity.ACTIVITY_COEFFICIENT),
        ("evaporation_coefficient_gamma_Si", Quantity.EVAPORATION_COEFFICIENT_ALPHA),
        ("mass_loss", Quantity.MASS_LOSS_FRACTION),
        ("assembly_mass_loss_relative_to_initial_mass", Quantity.MASS_LOSS_FRACTION),
        ("total_integrated_mass_loss", Quantity.MASS_LOSS_FRACTION),
        ("total_gas_evolution_mass_loss", Quantity.MASS_LOSS_FRACTION),
        ("isothermal_hold_mass_loss", Quantity.MASS_LOSS_FRACTION),
        ("water_released_during_drying", Quantity.MASS_LOSS_FRACTION),
        ("dta_transition_temperatures", Quantity.TRANSITION_TEMPERATURE),
        ("invariant_transformation_temperature", Quantity.TRANSITION_TEMPERATURE),
        ("invariant_transformation_temperature_range", Quantity.TRANSITION_TEMPERATURE),
        ("pure_Fe_melting_onset", Quantity.TRANSITION_TEMPERATURE),
        ("solidus", Quantity.TRANSITION_TEMPERATURE),
        ("composition_dependent_solidus_points", Quantity.TRANSITION_TEMPERATURE),
        ("miscibility_gap_temperature", Quantity.TRANSITION_TEMPERATURE),
        ("measured_KEMS_ion_intensities", Quantity.ION_INTENSITY),
        ("ion_count_rate", Quantity.ION_INTENSITY),
        ("ion_intensity_isotherm", Quantity.ION_INTENSITY),
        ("ion_intensity_arrest_curve", Quantity.ION_INTENSITY),
        ("ion_intensity_monovariant_solidus_liquidus", Quantity.ION_INTENSITY),
        ("ion_intensity_vs_time_cooling", Quantity.ION_INTENSITY),
        ("ion_intensity_vs_time_heating", Quantity.ION_INTENSITY),
        ("I_T_vs_time_figure_only", Quantity.ION_INTENSITY),
        ("I+_Al / I+_Fe vs chamber voltage", Quantity.ION_INTENSITY_RATIO),
        ("ion_current_ratio_vs_time", Quantity.ION_INTENSITY_RATIO),
        ("ion_current_ratio_vs_T", Quantity.ION_INTENSITY_RATIO),
        ("ion_intensity_ratio_Mg_Fe_figure_only", Quantity.ION_INTENSITY_RATIO),
        (
            "Fig. 1. Experimental values of the ion current ratio for the Fe-Ti system",
            Quantity.ION_INTENSITY_RATIO,
        ),
        (
            "Fig. 3. Experimental values of the ion current ratio for the Fe-S system",
            Quantity.ION_INTENSITY_RATIO,
        ),
        ("Fig. 3. Temperature dependence of the ion current ratio", Quantity.ION_INTENSITY_RATIO),
        ("Fig. 4. Ion current ratios for the Fe-P system at 1600 C", Quantity.ION_INTENSITY_RATIO),
        ("Fig. 5 Experimental intensity ratios for the liquid Ti-Co alloys.", Quantity.ION_INTENSITY_RATIO),
        ("second_law_enthalpy_of_vaporization", Quantity.ENTHALPY_OF_VAPORIZATION_2ND_LAW),
        ("stable_isotope_delta", Quantity.ISOTOPE_DELTA),
        ("delta_53Cr_average", Quantity.ISOTOPE_DELTA),
        ("delta_53Cr_reference_material", Quantity.ISOTOPE_DELTA),
    ],
)
def test_l02_empirical_quantity_aliases_are_closed(alias: str, expected: Quantity) -> None:
    assert QUANTITY_ALIASES[alias] is expected


def test_adamkovicova_crystal_cooling_is_the_enthalpy_increment() -> None:
    """Table I cooling is H(T)-H(298 K). Eq. (1) Hrel is that column plus ΔHsol."""

    extract = REPO_ROOT / "data/literature/extracts/adamkovicova-1980-casio3-heat-of-fusion.yaml"
    document = yaml.safe_load(extract.read_text(encoding="utf-8"))
    observations = document["species"]["CaSiO3"]["observations"]
    cooling = next(
        row
        for row in observations
        if row["observation_id"] == "adamkovicova_1980_table1_solid_cooling_measured"
    )
    # Table I, pdftotext lines 154-159. 448.8 - 139.6 = 309.2, the printed mean −ΔHsol.
    assert [point["minus_delta_H_cool_kJ_mol-1"] for point in cooling["values"]["points"]] == [
        139.6, 150.6, 157.1, 165.0, 173.9, 183.3,
    ]
    crystal_hrel = next(
        row
        for row in observations
        if row["observation_id"] == "adamkovicova_1980_table1_solid_relative_enthalpy_measured_reduced"
    )
    melt_hrel = next(
        row
        for row in observations
        if row["observation_id"] == "adamkovicova_1980_table3_melt_relative_enthalpy_measured_reduced"
    )
    assert [point["H_rel_kJ_mol-1"] for point in crystal_hrel["values"]["points"]] == [
        448.8, 459.8, 466.3, 474.2, 483.1, 492.5,
    ]
    assert [point["H_rel_kJ_mol-1"] for point in melt_hrel["values"]["points"]] == [
        557.6, 559.4, 561.2, 567.8, 577.9,
    ]
    assert "H_rel_kJ_mol-1" not in QUANTITY_SOURCE_FIELDS[Quantity.H_MINUS_H298]

    migrator = Migrator(root=REPO_ROOT, index=None, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    assert not migrator.result.validation.hard_issues

    source_id = "adamkovicova-1980-casio3-heat-of-fusion"
    by_stem = {
        observation.observation_id.removeprefix(f"{source_id}::").split(":h=", 1)[0]: observation
        for observation in migrator.result.observations.values()
        if observation.source_id == source_id
    }
    expected_cooling = {
        "adamkovicova_1980_table1_solid_cooling_measured::T=1506": "139.6",
        "adamkovicova_1980_table1_solid_cooling_measured::T=1576": "150.6",
        "adamkovicova_1980_table1_solid_cooling_measured::T=1630": "157.1",
        "adamkovicova_1980_table1_solid_cooling_measured::T=1678": "165.0",
        "adamkovicova_1980_table1_solid_cooling_measured::T=1730": "173.9",
        "adamkovicova_1980_table1_solid_cooling_measured::T=1780": "183.3",
    }
    for row_id, value in expected_cooling.items():
        observation = by_stem[row_id]
        assert observation.identity.quantity.value is Quantity.H_MINUS_H298
        assert observation.identity.species.phase.value is Phase.CR
        assert observation.identity.species.polymorph.value is Polymorph.PSEUDOWOLLASTONITE
        assert observation.identity.per.value is PerBasis.MOL_SPECIES
        assert observation.identity.subtype.value == "H(T)-H(298 K)"
        assert observation.value.kind is ValueKind.POINT
        assert observation.value.point == Decimal(value)
        assert observation.derivation is not None
        assert observation.derivation.relation == "negative_cooling_enthalpy_to_H_minus_H298"
        temperature = Decimal(row_id.rsplit("=", 1)[1])
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == temperature
        located = observation.point_conditions["temperature_K"]
        assert located.state.is_value
        assert located.state.value == temperature
        assert located.locator == observation.locator
    assert not any(
        entry.observation_id in {
            by_stem[row_id].observation_id for row_id in expected_cooling
        }
        and "quantity" in (entry.axes or ())
        for entry in migrator.result.queue
    )

    hrel_stems = [
        stem
        for stem in by_stem
        if "relative_enthalpy_measured_reduced::T=" in stem
    ]
    assert len(hrel_stems) == 11
    for stem in hrel_stems:
        observation = by_stem[stem]
        assert observation.identity.quantity.tag is StateTag.UNKNOWN
        assert "relative_enthalpy" in (observation.identity.quantity.reason or "")
        assert observation.identity.quantity.value is not Quantity.H_MINUS_H298
        assert observation.value.kind is ValueKind.UNAVAILABLE
        assert observation.identity.species.phase.value is not Phase.L
        subtype = observation.identity.subtype
        assert subtype is None or not subtype.is_value or subtype.value != "H(T)-H(298 K)"

    melt_cooling = [
        observation
        for stem, observation in by_stem.items()
        if stem.startswith("adamkovicova_1980_table3_melt_cooling_measured::T=")
    ]
    assert len(melt_cooling) == 5
    assert all(
        observation.identity.quantity.tag is StateTag.UNKNOWN
        and "sample_dependent_enthalpy_change_on_cooling"
        in (observation.identity.quantity.reason or "")
        and observation.value.kind is ValueKind.UNAVAILABLE
        and (
            observation.identity.species.phase.value is not Phase.L
            if observation.identity.species.phase.is_value
            else True
        )
        for observation in melt_cooling
    )
    melt_note = next(
        row
        for row in observations
        if row["observation_id"] == "adamkovicova_1980_table3_melt_cooling_measured"
    )["values"]["note"]
    assert "glass" in melt_note
    assert "not liquid H(T)-H(298 K)" in melt_note

    located_rows = [
        observation
        for observation in by_stem.values()
        if "::T=" in observation.observation_id
    ]
    assert located_rows
    assert all(
        observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].state.value
        == observation.identity.temperature_K.value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in located_rows
    )

    cp_rows = {
        observation.observation_id.removeprefix(f"{source_id}::"): observation
        for observation in migrator.result.observations.values()
        if observation.source_id == source_id
        and "melt_heat_capacity" in observation.observation_id
    }
    assert {
        row_id: observation.value.point
        for row_id, observation in cp_rows.items()
    } == {
        "adamkovicova_1980_melt_heat_capacity_stated": Decimal("149.85000"),
        "adamkovicova_1980_prior_melt_heat_capacity_0_15073_quote": Decimal("150.73000"),
        "adamkovicova_1980_prior_melt_heat_capacity_0_14654_quote": Decimal("146.54000"),
    }
    assert all(
        observation.identity.quantity.value is Quantity.CP
        and observation.identity.species.phase.value is Phase.L
        and observation.identity.per.value is PerBasis.MOL_SPECIES
        for observation in cp_rows.values()
    )
    fit_rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == source_id
        and "relative_enthalpy_fit_eq" in observation.observation_id
    ]
    assert len(fit_rows) == 2
    assert all(observation.identity.quantity.is_unknown for observation in fit_rows)


def test_l02_empirical_quantity_aliases_map_numeric_witnesses() -> None:
    cases = [
        (
            "pure_vapor_pressure",
            {"quantity": "pure_vapor_pressure", "points": [{"T_K": 1400, "p_atm": 1.0}]},
            None,
            Quantity.P_SAT,
        ),
        (
            "raoultian_activity",
            {"quantity": "raoultian_activity", "activity": 0.2},
            "dimensionless",
            Quantity.ACTIVITY,
        ),
        (
            "solidus",
            {"quantity": "solidus", "T_K": 2050},
            "K",
            Quantity.TRANSITION_TEMPERATURE,
        ),
        (
            "partial_pressure_intermediate_range_reliable",
            {
                "quantity": "partial_pressure_intermediate_range_reliable",
                "points": [{"T_K": 2060, "p_Pa": 0.0005137178}],
            },
            "atm as published",
            Quantity.P_PARTIAL,
        ),
        (
            "partial_pressure_BC_12065",
            {
                "quantity": "partial_pressure_BC_12065",
                "points": [{"T_K": 2320, "p_Pa": 0.0001}],
            },
            "atm as published",
            Quantity.P_PARTIAL,
        ),
        (
            "assembly_mass_loss_relative_to_initial_mass",
            {
                "quantity": "assembly_mass_loss_relative_to_initial_mass",
                "runs": [{"Tmax_C": 2183, "mass_loss_wt_pct": 97.4}],
            },
            "wt_pct_mass_loss",
            Quantity.MASS_LOSS_FRACTION,
        ),
        (
            "ion_count_rate",
            {"quantity": "ion_count_rate", "count_rate": 12.0},
            "counts/s",
            Quantity.ION_INTENSITY,
        ),
        (
            "second_law_enthalpy_of_vaporization",
            {"quantity": "second_law_enthalpy_of_vaporization", "value": 42.0},
            "kcal/mol",
            Quantity.ENTHALPY_OF_VAPORIZATION_2ND_LAW,
        ),
        (
            "stable_isotope_delta",
            {"quantity": "stable_isotope_delta"},
            "permil",
            Quantity.ISOTOPE_DELTA,
        ),
        (
            "delta_53Cr_average",
            {"quantity": "delta_53Cr_average"},
            "permil vs SRM 979",
            Quantity.ISOTOPE_DELTA,
        ),
        (
            "delta_53Cr_reference_material",
            {"quantity": "delta_53Cr_reference_material"},
            "permil vs SRM 979",
            Quantity.ISOTOPE_DELTA,
        ),
    ]
    for alias, values, units, expected in cases:
        state, reason = map_quantity(None, values, units=units)
        assert state.is_value and state.value is expected, (alias, state, reason)


_BLOCKED_QUANTITY_ALIASES = (
    "ion_current",
    "henrian_activity",
    "relative_ion_intensity",
    "partial_pressure_figure_only",
)

_QUANTITY_FIELD_RE = re.compile(
    r"(?m)(?:^|\s)quantity:\s*(?:\"([^\"]+)\"|'([^']+)'|([^\"'\n#,}]+))"
)


def _quantity_token(raw: str) -> Quantity | None:
    state, _reason = map_quantity(None, {"quantity": raw})
    if state.is_value:
        return state.value
    return None


def _alias_extends_shorter(alias: str) -> bool:
    return any(
        other != alias and alias.startswith(other + "_") for other in QUANTITY_ALIASES
    )


def _parse_pair(raw: str) -> tuple[tuple[Quantity | None, str | None], Quantity | None]:
    return split_qualified_quantity(raw), _quantity_token(raw)


def test_l02_blocked_quantity_aliases_are_absent() -> None:
    """Wrong observables stay unmapped. Henrian activity is not Raoultian activity."""

    for alias in _BLOCKED_QUANTITY_ALIASES:
        assert alias not in QUANTITY_ALIASES
        state, reason = map_quantity(None, {"quantity": alias})
        assert not state.is_value, (alias, state, reason)
        assert reason and alias in reason


def test_l02_alias_prefix_does_not_retarget_closed_names() -> None:
    """A label must not change how a longer closed quantity or alias parses.

    A species-formula suffix from a stem that is not itself `shorter_formula`
    may still split (`partial_pressure` + `NaBO2`). A bare remainder
    (`fraction`, `rate`, `ratio`, `fit`, `coefficient`) may not.
    """

    protected = [quantity.value for quantity in Quantity] + list(QUANTITY_ALIASES)
    for alias in list(QUANTITY_ALIASES):
        victims = [name for name in protected if name != alias and name.startswith(alias + "_")]
        saved = QUANTITY_ALIASES.pop(alias)
        try:
            without = {name: _parse_pair(name) for name in victims}
        finally:
            QUANTITY_ALIASES[alias] = saved
        for name, baseline in without.items():
            suffix = name[len(alias) + 1 :]
            got = _parse_pair(name)
            formula, derivation, _reference = parse_quantity_suffix(suffix)
            assert got[1] == baseline[1], (alias, name, got, baseline)
            if formula is None and derivation is None:
                assert got[0] == baseline[0], (alias, name, got, baseline)
            elif _alias_extends_shorter(alias):
                assert got[0] == baseline[0], (alias, name, got, baseline)


def _extract_quantity_strings() -> set[str]:
    found: set[str] = set()
    root = REPO_ROOT / "data" / "literature" / "extracts"
    for path in root.iterdir():
        if path.suffix != ".yaml":
            continue
        text = path.read_text(encoding="utf-8")
        for match in _QUANTITY_FIELD_RE.finditer(text):
            raw = next(group for group in match.groups() if group)
            found.add(raw.strip())
    return found


def test_l02_alias_prefix_does_not_retarget_extract_quantity_strings() -> None:
    """No alias changes the parse of another quantity string in the extracts.

    Historical stems may still prefix an unqualified string that is not itself
    a closed quantity or alias (`partial_pressure_atomic_oxygen`). They may
    not change a string that is already a closed name.
    """

    strings = _extract_quantity_strings()
    assert strings
    protected = {quantity.value for quantity in Quantity} | set(QUANTITY_ALIASES)
    for alias in list(QUANTITY_ALIASES):
        victims = [raw for raw in strings if raw.startswith(alias + "_")]
        saved = QUANTITY_ALIASES.pop(alias)
        try:
            without = {raw: _parse_pair(raw) for raw in victims}
        finally:
            QUANTITY_ALIASES[alias] = saved
        extends = _alias_extends_shorter(alias)
        for raw, baseline in without.items():
            suffix = raw[len(alias) + 1 :]
            got = _parse_pair(raw)
            formula, derivation, _reference = parse_quantity_suffix(suffix)
            cuts_closed = raw in protected or any(
                name != alias and name.startswith(alias + "_") and raw.startswith(name + "_")
                for name in protected
            )
            if formula is None and derivation is None:
                if cuts_closed or alias not in _HISTORICAL_PREFIX_STEMS:
                    assert got == baseline, (alias, raw, got, baseline)
            elif extends:
                assert got == baseline, (alias, raw, got, baseline)
            else:
                assert got[1] == baseline[1], (alias, raw, got, baseline)


def test_l02_reviewed_prefix_collisions_keep_the_unaliased_parse() -> None:
    assert split_qualified_quantity("activity_CsBO2") == (Quantity.ACTIVITY, "CsBO2")
    assert split_qualified_quantity("mass_loss_fraction") == (None, None)
    assert split_qualified_quantity("mass_loss_rate") == (None, None)
    assert _quantity_token("mass_loss_fraction") is Quantity.MASS_LOSS_FRACTION
    assert _quantity_token("mass_loss_rate") is Quantity.MASS_LOSS_RATE
    assert split_qualified_quantity("ion_current_ratio") == (None, None)
    assert _quantity_token("ion_current_ratio") is Quantity.ION_INTENSITY_RATIO
    assert split_qualified_quantity("henrian_activity_coefficient") == (None, None)
    assert split_qualified_quantity("partial_pressure_NaBO2_fit") == (
        Quantity.P_PARTIAL,
        "NaBO2_fit",
    )
    assert split_qualified_quantity("partial_pressure_LiBO2_fit") == (
        Quantity.P_PARTIAL,
        "LiBO2_fit",
    )
    assert split_qualified_quantity("partial_pressure_CsBO2_fit") == (
        Quantity.P_PARTIAL,
        "CsBO2_fit",
    )
    assert split_qualified_quantity("partial_pressure_NaBO2") == (
        Quantity.P_PARTIAL,
        "NaBO2",
    )
    assert _quantity_token("partial_pressure_NaBO2") is Quantity.P_PARTIAL
    assert _quantity_token("mass_loss") is Quantity.MASS_LOSS_FRACTION
    assert split_qualified_quantity("pure_vapor_pressure_fit") == (None, None)
    assert split_qualified_quantity("raoultian_activity_coefficient") == (None, None)
    assert split_qualified_quantity("relative_ion_intensity_comparison") == (None, None)
    for label in (
        "mass_loss",
        "pure_vapor_pressure",
        "partial_pressure_NaBO2",
        "partial_pressure_LiBO2",
        "partial_pressure_CsBO2",
        "raoultian_activity",
        "solidus",
        "henrian_activity",
        "ion_current",
        "relative_ion_intensity",
        "partial_pressure_figure_only",
        "second_law_enthalpy_of_vaporization",
        "invariant_transformation_temperature",
    ):
        assert label not in _HISTORICAL_PREFIX_STEMS


_TYPE_CONTRADICTIONS = [
    # These current rows pin quantity refusals. Four Stebbins replacements
    # now exercise missing-quantity handling, not the former calorimetry guard.
    ("ames-walsh-white-1967.yaml", "Ames67_EuO_dissociation"),
    ("ames-walsh-white-1967.yaml", "Ames67_YbO_dissociation"),
    ("banchor-matsui-naito-1986.yaml", "Ban86_equations"),
    ("datz-and-smith-1961.yaml", "Datz1961_TableII_Kd"),
    ("datz-and-smith-1961.yaml", "JANAF1998_WebBook_Shomate"),
    ("datz-and-smith-1961.yaml", "Datz1961_TableII_Kd_nacl_side"),
    ("habermann-daane-1964.yaml", "Hab64_Eu_metal_third_law"),
    ("kems-001-homma-1966.yaml", "homma_1966_mn_olette_theoretical_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_cu_olette_theoretical_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_sn_olette_theoretical_quoted_deep"),
    ("kems-011-wetzel-gail-2013.yaml", "wetzel_gail_2013_sio_growth_alpha_arrhenius"),
    ("kems-011-wetzel-gail-2013.yaml", "wetzel_gail_2013_sio_growth_class_b1"),
    ("kems-022-demaria-1971.yaml", "demaria_1971_sio_lunar_basalt_kems_main_cell"),
    ("kems-041-sossi-fegley-2018.yaml", "sossi_fegley_2018_alias_SF18_T1_P4O10_KEMS_dominance"),
    ("kems-041-sossi-fegley-2018.yaml", "sossi_fegley_2018_alias_sf18_speciation_VO_VO2"),
    ("kems-041-sossi-fegley-2018.yaml", "sossi_fegley_2018_alias_SF18_Eu2O3_window"),
    ("kems-041-sossi-fegley-2018.yaml", "sossi_fegley_2018_alias_SF18_Yb2O3_window"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si_second_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si_second_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si_third_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si_third_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_si_activation_enthalpy"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_si_equilibrium_enthalpy_and_barrier"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si2c_second_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si2c_second_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si2c_third_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_si2c_third_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_si2c_formation_enthalpies"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_sic2_second_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_sic2_second_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_sic2_third_law_this_work"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_table1_sic2_third_law_reference_10"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_sic2_activation_enthalpy"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_sic2_equilibrium_enthalpy_and_barrier"),
    ("kems-184-behrens-1979.yaml", "behrens_1979_sic2_formation_enthalpies"),
    ("nist-webbook.yaml", "Rau74_critical_constants"),
    # The four current series rows return missing quantity; inline fixtures
    # below retain the former calorimetric gibbs_table guard probes. Anorthite
    # still exercises that guard from the current extract.
    ("stebbins-carmichael-weill-1983.yaml", "stebbins_1983_diopside_calorimetry_measured_tables_1_3"),
    ("stebbins-carmichael-weill-1983.yaml", "stebbins_1983_albite_analbite_calorimetry_measured_tables_1_5"),
    ("stebbins-carmichael-weill-1983.yaml", "stebbins_1983_sanidine_calorimetry_measured_table_3"),
    ("stebbins-carmichael-weill-1983.yaml", "stebbins_1983_nepheline_calorimetry_measured_table_3"),
    ("stebbins-carmichael-weill-1983.yaml", "stebbins_1983_anorthite_calorimetry_measured_table_1"),
    ("wetzel-gail-2013-sio-arrhenius.yaml", "wetzel_gail_2013_sio_arrhenius"),
]
_L05_CALORIMETRIC_GIBBS_GUARD_REASON = (
    "source is calorimetric enthalpy/heat content, not delta_fG"
)
_L05_CALORIMETRIC_GIBBS_FIXTURES = [
    (
        "fixture:stebbins_1983_diopside_calorimetry_tables_1_7",
        {
            "observation_id": "fixture:stebbins_1983_diopside_calorimetry_tables_1_7",
            "type": "gibbs_table",
            "units": "as published",
            "standard_state": "heat content referred to 300 K; heat of fusion at 1 bar",
            "regime": "drop calorimetry",
            "values": {
                "composition": "CaMgSi2O6",
                "system": "diopside calorimetric heat content",
            },
        },
        _L05_CALORIMETRIC_GIBBS_GUARD_REASON,
    ),
    (
        "fixture:stebbins_1983_albite_analbite_calorimetry_tables_1_7",
        {
            "observation_id": "fixture:stebbins_1983_albite_analbite_calorimetry_tables_1_7",
            "type": "gibbs_table",
            "units": "as published",
            "standard_state": "heat content referred to 300 K; heat of fusion at 1 bar",
            "regime": "drop calorimetry",
            "values": {
                "composition": "NaAlSi3O8",
                "system": "albite and analbite calorimetric heat content",
            },
        },
        _L05_CALORIMETRIC_GIBBS_GUARD_REASON,
    ),
    (
        "fixture:stebbins_1983_sanidine_calorimetry_tables_3_7",
        {
            "observation_id": "fixture:stebbins_1983_sanidine_calorimetry_tables_3_7",
            "type": "gibbs_table",
            "units": "as published",
            "standard_state": "heat content referred to 300 K; heat of fusion at 1 bar",
            "regime": "drop calorimetry",
            "values": {
                "composition": "KAlSi3O8",
                "system": "sanidine calorimetric heat content",
            },
        },
        _L05_CALORIMETRIC_GIBBS_GUARD_REASON,
    ),
    (
        "fixture:stebbins_1983_nepheline_calorimetry_tables_3_7",
        {
            "observation_id": "fixture:stebbins_1983_nepheline_calorimetry_tables_3_7",
            "type": "gibbs_table",
            "units": "as published",
            "standard_state": "heat content referred to 300 K; heat of fusion at 1 bar",
            "regime": "drop calorimetry",
            "values": {
                "composition": "NaAlSiO4",
                "system": "nepheline calorimetric heat content",
            },
        },
        _L05_CALORIMETRIC_GIBBS_GUARD_REASON,
    ),
]
_L05_CALORIMETRIC_REPLACEMENT_REASONS = [
    ("stebbins_1983_diopside_calorimetry_measured_tables_1_3", "missing quantity"),
    ("stebbins_1983_albite_analbite_calorimetry_measured_tables_1_5", "missing quantity"),
    ("stebbins_1983_sanidine_calorimetry_measured_table_3", "missing quantity"),
    ("stebbins_1983_nepheline_calorimetry_measured_table_3", "missing quantity"),
    (
        "stebbins_1983_anorthite_calorimetry_measured_table_1",
        _L05_CALORIMETRIC_GIBBS_GUARD_REASON,
    ),
]
_FIELD_ALPHA_CONTRADICTIONS = [
    ("kems-001-homma-1966.yaml", "homma_1966_mn_olette_alpha_exp_table1"),
    ("kems-001-homma-1966.yaml", "homma_1966_mn_olette_class_fence_b1"),
    ("kems-001-homma-1966.yaml", "homma_1966_mn_olette_experimental_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_mn_olette_class_fence_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_cu_olette_alpha_exp_table2"),
    ("kems-001-homma-1966.yaml", "homma_1966_cu_olette_class_fence_b1"),
    ("kems-001-homma-1966.yaml", "homma_1966_cu_olette_experimental_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_cu_olette_class_fence_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_sn_olette_alpha_exp_table3"),
    ("kems-001-homma-1966.yaml", "homma_1966_sn_olette_class_fence_b1"),
    ("kems-001-homma-1966.yaml", "homma_1966_sn_olette_experimental_quoted_deep"),
    ("kems-001-homma-1966.yaml", "homma_1966_sn_olette_class_fence_quoted_deep"),
    ("kems-002-ohno-1967.yaml", "ohno_1967_mn_olette_alpha_table3"),
    ("kems-002-ohno-1967.yaml", "ohno_1967_cu_olette_alpha_table3"),
    ("kems-002-ohno-1967.yaml", "ohno_1967_sn_olette_alpha_table3"),
    ("kems-002-ohno-1967.yaml", "ohno_1967_cr_olette_alpha_table3"),
]


def _extract_observation(fname: str, observation_id: str) -> dict:
    source = load_cached_safe_yaml(
        (REPO_ROOT / "data" / "literature" / "extracts" / fname).read_text(encoding="utf-8")
    )
    for body in (source.get("species") or {}).values():
        if not isinstance(body, dict):
            continue
        for row in body.get("observations") or []:
            if isinstance(row, dict) and row.get("observation_id") == observation_id:
                return row
    raise AssertionError(f"missing extract row {fname}::{observation_id}")


def test_l05c1_type_contradictions_are_quantity_unknown() -> None:
    assert len(_TYPE_CONTRADICTIONS) == 42
    for fname, oid in _TYPE_CONTRADICTIONS:
        row = _extract_observation(fname, oid)
        values = row.get("values") if isinstance(row.get("values"), dict) else {}
        state, reason = map_quantity(
            row.get("type"), values, units=row.get("units"), row=row
        )
        assert not state.is_value, (oid, state, reason)
        assert reason


def test_l05c1_calorimetric_gibbs_guard_reasons_are_pinned() -> None:
    for fixture_id, row, expected_reason in _L05_CALORIMETRIC_GIBBS_FIXTURES:
        assert fixture_id.startswith("fixture:")
        state, reason = map_quantity(
            row["type"], row["values"], units=row["units"], row=row
        )
        assert not state.is_value
        assert reason == expected_reason, (fixture_id, state, reason)

    for observation_id, expected_reason in _L05_CALORIMETRIC_REPLACEMENT_REASONS:
        row = _extract_observation(
            "stebbins-carmichael-weill-1983.yaml", observation_id
        )
        state, reason = map_quantity(
            row.get("type"), row.get("values"), units=row.get("units"), row=row
        )
        assert not state.is_value
        assert reason == expected_reason, (observation_id, state, reason)


def test_l05c1_olette_alpha_fields_are_quantity_unknown() -> None:
    assert len(_FIELD_ALPHA_CONTRADICTIONS) == 16
    for fname, oid in _FIELD_ALPHA_CONTRADICTIONS:
        row = _extract_observation(fname, oid)
        values = row.get("values") if isinstance(row.get("values"), dict) else {}
        state, reason = map_quantity(
            row.get("type"), values, units=row.get("units"), row=row
        )
        assert not state.is_value, (oid, state, reason)
        assert reason


def test_l05c1_alpha_outside_unit_interval_is_unknown() -> None:
    state, reason = map_quantity("alpha", {"alpha": 115}, units="dimensionless")
    assert not state.is_value
    assert reason and "outside" in reason
    state, _reason = map_quantity("alpha", {"alpha": 0.02}, units="dimensionless")
    assert state.is_value and state.value is Quantity.EVAPORATION_COEFFICIENT_ALPHA


def _write_compilation(root: Path, source_id: str, record_id: str, doc: dict) -> Path:
    path = (
        root
        / "data"
        / "literature"
        / "compilations"
        / source_id
        / "auxiliary"
        / f"{record_id}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_l05g0_atomic_weight_rows_are_not_delta_fg(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _write_compilation(
        root,
        "robie-hemingway-1995-usgs-b2131",
        "atomic-weight-001",
        {
            "schema_version": "literature_compilation.v1",
            "source_id": "robie-hemingway-1995-usgs-b2131",
            "record_id": "atomic-weight-001",
            "record_kind": "atomic_weight",
            "formula": "Ac",
            "rows": [{"atomic_weight": {"value": 227}}],
        },
    )
    result = migrate(root, write=False)
    obs = result.observations["robie-hemingway-1995-usgs-b2131:atomic-weight-001"]
    token, reason = _quantity_state(obs)
    assert token is None
    assert reason and "closed quantity" in reason
    assert any(
        e.observation_id == obs.observation_id and "quantity" in (e.axes or ())
        for e in result.queue
    )


def test_l05g0_janaf_style_delta_fg_cells_stay_delta_fg(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _write_compilation(
        root,
        "robie-hemingway-1995-usgs-b2131",
        "al-ht",
        {
            "schema_version": "literature_compilation.v1",
            "source_id": "robie-hemingway-1995-usgs-b2131",
            "record_id": "al-ht",
            "table_kind": "high_temperature",
            "formula": "Al",
            "rows": [
                {
                    "temperature": {"value": 298.15},
                    "delta_f_G": {"value": 0.0},
                    "delta_fG": 0.0,
                }
            ],
        },
    )
    result = migrate(root, write=False)
    obs = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("robie-hemingway-1995-usgs-b2131:al-ht")
    )
    token, _reason = _quantity_state(obs)
    assert token is Quantity.DELTA_FG


def test_l05g1a_qualified_activity_token_lifts_activity(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity_CsBO2",
        units="dimensionless",
        values={
            "quantity": "activity_CsBO2",
            "activity": 4.0e-6,
            "T_K": 1200.0,
            "method_class": "measured_direct",
        },
        obs_type="activity_coefficient",
    )
    extract["species"]["Na"]["observations"][0]["observation_id"] = (
        "plante_hastie_1983_csbo2_activity_1200K"
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert quantity_token(obs.identity) is not Quantity.ACTIVITY_COEFFICIENT
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("4e-06")
    assert obs.identity.species.formula == "CsBO2"


def test_activity_standard_state_source_prose_lifts_typed_reference(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity_from_table2_AT_B",
        units="dimensionless",
        values={
            "quantity": "activity_from_table2_AT_B",
            "activity": 0.12,
            "method_class": "measured_direct",
        },
        obs_type="activity_coefficient",
    )
    row = extract["species"]["Na"]["observations"][0]
    row["phase"] = "condensed_liquid"
    row["standard_state"] = (
        "raoultian_pure_endmember; pure liquid Na2O endmember=Na2O"
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    reference_state = obs.identity.reference_state
    assert reference_state is not None and reference_state.is_value
    assert reference_state.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    assert reference_state.value.endmember.formula == "Na2O"
    assert reference_state.value.endmember.phase.value is Phase.L
    assert reference_state.value.reference_pressure_bar is None


def test_inferred_reference_can_remain_unknown_in_melting_band() -> None:
    source = "shornikova-2019-perovskite-thermodynamics"
    rows = _migrate_extract_path(REPO_ROOT / "data/literature/extracts" / f"{source}.yaml")
    row = rows[f"{source}::shornikova_2019_fig3b_TiO2_t2181_7"]
    assert row.identity.reference_state.is_unknown
    assert any(
        "inferred=true" in notice.reason
        and "reference phase and polymorph stay unresolved" in notice.reason
        for notice in row.notices
    )


@pytest.mark.parametrize("detail_key", [None, "inference", "basis", "note", "locator"])
def test_guo_structured_standard_state_lifts_periclase_reference(
    tmp_path: Path, detail_key: str | None
) -> None:
    source = REPO_ROOT / "data/literature/extracts/guo-2021-mgo-activity-cmas-slag.yaml"
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    row = extract["species"]["MgO"]["observations"][0]
    row["standard_state"] = {
        "state": {
            "tag": "value",
            "value": {
                "convention": "raoultian_pure_endmember",
                "endmember": {
                    "formula": "MgO",
                    "phase": {"tag": "value", "value": "cr"},
                    "polymorph": {"tag": "value", "value": "periclase"},
                },
                "component_basis": "MgO",
            },
        },
        "inferred": False,
        "note": "Typed crystal MgO as periclase; the extract states pure solid MgO.",
        "locator": {
            "published_page": 2728,
            "pdf_page_index": 4,
            "table": "5",
            "note": "Table 5 activity standard state",
        },
    }
    standard = row["standard_state"]
    if detail_key:
        standard["inferred"] = True
        if detail_key == "locator":
            del standard["note"]
            detail = standard["locator"]["note"]
        else:
            detail = "Pure MgO is solid periclase at 1873 K."
            standard[detail_key] = detail
        if detail_key == "inference":
            row["values"]["standard_state"] = row.pop("standard_state")
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    observations = [
        obs
        for obs in result.observations.values()
        if "guo_2021_table5_mgo_activities_1873k" in obs.observation_id
    ]
    assert len(observations) == 8
    for obs in observations:
        inferred = [n for n in obs.notices if "Reference state inference" in n.reason]
        assert len(inferred) == int(detail_key is not None)
        if detail_key:
            assert detail in inferred[0].reason
            assert inferred[0].affected_quantities == (Quantity.ACTIVITY,)
        reference_state = obs.identity.reference_state
        assert reference_state is not None and reference_state.is_value
        assert reference_state.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
        assert reference_state.value.endmember.formula == "MgO"
        assert reference_state.value.endmember.phase.value is Phase.CR
        assert reference_state.value.endmember.polymorph.value is Polymorph.PERICLASE


def test_ohta_feto_standard_state_lifts_liquid_reference(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "ohta-1996-cao-mgo-al2o3-activities.yaml",
        use_repository_index_row=True,
    )
    observation = next(
        obs
        for obs in result.observations.values()
        if "ohta_1996_feto_activity_coefficient_spinel_line" in obs.observation_id
    )
    reference_state = observation.identity.reference_state
    assert reference_state is not None and reference_state.is_value
    assert (
        reference_state.value.convention
        is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    )
    assert reference_state.value.component_basis == "Fe_tO"
    assert reference_state.value.endmember.formula == "Fe_tO"
    assert reference_state.value.endmember.phase.value is Phase.L


def test_stolyarova_table3_reference_states_are_stable(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "stolyarova-1996-cao-alumina-silica-kems.yaml"
    )
    actual = {
        oid: to_plain(obs.identity.reference_state)
        for oid, obs in result.observations.items()
        if "stolyarova_1996_table3_" in oid
    }
    expected = load_named_manifest(
        REPO_ROOT
        / "tests"
        / "manifests"
        / "stolyarova_table3_reference_states.jsonl"
    )
    assert_named_rows(actual, expected, label="Stolyarova 1996 Table 3 reference states")


def test_schaefer_photochemical_lifetimes_retain_table4_rate_ancestry(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "schaefer-fegley-2011-vaporization-earth.yaml",
        use_repository_index_row=True,
    )
    lifetime_rows = [
        obs
        for obs in result.observations.values()
        if "schaefer_2012_table4_photochemical_lifetimes" in obs.observation_id
    ]

    assert len(lifetime_rows) == 33
    for obs in lifetime_rows:
        gas = obs.observation_id.rsplit("::rows:row=", 1)[1].split(":", 1)[0]
        rate_record = (
            "schaefer_2012_table4_sio_j1_photolysis_rate"
            if gas == "sio"
            else (
                "schaefer_2012_table4_j1_photolysis_rates"
                if gas == "h2o"
                else f"schaefer_2012_table4_j1_photolysis_rates_{gas}"
            )
        )
        assert obs.derived_from is not None and len(obs.derived_from) == 1
        assert obs.derived_from[0].startswith(
            "schaefer-fegley-2011-vaporization-earth::"
            f"{rate_record}::rows:row={gas}:"
        )
        assert obs.derivation is not None
        assert obs.derivation.inputs == obs.derived_from
        assert "§4.3" in obs.derivation.relation
        assert "PDF page index 24" in obs.derivation.relation
        assert (
            "We then scaled the solar flux as a function of radial distance"
            in obs.derivation.relation
        )
        assert all("table2" not in parent for parent in obs.derived_from)


def test_stolyarova_1996_comparison_provenance_is_activity_only(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import Identity

    result = _migrate_real_extract(
        tmp_path, "stolyarova-1996-cao-alumina-silica-kems.yaml"
    )
    activities = [
        obs
        for obs in result.observations.values()
        if "stolyarova_1996_table3_" in obs.observation_id
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.ACTIVITY
    ]
    pressures = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "stolyarova-1996-cao-alumina-silica-kems"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    ]

    assert all(
        obs.provenance is not None
        and obs.provenance.get("comparison_method", {}).get("kind")
        == "comparison_ratio"
        for obs in activities
    )
    assert len(pressures) == 108
    assert all(
        not obs.provenance
        or not {
            "comparison_method",
            "common_knudsen_cell_constant",
            "melt_reference_pairing",
        }.intersection(obs.provenance)
        for obs in pressures
    )


def test_stolyarova_1996_printed_compositions_reach_migrated_observations(
    tmp_path: Path,
) -> None:
    from collections import Counter

    from simulator.battery.identity import Identity
    from simulator.battery.score import (
        ScoreContext,
        comparison_candidates,
        rail_for_quantity,
    )

    result = _migrate_real_extract(
        tmp_path, "stolyarova-1996-cao-alumina-silica-kems.yaml"
    )
    rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "stolyarova-1996-cao-alumina-silica-kems"
    ]
    composition_rows = [
        obs
        for obs in rows
        if isinstance(obs.identity, Identity)
        and obs.identity.composition is not None
        and obs.identity.composition.is_value
    ]
    table_composition_rows = [
        obs
        for obs in composition_rows
        if "stolyarova_1996_table2_" in obs.observation_id
        or "stolyarova_1996_table3_" in obs.observation_id
    ]
    figure_composition_rows = [
        obs
        for obs in composition_rows
        if "stolyarova_1996_fig2_" in obs.observation_id
        and "_digitized" in obs.observation_id
    ]
    assert len(table_composition_rows) == 300
    assert len(figure_composition_rows) == 277
    assert len(composition_rows) == (
        len(table_composition_rows) + len(figure_composition_rows)
    )
    for obs in table_composition_rows:
        assert obs.identity.temperature_K.is_value
        assert obs.identity.temperature_K.value == Decimal("1933")
        condition = obs.point_conditions["composition"]
        assert condition.state.is_value
        assert condition.locator is not None
        # t-1353 stores the physical PDF page on locator.page. Table 2 is
        # folio 20 (PDF page 6) and Table 3 is folio 23 (PDF page 9).
        assert condition.locator.published_page in {20, 23}
        assert condition.locator.page in {6, 9}
        assert condition.locator.table in {"2", "3"}

    table2_cao = next(
        obs
        for obs in composition_rows
        if "stolyarova_1996_table2_pCa_1933k" in obs.observation_id
        and "xA/xC=0.11, xS=0.44"
        in obs.point_conditions["composition"].locator.note
    )
    assert dict(table2_cao.identity.composition.value.components) == {
        "CaO": Decimal("0.504504504505"),
        "Al2O3": Decimal("0.055495495495"),
        "SiO2": Decimal("0.44"),
    }

    table3_alumina = next(
        obs
        for obs in composition_rows
        if "stolyarova_1996_table3_al2o3_activity_column_2_1933k"
        in obs.observation_id
        and "xA/xC=0.16, xS=0.50"
        in obs.point_conditions["composition"].locator.note
    )
    assert dict(table3_alumina.identity.composition.value.components) == {
        "CaO": Decimal("0.431034482759"),
        "Al2O3": Decimal("0.068965517241"),
        "SiO2": Decimal("0.50"),
    }

    ion_currents = [obs for obs in rows if "table1_" in obs.observation_id]
    assert len(ion_currents) == 6
    assert all(obs.identity.species.phase.value is Phase.G for obs in ion_currents)
    assert all(quantity_token(obs.identity) is Quantity.ION_INTENSITY for obs in ion_currents)
    figure_rows = [obs for obs in rows if "figure_only" in obs.observation_id]
    assert len(figure_rows) == 6
    assert all(obs.identity.quantity.is_value for obs in figure_rows)
    assert all(obs.identity.quantity.value is Quantity.ACTIVITY for obs in figure_rows)
    assert all(obs.value.kind is ValueKind.UNAVAILABLE for obs in figure_rows)
    assert all(obs.value.unavailable_reason == "figure_not_digitized" for obs in figure_rows)
    assert all(obs.admission.status is AdmissionStatus.REJECTED for obs in figure_rows)
    assert all(obs.locator is not None and obs.locator.figure in {"1", "2"} for obs in figure_rows)
    assert all(
        "bound_not_point_ordering" in obs.locator.note
        and "never a point value" in obs.locator.note
        for obs in figure_rows
    )
    assert all(obs.value.kind is not ValueKind.POINT for obs in figure_rows)
    assert all(obs.identity.species.phase.value is Phase.L for obs in figure_rows)
    candidates = comparison_candidates(
        ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations=result.observations,
        )
    )
    assert {obs.observation_id for obs in figure_rows}.isdisjoint(
        obs.observation_id for obs in candidates
    )
    candidates = [
        obs
        for obs in candidates
        if obs.source_id == "stolyarova-1996-cao-alumina-silica-kems"
    ]
    def _rail_counter(observations):
        return Counter(
            str(
                rail_for_quantity(
                    obs.identity.quantity.value if obs.identity.quantity.is_value else None,
                    species_formula=obs.identity.species.formula,
                )
            )
            for obs in observations
        )

    table_candidates = [
        obs
        for obs in candidates
        if "stolyarova_1996_fig2_" not in obs.observation_id
    ]
    figure_candidates = [
        obs
        for obs in candidates
        if "stolyarova_1996_fig2_" in obs.observation_id
        and "_digitized" in obs.observation_id
    ]
    table3_candidates = [
        obs
        for obs in table_candidates
        if "stolyarova_1996_table3_" in obs.observation_id
    ]
    table3_manifest = load_named_manifest(
        REPO_ROOT
        / "tests"
        / "manifests"
        / "stolyarova_table3_reference_states.jsonl"
    )
    assert_named_rows(
        {
            obs.observation_id: to_plain(obs.identity.reference_state)
            for obs in table3_candidates
        },
        table3_manifest,
        label="Stolyarova 1996 Table 3 comparison candidates",
    )
    assert _rail_counter(table_candidates) == {
        "None": 6,
        "SiO_evolution": 45,
        "melt_activity": len(table3_manifest),
        "vapour": 118,
    }
    assert _rail_counter(figure_candidates) == {"melt_activity": 277}


def test_comparison_provenance_is_not_inherited_by_unknown_quantity_points(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import Identity

    result = _migrate_real_extract(tmp_path, "kems-ms2000-044.yaml")
    comparison_rows = [
        obs
        for obs in result.observations.values()
        if obs.provenance and "comparison_method" in obs.provenance
    ]
    assert comparison_rows
    assert all(
        isinstance(obs.identity, Identity)
        and quantity_token(obs.identity)
        in {Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT}
        for obs in comparison_rows
    )


def test_reference_prose_keeps_printed_endmember_and_does_not_stamp_one_bar() -> None:
    feo = reference_state_from_extract(
        "raoultian_pure_endmember; pure liquid FeO endmember=FeO. "
        "The pure condensed solid/liquid activity is unity.",
        species_formula="Fe",
        values={},
    )
    assert feo is not None and feo.is_value
    assert feo.value.endmember.formula == "FeO"
    assert feo.value.endmember.phase.is_value
    assert feo.value.endmember.phase.value is Phase.L
    assert feo.value.reference_pressure_bar is None

    ichise = reference_state_from_extract(
        "Fe(l)=Fe (in alloy), Raoultian liquid Fe; "
        "Mo(s)=Mo (in alloy), Raoultian solid Mo",
        species_formula="Fe",
        values={},
    )
    assert ichise is not None and ichise.is_value
    assert ichise.value.endmember.formula == "Fe"
    assert ichise.value.endmember.phase.value is Phase.L

    ueshima = reference_state_from_extract(
        "a_Fe liquid Fe; a_W solid W",
        species_formula="Fe",
        values={},
    )
    assert ueshima is not None and ueshima.is_value
    assert ueshima.value.endmember.formula == "Fe"
    assert ueshima.value.endmember.phase.value is Phase.L

    ambiguous = reference_state_from_extract(
        "Fe(l)=Fe (in alloy), Raoultian liquid Fe; "
        "Mo(s)=Mo (in alloy), Raoultian solid Mo",
        species_formula="not-either",
        values={},
    )
    assert ambiguous is not None and ambiguous.is_unknown

    sossi = reference_state_from_extract(
        "raoultian_pure_endmember; pure liquid oxide at the temperature and "
        "pressure of interest; endmember=NaO0.5; the coefficient is the "
        "Henry/infinite-dilution limit",
        species_formula="Na",
        values={},
    )
    assert sossi is not None and sossi.is_value
    assert sossi.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    assert sossi.value.endmember.formula == "NaO0.5"
    assert sossi.value.endmember.phase.value is Phase.L
    assert sossi.value.reference_pressure_bar is None
    plain = to_plain(sossi.value)
    assert isinstance(plain, dict)
    assert "reference_pressure_bar" not in plain
    assert _standard_state_from_plain(plain).reference_pressure_bar is None

    printed_bar = reference_state_from_extract(
        "pure liquid Na2O at 1 bar endmember=Na2O",
        species_formula="Na2O",
        values={},
    )
    assert printed_bar is not None and printed_bar.is_value
    assert printed_bar.value.reference_pressure_bar == as_decimal("1")

    sodium = reference_state_from_extract(
        "γ°_Na is the infinite-dilution (Henry) coefficient in Pb such that "
        "Raoultian a_Na = γ°_Na · X_Na. "
        "「a_Na: ラウール基準のナトリウムの活量」.",
        species_formula="Na",
        values={},
    )
    assert sodium is not None and sodium.is_value
    assert sodium.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    assert sodium.value.endmember.formula == "Na"

    henry = reference_state_from_extract(
        "infinite-dilution activity coefficient of Al in liquid Fe",
        species_formula="Al",
        values={},
    )
    assert henry is not None and henry.is_value
    assert henry.value.convention is ReferenceStateConvention.HENRIAN_LIQUID
    assert henry.value.endmember.phase.value is Phase.L


def test_ts1985_and_yam1983_tridymite_reference_state_baseline() -> None:
    ts1985 = next(
        row
        for row in _extract_observations("ts1985.yaml")
        if row.get("observation_id") == "ts1985_sio2_gibbs_duhem_1200C_X0500"
    )
    ts_state = reference_state_from_extract(
        ts1985["standard_state"], species_formula="SiO2", values=ts1985["values"]
    )
    assert ts_state is not None and ts_state.is_value
    assert ts_state.value.endmember.polymorph is not None
    assert ts_state.value.endmember.polymorph.is_value
    assert ts_state.value.endmember.polymorph.value is Polymorph.TRIDYMITE

    allibert = next(
        row
        for row in _extract_observations("kems-051-allibert-1981.yaml")
        if row.get("observation_id")
        == "allibert_1981_table2_alumina_activity_kems"
    )
    allibert_state = reference_state_from_extract(
        allibert["standard_state"],
        species_formula="Al2O3",
        values=allibert["values"],
    )
    assert allibert_state is not None and allibert_state.is_value
    allibert_polymorph = allibert_state.value.endmember.polymorph
    assert allibert_polymorph is not None and allibert_polymorph.is_value
    assert allibert_polymorph.value is Polymorph.CORUNDUM

    without_printed_form = reference_state_from_extract(
        allibert["standard_state"].replace("alpha-Al2O3", "Al2O3"),
        species_formula="Al2O3",
        values=allibert["values"],
    )
    assert without_printed_form is not None and without_printed_form.is_value
    missing_polymorph = without_printed_form.value.endmember.polymorph
    assert missing_polymorph is not None and missing_polymorph.is_unknown
    assert missing_polymorph.reason == "source does not state polymorph"

    ca2sio4_alpha = next(
        row
        for row in _extract_observations(
            "robie-hemingway-wilson-1980-usgs-of-80-908.yaml"
        )
        if row.get("observation_id")
        == "t1101_robie1980_ca2sio4_alpha_summary_29815_absent"
    )
    ca2sio4_state = reference_state_from_extract(
        ca2sio4_alpha["standard_state"],
        species_formula="Ca2SiO4_alpha",
        values=ca2sio4_alpha["values"],
    )
    assert ca2sio4_state is not None and ca2sio4_state.is_value
    ca2sio4_polymorph = ca2sio4_state.value.endmember.polymorph
    assert ca2sio4_polymorph is not None and ca2sio4_polymorph.is_value
    assert ca2sio4_polymorph.value is Polymorph.ALPHA

    ambiguous = reference_state_from_extract(
        "Pure solid tridymite or quartz; endmember=SiO2",
        species_formula="SiO2",
        values={},
    )
    assert ambiguous is not None and ambiguous.is_value
    ambiguous_polymorph = ambiguous.value.endmember.polymorph
    assert ambiguous_polymorph is not None and ambiguous_polymorph.is_unknown
    assert ambiguous_polymorph.reason == "source names more than one polymorph"

    coefficient = reference_state_from_extract(
        "Raoultian pure solid SiO2; gamma_SiO2 relative to solid SiO2",
        species_formula="SiO2",
        values={},
    )
    assert coefficient is not None and coefficient.is_value
    coefficient_polymorph = coefficient.value.endmember.polymorph
    assert coefficient_polymorph is not None and coefficient_polymorph.is_unknown
    assert coefficient_polymorph.reason == "source does not state polymorph"

    table_number = reference_state_from_extract(
        "solid CaO standard state; Table II footnote",
        species_formula="CaO",
        values={},
    )
    assert table_number is not None and table_number.is_value
    table_polymorph = table_number.value.endmember.polymorph
    assert table_polymorph is not None and table_polymorph.is_unknown
    assert table_polymorph.reason == "source does not state polymorph"

    yam1983 = next(
        row
        for row in _extract_observations("yam1983.yaml")
        if row.get("observation_id") == "yam1983_sio2_table2_minus_log10_a_AT_B"
    )
    yam_state = reference_state_from_extract(
        yam1983["standard_state"], species_formula="SiO2", values=yam1983["values"]
    )
    assert yam_state is not None and yam_state.is_unknown
    assert yam_state.reason == (
        "source standard_state does not name one reference endmember"
    )


def test_reference_prose_binds_polymorphs_to_their_own_endmember() -> None:
    ms2000_text = (
        "raoultian pure solid; beta-Na2O, solid K2O, and quartz as published; "
        "endmember=K2O"
    )
    k2o_state = reference_state_from_extract(
        ms2000_text, species_formula="K2O", values={}
    )
    assert k2o_state is not None and k2o_state.is_value
    assert k2o_state.value.endmember.phase.value is Phase.CR
    assert k2o_state.value.endmember.polymorph.is_unknown

    na2o_state = reference_state_from_extract(
        ms2000_text.replace("endmember=K2O", "endmember=Na2O"),
        species_formula="Na2O",
        values={},
    )
    assert na2o_state is not None and na2o_state.is_value
    assert na2o_state.value.endmember.polymorph.is_value
    assert na2o_state.value.endmember.polymorph.value is Polymorph.BETA

    multi_endmember_text = (
        "raoultian pure solid; quartz for SiO2 and corundum for Al2O3; "
        "endmember=SiO2"
    )
    quartz_state = reference_state_from_extract(
        multi_endmember_text, species_formula="SiO2", values={}
    )
    corundum_state = reference_state_from_extract(
        multi_endmember_text.replace("endmember=SiO2", "endmember=Al2O3"),
        species_formula="Al2O3",
        values={},
    )
    assert quartz_state is not None and quartz_state.is_value
    assert quartz_state.value.endmember.polymorph.value is Polymorph.QUARTZ
    assert corundum_state is not None and corundum_state.is_value
    assert corundum_state.value.endmember.polymorph.value is Polymorph.CORUNDUM


@pytest.mark.parametrize(
    ("filename", "experiment_id"),
    (
        ("kems-010-richter-2007.yaml", "type-b-cai-like-lab-melt"),
        ("kems-015-hashimoto-1983.yaml", "fcmas-free-evap-series"),
    ),
)
def test_richter_hashimoto_declared_experiments_resolve_langmuir_method(
    tmp_path: Path, filename: str, experiment_id: str
) -> None:
    result = _migrate_real_extract(tmp_path / filename, filename)
    experiment = next(
        experiment
        for experiment in result.experiments.values()
        if experiment.experiment_id.endswith(f"::experiment::{experiment_id}")
    )
    assert experiment.method.is_value
    assert experiment.method.value is MethodToken.LANGMUIR_FREE_EVAPORATION


def test_allibert_alumina_polymorph_binds_in_isolated_migration(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-051-allibert-1981.yaml")
    rows = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "kems-051-allibert-1981::allibert_1981_table2_alumina_activity_kems"
        )
    ]

    assert len(rows) == 8
    for observation in rows:
        reference_state = observation.identity.reference_state
        assert reference_state is not None and reference_state.is_value
        polymorph = reference_state.value.endmember.polymorph
        assert polymorph is not None and polymorph.is_value
        assert polymorph.value is Polymorph.CORUNDUM


def test_reference_prose_rejects_ambiguous_or_negated_raoult_conventions() -> None:
    furukawa = next(
        row
        for row in _extract_observations("kems-119-furukawa-1975.yaml")
        if row.get("observation_id") == "furukawa_1975_quoted_fruehan_gamma_v"
    )
    mixed = reference_state_from_extract(
        furukawa["standard_state"],
        species_formula="V",
        values=furukawa["values"],
    )
    assert mixed is not None and mixed.is_unknown

    plante = next(
        row
        for row in _extract_observations("kems-027-plante-hastie-1983.yaml")
        if row.get("observation_id") == "plante_hastie_1983_nabo2_activity_approx"
    )
    negated = reference_state_from_extract(
        plante["standard_state"]["note"],
        species_formula="NaBO2",
        values=plante["values"],
    )
    assert negated is not None and negated.is_unknown
    typed = reference_state_from_extract(
        plante["standard_state"],
        species_formula="NaBO2",
        values=plante["values"],
    )
    assert typed is not None and typed.is_value
    assert typed.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
    assert typed.value.endmember.formula == "NaBO2"
    assert typed.value.endmember.phase.value is Phase.L


def test_demaria_1973_table1_temperature_and_conditions_reach_every_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-023-demaria-1973.yaml")
    assert result.validation is not None
    # Keep each sample's source-cited composition on its point rows. A single
    # source-level experiment must not merge different Apollo charges.
    assert result.validation.hard_issues == ()
    assert len(result.benches) == 2
    this_work_bench = next(
        bench
        for bench in result.benches.values()
        if bench.identity.basis is BenchIdentityBasis.DESCRIBED_IN_THIS_WORK
    )
    cited_bench = next(
        bench
        for bench in result.benches.values()
        if bench.identity.basis is BenchIdentityBasis.CITED_BY_AUTHOR
    )
    assert this_work_bench.apparatus_family is not None
    assert (
        this_work_bench.apparatus_family.state.value
        == "Knudsen-cell mass spectrometry"
    )
    cell = this_work_bench.cell_material_and_liner
    assert cell is not None and cell.state.is_unknown
    assert cell.state.reason == "not_published"
    assert cell.locator is not None and cell.locator.published_page == 175
    assert cited_bench.cell_materials is not None
    assert cited_bench.cell_materials[0].state.value == "Re"
    assert cited_bench.cell_materials[0].locator.published_page == 1368
    assert cited_bench.identity.ref is not None
    assert cited_bench.identity.ref.cited_as.startswith("De Maria, Balducci")
    assert cited_bench.identity.ref.work_id == (
        "ff4cdbe68d33f2e3b985b508079df745394cb7f951a58d8eb2770081e1df6978"
    )
    assert cited_bench.identity.ref.locator.published_page == 176
    rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "kems-023-demaria-1973"
        and "table1" in obs.observation_id
    ]
    assert len(rows) == 61
    expected_row_counts = Counter(
        {
            ("Na", 1300): 2,
            ("Na", 1400): 4,
            ("Na", 1500): 3,
            ("Fe", 1400): 4,
            ("Fe", 1500): 4,
            ("Fe", 1600): 4,
            ("Mg", 1700): 2,
            ("Mg", 1800): 4,
            ("Mg", 1900): 4,
            ("SiO", 1800): 4,
            ("SiO", 1900): 4,
            ("SiO", 2000): 4,
            ("Ca", 1900): 4,
            ("Ca", 2000): 4,
            ("TiO", 2100): 4,
            ("TiO", 2200): 3,
            ("Al", 2100): 3,
        }
    )
    actual_row_counts = Counter(
        (obs.identity.species.formula, int(obs.identity.temperature_K.value))
        for obs in rows
    )
    assert actual_row_counts == expected_row_counts

    expected_na_ids_by_sample_temperature = {
        ("12022", 1300): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_quoted_demaria_1971"
            "::T=1300.0:row=12022:h=b80cfd40776e"
        ),
        ("12022", 1400): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_quoted_demaria_1971"
            "::T=1400.0:row=12022:h=e73a6626cdd0"
        ),
        ("12065", 1300): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_quoted_demaria_1971"
            "::T=1300.0:row=12065:h=5aa6edd72892"
        ),
        ("12065", 1400): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_quoted_demaria_1971"
            "::T=1400.0:row=12065:h=e88ed71705eb"
        ),
        ("12065", 1500): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_quoted_demaria_1971"
            "::T=1500.0:row=12065:h=1ab8768e29c2"
        ),
        ("10017", 1400): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_this_work"
            "::T=1400.0:row=10017:h=60df169fee87"
        ),
        ("12073", 1400): (
            "kems-023-demaria-1973::demaria_1973_na_psat_table1_this_work_12073"
            "::T=1400.0:row=12073:h=e710b7f1433b"
        ),
    }
    na_ids_by_sample_temperature = {
        (
            obs.point_conditions["run_id"].state.value.split(":")[1],
            int(obs.identity.temperature_K.value),
        ): obs.observation_id
        for obs in rows
        if obs.identity.species.formula == "Na"
        and (
            obs.point_conditions["run_id"].state.value.split(":")[1],
            int(obs.identity.temperature_K.value),
        )
        in expected_na_ids_by_sample_temperature
    }
    assert na_ids_by_sample_temperature == expected_na_ids_by_sample_temperature

    # Independent source values: compendium analyses for 10017 and 12073;
    # Smales Table 2 maps remain explicit for 12022/12065, with the located
    # De Maria alkalis for 12022 and printed Cr2O3 for 12065 overlaid.
    source_oxide_maps = {
        "10017": {
            "SiO2": 40.78,
            "TiO2": 11.71,
            "Al2O3": 8.12,
            "FeO": 19.82,
            "MnO": 0.22,
            "MgO": 7.65,
            "CaO": 10.55,
            "Na2O": 0.51,
            "K2O": 0.30,
            "P2O5": 0.13,
        },
        "12073": {
            "SiO2": 41.0,
            "TiO2": 3.1,
            "Al2O3": 15.0,
            "FeO": 17.0,
            "MnO": 0.13,
            "MgO": 11.0,
            "CaO": 11.5,
            "Na2O": 0.5,
            "K2O": 0.25,
        },
        "12022": {
            "SiO2": 42.3,
            "Al2O3": 8.2,
            "FeO": 21.6,
            "MgO": 11.9,
            "CaO": 9.0,
            "Na2O": 0.23,
            "K2O": 0.061,
            "TiO2": 4.9,
            "MnO": 0.31,
        },
        "12065": {
            "SiO2": 47.1,
            "Al2O3": 9.8,
            "FeO": 20.0,
            "MgO": 9.2,
            "CaO": 10.1,
            "Na2O": 0.24,
            "K2O": 0.063,
            "TiO2": 3.1,
            "MnO": 0.26,
        },
    }
    composition_overlays = {
        "10017": {},
        "12073": {},
        "12022": {"Na2O": 0.36, "K2O": 0.068},
        "12065": {"Cr2O3": 0.50},
    }
    smales_methods = {
        "12022": {
            "SiO2": "XRF",
            "Al2O3": "XRF",
            "FeO": "XRF",
            "MgO": "XRF",
            "CaO": "XRF",
            "Na2O": "INAA",
            "K2O": "MSID",
            "TiO2": "XRF",
            "MnO": "INAA",
        },
        "12065": {
            "SiO2": "XRF",
            "Al2O3": "XRF",
            "FeO": "XRF",
            "MgO": "XRF",
            "CaO": "XRF",
            "Na2O": "INAA",
            "K2O": "MSID",
            "TiO2": "XRF",
            "MnO": "INAA",
            "Cr2O3": "INAA",
        },
    }
    expected_charge_maps = {
        sample: {**source_map, **composition_overlays[sample]}
        for sample, source_map in source_oxide_maps.items()
    }
    expected_compositions = {
        sample: wt_pct_to_mole_fraction(
            {name: Decimal(str(value)) for name, value in oxide_map.items()}
        ).as_map()
        for sample, oxide_map in expected_charge_maps.items()
    }
    expected_selection_rules = {
        "10017": (
            "use the first complete named whole-sample bulk-analysis column after "
            "the reference summary, excluding component and clast analyses; do "
            "not average analyses"
        ),
        "12073": (
            "use the first complete named whole-sample bulk-analysis column; do "
            "not average analyses"
        ),
        "12022": "printed_alkali_fields_plus_same_sample_catalog_major_oxides",
        "12065": "same_sample_catalog_whole_sample_xrf_major_oxides",
    }
    extract_doc = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-023-demaria-1973.yaml").read_text()
    )
    source_points = {}
    for formula, species_doc in extract_doc["species"].items():
        for parent in species_doc.get("observations", ()):
            if "table1" not in parent.get("observation_id", ""):
                continue
            for point in parent.get("values", {}).get("series", ()):
                run_id = point["point_conditions"]["run_id"]["state"]["value"]
                source_points[(formula, run_id)] = point

    for obs in rows:
        temperature = obs.identity.temperature_K
        assert temperature is not None and temperature.is_value
        run_id = (obs.point_conditions or {})["run_id"]
        condition = (obs.point_conditions or {}).get("temperature_K")
        assert condition is not None and condition.state.is_value
        assert condition.state.value == temperature.value
        assert condition.locator is not None
        assert condition.locator.table == "1"
        assert condition.locator.published_page == 176
        assert condition.locator.pdf_page_index == 2
        assert obs.locator is not None and obs.locator.table == "1"
        assert obs.admission.status is AdmissionStatus.ADMITTED

        composition = obs.identity.composition
        assert composition is not None and composition.is_value
        sample = (obs.point_conditions or {})["run_id"].state.value.split(":")[1]
        expected_proxy_flag = (
            "composition_from_other_laboratory"
            if sample == "12065"
            else "composition_from_sample_catalog"
        )
        assert composition.value.proxy_flag == expected_proxy_flag
        assert composition.value.as_map() == expected_compositions[sample]
        assert (
            composition.value.analysis_selection_rule
            == expected_selection_rules[sample]
        )
        source_point = source_points[(obs.identity.species.formula, run_id.state.value)]
        assert source_point["sample_oxide_composition_wt_pct"] == source_oxide_maps[
            sample
        ]
        if sample == "10017":
            assert "S = 0.22 wt% (0.0022 mass fraction)" in source_point[
                "composition_source"
            ]
            assert "no sulfur-bearing species are in the engine feed" in source_point[
                "composition_source"
            ]
            assert "S% row, Maxwell70 GSC column" in source_point[
                "composition_source_locator"
            ]["published_pages"]
            assert "image checked" in source_point["composition_source_locator"][
                "quote"
            ]
            assert "S" not in source_point["sample_oxide_composition_wt_pct"]
        assert source_point.get("composition_overlay_wt_pct", {}) == composition_overlays[
            sample
        ]
        if sample in smales_methods:
            assert source_point["smales_method_by_oxide"] == smales_methods[sample]
        experiment = result.experiments[obs.experiment_id]
        assert experiment.method.value is MethodToken.KNUDSEN_EFFUSION
        assert experiment.bench_id is not None
        resolved_bench = result.benches[experiment.bench_id]
        expected_basis = (
            BenchIdentityBasis.CITED_BY_AUTHOR
            if sample in {"12022", "12065"}
            else BenchIdentityBasis.DESCRIBED_IN_THIS_WORK
        )
        assert resolved_bench.identity.basis is expected_basis
        if sample == "12065":
            cell_material = (obs.point_conditions or {}).get("cell_material")
            assert cell_material is not None
            assert cell_material.state.value == "passivated rhenium"
            assert cell_material.locator is not None
            assert cell_material.locator.published_page == 1369
        else:
            assert (obs.point_conditions or {}).get("cell_material") is None
        spread = source_point.get("point_conditions", {}).get(
            "composition_interlab_spread"
        )
        if obs.identity.species.formula == "Na" and sample == "12022" and int(
            temperature.value
        ) in {1300, 1400}:
            assert spread is not None
            spread_values = spread["state"]["value"]
            assert spread_values["primary_wt_pct"] == {
                "Na2O": 0.36,
                "K2O": 0.068,
            }
            assert spread_values["alternate_wt_pct"] == {
                "Na2O": 0.23,
                "K2O": 0.061,
            }
        else:
            assert spread is None
        expected_source = {
            "10017": "lpi-compendium-10017",
            "12073": "lpi-compendium-12073",
            "12022": "Smales et al. 1971",
            "12065": "Smales et al. 1971",
        }[sample]
        assert expected_source in composition.value.proxy_source

        assert run_id.state.is_value
        assert run_id.locator is not None and run_id.locator.table == "1"
        assert run_id.state.value == (
            f"demaria-1973:{sample}:T{int(temperature.value)}"
        )
        oxygen = (obs.point_conditions or {})["fO2_log"]
        assert oxygen.state.is_unknown
        assert oxygen.state.reason == "oxygen_condition_not_stated_for_table1_point"
        assert oxygen.locator is not None and oxygen.locator.published_page == 176

        phase_evidence = (obs.point_conditions or {}).get("phase_evidence")
        if sample == "12022":
            assert phase_evidence is not None and phase_evidence.state.is_value
            assert phase_evidence.state.value == {
                "source_id": "green-1971-apollo12-basalt-petrology",
                "observation_id": "green1971_12022_liquidus_figure_read",
            }
            assert phase_evidence.locator is not None
            assert phase_evidence.locator.page == 4
            assert phase_evidence.locator.published_page == 604
            assert phase_evidence.locator.figure == "2"
        elif sample == "12065":
            assert phase_evidence is not None and phase_evidence.state.is_value
            assert phase_evidence.state.value == {
                "source_id": "green-1971-apollo12-basalt-petrology",
                "observation_id": "green1971_12065_liquidus",
            }
            assert phase_evidence.locator is not None
            assert phase_evidence.locator.page == 5
            assert phase_evidence.locator.published_page == 605
            assert phase_evidence.locator.section == "Results"
        else:
            assert phase_evidence is None

        condensed_form = (obs.provenance or {})["measured_condensed_form"]
        assert condensed_form["state"] == {
            "tag": "unknown",
            "reason": "phase_not_stated_in_source",
        }
        assert condensed_form["locator"]["published_page"] == 176

    green_observation_ids = {
        row["observation_id"]
        for row in _extract_observations("green-1971-apollo12-basalt-petrology.yaml")
    }
    assert {
        "green1971_12022_liquidus_figure_read",
        "green1971_12065_liquidus",
    } <= green_observation_ids

    pair_groups = {}
    for obs in rows:
        formula = obs.identity.species.formula
        if formula not in {"Mg", "SiO"}:
            continue
        run_id = obs.point_conditions["run_id"].state.value
        _prefix, sample, temperature = run_id.split(":")
        key = (sample, int(temperature.removeprefix("T")))
        pair = pair_groups.setdefault(key, {})
        assert formula not in pair
        pair[formula] = obs

    samples = {"10017", "12073", "12022", "12065"}
    expected_pair_keys = {
        (sample, temperature)
        for sample in samples
        for temperature in (1800, 1900)
    }
    paired_keys = {
        key for key, group in pair_groups.items() if set(group) == {"Mg", "SiO"}
    }
    assert paired_keys == expected_pair_keys
    assert len(paired_keys) == 8
    for key in expected_pair_keys:
        pair = pair_groups[key]
        mg, sio = pair["Mg"], pair["SiO"]
        assert mg.identity.temperature_K == sio.identity.temperature_K
        assert (
            mg.identity.composition.value.as_map()
            == sio.identity.composition.value.as_map()
        )
        assert (
            mg.point_conditions["run_id"].state.value
            == sio.point_conditions["run_id"].state.value
        )

    expected_unpaired = {
        ("10017", 1700): "Mg",
        ("12022", 1700): "Mg",
        **{(sample, 2000): "SiO" for sample in samples},
    }
    unpaired_groups = {
        key: group for key, group in pair_groups.items() if key not in paired_keys
    }
    assert {
        key: next(iter(group)) for key, group in unpaired_groups.items()
    } == expected_unpaired
    unpaired_ids = {
        observation.observation_id
        for group in unpaired_groups.values()
        for observation in group.values()
    }
    assert len(unpaired_ids) == 6
    assert pair_groups[("12022", 1700)]["Mg"].observation_id == (
        "kems-023-demaria-1973::demaria_1973_mg_psat_table1_quoted_demaria_1971"
        "::T=1700.0:row=12022:h=b477761f9d29"
    )
    assert pair_groups[("10017", 1700)]["Mg"].observation_id == (
        "kems-023-demaria-1973::demaria_1973_mg_psat_table1_this_work"
        "::T=1700.0:row=10017:h=c51308d09647"
    )

    from simulator.battery.enums import Authority, ExecutionState, QUANTITY_UNITS
    from simulator.battery.records import Execution, Notice
    from simulator.battery.score import (
        ENGINE_CHANNELS,
        OXYGEN_BALANCE_NOTICE_PREFIX,
        EnginePrediction,
        ScoreContext,
        score_store,
    )

    score_observations = {}
    for observation_id, observation in result.observations.items():
        composition = observation.identity.composition
        is_other_laboratory_proxy = (
            composition is not None
            and composition.is_value
            and composition.value is not None
            and composition.value.proxy_flag == "composition_from_other_laboratory"
        )
        if is_other_laboratory_proxy:
            score_observations[observation_id] = replace(
                observation,
                notices=tuple(
                    notice
                    for notice in observation.notices
                    if notice.kind is not NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG
                ),
            )
        else:
            score_observations[observation_id] = observation

    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=score_observations,
        extract_review={"kems-023-demaria-1973": "reviewed"},
        benches=result.benches,
    )

    def prediction_for(solved_oxygen: bool):
        def test_prediction(engine, observation, **_kwargs):
            quantity = quantity_token(observation.identity)
            assert quantity is not None
            notices = (
                (
                    Notice(
                        kind=NoticeKind.SOURCE_DISAGREEMENT,
                        affected_quantities=(quantity,),
                        reason=(
                            OXYGEN_BALANCE_NOTICE_PREFIX
                            + ' {"pO2_bar":0.12}'
                        ),
                        origin=f"engine:{engine.value}",
                    ),
                )
                if solved_oxygen
                else ()
            )
            return EnginePrediction(
                engine=engine,
                channel=ENGINE_CHANNELS[engine],
                execution=Execution(
                    state=ExecutionState.PRODUCED,
                    call_evidence="test:demaria-migration",
                ),
                value=Decimal("1e-10"),
                unit=QUANTITY_UNITS[quantity],
                authority=Authority.CERTIFIED,
                lineage_complete=True,
                notices=notices,
                identity=observation.identity,
            )

        return test_prediction

    test_prediction = prediction_for(solved_oxygen=True)
    prediction_without_solved_oxygen = prediction_for(solved_oxygen=False)

    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        include_diagnostics=False,
        predict=test_prediction,
    )
    residuals_without_solved_oxygen, _unresolved_candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        include_diagnostics=False,
        predict=prediction_without_solved_oxygen,
    )
    def identity_signature(observation):
        def state_signature(state):
            if state is None:
                return None
            if state.is_value:
                value = state.value
                return (state.tag.value, getattr(value, "value", value))
            return (state.tag.value, state.reason)

        identity = observation.identity
        species = identity.species
        return {
            "quantity": state_signature(identity.quantity),
            "species_formula": None if species is None else species.formula,
            "species_phase": (
                None if species is None else state_signature(species.phase)
            ),
            "species_charge": (
                None if species is None else state_signature(species.charge)
            ),
        }

    unpaired_identity_pairs = {}
    expected_unpaired_identity = {}
    for (sample, _temperature), formula in expected_unpaired.items():
        unpaired = unpaired_groups[(sample, _temperature)][formula]
        paired = pair_groups[(sample, 1800)][formula]
        expected = {
            "quantity": ("value", "p_partial"),
            "species_formula": formula,
            "species_phase": ("value", "g"),
            "species_charge": ("value", 0),
        }
        unpaired_identity_pairs[unpaired.observation_id] = {
            "unpaired": identity_signature(unpaired),
            "paired_1800": identity_signature(paired),
        }
        expected_unpaired_identity[unpaired.observation_id] = expected
    assert {
        observation_id: axes["unpaired"]
        for observation_id, axes in unpaired_identity_pairs.items()
    } == expected_unpaired_identity, (
        "Unpaired Table I identity differs from the printed gas species and "
        f"partial-pressure quantity; paired comparison shown: {unpaired_identity_pairs}"
    )
    assert {
        observation_id: axes["paired_1800"]
        for observation_id, axes in unpaired_identity_pairs.items()
    } == expected_unpaired_identity, (
        "Paired Table I identity differs from the printed gas species and "
        f"partial-pressure quantity: {unpaired_identity_pairs}"
    )
    other_laboratory_na = next(
        observation
        for observation in rows
        if observation.identity.species.formula == "Na"
        and observation.point_conditions["run_id"].state.value.split(":")[1]
        == "12065"
        and int(observation.identity.temperature_K.value) == 1300
    )
    other_laboratory_residual = next(
        residual
        for residual in residuals
        if residual.reference == other_laboratory_na.observation_id
    )
    other_laboratory_notice = next(
        notice
        for notice in other_laboratory_residual.notices
        if notice.kind is NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG
    )
    assert other_laboratory_notice.reason.startswith(
        "composition_from_other_laboratory: "
    )
    assert "Smales et al. 1971" in other_laboratory_notice.reason
    assert "1254" in other_laboratory_notice.reason

    from simulator.battery import records as records_module
    from simulator.battery.score import compile_residual

    with monkeypatch.context() as mutation:
        mutation.setattr(
            records_module,
            "is_proxy_composition_flag",
            lambda flag: flag == "composition_from_sample_catalog",
        )
        mutated_residual, _ = compile_residual(
            score_observations[other_laboratory_na.observation_id],
            Engine.INTERNAL_ANALYTICAL,
            context=context,
            predict=test_prediction,
        )
    assert not any(
        notice.reason.startswith("composition_from_other_laboratory: ")
        for notice in mutated_residual.notices
    )
    interlab_ids = {
        expected_na_ids_by_sample_temperature[("12022", 1300)],
        expected_na_ids_by_sample_temperature[("12022", 1400)],
    }
    solved_ids = unpaired_ids | interlab_ids
    scored_repaired_rows = {
        residual.reference: residual
        for residual in residuals
        if residual.reference in solved_ids
    }
    assert set(scored_repaired_rows) == solved_ids
    # Green keeps disclosed catalogue-proxy rows out of the eligible stratum;
    # the solved-oxygen path still produces their numeric residuals.
    for residual in scored_repaired_rows.values():
        assert residual.numeric is not None
        assert residual.status is not ResidualStatus.REFUSED
        assert residual.score_eligible is False
        assert "not_flagged_stratum" in residual.exclusions
        assert any(
            notice.kind is NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG
            for notice in residual.notices
        )

    refused_repaired_rows = {
        residual.reference: {
            "status": residual.status.value,
            "reason": residual.refusal.reason.value
            if residual.refusal is not None
            else None,
            "fields": residual.refusal.detail.get("fields")
            if residual.refusal is not None
            else None,
            "detail": residual.refusal.detail.get("detail")
            if residual.refusal is not None
            else None,
        }
        for residual in residuals_without_solved_oxygen
        if residual.reference in solved_ids
    }
    # Green still requires identity.fO2_Pa for p_partial comparisons. b-1346
    # changes this to predict-and-flag with the intrinsic vacuum-rung default.
    assert refused_repaired_rows == {
        observation_id: {
            "status": "refused",
            "reason": "identity_unknown",
            "fields": ["fO2_Pa"],
            "detail": "",
        }
        for observation_id in solved_ids
    }
    interlab_residuals = {
        residual.reference: residual
        for residual in residuals
        if residual.reference in interlab_ids
    }
    assert set(interlab_residuals) == interlab_ids
    for reference_id, residual in interlab_residuals.items():
        assert residual.numeric is not None
        assert residual.status is not ResidualStatus.REFUSED
        assert residual.score_eligible is False
        assert "not_flagged_stratum" in residual.exclusions
        spread_notice = next(
            notice
            for notice in residual.notices
            if notice.reason.startswith("composition_interlab_spread:")
        )
        assert spread_notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        assert spread_notice.origin == reference_id
        assert 'primary_wt_pct={"K2O":0.068,"Na2O":0.36}' in spread_notice.reason
        assert 'alternate_wt_pct={"K2O":0.061,"Na2O":0.23}' in spread_notice.reason


def test_demaria_fe_rows_use_the_pure_iron_reference_state(tmp_path: Path) -> None:
    result = _migrate_real_extract(tmp_path, "kems-022-demaria-1971.yaml")
    assert result.validation is not None
    assert result.validation.hard_issues == ()
    expected = {
        "demaria_1971_fe_lunar_basalt_kems_main_cell",
        "demaria_1971_fe_activity_multi_rotating_cell",
    }
    loaded = {
        obs.observation_id.split("::", 1)[1]: obs
        for obs in result.observations.values()
        if obs.observation_id.split("::", 1)[-1] in expected
    }
    assert set(loaded) == expected
    for obs in loaded.values():
        reference = obs.identity.reference_state
        assert reference is not None and reference.is_value
        assert reference.value.convention is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
        assert reference.value.endmember.formula == "Fe"
        assert reference.value.endmember.phase.value is Phase.CR
        assert reference.value.component_basis == "Fe"
        polymorph = reference.value.endmember.polymorph
        assert polymorph is not None and polymorph.is_unknown
        assert polymorph.reason == "source does not state polymorph"


def test_demaria_partial_alkalis_do_not_become_a_complete_composition(
    tmp_path: Path,
) -> None:
    name = "kems-022-demaria-1971.yaml"
    prefixes = (
        "demaria_1971_na_psat_figure1_sample_12022_digitized",
        "demaria_1971_na_psat_figure1_sample_12065_digitized",
    )
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    complete = _migrate_real_extract(tmp_path / "bulk", name)
    # Revert the bulk binding and its role, leaving the reported alkalis.
    for row in doc["species"]["Na"]["observations"]:
        if row["observation_id"] in prefixes:
            for point in row["values"]["points"]:
                del point["point_conditions"]
                del point["composition_role"]
    partial = _migrate_real_extract(tmp_path / "partial", name, extract_doc=doc)
    for prefix, count, has_chromium in zip(prefixes, (6, 14), (False, True), strict=True):
        bound, related = (
            [obs for key, obs in result.observations.items() if prefix in key]
            for result in (complete, partial)
        )
        assert len(bound) == len(related) == count
        # Only the 12065 bulk assay includes Cr2O3.
        assert all(
            ("Cr2O3" in dict(obs.identity.composition.value.components)) == has_chromium
            for obs in bound
        )
        assert all(obs.identity.composition.is_value for obs in bound)
        assert all(
            any(
                n.stated_default and n.stated_default.axis == "composition"
                for n in obs.notices
            )
            for obs in bound
        )
        assert all(obs.identity.composition is not None for obs in related)
        assert all(obs.identity.composition.is_unknown for obs in related)
        assert all(
            obs.identity.composition.reason == "no composition mapped from source"
            for obs in related
        )

    extract_rows = _extract_observations("kems-022-demaria-1971.yaml")
    sample_12022 = next(
        row
        for row in extract_rows
        if row.get("observation_id")
        == "demaria_1971_na_psat_figure1_sample_12022_digitized"
    )
    values = sample_12022["values"]
    assert values["sample_alkali_content_wt_pct"] == {
        "Na2O": 0.36,
        "K2O": 0.068,
    }
    assert "reported elsewhere (SMALES, 1971)" in values["composition_source_gap"]
    assert "composition_from_sample_catalog" not in values
    assert "sample_oxide_composition_wt_pct" not in values
    assert "printed_composition" not in values
    sample_12065 = next(
        row
        for row in extract_rows
        if row.get("observation_id")
        == "demaria_1971_na_psat_figure1_sample_12065_digitized"
    )
    assert "does not print a bulk composition" in sample_12065["values"][
        "composition_source_gap"
    ]


def test_demaria_undigitized_pressure_figures_are_unavailable_not_points(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import ScoreContext, comparison_candidates

    result = _migrate_real_extract(tmp_path, "kems-022-demaria-1971.yaml")
    expected = {
        "demaria_1971_ca_figure_only_and_measurement_difficulty",
        "demaria_1971_tio_tio2_figure6_comparable_pressures",
        "demaria_1971_tio2_figure6_comparable_to_tio",
        "demaria_1971_al_monatomic_figure7",
    }
    rows = {
        obs.observation_id.split("::", 1)[1]: obs
        for obs in result.observations.values()
        if obs.source_id == "kems-022-demaria-1971"
    }
    assert expected <= rows.keys()
    extract_rows = {
        row["observation_id"]: row
        for row in _extract_observations("kems-022-demaria-1971.yaml")
    }
    for observation_id in expected:
        obs = rows[observation_id]
        source_values = extract_rows[observation_id]["values"]
        assert "points" not in source_values
        assert source_values["pressure_atm"] is None
        assert quantity_token(obs.identity) is Quantity.P_PARTIAL
        assert obs.identity.species.phase.is_value
        assert obs.identity.species.phase.value is Phase.G
        assert obs.evidence.class_.is_value
        assert obs.evidence.class_.value is EvidenceClass.FIGURE_ONLY
        assert obs.value.kind is ValueKind.UNAVAILABLE
        assert obs.value.unavailable_reason
        assert obs.admission.status is AdmissionStatus.REJECTED

    candidates = comparison_candidates(
        ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations=result.observations,
        )
    )
    assert expected.isdisjoint(
        obs.observation_id.split("::", 1)[1] for obs in candidates
    )


def test_tsaplin_gibbs_duhem_sio2_is_not_measured_direct(tmp_path: Path) -> None:
    from simulator.battery.score import (
        ScoreContext,
        comparison_candidates,
        score_store,
    )

    result = _migrate_real_extract(tmp_path, "kems-ms2000-044.yaml")
    r2 = [
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith("_class_quote_r2")
        and "sio2_activity" in obs.observation_id
    ]
    assert len(r2) == 24
    r2_ids = {obs.observation_id for obs in r2}
    for obs in r2:
        evidence = obs.evidence.class_
        assert obs.evidence.original_method_class == "derived"
        assert not (evidence.is_value and evidence.value in MEASURED_EVIDENCE)
        reference = obs.identity.reference_state
        assert reference is not None and reference.is_value
        assert reference.value.endmember.formula == "SiO2"
        assert reference.value.endmember.phase.value is Phase.L
        assert reference.value.reference_pressure_bar is None
        species_phase = obs.identity.species.phase
        assert species_phase is not None and species_phase.is_value
        assert species_phase.value is Phase.L
    superseded = [
        obs
        for obs in result.observations.values()
        if obs.admission.superseded_by in r2_ids
    ]
    assert len(superseded) == 24
    for obs in superseded:
        assert obs.admission.status is AdmissionStatus.SUPERSEDED
        assert obs.evidence.class_.is_value
        assert obs.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    candidates = comparison_candidates(
        ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations=result.observations,
        )
    )
    candidate_ids = {obs.observation_id for obs in candidates}
    reprints = {key for key in r2_ids if "_na_system_" in key}
    assert len(reprints) == 12
    assert r2_ids & candidate_ids == r2_ids - reprints
    assert {obs.observation_id for obs in superseded}.isdisjoint(candidate_ids)
    residuals, _ = score_store(
        ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations=result.observations,
            benches=result.benches,
        ),
        engines=(Engine.OPENIMCC,),
        rail=Rail.MELT_ACTIVITY,
    )
    silica_residuals = [row for row in residuals if row.reference in r2_ids]
    assert len(silica_residuals) == 24
    assert {row.reference for row in silica_residuals} == r2_ids
    for row in silica_residuals:
        if row.reference in reprints:
            F.assert_reprint_refusal(row, result.observations[row.reference], "primary_missing")
    silica_residuals = [row for row in silica_residuals if row.reference not in reprints]
    assert len(silica_residuals) == 12
    assert all(row.status is ResidualStatus.NO_BAND for row in silica_residuals)
    assert all(row.numeric is not None for row in silica_residuals)
    assert all(row.numeric.value.is_finite() for row in silica_residuals if row.numeric)
    assert all(
        any(
            notice.kind is NoticeKind.FIGURE_ONLY
            and notice.reason == "evidence_class:model_derived"
            for notice in row.notices
        )
        for row in silica_residuals
    )


def test_unprinted_temperature_envelopes_are_not_loaded(tmp_path: Path) -> None:
    arxiv_rows = _extract_observations("arxiv-1902-05005.yaml")
    table2 = next(
        row
        for row in arxiv_rows
        if row.get("observation_id") == "sossi_fegley_2018_table2_activity_coefficients"
    )
    assert "T_range_K" not in table2
    assert "standard_state" not in table2
    arxiv = _migrate_real_extract(tmp_path, "arxiv-1902-05005.yaml")
    loaded = next(
        obs
        for obs in arxiv.observations.values()
        if "sossi_fegley_2018_table2_activity_coefficients" in obs.observation_id
    )
    reference = loaded.identity.reference_state
    assert reference is None or not reference.is_value or (
        reference.value.endmember.formula not in {"FeO", "FeO."}
    )
    temperature = loaded.identity.temperature_K
    if temperature is not None and temperature.is_unknown:
        assert "1573" not in (temperature.reason or "")
        assert "1923" not in (temperature.reason or "")

    demaria_rows = _extract_observations("kems-022-demaria-1971.yaml")
    rotating = next(
        row
        for row in demaria_rows
        if row.get("observation_id") == "demaria_1971_fe_activity_multi_rotating_cell"
    )
    assert "T_range_K" not in rotating


def test_ts1985_printed_binary_complement_is_not_a_float_residue() -> None:
    rows = [
        row
        for row in _extract_observations("ts1985.yaml")
        if isinstance(row.get("values"), dict)
        and row["values"].get("X_Na2O_as_published") == 0.55
    ]
    assert len(rows) == 3
    for row in rows:
        composition, _omitted = _mole_fraction_composition_from_values(row["values"])
        assert composition is not None
        assert composition.as_map() == {
            "Na2O": as_decimal("0.55"),
            "SiO2": as_decimal("0.45"),
        }


def test_dacko_minor_constituents_are_omitted_from_activity_composition() -> None:
    rows = [
        row
        for row in _extract_observations("ta-dacko-conradt-low-p-transpiration.yaml")
        if str(row.get("observation_id") or "").startswith("dacko_2004_table2_activity_")
    ]
    assert len(rows) == 6
    for row in rows:
        composition, omitted = _mole_fraction_composition_from_values(row["values"])
        assert composition is None
        assert "minor constituents" in omitted


def test_kume_activity_values_use_schema_type_and_map_to_activity() -> None:
    extract = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kume-2000-cao-activities.yaml")
        .read_text(encoding="utf-8")
    )
    rows = []
    for species in ("CaO", "SiO2"):
        block = extract["species"][species]
        rows.extend(
            row
            for row in block["observations"]
            if "activity" in (row.get("values") or {})
        )

    assert len(rows) == 208
    for row in rows:
        assert row["type"] == "activity_coefficient", row["observation_id"]
        quantity, reason = map_quantity(
            row.get("type"), row.get("values"), units=row.get("units"), row=row
        )
        assert quantity.is_value and quantity.value is Quantity.ACTIVITY
        assert reason is None

    expected_observables = {
        "kume_2000_table1_sample_1": "activity_coefficient",
        "kume_2000_table2_sample_101": "activity_coefficient",
        "kume_2000_table3_sample_201": "activity_coefficient",
        "kume_2000_table4_sample_301": "activity_coefficient",
        "kume_2000_table3_sample_207_sio2_activity": "activity_coefficient",
        "kume_2000_table3_sample_207_mgo_activity": "activity_coefficient",
        "kume_2000_table4_sample_306_mgo_activity": "activity_coefficient",
        "kume_2000_table4_sample_306_alo1_5_activity": "activity_coefficient",
        "kume_2000_table3_sample_207_metal_composition": "concentration_series",
        "kume_2000_table4_sample_306_metal_composition": "concentration_series",
    }
    assert {
        sample["observation_id"]: sample["observable"]
        for sample in extract["fidelity_samples"]
    } == expected_observables


def test_kume_experiment_temperatures_have_table_locators(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path, "kume-2000-cao-activities.yaml", write=False
    )
    expected = {
        "kume-2000-table1-1823k": (Decimal("1823"), "1", 562),
        "kume-2000-table1-1873k": (Decimal("1873"), "1", 562),
        "kume-2000-table2-1823k": (Decimal("1823"), "2", 563),
        "kume-2000-table3-1873k": (Decimal("1873"), "3", 564),
        "kume-2000-table4-1873k": (Decimal("1873"), "4", 565),
        "kume-2000-table4-rein-chipman-1873k": (Decimal("1873"), "4", 565),
    }
    seen = set()
    for experiment in result.experiments.values():
        local_id = experiment.experiment_id.rsplit("::", 1)[-1]
        if local_id not in expected:
            continue
        temperature, table, page = expected[local_id]
        condition = experiment.conditions["temperature_K"]
        assert condition.state.is_value
        assert condition.state.value == temperature
        assert condition.locator is not None
        assert str(condition.locator.table) == table
        assert condition.locator.page == page
        seen.add(local_id)

    assert seen == set(expected)


def test_kume_activity_compositions_map_to_parent_oxide_basis(tmp_path: Path) -> None:
    name = "kume-2000-cao-activities.yaml"
    result = _migrate_real_extract(tmp_path / "real", name)
    observations = {
        obs.observation_id.rsplit("::", 1)[-1]: obs
        for obs in result.observations.values()
    }

    table2 = observations["kume_2000_table2_sample_101"]
    assert table2.identity.composition is not None
    assert table2.identity.composition.is_value
    # Hand conversion: 0.085 mol AlO1.5 is 0.0425 mol Al2O3;
    # the renormalised total is 0.876 + 0.039 + 0.0425 = 0.9575.
    assert table2.identity.composition.value.as_map() == {
        "SiO2": Decimal("0.876") / Decimal("0.9575"),
        "CaO": Decimal("0.039") / Decimal("0.9575"),
        "Al2O3": Decimal("0.0425") / Decimal("0.9575"),
    }

    table4 = observations["kume_2000_table4_sample_301"]
    assert table4.identity.composition is not None
    assert table4.identity.composition.is_value
    raw_table4 = next(
        row
        for row in _extract_observations(name)
        if row.get("observation_id") == "kume_2000_table4_sample_301"
    )
    table4_mass = _initial_oxide_map_from_values(raw_table4["values"])
    assert table4_mass is not None
    assert table4_mass["Al2O3"] == Decimal("27.8")
    assert "AlO1.5" not in table4_mass

    # A chemically parseable but unsupported oxide must invalidate the whole
    # composition; mapping only the components we happen to recognise is lossy.
    from simulator.battery.migrate import _kume_formula_unit_oxide

    assert _kume_formula_unit_oxide("CuO") is None
    assert _kume_formula_unit_oxide("PbO") is None
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    extract["source_id"] = "fixture-source"
    raw_table2 = next(
        row
        for row in _extract_observations(name)
        if row.get("observation_id") == "kume_2000_table2_sample_101"
    )
    raw_table2["values"]["composition_mole_fraction"]["CuO"] = 0.001
    for block in extract["species"].values():
        block["observations"] = [
            raw_table2
            if row.get("observation_id") == "kume_2000_table2_sample_101"
            else row
            for row in block.get("observations", [])
        ]
    unknown_result = migrate(_write_min_tree(tmp_path / "unknown", extract), write=False)
    unknown_observation = next(
        obs
        for obs in unknown_result.observations.values()
        if obs.observation_id.endswith("::kume_2000_table2_sample_101")
    )
    assert unknown_observation.identity.composition is not None
    assert unknown_observation.identity.composition.is_unknown


def test_kume_tables_3_and_4_printed_compositions_and_activities_bind(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path / "real", "kume-2000-cao-activities.yaml"
    )
    observations = {
        obs.observation_id.rsplit("::", 1)[-1]: obs
        for obs in result.observations.values()
    }

    sio2_rows = [
        obs for obs in observations.values()
        if obs.observation_id.endswith("_sio2_activity")
    ]
    assert len(sio2_rows) == 104
    assert all(
        obs.identity.composition is not None
        and obs.identity.composition.is_value
        for obs in sio2_rows
    )
    for sample_id in (
        "kume_2000_table3_sample_207",
        "kume_2000_table4_sample_306",
    ):
        assert (
            observations[f"{sample_id}_sio2_activity"].identity.composition
            == observations[sample_id].identity.composition
        )

    mgo_rows = [
        obs for obs in observations.values()
        if obs.observation_id.endswith("_mgo_activity")
    ]
    alo_rows = [
        obs for obs in observations.values()
        if obs.observation_id.endswith("_alo1_5_activity")
    ]
    assert len(mgo_rows) == 45
    assert len(alo_rows) == 18

    table3_mgo = observations["kume_2000_table3_sample_207_mgo_activity"]
    assert table3_mgo.value.point == Decimal("0.103")
    assert (
        table3_mgo.identity.composition
        == observations["kume_2000_table3_sample_207"].identity.composition
    )
    table4_mgo = observations["kume_2000_table4_sample_306_mgo_activity"]
    table4_al = observations["kume_2000_table4_sample_306_alo1_5_activity"]
    assert table4_mgo.value.point == Decimal("0.362")
    assert table4_al.value.point == Decimal("0.0076")
    assert table4_al.identity.composition.value.as_map()["Al2O3"] > 0
    assert "AlO1.5" not in table4_al.identity.composition.value.as_map()


@pytest.mark.parametrize(
    ("composition_key", "observation_id"),
    [
        ("composition_mole_fraction", "kume_2000_table2_sample_101"),
        ("composition_mass_percent", "kume_2000_table4_sample_301"),
    ],
)
def test_kume_malformed_declared_composition_amount_makes_whole_composition_unknown(
    tmp_path: Path, composition_key: str, observation_id: str
) -> None:
    name = "kume-2000-cao-activities.yaml"
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    extract["source_id"] = "fixture-source"
    row = next(
        row
        for row in extract["species"]["CaO"]["observations"]
        if row.get("observation_id") == observation_id
    )
    composition = row["values"][composition_key]
    component = "CaO"
    assert component in composition and len(composition) > 2
    composition[component] = "not-a-number"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        item
        for item in result.observations.values()
        if item.observation_id.endswith(f"::{observation_id}")
    )
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    hard = result.validation.hard_issues if result.validation is not None else ()
    key_matches = [
        issue
        for issue in hard
        if issue.reason is RefusalReason.INVALID_SOURCE
        and composition_key in (issue.path or "")
        and "malformed declared amount" in (issue.detail or "")
    ]
    if composition_key == "composition_mole_fraction":
        assert len(key_matches) == 1
    else:
        assert key_matches == []


def _score_activity_composition_case(
    tmp_path: Path, *, malformed: bool, exploded: bool
):
    values = {
        "quantity": "activity",
        "activity": 0.2,
        "method_class": "measured_direct",
    }
    if malformed:
        values["composition_mol"] = {
            "SiO2": 0.6,
            "MgO": "not-a-number",
            "CaO": 0.4,
        }
    if exploded:
        values["points"] = [{"T_K": 1773.15, "activity": 0.2}]
    extract = _scalar_extract(
        quantity="activity",
        units="dimensionless",
        values=values,
        obs_type="activity_coefficient",
    )
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "experiment": "sample",
            "T_K": 1773.15,
            "standard_state": "Raoultian pure liquid MgO",
        }
    )
    extract["species"] = {"MgO": {"observations": [row]}}
    extract["experiments"] = [
        {
            "experiment_id": "sample",
            "sample": {
                "printed_composition": {
                    "state": {"tag": "value", "value": {"SiO2": 50, "MgO": 50}},
                    "locator": {"table": "1", "page": 1},
                }
            },
        }
    ]
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))
    assert ("::T=" in observation.observation_id) is exploded
    experiment = result.experiments[observation.experiment_id]
    prediction = predict_with_engine(
        Engine.OPENIMCC, observation, experiment=experiment
    )
    return observation, experiment, prediction


@pytest.mark.parametrize("exploded", [False, True], ids=["row", "exploded-child"])
def test_malformed_activity_composition_is_terminal_refusal(
    tmp_path: Path, exploded: bool
) -> None:
    observation, _experiment, prediction = _score_activity_composition_case(
        tmp_path, malformed=True, exploded=exploded
    )

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.INVALID_SOURCE
    assert prediction.refusal_detail["reason"] == RefusalReason.INVALID_SOURCE.value
    (gap,) = prediction.refusal_detail["gaps"]
    assert gap["waypoint"] == "normalized_composition"
    assert gap["reason"] == "unsupported_print_form"
    assert gap["missing"] == [
        f"observation[{observation.observation_id}].point_conditions.composition"
    ]


def test_activity_without_row_composition_uses_sample_numeric_pin(tmp_path: Path) -> None:
    _observation, _experiment, prediction = _score_activity_composition_case(
        tmp_path, malformed=False, exploded=False
    )

    assert prediction.value is not None
    # Was 0x1.a4079127a495dp-5 (0.0512731) under OpenIMCC 66ec4a3d. OpenIMCC
    # 2064476 (D066 v4) uses the measured liquid heat capacities of Richet,
    # Bottinga & Tequi (1984): SiO2(l) Cp 85.772 -> 81.37 J/mol/K. That shifts the
    # MgO-SiO2 association constants, so a(MgO) rises 0.157 % at 1773.15 K. At the
    # current pin, loading the previous D066 v3 pack returns the old value exactly.
    assert float(prediction.value).hex() == "0x1.a4b00bf72eb44p-5"
    assert prediction.refusal_reason is None
    assert prediction.requested_composition is not None
    assert prediction.requested_composition.is_value
    assert prediction.requested_composition.value.as_map() == {
        "SiO2": Decimal("0.40148624821939094"),
        "MgO": Decimal("0.5985137517806091"),
    }


def _score_initial_charge_composition_path(
    tmp_path: Path,
    *,
    path: str,
    invalid_kind: str | None,
    consumer: str = "melt",
    starting_wt_pct: dict[str, int] | None = None,
):
    starting_composition = (
        {"SiO2": 50, "MgO": 50}
        if starting_wt_pct is None
        else starting_wt_pct
    )
    if consumer == "vapour":
        quantity = "p_partial"
        units = "Pa"
        obs_type = "p_partial"
    elif path == "yield_series":
        quantity = "mass_loss_fraction"
        units = "percent"
        obs_type = "mass_loss"
    else:
        quantity = "activity"
        units = "dimensionless"
        obs_type = "activity_coefficient"
    values = {
        "quantity": quantity,
        "activity": 0.2,
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "composition_wt_pct": starting_composition,
    }
    values["composition_role"] = INITIAL_CHARGE_ONLY_PROXY_FLAG
    malformed_map = {
        "SiO2": "0.5",
        "MgO": "not-a-number",
        "CaO": "0.4",
    }
    valid_mole_map = {"SiO2": "0.5", "MgO": "0.5"}
    partial_map = {"SiO2": "0.5", "MgO": "0.4", "minor constituents": "0.1"}
    refused_wt_map = {"SiO2": 40, "MgO": 20}
    if path == "scalar":
        target = values
    else:
        point = (
            {"T_K": 1773.15, "mass_loss_pct": 20.0}
            if path == "yield_series"
            else {"T_K": 1773.15, "P": 1.0e-4}
            if consumer == "vapour"
            else {"T_K": 1773.15, "activity": 0.2}
        )
        container = "points" if path == "yield_series" else path
        values[container] = [point]
        target = point
    if invalid_kind == "malformed_amount":
        target["composition_mol"] = malformed_map
    elif invalid_kind == "partial_component":
        target["composition_mol"] = partial_map
    elif invalid_kind == "printed_wt_refusal":
        target["composition_wt_pct"] = refused_wt_map
    elif invalid_kind == "malformed_amount_with_wt_refusal":
        target["composition_mol"] = malformed_map
        target["composition_wt_pct"] = refused_wt_map
    elif invalid_kind == "valid_mole_with_wt_refusal":
        target["composition_mol"] = valid_mole_map
        target["composition_wt_pct"] = refused_wt_map
    elif invalid_kind == "unsupported_map":
        target["composition_wt_pct"] = {"SiO2": 50, "MgO": 40, "XxO": 10}
    extract = _scalar_extract(
        quantity=quantity,
        units=units,
        values=values,
        obs_type=obs_type,
    )
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "experiment": "sample",
            "T_K": 1773.15,
            "standard_state": "Raoultian pure liquid MgO",
        }
    )
    extract["species"] = {"MgO": {"observations": [row]}}
    experiment = {
        "experiment_id": "sample",
        "sample": {
            "printed_composition": {
                "state": {
                    "tag": "value",
                    "value": starting_composition,
                },
                "locator": {"table": "1", "page": 1},
            }
        },
    }
    if path == "yield_series" and consumer != "vapour":
        experiment["method"] = MethodToken.LANGMUIR_FREE_EVAPORATION.value
    extract["experiments"] = [experiment]
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observations = tuple(result.observations.values())
    assert len(observations) == 1, (path, invalid_kind, observations)
    observation = observations[0]
    validation = result.validation
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        benches=result.benches,
        hard_issues_by_observation=(
            validation.hard_issues_by_observation if validation is not None else {}
        ),
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        include_diagnostics=False,
    )
    return observation, tuple(
        residual
        for residual in residuals
        if residual.reference == observation.observation_id
    ), result


@pytest.mark.parametrize(
    "path",
    ["scalar", "points", "rows", "series", "yield_series", "tests"],
    ids=["scalar", "points", "rows", "series", "yield-series", "tests"],
)
@pytest.mark.parametrize(
    ("invalid_kind", "reason_fragment"),
    [
        ("malformed_amount", "malformed declared amount"),
        ("partial_component", "partial_composition"),
        ("printed_wt_refusal", "mass-percent composition"),
        ("malformed_amount_with_wt_refusal", "malformed declared amount"),
        ("valid_mole_with_wt_refusal", "mass-percent composition"),
        ("unsupported_map", "unsupported component"),
    ],
)
def test_initial_charge_proxy_classifies_invalid_inputs_across_all_containers(
    tmp_path: Path, path: str, invalid_kind: str, reason_fragment: str
) -> None:
    invalid, refused, result = _score_initial_charge_composition_path(
        tmp_path / "invalid", path=path, invalid_kind=invalid_kind
    )
    composition_states = [invalid.identity.composition]
    point_composition = (invalid.point_conditions or {}).get("composition")
    if isinstance(point_composition, Located):
        composition_states.append(point_composition.state)
    identity_composition = invalid.identity.composition
    assert identity_composition is not None and identity_composition.is_unknown, (
        path,
        invalid_kind,
        identity_composition,
    )
    assert reason_fragment in (identity_composition.reason or ""), (
        path,
        invalid_kind,
        identity_composition,
    )
    assert isinstance(point_composition, Located)
    assert point_composition.state.is_unknown, (path, invalid_kind, point_composition)
    assert reason_fragment in (point_composition.state.reason or ""), (
        path,
        invalid_kind,
        point_composition.state.reason,
    )
    assert all(
        state is None or not state.is_value for state in composition_states
    ), (path, invalid_kind, composition_states)
    experiment = result.experiments[invalid.experiment_id]
    for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
        prediction = predict_with_engine(engine, invalid, experiment=experiment)
        assert prediction.value is None, (path, invalid_kind, engine, prediction)
        assert prediction.refusal_reason is not None, (path, invalid_kind, engine)
    assert refused
    assert all(row.status is ResidualStatus.REFUSED for row in refused)
    assert all(row.numeric is None for row in refused)
    if path == "yield_series":
        # The area default gets past the apparatus gate. These fixtures still
        # have no usable initial composition, so the engine-input refusal wins.
        assert all(
            row.refusal is not None
            and row.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
            for row in refused
        )
    else:
        assert all(
            row.refusal is not None
            and row.refusal.reason is RefusalReason.INVALID_SOURCE
            for row in refused
        )


@pytest.mark.parametrize(
    "path",
    ["scalar", "points", "rows", "series", "tests"],
    ids=["scalar", "points", "rows", "series", "tests"],
)
@pytest.mark.parametrize(
    ("invalid_kind", "reason_fragment"),
    [
        ("malformed_amount", "malformed declared amount"),
        ("partial_component", "partial_composition"),
        ("printed_wt_refusal", "mass-percent composition"),
        ("malformed_amount_with_wt_refusal", "malformed declared amount"),
        ("valid_mole_with_wt_refusal", "mass-percent composition"),
        ("unsupported_map", "unsupported component"),
    ],
)
def test_invalid_run_composition_refuses_vapour_prediction(
    tmp_path: Path, path: str, invalid_kind: str, reason_fragment: str
) -> None:
    """Vapour reads identity first. An invalid run map must not predict."""

    invalid, refused, result = _score_initial_charge_composition_path(
        tmp_path / "vapour",
        path=path,
        invalid_kind=invalid_kind,
        consumer="vapour",
    )
    identity_composition = invalid.identity.composition
    assert identity_composition is not None and identity_composition.is_unknown
    assert reason_fragment in (identity_composition.reason or "")
    point_composition = (invalid.point_conditions or {}).get("composition")
    assert isinstance(point_composition, Located)
    assert point_composition.state.is_unknown
    assert reason_fragment in (point_composition.state.reason or "")
    experiment = result.experiments[invalid.experiment_id]
    for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
        prediction = predict_with_engine(engine, invalid, experiment=experiment)
        assert prediction.value is None
        assert prediction.refusal_reason is RefusalReason.INVALID_SOURCE
        assert prediction.refusal_detail["reason"] == point_composition.state.reason
        assert prediction.refusal_detail["consumer"] == "vapour"
    assert refused
    assert all(row.refusal is not None for row in refused)
    assert all(row.status is ResidualStatus.REFUSED and row.numeric is None for row in refused)


def _migrate_flat_run_columns(
    tmp_path: Path,
    point_columns: dict,
    *,
    depletion: tuple[str, ...] = (),
):
    from simulator.battery.input_provenance import PRINTED_STARTING_BULK

    values = {
        "quantity": "p_partial",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
        "composition_wt_pct": {"SiO2": 40, "MgO": 60},
        "points": [
            {
                "T_K": 1773.15,
                "P": 1.0e-4,
                **point_columns,
            }
        ],
    }
    if depletion:
        values["caption_depletion_columns"] = {
            "columns": list(depletion),
            "locator": {
                "page": 51,
                "pdf_page": 57,
                "note": "caption depletion, not the run composition",
            },
            "quote": "start-to-end depletion",
        }
    extract = _scalar_extract(
        quantity="p_partial",
        units="Pa",
        values=values,
        obs_type="p_partial",
    )
    row = extract["species"]["Na"]["observations"][0]
    row.update({"experiment": "sample", "T_K": 1773.15})
    extract["species"] = {"MgO": {"observations": [row]}}
    extract["experiments"] = [
        {
            "experiment_id": "sample",
            "sample": {
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": {"SiO2": 40, "MgO": 60},
                    },
                    "locator": {"table": "1", "page": 1},
                }
            },
        }
    ]
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))
    return observation, result, PRINTED_STARTING_BULK


def test_parent_flat_columns_are_a_declared_run_composition(tmp_path: Path) -> None:
    malformed, malformed_result, _provenance = _migrate_flat_run_columns(
        tmp_path / "malformed",
        {"SiO2_wt_pct": "17.0-16.7", "MgO_wt_pct": 50},
    )
    malformed_identity = malformed.identity.composition
    assert malformed_identity is not None and malformed_identity.is_unknown
    assert "malformed printed component amount" in (malformed_identity.reason or "")
    malformed_point = malformed.point_conditions["composition"]
    assert malformed_point.state.is_unknown
    assert "malformed printed component amount" in (malformed_point.state.reason or "")
    experiment = malformed_result.experiments[malformed.experiment_id]
    prediction = predict_with_engine(
        Engine.OPENIMCC, malformed, experiment=experiment
    )
    assert prediction.value is None

    valid, _valid_result, _provenance = _migrate_flat_run_columns(
        tmp_path / "valid",
        {"SiO2_wt_pct": 50, "MgO_wt_pct": 50},
    )
    charge_only, _charge_result, provenance = _migrate_flat_run_columns(
        tmp_path / "charge",
        {},
    )
    valid_identity = valid.identity.composition
    charge_identity = charge_only.identity.composition
    assert valid_identity is not None and valid_identity.is_value
    assert isinstance(valid_identity.value, Composition)
    assert valid_identity.value.proxy_flag is None
    assert valid_identity.value.input_provenance is None
    assert charge_identity is not None and charge_identity.is_value
    assert isinstance(charge_identity.value, Composition)
    assert charge_identity.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert charge_identity.value.input_provenance == provenance
    assert valid_identity.value.components != charge_identity.value.components


def test_caption_depletion_columns_keep_the_initial_charge_proxy(
    tmp_path: Path,
) -> None:
    observation, _result, provenance = _migrate_flat_run_columns(
        tmp_path,
        {"SiO2_wt_pct": "17.0-16.7", "MgO_wt_pct": "15.6-13.3"},
        depletion=("SiO2_wt_pct", "MgO_wt_pct"),
    )
    identity_composition = observation.identity.composition
    assert identity_composition is not None and identity_composition.is_value
    assert isinstance(identity_composition.value, Composition)
    assert identity_composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert identity_composition.value.input_provenance == provenance
    point_composition = observation.point_conditions["composition"]
    assert point_composition.state.is_value
    assert point_composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert point_composition.state.value.input_provenance == provenance


@pytest.mark.parametrize(
    "path",
    ["scalar", "points", "rows", "series", "yield_series", "tests"],
    ids=["scalar", "points", "rows", "series", "yield-series", "tests"],
)
def test_initial_charge_proxy_is_used_only_when_composition_is_not_printed(
    tmp_path: Path, path: str
) -> None:
    unprinted, scored, _result = _score_initial_charge_composition_path(
        tmp_path / "unprinted", path=path, invalid_kind=None
    )
    composition_states = [unprinted.identity.composition]
    point_composition = (unprinted.point_conditions or {}).get("composition")
    if isinstance(point_composition, Located):
        composition_states.append(point_composition.state)
    assert any(
        state is not None
        and state.is_value
        and isinstance(state.value, Composition)
        and state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        for state in composition_states
    ), (path, unprinted)
    assert scored, path
    assert all(
        row.refusal is None
        or row.refusal.reason is not RefusalReason.INVALID_SOURCE
        for row in scored
    ), (path, scored)


@pytest.mark.parametrize(
    ("charge_source", "invalid_kind"),
    [
        ("initial", "malformed_amount"),
        ("initial", "partial_component"),
        ("initial", "printed_wt_refusal"),
        ("initial", "malformed_amount_with_wt_refusal"),
        ("initial", "valid_mole_with_wt_refusal"),
        ("initial", "unsupported_map"),
        ("printed", "malformed_amount"),
        ("invalid", "malformed_amount"),
        ("invalid", "unsupported_map"),
        ("absent", "malformed_amount"),
        ("not_printed", None),
    ],
    ids=[
        "initial-malformed-amount",
        "initial-partial-component",
        "initial-printed-wt-refusal",
        "initial-malformed-plus-wt-refusal",
        "initial-valid-mole-plus-wt-refusal",
        "initial-unsupported-map",
        "printed-charge",
        "invalid-charge",
        "invalid-charge-with-invalid-run-echo",
        "absent-charge",
        "not-printed-proxy",
    ],
)
def test_migrated_point_run_composition_does_not_replace_kems_charge(
    tmp_path: Path, charge_source: str, invalid_kind: str | None
) -> None:
    from simulator.battery.consumer_inputs import collect_consumer_inputs
    from simulator.battery.generators import kems_case
    from simulator.battery.waypoints import GapReason, ReadinessStatus
    from tests.battery.test_bench_generators import complete_kems

    migrated, _refused, migrated_result = _score_initial_charge_composition_path(
        tmp_path / "migrated",
        path="points",
        invalid_kind=invalid_kind,
        consumer="vapour",
        starting_wt_pct={"MgO": 100},
    )
    migrated_point_composition = (migrated.point_conditions or {}).get("composition")
    assert isinstance(migrated_point_composition, Located)
    if invalid_kind is None:
        assert migrated.identity.composition is not None
        assert migrated.identity.composition.is_value
        assert migrated.identity.composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    else:
        assert migrated_point_composition.state.is_unknown

    base_experiment, bench, kems_observation = complete_kems()
    migrated_experiment = migrated_result.experiments[migrated.experiment_id]
    sample = replace(
        migrated_experiment.sample,
        mass_kg=base_experiment.sample.mass_kg,
        initial_composition=None,
        printed_composition=None,
    )
    if charge_source == "initial":
        sample = replace(
            sample,
            initial_composition=F.located(
                Composition(
                    "formula",
                    (("MgO", Decimal("1")),),
                    AmountBasis.MOL_INVENTORY,
                )
            ),
        )
    elif charge_source in {"printed", "not_printed"}:
        sample = replace(
            sample,
            printed_composition=F.located({"MgO": Decimal("100")}),
        )
    elif charge_source == "invalid":
        sample = replace(
            sample,
            printed_composition=F.located(
                {"MgO": Decimal("97"), "Unobtainium2O": Decimal("3")}
            ),
        )
    experiment = replace(base_experiment, sample=sample)
    observation = replace(
        migrated,
        observation_id=kems_observation.observation_id,
        experiment_id=experiment.experiment_id,
        point_conditions={
            **(migrated.point_conditions or {}),
            **(kems_observation.point_conditions or {}),
        },
    )
    identity_before = observation.identity.composition
    conditions_before = observation.point_conditions

    generated = kems_case(
        collect_consumer_inputs(experiment, bench, observation)
    )

    if charge_source in {"initial", "printed", "not_printed"}:
        assert generated.readiness.status is ReadinessStatus.READY
        assert generated.payload is not None
        assert generated.payload["oxide"]["formula"] == "MgO"
    elif charge_source == "invalid":
        assert generated.payload is None
        assert generated.readiness.status is ReadinessStatus.GAP
        assert any(
            gap.reason is GapReason.UNSUPPORTED_PRINT_FORM
            and any("Unobtainium2O" in path for path in gap.missing)
            for gap in generated.readiness.gaps
        )
    else:
        assert generated.payload is None
        assert generated.readiness.status is ReadinessStatus.GAP
        assert any(
            gap.waypoint == "charge_moles_by_species"
            and gap.reason is GapReason.MISSING_EVIDENCE
            for gap in generated.readiness.gaps
        )
    if charge_source == "not_printed":
        assert observation.identity.composition == identity_before
        assert observation.point_conditions == conditions_before


@pytest.mark.parametrize(
    "quantity",
    [
        Quantity.DELTA_FG,
        Quantity.ACTIVITY_COEFFICIENT_TEMPERATURE_FIT,
    ],
    ids=["tabulated-delta-fG", "rows-as-printed-fit"],
)
def test_initial_charge_proxy_leaves_not_applicable_composition_untouched(
    quantity: Quantity,
) -> None:
    not_applicable = State.not_applicable("quantity profile does not use composition")
    identity = fill_identity(quantity, None, composition=not_applicable)
    point_conditions = {
        "composition": Located(not_applicable),
    }
    updated_identity, updated_conditions, notices = (
        _initial_charge_only_composition_proxy(
            identity,
            point_conditions,
            (),
            role=INITIAL_CHARGE_ONLY_PROXY_FLAG,
            quantity=quantity,
            quantity_as_printed=None,
            locator=None,
            origin="not-applicable-composition",
            composition_refusal_reasons=("mass-percent composition refused",),
            malformed_composition_reason="malformed declared amount: invalid cell",
        )
    )
    assert updated_identity == identity
    assert updated_conditions == point_conditions
    assert notices == []
    assert updated_identity.composition is not None
    assert updated_identity.composition.is_not_applicable
    updated_point_composition = updated_conditions["composition"]
    assert updated_point_composition.state.is_not_applicable


def test_malformed_amount_does_not_replace_explicit_point_composition() -> None:
    reason = "malformed declared amount: invalid cell"
    composition = Composition(
        basis="printed_oxides",
        components=(("SiO2", Decimal("0.5")), ("MgO", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    composition_state = State.of(composition)
    identity = fill_identity(
        Quantity.ACTIVITY, None, composition=composition_state
    )
    point_conditions = {"composition": Located(composition_state)}

    updated_identity, updated_conditions, notices = (
        _initial_charge_only_composition_proxy(
            identity,
            point_conditions,
            (),
            role=None,
            quantity=Quantity.ACTIVITY,
            quantity_as_printed="activity",
            locator=None,
            origin="explicit-point-composition",
            malformed_composition_reason=reason,
            declared_composition_state=State.unknown(reason),
        )
    )

    assert updated_identity.composition == composition_state
    assert updated_conditions == point_conditions
    assert notices == []


def test_malformed_amount_does_not_replace_resolved_named_material_mixture() -> None:
    reason = "malformed declared amount: invalid cell"
    binding = _named_material_mixture_binding(
        {
            "basis": "printed_reactant_mass_percent",
            "amount_basis": "mass_percent",
            "components": [["Mg", "26"], ["JSC-1A", "74"]],
            "named_material_records": {"JSC-1A": "jsc1a"},
        },
        records={
            "jsc1a": (
                {"SiO2": Decimal("50"), "MgO": Decimal("50")},
                None,
            )
        },
        source_id="fixture-source",
    )
    assert binding is not None
    assert binding.located.state.is_value
    mixture_state = binding.located.state
    identity = fill_identity(Quantity.ACTIVITY, None, composition=mixture_state)
    point_conditions = {"composition": binding.located}

    updated_identity, updated_conditions, notices = (
        _initial_charge_only_composition_proxy(
            identity,
            point_conditions,
            (),
            role=None,
            quantity=Quantity.ACTIVITY,
            quantity_as_printed="activity",
            locator=None,
            origin="named-material-mixture",
            malformed_composition_reason=reason,
            declared_composition_state=State.unknown(reason),
        )
    )

    assert updated_identity.composition == mixture_state
    assert updated_conditions == point_conditions
    assert notices == []


def test_malformed_inherited_identity_composition_is_refused_without_parameter() -> None:
    reason = "malformed declared amount: inherited input"
    identity = fill_identity(
        Quantity.ACTIVITY, None, composition=State.unknown(reason)
    )

    updated_identity, updated_conditions, notices = (
        _initial_charge_only_composition_proxy(
            identity,
            None,
            (),
            role=None,
            quantity=Quantity.ACTIVITY,
            quantity_as_printed="activity",
            locator=None,
            origin="inherited-malformed-composition",
            malformed_composition_reason=None,
        )
    )

    assert updated_identity.composition is not None
    assert updated_identity.composition.is_unknown
    assert updated_identity.composition.reason == reason
    assert updated_conditions is not None
    assert updated_conditions["composition"].state.reason == reason
    assert notices == []


@pytest.mark.parametrize("printed_marker", ["<0.01", "tr."])
def test_kume_bound_and_trace_composition_amounts_are_typed_absence(
    tmp_path: Path, printed_marker: str
) -> None:
    name = "kume-2000-cao-activities.yaml"
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    extract["source_id"] = "fixture-source"
    observation_id = "kume_2000_table2_sample_101"
    row = next(
        row
        for row in extract["species"]["CaO"]["observations"]
        if row.get("observation_id") == observation_id
    )
    row["values"]["composition_mole_fraction"]["CaO"] = printed_marker

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        item
        for item in result.observations.values()
        if item.observation_id.endswith(f"::{observation_id}")
    )
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    hard = result.validation.hard_issues if result.validation is not None else ()
    assert not any(
        issue.reason is RefusalReason.INVALID_SOURCE
        and "composition_mole_fraction" in (issue.path or "")
        for issue in hard
    )


def test_kume_measured_reduced_activity_preserves_structured_derivation(
    tmp_path: Path,
) -> None:
    name = "kume-2000-cao-activities.yaml"
    result = _migrate_real_extract(tmp_path, name)
    observation_id = "kume_2000_table2_sample_101"
    observation = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith(f"::{observation_id}")
    )
    raw = next(
        row
        for row in _extract_observations(name)
        if row.get("observation_id") == observation_id
    )
    raw_derivation = raw["derivation"]

    assert observation.derivation is not None
    assert observation.derivation.relation == raw_derivation["relation"]
    assert observation.derivation.inputs == tuple(
        f"kume-2000-cao-activities::{item}"
        for item in raw_derivation["inputs"]
    )
    assert not any(
        entry.observation_id == observation.observation_id
        and entry.axes in (["derivation"], ["derived_from"])
        for entry in result.queue
    )


def test_kume_tables3_and4_derivation_evidence_fresh_migration_and_mutations(
    tmp_path: Path,
) -> None:
    name = "kume-2000-cao-activities.yaml"
    result = _migrate_real_extract(tmp_path / "fresh", name)
    assert len(result.observations) == 375
    assert result.validation is not None
    assert not result.validation.hard_issues

    table3_id = "kume_2000_table3_sample_207_mgo_activity"
    table4_id = "kume_2000_table4_sample_306_mgo_activity"
    table3 = next(
        obs for obs in result.observations.values()
        if obs.observation_id.endswith(f"::{table3_id}")
    )
    table4 = next(
        obs for obs in result.observations.values()
        if obs.observation_id.endswith(f"::{table4_id}")
    )
    assert table3.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
    assert table3.derivation is not None
    assert "exchange reaction (3) and Eq. (4)" in table3.derivation.relation
    assert table3.derivation.inputs == table3.derived_from
    assert table4.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
    assert table4.derivation is not None
    assert "exchange relation (Eqs. 1-6" in table4.derivation.relation
    assert table4.derivation.inputs == table4.derived_from

    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    extract["source_id"] = "fixture-source"
    rows = {
        row["observation_id"]: row
        for block in extract["species"].values()
        for row in block["observations"]
    }
    rows[table3_id].pop("derivation")
    mutated_table4 = rows[table4_id]
    mutated_table4.pop("derivation")
    mutated_table4["derived_from"] = ["missing-parent"]
    mutated = migrate(_write_min_tree(tmp_path / "mutated", extract), write=False)
    issues = {
        issue.path: issue.detail
        for issue in mutated.validation.hard_issues
    }
    assert issues[
        f"observation[fixture-source::{table3_id}].derivation"
    ] == "derived observation requires derivation"
    assert issues[
        f"observation[fixture-source::{table4_id}].derivation"
    ] == "derived observation requires derivation"


def test_unregistered_table_assets_are_referential_issues(
    tmp_path: Path,
) -> None:
    name = "kume-2000-cao-activities.yaml"
    extract = yaml.safe_load(
        (REPO_ROOT / "data" / "literature" / "extracts" / name).read_text(
            encoding="utf-8"
        )
    )
    extract["source_id"] = "fixture-source"
    observation_id = "kume_2000_table2_sample_101"
    unregistered_parent = "tables:fixture-source"
    unregistered_input = "tables:fixture-source/not-registered.csv"
    unregistered_placeholder = "unknown:unregistered-fixture"
    row = next(
        row
        for block in extract["species"].values()
        for row in block["observations"]
        if row.get("observation_id") == observation_id
    )
    row["values"]["method_class"] = "calculated"
    row["derived_from"] = [unregistered_parent]
    row["derivation"]["inputs"] = [unregistered_input, unregistered_placeholder]
    no_inputs_row = deepcopy(row)
    no_inputs_row["observation_id"] = f"{observation_id}_without_inputs"
    no_inputs_row["derivation"]["inputs"] = []
    next(
        block
        for block in extract["species"].values()
        if row in block["observations"]
    )["observations"].append(no_inputs_row)

    root = _write_min_tree(tmp_path, extract)
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index["sources"][0]["corpus"]["tables"] = {
        "exists": False,
        "path": "tables/fixture-source",
    }
    index_path.write_text(yaml.safe_dump(index, sort_keys=False), encoding="utf-8")
    result = migrate(root, write=False)
    observation = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith(f"::{observation_id}")
    )
    work = result.works[result.experiments[observation.experiment_id].work_id]
    registered_assets = {asset.asset_id for asset in work.source_files.files}
    assert "unknown:fixture-source" in registered_assets
    assert unregistered_placeholder not in registered_assets
    assert observation.derived_from == (unregistered_parent,)
    assert observation.derivation is not None
    assert observation.derivation.inputs == (
        unregistered_input,
        unregistered_placeholder,
    )
    assert observation.evidence.class_.is_unknown
    issues = [
        issue
        for issue in result.validation.hard_issues
        if issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
    ]
    assert {
        (issue.path.rsplit(".", 1)[-1], issue.detail)
        for issue in issues
    } >= {
        ("derived_from", f"derived_from {unregistered_parent!r} does not resolve"),
        (
            "inputs",
            f"derivation input {unregistered_input!r} does not resolve",
        ),
        (
            "inputs",
            f"derivation input {unregistered_placeholder!r} does not resolve",
        ),
    }
    assert any(
        issue.reason is RefusalReason.INVALID_SOURCE
        and issue.path.endswith(f"::{observation_id}_without_inputs.derivation")
        and issue.detail
        == (
            "invalid derivation annotation: Derivation.inputs is required unless "
            "raw_inputs is located not_printed"
        )
        for issue in result.validation.hard_issues
    )


def test_registered_table_asset_resolves_as_lineage(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    table_asset = "tables:fixture-source"
    row["values"]["method_class"] = "measured_reduced"
    row["derived_from"] = [table_asset]
    row["derivation"] = {
        "relation": "author_mass_balance_reduction",
        "inputs": [table_asset],
        "output_unit": "Pa",
    }
    root = _write_min_tree(tmp_path, extract)
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index["sources"][0]["corpus"]["tables"] = {
        "exists": True,
        "path": "tables/fixture-source",
    }
    index_path.write_text(yaml.safe_dump(index, sort_keys=False), encoding="utf-8")

    result = migrate(root, write=False)

    observation = next(iter(result.observations.values()))
    work = result.works[result.experiments[observation.experiment_id].work_id]
    assert table_asset in {asset.asset_id for asset in work.source_files.files}
    assert observation.derived_from == (table_asset,)
    assert observation.derivation is not None
    assert observation.derivation.inputs == (table_asset,)
    assert not any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
        and table_asset in issue.detail
        for issue in result.validation.hard_issues
    )


def test_registered_unknown_placeholder_resolves_as_lineage(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    placeholder_asset = "unknown:fixture-source"
    row["values"]["method_class"] = "measured_reduced"
    row["derived_from"] = [placeholder_asset]
    row["derivation"] = {
        "relation": "author_mass_balance_reduction",
        "inputs": [placeholder_asset],
        "output_unit": "Pa",
    }
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(iter(result.observations.values()))
    work = result.works[result.experiments[observation.experiment_id].work_id]
    assert placeholder_asset in {asset.asset_id for asset in work.source_files.files}
    assert observation.derived_from == (placeholder_asset,)
    assert observation.derivation is not None
    assert observation.derivation.inputs == (placeholder_asset,)
    lineage_paths = {
        f"observation[{observation.observation_id}].derived_from",
        f"observation[{observation.observation_id}].derivation.inputs",
    }
    assert not any(
        issue.path in lineage_paths
        and issue.reason
        in {RefusalReason.CONDITIONAL_FIELD, RefusalReason.REFERENTIAL_INTEGRITY}
        for issue in result.validation.hard_issues
    )


def test_measured_reduced_derivation_printed_input_is_kept_and_flagged(
    tmp_path: Path,
) -> None:
    """b-979: printed derivation inputs are not stored as pointers.

    The derivation stays. Each printed input is a conditional_field and a
    queue entry carrying the same verbatim text. referential_integrity
    stays clear, including on validate_corpus of the stored rows.
    """

    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    raw = extract["species"]["Na"]["observations"][0]
    raw["values"]["method_class"] = "measured_reduced"
    raw["values"]["derivation"] = {
        "relation": "calculated from measured quantities",
        "inputs": [
            "Table 2 DSC Cp points",
            "Table 3 drop-calorimetric heat contents",
        ],
        "output_unit": "atm",
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=True)
    observation = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.startswith("fixture-source::na_psat::T=1200.0")
    )
    assert observation.derived_from is None
    assert observation.derivation is not None
    assert observation.derivation.inputs == ()
    assert observation.locator
    for printed in (
        "Table 2 DSC Cp points",
        "Table 3 drop-calorimetric heat contents",
    ):
        _assert_printed_lineage_flagged(result, printed, "derivation.inputs")
    report = validate_corpus(
        result.works, result.experiments, result.observations, residuals=None
    )
    assert not any(
        issue.reason is RefusalReason.REFERENTIAL_INTEGRITY for issue in report.hard_issues
    )


def test_kume_measured_reduced_activity_without_derivation_stays_queued(
    tmp_path: Path,
) -> None:
    name = "kume-2000-cao-activities.yaml"
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    extract["source_id"] = "fixture-source"
    observation_id = "kume_2000_table2_sample_101"
    for block in extract["species"].values():
        for row in block.get("observations", []):
            if row.get("observation_id") == observation_id:
                row.pop("derivation")

    root = _write_min_tree(tmp_path, extract)
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index["sources"][0]["corpus"]["tables"] = {
        "exists": True,
        "path": "tables/fixture-source",
    }
    index_path.write_text(yaml.safe_dump(index, sort_keys=False), encoding="utf-8")
    result = migrate(root, write=False)
    observation = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith(f"::{observation_id}")
    )
    assert observation.derivation is None
    derivation_queue = [
        entry
        for entry in result.queue
        if entry.observation_id == observation.observation_id
        and entry.axes == ["derivation"]
    ]
    assert len(derivation_queue) == 1
    assert derivation_queue[0].why == (
        "derived evidence class with unstated derivation; queued for page-grounding"
    )


def test_l05g1a_table_qualifier_leaves_reference_state_unknown(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="activity_vapor_reference_eq7",
        units="dimensionless",
        values={
            "quantity": "activity_vapor_reference_eq7",
            "activity": 0.12,
            "method_class": "measured_direct",
        },
        obs_type="activity_coefficient",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.ACTIVITY
    assert obs.value.kind is ValueKind.POINT
    assert obs.identity.reference_state is not None
    assert obs.identity.reference_state.is_unknown
    assert "vapor_reference_eq7" in (obs.identity.reference_state.reason or "")
    assert any("reference_state" in (e.axes or ()) for e in result.queue)


def test_l05g1a_does_not_cross_condensation_or_log_pressure() -> None:
    state, reason = map_quantity(
        None, {"quantity": "condensation_coefficient", "activity": 0.2}
    )
    assert not state.is_value
    state, reason = map_quantity(
        None,
        {"quantity": "log10_Psat_over_P0", "table_kJ_mol": 316.034, "activity": 1},
    )
    assert not state.is_value
    assert "unsupported" in (reason or "")


def test_l02_value_k_lifts_transition_temperature(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="K",
        values={
            "property_kind": "melting_point",
            "value_K": 370.96,
            "phase_from": "solid",
            "phase_to": "liquid",
            "pressure_basis": "near 1 atm",
            "method_class": "compilation_calculated_table",
        },
        obs_type="transition_point",
    )
    extract["species"]["Na"]["observations"][0]["observation_id"] = "Na_melting_point"
    boil = yaml.safe_load(yaml.safe_dump(extract["species"]["Na"]["observations"][0]))
    boil["observation_id"] = "Na_normal_boiling_point"
    boil["values"] = {
        "property_kind": "normal_boiling_point",
        "value_K": 1156.0,
        "pressure_basis_Pa": 101325,
        "method_class": "compilation_calculated_table",
    }
    extract["species"]["Na"]["observations"].append(boil)
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    melt = result.observations["fixture-source::Na_melting_point"]
    assert quantity_token(melt.identity) is Quantity.TRANSITION_TEMPERATURE
    assert melt.value.kind is ValueKind.POINT
    assert melt.value.point == as_decimal("370.96")
    assert melt.identity.subtype.is_value and melt.identity.subtype.value == "melting_point"
    assert melt.identity.temperature_K is None or melt.identity.temperature_K.is_not_applicable
    assert melt.identity.total_pressure_Pa.is_unknown
    assert any(
        e.observation_id == melt.observation_id and "total_pressure_Pa" in (e.axes or ())
        for e in result.queue
    )
    nbp = result.observations["fixture-source::Na_normal_boiling_point"]
    assert nbp.value.kind is ValueKind.POINT
    assert nbp.value.point == as_decimal("1156.0")
    assert nbp.identity.subtype.value == "normal_boiling_point"
    assert nbp.identity.total_pressure_Pa.is_value
    assert nbp.identity.total_pressure_Pa.value == as_decimal("101325")


def test_gornerup_liquidus_rows_preserve_printed_temperature_and_composition(
    tmp_path: Path,
) -> None:
    filename = "gornerup-1996-cao-corner-liquidus.yaml"
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts" / filename).read_text(
            encoding="utf-8"
        )
    )
    printed_row = source["species"]["CaO"]["observations"][0]
    printed_values = printed_row["values"]
    printed_composition = {
        key: as_decimal(value)
        for key, value in printed_values["composition_mass_percent"].items()
    }
    assert printed_values["property_kind"] == "liquidus"
    assert printed_values["points"][0]["T_C"] == 1600
    assert printed_composition == {
        "Al2O3": as_decimal("35.3"),
        "CaO": as_decimal("59.8"),
        "SiO2": as_decimal("4.9"),
    }

    result = _migrate_real_extract(
        tmp_path, filename, use_repository_index_row=True
    )
    liquidus_rows = [
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.TRANSITION_TEMPERATURE
        and observation.identity.subtype.is_value
        and observation.identity.subtype.value == "liquidus"
    ]
    assert len(liquidus_rows) == 39
    assert result.validation is not None
    assert not result.validation.hard_issues

    observation = next(
        observation
        for observation in liquidus_rows
        if observation.observation_id.split("::")[-2]
        == "gornerup_1996_t1_exp_3_4"
    )
    assert observation.value.kind is ValueKind.POINT
    assert observation.value.point == as_decimal("1873.15")
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value
    assert observation.identity.composition.value == wt_pct_to_mole_fraction(
        printed_composition
    )


def test_l05g0_rows_list_alone_does_not_name_delta_fg() -> None:
    state, reason = compilation_quantity_from_record(
        {"record_kind": "atomic_weight", "rows": [{"atomic_weight": {"value": 227}}]}
    )
    assert not state.is_value
    assert reason == "printed compilation columns are not mapped to a closed quantity"
    state, reason = compilation_quantity_from_record(
        {
            "table_kind": "high_temperature",
            "rows": [{"temperature": {"value": 1100}, "delta_f_G": {"value": -100.0}}],
        }
    )
    assert state.is_value and state.value is Quantity.DELTA_FG


def test_g1_formation_enthalpy_maps_to_delta_fh_quantity() -> None:
    """Printed ATcT / NASA-Glenn formation enthalpy is Quantity.DELTA_FH."""
    atct = {
        "record_id": "atct-fixture",
        "formula": "H2",
        "phase": "g",
        "formation_enthalpy_298_15_K_as_published": "0",
        "units_as_published": "kJ/mol",
    }
    state, reason = compilation_quantity_from_record(atct)
    assert state.is_value and state.value is Quantity.DELTA_FH and reason is None
    sel = select_declared_source(state, None, atct)
    assert sel.amount == as_decimal("0")
    assert sel.value.kind is ValueKind.POINT
    assert sel.field_name == "formation_enthalpy_298_15_K_as_published"
    named = select_declared_source(
        Quantity.DELTA_FH,
        None,
        {"delta_h": "94", "units": {"delta_h": "kcal/mol"}},
    )
    assert named.value.kind is ValueKind.POINT
    assert named.amount == as_decimal("393.296")
    assert named.unit_trail == "thermochemical_kcal_to_kJ_exact"

    nasa = {
        "record_id": "NG-fixture",
        "formula": "CO2",
        "phase": "gas",
        "delta_f_H_298_15": {
            "as_published": "-393510.000",
            "value": -393510.0,
            "units_as_published": "J/mol",
        },
        "intervals": [{"range_as_published": "200 1000"}],
    }
    state, reason = compilation_quantity_from_record(nasa)
    assert state.is_value and state.value is Quantity.DELTA_FH and reason is None
    sel = select_declared_source(state, None, nasa)
    assert sel.amount == as_decimal("-393.51")
    assert sel.value.kind is ValueKind.POINT
    assert sel.field_name == "delta_f_H_298_15"


def test_thermochemical_calorie_to_kilojoule_conversion_is_independently_pinned(
) -> None:
    # 1000 thermochemical cal/mol = 4184 J/mol = 4.184 kJ/mol.
    named = select_declared_source(
        Quantity.DELTA_FH,
        None,
        {"delta_h": "1000", "units": {"delta_h": "cal/mol"}},
    )
    assert named.value.kind is ValueKind.POINT
    assert named.amount == as_decimal("4.184")
    assert named.unit_trail == "thermochemical_cal_to_kJ_exact"


def test_calorie_conventions_remain_distinct_and_unknown_variants_refuse() -> None:
    from simulator.battery.migrate import (
        CALORIE_15_C_J,
        INTERNATIONAL_TABLE_CALORIE_J,
        THERMOCHEMICAL_CALORIE_J,
    )

    assert THERMOCHEMICAL_CALORIE_J == Decimal("4.184")
    assert CALORIE_15_C_J == Decimal("4.1855")
    assert INTERNATIONAL_TABLE_CALORIE_J == Decimal("4.1868")

    cal15_energy = _convert_compilation_amount(
        Decimal("2"), Quantity.H_MINUS_H298, "cal.15 mole−1"
    )
    assert cal15_energy == (Decimal("0.0083710"), "calorie_15C_to_kJ_exact")
    cal15_cp = _convert_compilation_amount(
        Decimal("2"), Quantity.CP, "cal.15 mole−1 °C−1"
    )
    assert cal15_cp == (Decimal("8.3710"), "calorie_15C_to_J_exact")
    cal15_cp_kelvin = _convert_compilation_amount(
        Decimal("2"), Quantity.CP, "cal.15 mole−1 K−1"
    )
    assert cal15_cp_kelvin == cal15_cp

    assert _convert_compilation_amount(
        Decimal("1"), Quantity.CP, "cal/mol/K"
    ) == (Decimal("4.184"), "thermochemical_calorie_to_J_exact")
    assert _convert_compilation_amount(
        Decimal("1"), Quantity.ENTROPY_OF_FUSION, "J/(mol K)"
    ) == (Decimal("1"), "identity:J_per_mol_K")
    assert _convert_compilation_amount(
        Decimal("1"), Quantity.H_MINUS_H298, "cal_IT/mol"
    ) == (Decimal("0.0041868"), "international_table_calorie_to_kJ_exact")
    assert _convert_compilation_amount(
        Decimal("1"), Quantity.H_MINUS_H298, "cal.16 mole−1"
    ) is None
    assert _convert_compilation_amount(
        Decimal("448.8"), Quantity.H_MINUS_H298, "kJ mol−1 CaSiO3"
    ) == (Decimal("448.8"), "identity:kJ_per_mol")
    assert _convert_compilation_amount(
        Decimal("0.14985"), Quantity.CP, "kJ mol−1 K−1 CaSiO3"
    ) == (Decimal("149.85000"), "kJ_to_J_exact")
    unknown = select_declared_source(
        Quantity.H_MINUS_H298,
        None,
        {
            "enthalpy_increment": "1",
            "units": {"enthalpy_increment": "cal.16 mole−1"},
        },
    )
    assert unknown.value.kind is ValueKind.UNAVAILABLE
    assert unknown.value.unavailable_reason == (
        "unsupported printed unit for enthalpy_increment"
    )


def test_g1_delta_fh_migrate_refuses_blank_units_and_admits_declared_point(
    tmp_path: Path,
) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, "atct", "atct-1.222-0001.json")
    _copy_compilation_record(root, "nasa-glenn", "NG-0467.json")
    result = migrate(root, write=False)

    atct_obs = [
        obs
        for oid, obs in result.observations.items()
        if "atct-1.222-0001" in oid
    ]
    assert atct_obs
    assert all(quantity_token(obs.identity) is Quantity.DELTA_FH for obs in atct_obs)
    assert all(obs.value.kind is ValueKind.UNAVAILABLE for obs in atct_obs)
    assert any(
        "missing printed unit" in (entry.why or "")
        for entry in result.queue
        if "atct-1.222-0001" in (entry.observation_id or "")
    )

    ng_obs = [
        obs
        for oid, obs in result.observations.items()
        if "NG-0467" in oid
    ]
    assert ng_obs
    assert all(quantity_token(obs.identity) is Quantity.DELTA_FH for obs in ng_obs)
    assert all(obs.value.kind is ValueKind.POINT for obs in ng_obs)
    assert all(obs.value.point == as_decimal("-103.772885") for obs in ng_obs)
    assert all(
        obs.derivation is not None
        and obs.derivation.relation == "J_to_kJ_exact"
        for obs in ng_obs
    )

    for entry in result.queue:
        assert "not a v2.1 Quantity token" not in (entry.why or "")


def test_g1_scalar_units_guard_mutation_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    from simulator.battery import migrate as migrate_mod

    payload = {
        "formation_enthalpy_298_15_K_as_published": "12.5",
        "units_as_published": "kJ/mol",
    }
    live = select_declared_source(Quantity.DELTA_FH, None, payload)
    assert live.value.kind is ValueKind.POINT
    monkeypatch.setattr(
        migrate_mod,
        "_printed_unit_for_field",
        lambda _payload, _key: None,
    )
    mutant = select_declared_source(Quantity.DELTA_FH, None, payload)
    assert mutant.value.kind is ValueKind.UNAVAILABLE


def test_g1_delta_h_named_field_mutation_proof() -> None:
    from simulator.battery import migrate as migrate_mod

    payload = {"delta_h": "94", "units": {"delta_h": "kcal/mol"}}
    live = select_declared_source(Quantity.DELTA_FH, None, payload)
    assert live.amount == as_decimal("393.296")

    saved = migrate_mod.QUANTITY_SOURCE_FIELDS[Quantity.DELTA_FH]
    migrate_mod.QUANTITY_SOURCE_FIELDS[Quantity.DELTA_FH] = tuple(
        key for key in saved if key != "delta_h"
    )
    try:
        mutant = select_declared_source(Quantity.DELTA_FH, None, payload)
    finally:
        migrate_mod.QUANTITY_SOURCE_FIELDS[Quantity.DELTA_FH] = saved
    assert mutant.value.kind is ValueKind.UNAVAILABLE
    assert "no mapped delta_fH field" in (mutant.value.unavailable_reason or "")


def test_g1_delta_fh_mapping_mutation_proof() -> None:
    """Removing formation-enthalpy cell maps restores the pre-fix unknown reason."""
    from simulator.battery import migrate as migrate_mod

    doc = {
        "record_id": "atct-mut",
        "formation_enthalpy_298_15_K_as_published": "12.5",
    }
    live, live_reason = compilation_quantity_from_record(doc)
    assert live.is_value and live.value is Quantity.DELTA_FH and live_reason is None

    saved = dict(migrate_mod._COMPILATION_CELL_QUANTITY)
    try:
        for key in (
            "formation_enthalpy_298_15_K_as_published",
            "delta_f_H_298_15",
            "delta_f_H",
            "delta_fH",
            "deltafH",
            "formation_enthalpy",
        ):
            migrate_mod._COMPILATION_CELL_QUANTITY.pop(key, None)
        mutant, mutant_reason = compilation_quantity_from_record(doc)
        assert not mutant.is_value
        assert mutant_reason == "printed compilation columns are not mapped to a closed quantity"
    finally:
        migrate_mod._COMPILATION_CELL_QUANTITY.clear()
        migrate_mod._COMPILATION_CELL_QUANTITY.update(saved)

    restored, restored_reason = compilation_quantity_from_record(doc)
    assert restored.is_value and restored.value is Quantity.DELTA_FH and restored_reason is None


def test_registry_extracts_migrate_and_load_typed_observations(tmp_path: Path) -> None:
    names = (
        "jaggi-2021-mercury-atmosphere.yaml",
        "ta-shirai-2000-lpsc.yaml",
        "thomas-wood-2021-chlorine-silicate-melts.yaml",
        "ueshima-1982-fe-mo-thermal.yaml",
        "ta-mendybaev-2002-lpsc.yaml",
        "ta-mendybaev-2020-lpsc.yaml",
        "lpsc-2024-bennu-pyrolysis-vandam.yaml",
    )
    root = _write_min_tree(tmp_path)
    for name in names:
        _copy_extract(root, name)

    result = migrate(root, write=True)
    assert not result.registry_issues
    for name in names:
        source_id = name.removesuffix(".yaml")
        assert any(obs.source_id == source_id for obs in result.observations.values())

    experiments = result.experiments
    shirai_work_id = "c31f435ac3571abcf67819bf20c1353e15212bf08549e6c62bc389b6c5667bbf"
    canonical_experiment_ids = {
        f"{shirai_work_id}::experiment::{experiment_id}"
        for experiment_id in (
            "shirai-fig1a-1300-pO2-1e-8",
            "shirai-fig1a-1300-pO2-1e-9",
            "shirai-fig1a-1300-pO2-1e-10",
            "shirai-fig1b-1400-pO2-1e-8",
            "shirai-fig1b-1400-pO2-1e-9",
            "shirai-fig1b-1400-pO2-1e-10",
            "shirai-flow-check-1400-pO2-1e-9",
        )
    }
    canonical_experiment_ids.update(
        {
            "10.1016/j.gca.2020.11.018::experiment::table2_anhydrous_chlorine_series",
            "10.2355/tetsutohagane1955.68.16_2569::experiment::femo-kems-series",
            "10.2355/tetsutohagane1955.68.16_2569::experiment::pure-metal-calibration-series",
            "902510908415be31627b6455b1c2e313e9b13235dd467f9309dc5d4f7cc8425d::experiment::b133-vacuum-1800C-loop-series",
            "7ec3fe9fa2b6061b03cb4605140886a7244d4b260743cae7b2f7fc6336d49fe0::experiment::sio2-langmuir-ir-loop-1800C",
            "8b79bdb9022f5df4da0a30d1c4bc731d1e2bf5895fbebf188091571818833877::experiment::standard-pyrolysis-600C",
        }
    )
    assert canonical_experiment_ids <= set(experiments)

    shirai = experiments[
        f"{shirai_work_id}::experiment::shirai-fig1a-1300-pO2-1e-8"
    ]
    assert shirai.fO2_control is not None
    assert shirai.fO2_control.channel.is_value
    assert shirai.fO2_control.channel.value is FO2Channel.GAS_MIX

    ueshima = experiments[
        "10.2355/tetsutohagane1955.68.16_2569::experiment::femo-kems-series"
    ]
    assert ueshima.thermal_schedule is not None
    assert ueshima.thermal_schedule.setpoints_and_holds
    temperature = ueshima.thermal_schedule.setpoints_and_holds[0].temperature_K
    assert temperature.state.is_value
    assert temperature.state.value.kind is ValueKind.INTERVAL

    # Table 2 prints no operating pressure. The extract records that as
    # point_conditions.total_pressure_Pa unknown/not_published, and the
    # identity must carry that state rather than a contradictory absence claim.
    standards = (
        "ueshima-1982-fe-mo-thermal::ueshima_1982_table2_fe_a4_standard",
        "ueshima-1982-fe-mo-thermal::ueshima_1982_table2_fe_melting_standard",
        "ueshima-1982-fe-mo-thermal::ueshima_1982_table2_pd_melting_standard",
    )
    for oid in standards:
        pressure = result.observations[oid].identity.total_pressure_Pa
        assert pressure is not None and pressure.is_unknown
        assert pressure.reason == "not_published"
        assert pressure.value is None
        assert not any(
            entry.observation_id == oid
            and entry.why == "source does not state a numeric total_pressure_Pa"
            for entry in result.queue
        )
    table4 = [
        obs
        for obs in result.observations.values()
        if obs.observation_id.startswith(
            "ueshima-1982-fe-mo-thermal::ueshima_1982_table4_thermal_analysis"
        )
    ]
    assert table4
    assert all(
        obs.identity.total_pressure_Pa is not None
        and obs.identity.total_pressure_Pa.is_unknown
        and obs.identity.total_pressure_Pa.reason
        == "source does not state a numeric total_pressure_Pa"
        for obs in table4
    )

    works, loaded_experiments, loaded_observations = load_migrated_store(root)
    assert works and loaded_experiments and loaded_observations
    assert any(
        obs.source_id == "ueshima-1982-fe-mo-thermal"
        for obs in loaded_observations.values()
    )
    for oid in standards:
        loaded = loaded_observations[oid].identity.total_pressure_Pa
        assert loaded is not None and loaded.is_unknown
        assert loaded.reason == "not_published"
    assert (
        "10.2355/tetsutohagane1955.68.16_2569::experiment::femo-kems-series"
        in loaded_experiments
    )
    assert (
        "10.2355/tetsutohagane1955.68.16_2569::experiment::pure-metal-calibration-series"
        in loaded_experiments
    )


def test_registry_tagged_condition_mutation_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    from simulator.battery import migrate as migrate_mod
    from simulator.battery.migrate import experiment_from_plain

    raw = yaml.safe_load(
        (
            REPO_ROOT
            / "data/literature/extracts/ueshima-1982-fe-mo-thermal.yaml"
        ).read_text(encoding="utf-8")
    )["experiments"][0]
    raw = dict(raw)
    raw["conditions"] = {
        "temperature_K": raw["thermal_schedule"]["setpoints_and_holds"][0][
            "temperature_K"
        ]
    }
    raw["method"] = "knudsen_effusion"
    live = experiment_from_plain(raw)
    assert live.conditions["temperature_K"].state.value.kind is ValueKind.INTERVAL

    monkeypatch.setattr(migrate_mod, "_condition_value_from_plain", as_decimal)
    mutant = experiment_from_plain(raw)
    assert mutant.conditions["temperature_K"].state.is_unknown


def test_heck_inferred_pressure_survives_registry_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery import migrate as migrate_mod

    root = _write_min_tree(tmp_path)
    _copy_extract(root, "kems-140-heck-2025.yaml")
    result = migrate(root, write=True)
    experiment = next(
        exp
        for eid, exp in result.experiments.items()
        if eid.endswith("::experiment::open-furnace-mvce-degassing-series")
    )
    pressure = experiment.pressure_environment.total_pressure_Pa
    assert pressure.inference is not None
    assert pressure.inference.relation == "extract_inference"
    assert "inferred=true" in pressure.inference.inputs
    assert any("not printed" in item for item in pressure.inference.inputs)

    saved = migrate_mod._inferred_derivation_from_plain
    monkeypatch.setattr(
        migrate_mod,
        "_inferred_derivation_from_plain",
        lambda _payload: None,
    )
    mutated = migrate_mod._pressure_env_from_plain(
        yaml.safe_load(
            """
            total_pressure_Pa:
              state: {tag: value, value: {kind: point, point: '101325'}}
              inferred: true
            sweep_gas: {state: {tag: not_applicable, reason: not_published}}
            regime:
              regime_class: {tag: unknown, reason: not_published}
            """
        )
    )
    monkeypatch.setattr(migrate_mod, "_inferred_derivation_from_plain", saved)
    assert mutated.total_pressure_Pa.inference is None


def test_g5_compilation_column_series_maps_pankratz_and_kelley() -> None:
    """Multi-column Cp/S/H/ΔHf/ΔGf censuses explode to one series per Quantity."""
    pankratz = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/pankratz-1984-usbm-b677/records/table-1447.json"
        ).read_text(encoding="utf-8")
    )
    series = compilation_column_series_from_record(pankratz)
    quantities = [item.quantity for item in series]
    assert quantities == [
        Quantity.CP,
        Quantity.S,
        Quantity.H_MINUS_H298,
        Quantity.DELTA_FH,
        Quantity.DELTA_FG,
    ]
    assert all(item.value.kind is ValueKind.SERIES for item in series)
    assert all(len(item.value.series or ()) == 4 for item in series)
    # Never first-numeric-cell: T column stays out of the emitted quantities.
    assert Quantity.TRANSITION_TEMPERATURE not in quantities
    cp = next(item for item in series if item.quantity is Quantity.CP)
    assert cp.value.series[0] == (as_decimal("298"), as_decimal("317.984"))

    kelley = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/kelley-king-1961-usbm-b592/records/table-006-0007.json"
        ).read_text(encoding="utf-8")
    )
    k_series = compilation_column_series_from_record(kelley)
    k_by_key = {item.series_key: item for item in k_series}
    assert "cp_temperature_grid" in k_by_key
    assert k_by_key["cp_temperature_grid"].quantity is Quantity.CP
    assert k_by_key["cp_temperature_grid"].value.kind is ValueKind.SERIES
    assert len(k_by_key["cp_temperature_grid"].value.series or ()) == 7
    assert k_by_key["entropy_third_law"].quantity is Quantity.S
    assert k_by_key["entropy_third_law"].value.kind is ValueKind.POINT
    assert k_by_key["entropy_third_law"].value.point == as_decimal("111.21072")
    assert k_by_key["entropy_recommended"].value.point == as_decimal("111.21072")


@pytest.mark.parametrize(
    ("formula", "printed_phase", "expected_formula", "expected_phase"),
    (
        ("AlCl3(c)", "(c)", "AlCl3", Phase.CR),
        ("Ni(g)", "(g)", "Ni", Phase.G),
        ("Na(l)", "(l)", "Na", Phase.L),
        ("H2O(aq)", "(aq)", "H2O(aq)", None),
        ("AlCl3(c)", "(l)", "AlCl3(c)", None),
    ),
)
def test_kelley_king_phase_suffix_is_separated_using_closed_map(
    formula: str,
    printed_phase: str,
    expected_formula: str,
    expected_phase: Phase | None,
) -> None:
    normalized, phase = _kelley_king_formula_phase_suffix(formula, printed_phase)
    assert normalized == expected_formula
    if expected_phase is None:
        assert phase is None
    else:
        assert phase is not None and phase.is_value and phase.value is expected_phase


def test_kelley_king_phase_suffix_reaches_migrated_species(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(
        root, "kelley-king-1961-usbm-b592", "table-006-0007.json"
    )
    result = migrate(root, write=False)
    rows = [
        observation
        for observation in result.observations.values()
        if "table-006-0007" in observation.observation_id
    ]
    assert rows
    assert {quantity_token(row.identity) for row in rows} == {
        None,
        Quantity.CP,
        Quantity.S,
    }
    assert all(row.identity.species.formula == "AlCl3" for row in rows)
    assert all(
        row.identity.species.phase.is_value
        and row.identity.species.phase.value is Phase.CR
        for row in rows
    )


def test_pankratz_source_units_convert_and_missing_units_refuse() -> None:
    page = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/pankratz-1987-usbm-b689/records/page-0003.json"
        ).read_text(encoding="utf-8")
    )
    by_quantity = {
        item.quantity: item.value.series[0][1]
        for item in compilation_column_series_from_record(page)
    }
    assert by_quantity[Quantity.CP] == as_decimal("35.9824")
    assert by_quantity[Quantity.DELTA_FH] == as_decimal("393.296")
    trails = {
        item.quantity: item.unit_trail
        for item in compilation_column_series_from_record(page)
    }
    assert trails[Quantity.CP] == "thermochemical_calorie_to_J_exact"
    assert trails[Quantity.DELTA_FH] == "thermochemical_kcal_to_kJ_exact"

    for record in ("table-0001.json", "table-0002.json"):
        doc = json.loads(
            (
                REPO_ROOT
                / "data/literature/compilations/pankratz-1984-usbm-b677/records"
                / record
            ).read_text(encoding="utf-8")
        )
        assert compilation_column_series_from_record(doc) == ()

    selection = select_declared_source(
        Quantity.CP, None, {"cp": 25}
    )
    assert selection.value.kind is ValueKind.UNAVAILABLE
    assert selection.value.unavailable_reason == (
        "missing printed unit for cp; refusing ungrounded numeric value"
    )


def test_pankratz_1987_crystal_columns_reach_separate_series(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(
        root, "pankratz-1987-usbm-b689", "page-0005.json"
    )
    _copy_compilation_record(root, "nasa-glenn", "NG-1475.json")
    _copy_compilation_record(root, "burcat", "BU-2430.json")
    result = migrate(root, write=False)
    rows = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "pankratz-1987-usbm-b689:page-0005"
        )
    ]
    by_quantity = {
        quantity_token(observation.identity): observation
        for observation in rows
        if quantity_token(observation.identity)
        in {Quantity.CP, Quantity.S, Quantity.H_MINUS_H298}
    }
    assert set(by_quantity) == {Quantity.CP, Quantity.S, Quantity.H_MINUS_H298}
    for observation in by_quantity.values():
        assert observation.identity.species.phase.is_value
        assert observation.identity.species.phase.value is Phase.CR
        assert observation.value.kind is ValueKind.SERIES
        assert len(observation.value.series or ()) == 14

    for source_id, record_id in (
        ("nasa-glenn", "NG-1475"),
        ("burcat", "BU-2430"),
    ):
        record_prefix = f"{source_id}:{record_id}"
        observations = [
            observation
            for observation in result.observations.values()
            if observation.observation_id == record_prefix
            or observation.observation_id.startswith(f"{record_prefix}:")
        ]
        assert observations
        assert all(
            observation.identity.species.phase.is_unknown
            for observation in observations
        )


def test_g5_compilation_conversion_trail_mutation_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery import migrate as migrate_mod

    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, "pankratz-1987-usbm-b689", "page-0003.json")
    live = migrate(root, write=False)
    live_cp = next(
        obs for oid, obs in live.observations.items() if oid.endswith(":page-0003:cp")
    )
    assert live_cp.derivation is not None
    assert live_cp.derivation.relation == "thermochemical_calorie_to_J_exact"

    saved = dict(migrate_mod._CONVERSION_META)
    try:
        for trail in (
            "thermochemical_calorie_to_J_exact",
            "thermochemical_kcal_to_kJ_exact",
            "J_to_kJ_exact",
        ):
            migrate_mod._CONVERSION_META.pop(trail, None)
        mutant = migrate(root, write=False)
    finally:
        migrate_mod._CONVERSION_META.clear()
        migrate_mod._CONVERSION_META.update(saved)
    mutant_cp = next(
        obs
        for oid, obs in mutant.observations.items()
        if oid.endswith(":page-0003:cp")
    )
    assert mutant_cp.derivation is None


def test_joule_heat_capacity_unit_is_identity() -> None:
    selection = select_declared_source(Quantity.CP, "J/mol/K", {"cp": 25})
    assert selection.value.kind is ValueKind.POINT
    assert selection.value.point == as_decimal("25")


def test_g5_compilation_column_explode_migrate(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, "pankratz-1984-usbm-b677", "table-1447.json")
    _copy_compilation_record(root, "pankratz-1987-usbm-b689", "page-0003.json")
    _copy_compilation_record(root, "kelley-king-1961-usbm-b592", "table-006-0007.json")
    _copy_compilation_record(root, "kelley-king-1961-usbm-b592", "table-006-0923.json")
    result = migrate(root, write=False)

    pank = [
        obs
        for oid, obs in result.observations.items()
        if "table-1447" in oid
    ]
    pank_q = {quantity_token(obs.identity) for obs in pank}
    assert pank_q == {
        Quantity.CP,
        Quantity.S,
        Quantity.H_MINUS_H298,
        Quantity.DELTA_FH,
        Quantity.DELTA_FG,
    }
    assert all(obs.value.kind is ValueKind.SERIES for obs in pank)
    # Identity assertion: ΔHf series is not the first numeric column (T or Cp).
    dh = next(obs for obs in pank if quantity_token(obs.identity) is Quantity.DELTA_FH)
    assert dh.value.series is not None
    # table-1447 row0 ΔHf is column index 4, not the first numeric cell (T=298 or Cp=76).
    assert dh.value.series[0] == (as_decimal("298"), as_decimal("-2895.516280"))

    kel = [
        obs
        for oid, obs in result.observations.items()
        if "table-006-0007" in oid
    ]
    kel_q = {quantity_token(obs.identity) for obs in kel}
    assert Quantity.CP in kel_q and Quantity.S in kel_q
    assert any(
        obs.value.kind is ValueKind.SERIES and quantity_token(obs.identity) is Quantity.CP
        for obs in kel
    )
    assert sum(1 for obs in kel if quantity_token(obs.identity) is Quantity.S) == 2

    kel19 = [
        obs
        for oid, obs in result.observations.items()
        if "table-006-0923" in oid
    ]
    assert any(quantity_token(obs.identity) is Quantity.CP for obs in kel19)
    assert any(
        quantity_token(obs.identity) is Quantity.S and "entropy_spectrographic" in oid
        for oid, obs in result.observations.items()
        if "table-006-0923" in oid
    )

    for entry in result.queue:
        why = entry.why or ""
        if "table-1447" in (entry.observation_id or "") or "table-006-0007" in (
            entry.observation_id or ""
        ):
            assert "source column census" not in why
            assert "printed compilation columns are not mapped" not in why
    assert any(
        "gibbs_function" in (entry.why or "")
        for entry in result.queue
        if "page-0003" in (entry.observation_id or "")
    )


def test_h298_compilation_migration_emits_printed_anchor_and_basis(
    tmp_path: Path,
) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, "pankratz-1984-usbm-b677", "table-0007.json")
    _copy_compilation_record(root, "pankratz-1987-usbm-b689", "page-0003.json")
    _copy_compilation_record(root, "pankratz-1994-usbm-b696", "page-0006.json")
    _copy_compilation_record(
        root,
        "robie-waldbaum-1968-usgs-b1259",
        "b1259-ht-0001-silver-reference-state.json",
    )

    result = migrate(root, write=False)
    expected_sources = {
        "pankratz-1984-usbm-b677",
        "pankratz-1987-usbm-b689",
        "pankratz-1994-usbm-b696",
        "robie-waldbaum-1968-usgs-b1259",
    }
    h_rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id in expected_sources
        and quantity_token(obs.identity) is Quantity.H_MINUS_H298
    ]
    assert {obs.source_id for obs in h_rows} == expected_sources
    assert all(
        obs.identity.subtype.is_value
        and obs.identity.subtype.value == "H(T)-H(298.15 K)"
        for obs in h_rows
    )
    assert all(
        obs.identity.per.is_value
        and obs.identity.per.value is PerBasis.MOL_SPECIES
        for obs in h_rows
    )


def test_gas_entropy_migration_carries_the_published_standard_pressure() -> None:
    from simulator.battery.migrate import _printed_gas_entropy_pressure

    phase = State.of(Phase.G)
    value = Value(
        ValueKind.SERIES,
        series=((Decimal("298.15"), Decimal("1")),),
    )
    pressure_by_source = {
        "kelley-king-1961-usbm-b592": Decimal("101325"),
        "pankratz-1984-usbm-b677": Decimal("101325"),
        "robie-hemingway-1995-usgs-b2131": Decimal("100000"),
    }
    for source_id, expected_pressure in pressure_by_source.items():
        basis = compilation_source_basis(
            source_id=source_id,
            formula="O2",
            phase=phase,
            quantity=Quantity.S,
            value=value,
            temperature_K=State.of(Decimal("298.15")),
        )
        pressure = basis["standard_pressure_Pa"]
        assert pressure.is_value
        assert pressure.value == expected_pressure

    # Mutation pin: reintroducing 101325 Pa for these "unit fugacity" gas
    # standards changes the absent-pressure outcome and fails both assertions.
    for source_id in (
        "pankratz-1987-usbm-b689",
        "pankratz-1994-usbm-b696",
    ):
        assert _printed_gas_entropy_pressure(
            source_id, phase, Quantity.S
        ) is None
        basis = compilation_source_basis(
            source_id=source_id,
            formula="O2",
            phase=phase,
            quantity=Quantity.S,
            value=value,
            temperature_K=State.of(Decimal("298.15")),
        )
        assert basis.get("standard_pressure_Pa") is None

    extract_pressure_by_source = {
        "hastie-bonnell-1980-nbsir-80-2169-molecular-chemistry": Decimal(
            "101325"
        ),
        "nbs-1981-tn270-8-alkali-thermochemistry": Decimal("101325"),
    }
    extract_pressure_reason_by_source = {
        "hastie-bonnell-1980-nbsir-80-2169-molecular-chemistry": (
            "pdftotext-layout.txt:10137-10139"
        ),
        "nbs-1981-tn270-8-alkali-thermochemistry": (
            "pdftotext-layout.txt:335-336,387"
        ),
    }
    for source_id, expected_pressure in extract_pressure_by_source.items():
        pressure = _printed_gas_entropy_pressure(
            source_id, phase, Quantity.S
        )
        assert pressure is not None and pressure.is_value
        assert pressure.value == expected_pressure
        assert pressure.reason is not None
        assert extract_pressure_reason_by_source[source_id] in pressure.reason


def test_gas_entropy_extract_migration_uses_cited_pressure_values(
    tmp_path: Path,
) -> None:
    cases = (
        (
            "hastie-bonnell-1980-nbsir-80-2169-molecular-chemistry",
            "hastie_bonnell_synthetic_Na2O_g_S",
            "Hastie and Bonnell, NBSIR 80-2169",
            "pdftotext-layout.txt:10137-10139",
        ),
        (
            "nbs-1981-tn270-8-alkali-thermochemistry",
            "nbs81_table99_Na2O_g_S",
            "NBS Technical Note 270-8, alkali thermochemistry",
            "pdftotext-layout.txt:335-336,387",
        ),
    )
    for source_id, observation_id, citation, expected_reason in cases:
        extract = deepcopy(FIXTURE_EXTRACT)
        extract["source_id"] = source_id
        extract["source"] = {"citation": citation}
        extract["species"] = {
            "Na2O": {
                "observations": [
                    {
                        "observation_id": observation_id,
                        "type": "heat_capacity_and_heat_content_series",
                        "locator": {"page": 41, "table": "99", "row": "Na2O g"},
                        "phase": "gas",
                        "units": "cal/deg-mole",
                        "values": {
                            "quantity": "S",
                            "method_class": "compilation_assessed",
                            "admission_status": "admitted",
                            "formula": "Na2O",
                            "phase": "g",
                            "T_K": 298.15,
                            "value": "62.4",
                        },
                    }
                ]
            }
        }
        root = _write_min_tree(tmp_path / source_id, extract)
        migrated = migrate(root, write=False)
        observation = migrated.observations[f"{source_id}::{observation_id}"]

        pressure = observation.identity.standard_pressure_Pa
        assert pressure is not None and pressure.is_value
        assert pressure.value == Decimal("101325")
        assert pressure.reason is not None
        assert expected_reason in pressure.reason


def test_b2131_gas_entropy_generator_migration_carries_one_bar(tmp_path: Path) -> None:
    source_id = "robie-hemingway-1995-usgs-b2131"
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(root, source_id, "high-temperature-p100.json")

    migrated = migrate(root, write=False)
    observations = [
        observation
        for observation in migrated.observations.values()
        if observation.source_id == source_id
        and quantity_token(observation.identity) is Quantity.S
        and observation.identity.species.formula == "O2"
        and observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.G
    ]

    assert observations
    assert all(
        observation.identity.standard_pressure_Pa is not None
        and observation.identity.standard_pressure_Pa.is_value
        and observation.identity.standard_pressure_Pa.value == Decimal("100000")
        and observation.identity.standard_pressure_Pa.reason is not None
        and "robie-hemingway-1995-usgs-b2131 pdftotext-layout.txt:340-341"
        in observation.identity.standard_pressure_Pa.reason
        for observation in observations
    )


def test_g5_compilation_column_mapping_mutation_proof() -> None:
    """Clearing label maps restores the pre-fix empty explode / census path."""
    from simulator.battery import migrate as migrate_mod

    doc = json.loads(
        (
            REPO_ROOT
            / "data/literature/compilations/pankratz-1984-usbm-b677/records/table-1447.json"
        ).read_text(encoding="utf-8")
    )
    live = compilation_column_series_from_record(doc)
    assert len(live) == 5
    assert {item.quantity for item in live} == {
        Quantity.CP,
        Quantity.S,
        Quantity.H_MINUS_H298,
        Quantity.DELTA_FH,
        Quantity.DELTA_FG,
    }

    saved_heading = dict(migrate_mod._COMPILATION_HEADING_QUANTITY)
    saved_cell = dict(migrate_mod._COMPILATION_CELL_QUANTITY)
    try:
        migrate_mod._COMPILATION_HEADING_QUANTITY.clear()
        # Keep non-G5 cell keys so unrelated paths stay intact; drop multi-column keys.
        for key in list(migrate_mod._COMPILATION_CELL_QUANTITY):
            if key in {
                "cp",
                "heat_capacity",
                "entropy",
                "enthalpy_increment",
                "delta_h",
                "delta_g",
                "log_k",
                "cp_10_k",
                "cp_25_k",
                "cp_50_k",
                "cp_100_k",
                "cp_150_k",
                "cp_200_k",
                "cp_298_15_k",
                "entropy_third_law",
                "entropy_spectrographic_or_molecular_constants",
                "entropy_other_sources",
                "entropy_recommended",
                "delta_f_H",
                "delta_fH",
                "deltafH",
                "formation_enthalpy",
            }:
                migrate_mod._COMPILATION_CELL_QUANTITY.pop(key, None)
        mutant = compilation_column_series_from_record(doc)
        assert mutant == ()
        # First-numeric-cell mutant would invent a quantity from T/Cp; we require empty.
        assert not any(item.quantity is Quantity.CP for item in mutant)
    finally:
        migrate_mod._COMPILATION_HEADING_QUANTITY.clear()
        migrate_mod._COMPILATION_HEADING_QUANTITY.update(saved_heading)
        migrate_mod._COMPILATION_CELL_QUANTITY.clear()
        migrate_mod._COMPILATION_CELL_QUANTITY.update(saved_cell)

    restored = compilation_column_series_from_record(doc)
    assert len(restored) == 5




def test_l05c1_costa_owner_fe_control_is_not_condensation() -> None:
    row = _extract_observation(
        "kems-007-costa-2015.yaml",
        "costa_2015_fe_vaporization_coefficient_alpha_digitized",
    )
    values = row.get("values") if isinstance(row.get("values"), dict) else {}
    state, reason = map_quantity(
        row.get("type"), values, units=row.get("units"), row=row
    )
    assert state.is_value and state.value is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    assert reason is None
    assert [point["alpha"] for point in values["points"]] == [
        0.016269, 0.015517, 0.01978, 0.011505, 0.013045
    ]


def test_l03_per_mol_o2_ledger_lifts_delta_fg(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "comparison_quantity": "delta_fG_kJ_mol",
                "points": [
                    {
                        "key": "janaf::Al-096:T=1100::ellingham::delta_fG_kJ_per_mol_O2",
                        "source_id": "fixture-source",
                        "species": "Al",
                        "comparison_quantity": "delta_fG_kJ_per_mol_O2",
                        "temperature_K": 1100,
                        "table_kJ_mol": -885.524,
                        "note": "rescaled 2*dfG/n_O with n_O=3.0 via OXIDE_TO_METAL['Al2O3'] -> Al",
                        "provenance_class": "independent_tabulation",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations[
        "janaf::Al-096:T=1100::ellingham::delta_fG_kJ_per_mol_O2"
    ]
    assert quantity_token(obs.identity) is Quantity.DELTA_FG
    assert obs.identity.per.is_value
    from simulator.battery.enums import PerBasis

    assert obs.identity.per.value is PerBasis.MOL_O2
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("-885.524")
    assert obs.derivation is not None
    assert "rescaled" in obs.derivation.relation
    assert obs.evidence.class_.is_value
    from simulator.battery.enums import EvidenceClass

    assert obs.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED


def test_l04_log10_psat_over_p0_is_not_a_pressure(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    reason = (
        "the table value is the Gibbs energy of the vaporization "
        "reaction and the reaction identity is not lifted"
    )
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": "janaf::Al-005:T=100::log10_Psat_over_P0",
                        "source_id": "fixture-source",
                        "species": "Al",
                        "comparison_quantity": "log10_Psat_over_P0",
                        "temperature_K": 100,
                        "table_kJ_mol": 316.034,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["janaf::Al-005:T=100::log10_Psat_over_P0"]
    assert quantity_token(obs.identity) is not Quantity.P_SAT
    assert quantity_token(obs.identity) is not Quantity.P_PARTIAL
    assert obs.value.kind is ValueKind.UNAVAILABLE
    assert any(reason == (e.why or "") for e in result.queue if e.observation_id == obs.observation_id)




def test_g3_vaporization_note_lifts_reaction_and_delta_fg() -> None:
    """Printed dfG(g)-dfG(cr|l) note lifts reaction identity onto delta_fG."""
    note_cr = (
        "janaf p°=0.1 MPa; ln(P_sat/P0)=-[dfG(g)-dfG(cr)]/(R T); "
        "P0=100000 Pa; rail_id=Al; condensed_record=Al-002"
    )
    lifted = lift_vaporization_reaction_from_ledger_note("Al", note_cr)
    assert lifted is not None
    reaction, p0 = lifted
    assert p0 == as_decimal("100000")
    assert isinstance(reaction, Reaction)
    phases = {term.species.phase.value for term in reaction.terms}
    assert phases == {Phase.G, Phase.CR}
    coeffs = {
        term.species.phase.value: term.coefficient for term in reaction.terms
    }
    assert coeffs[Phase.G] == 1
    assert coeffs[Phase.CR] == -1

    note_l = (
        "janaf p°=0.1 MPa; ln(P_sat/P0)=-[dfG(g)-dfG(l)]/(R T); P0=100000 Pa"
    )
    lifted_l = lift_vaporization_reaction_from_ledger_note("Al", note_l)
    assert lifted_l is not None
    phases_l = {term.species.phase.value for term in lifted_l[0].terms}
    assert phases_l == {Phase.G, Phase.L}

    assert lift_vaporization_reaction_from_ledger_note("Al", "janaf p°=0.1 MPa") is None
    assert lift_vaporization_reaction_from_ledger_note("Al", "") is None


def test_g3_vaporization_ledger_admits_delta_fg_with_reaction(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    note = (
        "janaf p°=0.1 MPa; ln(P_sat/P0)=-[dfG(g)-dfG(cr)]/(R T); "
        "P0=100000 Pa; rail_id=Al; condensed_record=Al-002; "
        "a_melt=1; mechanism=compilation_disagreement"
    )
    oid = "janaf::Al-005:T=100::vapour_rail_psat::log10_Psat_over_P0"
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": oid,
                        "source_id": "fixture-source",
                        "species": "Al",
                        "comparison_quantity": "log10_Psat_over_P0",
                        "temperature_K": 100,
                        "table_kJ_mol": 316.034,
                        "note": note,
                        "provenance_class": "independent_tabulation",
                        "engine_channel": "vapour_rail_psat",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations[oid]
    assert quantity_token(obs.identity) is Quantity.DELTA_FG
    assert quantity_token(obs.identity) is not Quantity.P_SAT
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("316.034")
    assert obs.identity.species.phase.is_value
    assert obs.identity.species.phase.value is Phase.G
    assert obs.identity.reaction is not None and obs.identity.reaction.is_value
    reaction = obs.identity.reaction.value
    assert reaction is not None
    phases = {term.species.phase.value for term in reaction.terms}
    assert phases == {Phase.G, Phase.CR}
    assert obs.identity.per is not None and obs.identity.per.is_value
    assert obs.identity.per.value is PerBasis.MOL_SPECIES
    assert obs.identity.standard_pressure_Pa is not None
    assert obs.identity.standard_pressure_Pa.is_value
    assert obs.identity.standard_pressure_Pa.value == as_decimal("100000")
    reason = (
        "the table value is the Gibbs energy of the vaporization "
        "reaction and the reaction identity is not lifted"
    )
    assert not any(
        reason == (e.why or "")
        for e in result.queue
        if e.observation_id == obs.observation_id
    )
    assert not any(
        set(e.axes or ()) >= {"quantity", "value"}
        and reason in (e.why or "")
        for e in result.queue
        if e.observation_id == obs.observation_id
    )


def test_g3_vaporization_lift_mutation_proof(tmp_path: Path) -> None:
    """Stripping the reaction lift restores the paired quantity/value refusal."""
    import simulator.battery.migrate as migrate_mod

    root = _write_min_tree(tmp_path)
    note = (
        "janaf p°=0.1 MPa; ln(P_sat/P0)=-[dfG(g)-dfG(l)]/(R T); "
        "P0=100000 Pa; rail_id=Al; condensed_record=Al-003"
    )
    oid = "janaf::Al-005:T=1200::vapour_rail_psat::log10_Psat_over_P0"
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": oid,
                        "source_id": "fixture-source",
                        "species": "Al",
                        "comparison_quantity": "log10_Psat_over_P0",
                        "temperature_K": 1200,
                        "table_kJ_mol": 250.0,
                        "note": note,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    live = migrate(root, write=False)
    live_obs = live.observations[oid]
    assert quantity_token(live_obs.identity) is Quantity.DELTA_FG
    assert live_obs.value.kind is ValueKind.POINT

    reason = (
        "the table value is the Gibbs energy of the vaporization "
        "reaction and the reaction identity is not lifted"
    )
    saved = migrate_mod.lift_vaporization_reaction_from_ledger_note
    try:
        migrate_mod.lift_vaporization_reaction_from_ledger_note = (
            lambda formula, note: None  # type: ignore[assignment]
        )
        mutant = migrate(root, write=False)
    finally:
        migrate_mod.lift_vaporization_reaction_from_ledger_note = saved

    mutant_obs = mutant.observations[oid]
    assert mutant_obs.identity.quantity.is_unknown
    assert quantity_token(mutant_obs.identity) is not Quantity.DELTA_FG
    assert mutant_obs.value.kind is ValueKind.UNAVAILABLE
    assert any(
        reason == (e.why or "")
        for e in mutant.queue
        if e.observation_id == mutant_obs.observation_id
    )

    restored = migrate(root, write=False)
    restored_obs = restored.observations[oid]
    assert quantity_token(restored_obs.identity) is Quantity.DELTA_FG
    assert restored_obs.value.kind is ValueKind.POINT



def test_l05c3_tm_k_and_delta_f_g_298_and_table_log10_kf(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="",
        units="K and kK as published",
        values={
            "property_kind": "melting_point_and_enthalpy_of_fusion",
            "T_m_K": 1405.0,
            "T_m_uncertainty_K": 100.0,
            "T_range_K": [1405.0, 1405.0],
            "method_class": "compilation_calculated_table",
        },
        obs_type="transition_point",
    )
    extract["species"]["Na"]["observations"][0]["observation_id"] = "LH84_Na2O_fusion"
    se = yaml.safe_load(yaml.safe_dump(extract["species"]["Na"]["observations"][0]))
    se["observation_id"] = "NEA05_Se2_g"
    se["type"] = "gibbs_table"
    se["units"] = "kJ/mol"
    se["values"] = {
        "quantity": "delta_fG",
        "Delta_f_G_298_kJ_mol": 92.4,
        "method_class": "compilation_calculated_table",
    }
    extract["species"]["Na"]["observations"].append(se)
    root = _write_min_tree(tmp_path, extract)
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": "janaf::B-133:T=300::table_self_check::log10_Kf",
                        "source_id": "fixture-source",
                        "species": "B",
                        "comparison_quantity": "log10_Kf",
                        "temperature_K": 300,
                        "table_kJ_mol": -5516.922,
                        "table_log10_Kf": 966.926,
                        "provenance_class": "engine_own_input",
                        "status": "mismatch",
                        "finding_class": "compilation_table_self_check",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    fusion = result.observations["fixture-source::LH84_Na2O_fusion"]
    assert quantity_token(fusion.identity) is Quantity.TRANSITION_TEMPERATURE
    assert fusion.value.kind is ValueKind.POINT
    assert fusion.value.point == as_decimal("1405.0")
    assert fusion.identity.subtype.value == "melting_point_and_enthalpy_of_fusion"
    assert fusion.identity.temperature_K is None or fusion.identity.temperature_K.is_not_applicable
    assert fusion.identity.total_pressure_Pa.is_unknown
    assert fusion.uncertainty.kind.value == "printed"
    assert "100" in str(fusion.uncertainty.verbatim)
    se2 = result.observations["fixture-source::NEA05_Se2_g"]
    assert quantity_token(se2.identity) is Quantity.DELTA_FG
    assert se2.value.kind is ValueKind.POINT
    assert se2.value.point == as_decimal("92.4")
    assert se2.identity.temperature_K.is_value
    assert se2.identity.temperature_K.value == as_decimal("298.15")
    logk = result.observations["janaf::B-133:T=300::table_self_check::log10_Kf"]
    assert quantity_token(logk.identity) is Quantity.LOG10_KF
    assert logk.value.kind is ValueKind.POINT
    assert logk.value.point == as_decimal("966.926")
    assert logk.value.point != as_decimal("-5516.922")
    assert logk.notices
    assert "compilation_table_self_check" in logk.notices[0].reason


def test_l05g2b_langmuir_range_is_in_temperature_reason(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "langmuir_knudsen_flux_validation.yaml").write_text(
        yaml.safe_dump(
            {
                "measurements": {
                    "iron_olivine_kems": {
                        "species": "Fe",
                        "temperature_range_k": [1700, 1800],
                        "measured_langmuir_to_effusion_flux_ratio": {
                            "range": [0.011, 0.02]
                        },
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    obs = result.observations["iron_olivine_kems"]
    reason = getattr(obs.identity.temperature_K, "reason", "") or ""
    assert "1700" in reason and "1800" in reason


def test_l05g3_expected_value_is_not_a_generic_closed_quantity_field(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="delta_fG",
        units="kJ_per_mol",
        values={
            "quantity": "delta_fG",
            "expected_value": -100.0,
            "method_class": "measured_direct",
        },
        obs_type="gibbs_table",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(iter(result.observations.values()))
    assert quantity_token(obs.identity) is Quantity.DELTA_FG
    assert obs.value.kind is ValueKind.UNAVAILABLE


def test_l05g0_store_atomic_weight_is_not_delta_fg() -> None:
    path = (
        REPO_ROOT
        / "data"
        / "literature"
        / "observations-v2"
        / "compilations-robie-hemingway-1995-usgs-b2131.yaml"
    )
    if not path.is_file():
        pytest.skip("migrated store not generated yet")
    stored = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    rows = [
        o
        for o in stored.get("observations") or []
        if str(o.get("observation_id") or "").endswith("atomic-weight-001")
    ]
    assert rows
    q = (rows[0].get("identity") or {}).get("quantity") or {}
    assert q.get("tag") == "unknown"
    assert q.get("value") != "delta_fG"


def test_observation_store_reader_unions_file_and_shard_directory(tmp_path: Path) -> None:
    obs_dir = tmp_path / "observations-v2"
    obs_dir.mkdir()
    (obs_dir / "compilations-janaf.yaml").write_text("schema_version: battery_observations.v2.1\n", encoding="utf-8")
    shard_dir = obs_dir / "compilations-janaf"
    shard_dir.mkdir()
    (shard_dir / "janaf-Al.yaml").write_text("schema_version: battery_observations.v2.1\n", encoding="utf-8")
    (obs_dir / "compilations-janaf-reports").mkdir()
    (obs_dir / "compilations-janaf-reports" / "janaf-Al.yaml").write_text("audit: true\n", encoding="utf-8")
    (obs_dir / "kems_measurements.yaml").write_text("schema_version: battery_observations.v2.1\n", encoding="utf-8")
    names = {path.name for path in iter_observation_store_paths(obs_dir)}
    assert names == {"compilations-janaf.yaml", "janaf-Al.yaml", "kems_measurements.yaml"}
    janaf = iter_observation_store_paths(obs_dir, "compilations-janaf.yaml")
    assert {path.name for path in janaf} == {"compilations-janaf.yaml", "janaf-Al.yaml"}
    families = {compilation_family_from_store_path(path) for path in janaf}
    assert families == {"janaf"}
    assert compilation_family_from_store_path(obs_dir / "kems_measurements.yaml") is None
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "literature_index", REPO_ROOT / "data" / "literature" / "build_index.py"
    )
    builder = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(builder)
    assert builder.iter_observation_store_paths(obs_dir) == iter_observation_store_paths(obs_dir)
    assert builder.compilation_family_from_store_path(janaf[0]) == compilation_family_from_store_path(
        janaf[0]
    )


_OBS_V2 = REPO_ROOT / "data" / "literature" / "observations-v2"
_YAML_LOADER = YAML12SafeLoader


def _account_compilation_shard(path: Path, summary: dict[str, dict]) -> None:
    rel = path.relative_to(_OBS_V2).as_posix()
    cached = summary.get(rel)
    assert cached is not None, f"observation_store_summary missing {rel}"
    assert cached["size"] == path.stat().st_size, rel


def _load_store_if_needle(path: Path, needle: bytes, summary: dict[str, dict]) -> dict | None:
    """YAML-load a store file only when the needle is present.

    Compilation shards without the needle are not parsed; the derived summary
    accounts for them (size-matched). Same observations are compared when the
    needle is present.
    """
    raw = path.read_bytes()
    family = compilation_family_from_store_path(path)
    if family is not None:
        _account_compilation_shard(path, summary)
        if needle not in raw:
            return None
    elif needle not in raw:
        return None
    stored = yaml.load(raw.decode("utf-8"), Loader=_YAML_LOADER)
    return stored if isinstance(stored, dict) else {}


def test_l04_store_never_lifts_log10_psat_as_pressure() -> None:
    obs_dir = _OBS_V2
    if not obs_dir.is_dir():
        pytest.skip("migrated store not generated yet")
    bad = []
    summary = load_observation_store_summary(REPO_ROOT)
    needle = b"log10_Psat_over_P0"
    for path in iter_observation_store_paths(obs_dir):
        stored = _load_store_if_needle(path, needle, summary)
        if stored is None:
            continue
        for obs in stored.get("observations") or []:
            oid = str(obs.get("observation_id") or "")
            if "log10_Psat_over_P0" not in oid:
                continue
            q = ((obs.get("identity") or {}).get("quantity") or {}).get("value")
            if q in {"p_sat", "p_partial"}:
                bad.append(f"{oid} stored {q}")
    assert not bad, bad[:10]


def test_l05c1_store_alpha_values_lie_in_unit_interval() -> None:
    roots = [
        REPO_ROOT / "data" / "literature" / "extracts-v2",
        REPO_ROOT / "data" / "literature" / "observations-v2",
    ]
    if not roots[0].is_dir():
        pytest.skip("migrated store not generated yet")
    bad = []
    summary = load_observation_store_summary(REPO_ROOT)
    needle = b"evaporation_coefficient_alpha"
    for folder in roots:
        for path in iter_observation_store_paths(folder):
            stored = _load_store_if_needle(path, needle, summary)
            if stored is None:
                continue
            for obs in stored.get("observations") or []:
                q = ((obs.get("identity") or {}).get("quantity") or {}).get("value")
                if q != "evaporation_coefficient_alpha":
                    continue
                val = obs.get("value") or {}
                if val.get("kind") != "point":
                    continue
                amount = as_decimal(val.get("point"))
                if not (as_decimal("0") < amount <= as_decimal("1")):
                    bad.append(f"{obs.get('observation_id')} alpha={amount}")
    assert not bad, bad[:20]


def test_l05c5_store_unavailable_values_are_queued() -> None:
    queue_path = REPO_ROOT / "data" / "battery" / "migration-queue.yaml"
    roots = [
        REPO_ROOT / "data" / "literature" / "extracts-v2",
        REPO_ROOT / "data" / "literature" / "observations-v2",
    ]
    if not queue_path.is_file() or not roots[0].is_dir():
        pytest.skip("migrated store not generated yet")
    queued = yaml.load(queue_path.read_text(encoding="utf-8"), Loader=_YAML_LOADER) or {}
    entries = queued.get("entries") or queued.get("queue") or queued
    if isinstance(entries, dict):
        entries = entries.get("items") or []
    by_id: dict[str, list[str]] = {}
    # Grouped files keep observation_id under each group's observations list.
    flat_entries = expand_queue_entries(entries) if isinstance(entries, list) else []
    for e in flat_entries:
        oid = str(e.get("observation_id") or "")
        why = str(e.get("why") or "")
        axes = e.get("axes") or []
        by_id.setdefault(oid, []).append(why + " " + " ".join(str(a) for a in axes))
    missing = []
    scanned = 0
    summary = load_observation_store_summary(REPO_ROOT)
    needle = b"kind: unavailable"
    for folder in roots:
        for path in iter_observation_store_paths(folder):
            stored = _load_store_if_needle(path, needle, summary)
            if stored is None:
                continue
            for obs in stored.get("observations") or []:
                val = obs.get("value") or {}
                if val.get("kind") != "unavailable":
                    continue
                scanned += 1
                oid = str(obs.get("observation_id") or "")
                q = ((obs.get("identity") or {}).get("quantity") or {}).get("value") or (
                    ((obs.get("identity") or {}).get("quantity") or {}).get("reason") or ""
                )
                blob = " ".join(by_id.get(oid) or [])
                if not blob:
                    missing.append(oid)
                    continue
                token = str(q)
                if token and token not in blob and "field" not in blob.lower() and "value" not in blob.lower():
                    missing.append(f"{oid} queue={blob!r} token={token!r}")
    assert scanned > 0
    assert not missing, missing[:20]


def _queue_fingerprints(entries: list[dict]) -> list[str]:
    return [
        json.dumps(
            {
                "work_id": entry["work_id"],
                "source": entry["source"],
                "why": entry["why"],
                "axes": list(entry["axes"]),
                "observation_id": entry["observation_id"],
                "locator": entry["locator"],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        for entry in entries
    ]


def _reason_and_axis_counts(entries: list[dict]) -> tuple[dict[str, int], dict[str, int]]:
    reasons: dict[str, int] = {}
    axes: dict[str, int] = {}
    for entry in entries:
        why = entry["why"]
        reasons[why] = reasons.get(why, 0) + 1
        for axis in entry["axes"]:
            axes[axis] = axes.get(axis, 0) + 1
    return reasons, axes


def test_queue_group_roundtrip_is_lossless(tmp_path: Path) -> None:
    """Grouping then expanding returns the same entries, reasons, and axes.

    Two writes of the same entries, in different input order, are the same bytes.
    A long extract path stays one contiguous substring so the freshness check
    can still see it.
    """

    long_source = "data/literature/extracts/" + ("long-extract-stem-" * 6) + "tail.yaml"
    assert len(long_source) > 120
    shared = {
        "work_id": "w-shared",
        "source": long_source,
        "why": "source does not state phase",
        "axes": ["phase"],
    }
    locator_page = {"figure": "10", "published_page": 18, "note": "same page"}
    locator_other = {"note": "other page", "published_page": 19}
    entries = [
        {
            "work_id": "w-other",
            "source": "data/literature/extracts/other.yaml",
            "why": "declared quantity is unknown",
            "axes": ["quantity", "value"],
            "observation_id": "obs-two-axes",
            "locator": {"table": "2", "page": "4"},
        },
        {**shared, "observation_id": "obs-b", "locator": dict(locator_other)},
        {
            **shared,
            "observation_id": "obs-a",
            "locator": {"note": "same page", "published_page": 18, "figure": "10"},
        },
        {**shared, "observation_id": "obs-a", "locator": dict(locator_page)},
        {**shared, "observation_id": "obs-a", "locator": dict(locator_other)},
    ]
    expected = expand_queue_entries(entries)
    grouped = group_queue_entries(entries)
    expanded = expand_queue_entries(grouped)

    assert all("observations" in group and "observation_id" not in group for group in grouped)
    phase_groups = [group for group in grouped if group["why"] == shared["why"]]
    assert len(phase_groups) == 1
    assert len(phase_groups[0]["observations"]) == 4
    assert {item["observation_id"] for item in phase_groups[0]["observations"]} == {
        "obs-a",
        "obs-b",
    }

    assert set(_queue_fingerprints(expanded)) == set(_queue_fingerprints(expected))
    assert sorted(_queue_fingerprints(expanded)) == sorted(_queue_fingerprints(expected))
    assert _reason_and_axis_counts(expanded) == _reason_and_axis_counts(expected)
    page_fingerprint = _queue_fingerprints(
        [{**shared, "observation_id": "obs-a", "locator": locator_page}]
    )[0]
    # Same observation and locator twice must stay two entries.
    assert _queue_fingerprints(expanded).count(page_fingerprint) == 2

    legacy = expand_queue_entries(
        [
            {
                "work_id": "w-legacy",
                "locator": {"page": "1"},
                "axes": ["value"],
                "why": "missing value",
                "source": "data/literature/extracts/legacy.yaml",
                "observation_id": "obs-legacy",
            }
        ]
    )
    assert legacy[0]["observation_id"] == "obs-legacy"
    assert legacy[0]["why"] == "missing value"
    assert legacy[0]["axes"] == ["value"]

    aliases = [
        {
            "observation_id": "alias-1",
            "source": long_source,
            "row_indices": [3, 1],
        }
    ]
    first = tmp_path / "queue-a.yaml"
    second = tmp_path / "queue-b.yaml"
    dump_yaml(migration_queue_document(entries, aliases), first)
    dump_yaml(migration_queue_document(list(reversed(entries)), aliases), second)
    assert first.read_bytes() == second.read_bytes()
    text = first.read_text(encoding="utf-8")
    assert text.startswith(f"schema_version: {QUEUE_SCHEMA_VERSION}\n")
    filename = long_source.split("extracts/", 1)[1]
    assert f"extracts/{filename}" in text


def test_committed_migration_queue_is_canonical_grouped_form() -> None:
    path = REPO_ROOT / "data" / "battery" / "migration-queue.yaml"
    if not path.is_file():
        pytest.skip("migrated store not generated yet")
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    assert isinstance(document, dict)
    assert document.get("schema_version") == QUEUE_SCHEMA_VERSION
    entries = document.get("entries") or []
    expanded = expand_queue_entries(entries)
    rebuilt = migration_queue_document(expanded, document.get("dedupe_aliases") or [])
    assert rebuilt["entries"] == entries
    assert rebuilt["dedupe_aliases"] == document.get("dedupe_aliases")
    assert expanded
    assert len(expanded) == sum(len(group["observations"]) for group in entries)


def test_queue_accounting_uses_manifest_eligibility_and_tracks_mutation(
    tmp_path: Path,
) -> None:
    compilations = tmp_path / "data" / "literature" / "compilations"

    def source(source_id: str, manifest: dict | None, record: str) -> str:
        folder = compilations / source_id
        (folder / "records").mkdir(parents=True, exist_ok=True)
        if manifest is not None:
            (folder / "manifest.yaml").write_text(
                yaml.safe_dump(manifest), encoding="utf-8"
            )
        return (
            folder / "records" / f"{record}.yaml"
        ).relative_to(tmp_path).as_posix()

    false_manifest = {
        "source_id": "fixture-reference",
        "compilation_role": {"scoring_eligible": False},
    }
    false_source_a = source("fixture-reference", false_manifest, "a")
    false_source_b = source("fixture-reference", false_manifest, "b")
    true_source = source(
        "fixture-eligible",
        {
            "source_id": "fixture-eligible",
            "compilation_role": {"scoring_eligible": True},
        },
        "c",
    )
    missing_source = source("fixture-unmarked", {"source_id": "fixture-unmarked"}, "d")
    queue = [
        QueueEntry("w", {}, ["value"], "why", false_source_a, "obs-a"),
        QueueEntry("w", {}, ["value"], "why", false_source_b, "obs-b"),
        QueueEntry("w", {}, ["value"], "why", true_source, "obs-c"),
        QueueEntry("w", {}, ["value"], "why", missing_source, "obs-d"),
    ]

    counts = _queue_work_counts(queue, tmp_path)
    assert counts.backlog_by_source == {
        "fixture-eligible": 1,
        "fixture-unmarked": 1,
    }
    assert counts.reference_by_source == {"fixture-reference": 2}
    assert sum(counts.backlog_by_path.values()) == 2
    assert sum(counts.reference_by_path.values()) == 2

    manifest_path = compilations / "fixture-reference" / "manifest.yaml"
    false_manifest["compilation_role"]["scoring_eligible"] = True
    manifest_path.write_text(yaml.safe_dump(false_manifest), encoding="utf-8")
    counts = _queue_work_counts(queue, tmp_path)
    assert counts.backlog_by_source == {
        "fixture-eligible": 1,
        "fixture-reference": 2,
        "fixture-unmarked": 1,
    }
    assert counts.reference_by_source == {}


def test_migration_report_headline_is_accepted_by_scorer(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path / "repo")
    result = migrate(root, write=True)
    report = (root / "data" / "battery" / "migration-report.md").read_text(
        encoding="utf-8"
    )

    headline = parse_migration_headline(report)
    assert f"queue size: {len(result.queue)}\n" in report
    assert headline["queue"] == len(result.queue)
    assert f"queue backlog: {len(result.queue)}\n" in report


def test_l05c5_unavailable_value_is_queued(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="delta_fG",
        units="",
        values={"quantity": "delta_fG", "method_class": "measured_direct"},
        obs_type="gibbs_table",
    )
    root = _write_min_tree(tmp_path, extract)
    (root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": "ledger-logk",
                        "source_id": "fixture-source",
                        "species": "B",
                        "comparison_quantity": "log10_Kf",
                        "temperature_K": 300,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    logk = result.observations["ledger-logk"]
    assert logk.value.kind is ValueKind.UNAVAILABLE
    assert any(
        e.observation_id == "ledger-logk"
        and "value" in (e.axes or ())
        and ("log10_Kf" in (e.why or "") or "field" in (e.why or ""))
        for e in result.queue
    )


_USGS_F1_FAMILIES = (
    "robie-hemingway-fisher-1978-usgs-b1452",
    "hemingway-haas-robinson-1982-usgs-b1544",
    "robie-waldbaum-1968-usgs-b1259",
)
_ABSENT_DELTA_FG_CLAIM = re.compile(
    r"does not name a delta_fG field|series list had no numeric coordinate/value pairs|"
    r"source does not name a delta_fG",
    re.I,
)


def _copy_compilation_record(root: Path, source_id: str, filename: str) -> Path:
    src = (
        REPO_ROOT
        / "data"
        / "literature"
        / "compilations"
        / source_id
        / "records"
        / filename
    )
    dest = (
        root
        / "data"
        / "literature"
        / "compilations"
        / source_id
        / "records"
        / filename
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    return dest


def _copy_extract(root: Path, filename: str) -> Path:
    src = REPO_ROOT / "data" / "literature" / "extracts" / filename
    dest = root / "data" / "literature" / "extracts" / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    return dest


def _record_has_numeric_gibbs(doc: dict) -> bool:
    from simulator.battery.migrate import _census_formation_gibbs

    census = _census_formation_gibbs(doc)
    return any(info["numeric"] for info in census.values())


def test_f1_usgs_unavailable_reasons_match_printed_gibbs_cells(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    copies = [
        (
            "robie-hemingway-fisher-1978-usgs-b1452",
            "robie-hemingway-fisher-1978-usgs-b1452-0004.json",
        ),
        (
            "robie-hemingway-fisher-1978-usgs-b1452",
            "robie-hemingway-fisher-1978-usgs-b1452-0011-phase-02.json",
        ),
        (
            "hemingway-haas-robinson-1982-usgs-b1544",
            "usgs-b1544-al2sio5-reference.json",
        ),
        (
            "robie-waldbaum-1968-usgs-b1259",
            "b1259-ht-0001-silver-reference-state.json",
        ),
        (
            "robie-waldbaum-1968-usgs-b1259",
            "b1259-298k-0001-silver.json",
        ),
    ]
    for source_id, filename in copies:
        _copy_compilation_record(root, source_id, filename)
    result = migrate(root, write=False)

    b1452_prefix = (
        "robie-hemingway-fisher-1978-usgs-b1452:"
        "robie-hemingway-fisher-1978-usgs-b1452-0004:"
    )
    b1452 = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(b1452_prefix)
    ]
    assert b1452
    assert f"{b1452_prefix.rstrip(':')}" not in result.observations
    gibbs_0004 = [
        obs for obs in b1452 if quantity_token(obs.identity) is Quantity.DELTA_FG
    ]
    assert gibbs_0004
    assert all(obs.value.kind is ValueKind.POINT for obs in gibbs_0004)
    assert all(obs.identity.species.formula == "Ag" for obs in gibbs_0004)
    assert all(
        "not imported by the generic migrator" not in (obs.value.unavailable_reason or "")
        for obs in gibbs_0004
    )
    assert all(
        _ABSENT_DELTA_FG_CLAIM.search(obs.value.unavailable_reason or "") is None
        for obs in gibbs_0004
    )

    ocr_prefix = (
        "robie-hemingway-fisher-1978-usgs-b1452:"
        "robie-hemingway-fisher-1978-usgs-b1452-0011-phase-02:"
    )
    ocr = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(ocr_prefix)
    ]
    # Generator stored 0: every numeric cell is OCR-suspect or excluded.
    # The generic placeholder must not remain.
    assert ocr == []
    assert f"{ocr_prefix.rstrip(':')}" not in result.observations

    b1544_prefix = (
        "hemingway-haas-robinson-1982-usgs-b1544:usgs-b1544-al2sio5-reference:"
    )
    b1544 = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(b1544_prefix)
    ]
    assert b1544
    assert f"{b1544_prefix.rstrip(':')}" not in result.observations
    gibbs = [obs for obs in b1544 if quantity_token(obs.identity) is Quantity.DELTA_FG]
    assert gibbs
    assert all(obs.value.kind is ValueKind.POINT for obs in gibbs)
    assert all(obs.identity.species.formula == "Al2SiO5" for obs in gibbs)
    assert all(
        "not imported by the generic migrator" not in (obs.value.unavailable_reason or "")
        for obs in gibbs
    )
    assert all(
        _ABSENT_DELTA_FG_CLAIM.search(obs.value.unavailable_reason or "") is None
        for obs in gibbs
    )

    ht_prefix = (
        "robie-waldbaum-1968-usgs-b1259:b1259-ht-0001-silver-reference-state:"
    )
    ht = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(ht_prefix)
    ]
    assert ht
    assert f"{ht_prefix.rstrip(':')}" not in result.observations
    assert all(obs.value.kind is ValueKind.POINT for obs in ht)
    assert all(obs.identity.species.formula == "Ag" for obs in ht)
    assert all(
        "not imported by the generic migrator" not in (obs.value.unavailable_reason or "")
        for obs in ht
    )
    assert all(
        _ABSENT_DELTA_FG_CLAIM.search(obs.value.unavailable_reason or "") is None
        for obs in ht
    )

    silver_prefix = "robie-waldbaum-1968-usgs-b1259:b1259-298k-0001-silver:"
    silver = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(silver_prefix)
    ]
    assert silver
    assert f"{silver_prefix.rstrip(':')}" not in result.observations
    assert all(obs.value.kind is ValueKind.POINT for obs in silver)
    assert all(obs.identity.species.formula == "Ag" for obs in silver)
    assert all(
        "not imported by the generic migrator" not in (obs.value.unavailable_reason or "")
        for obs in silver
    )
    assert all(
        _ABSENT_DELTA_FG_CLAIM.search(obs.value.unavailable_reason or "") is None
        for obs in silver
    )
    assert all(
        "as_published=" in (obs.locator.note or "")
        and "calories stay as published" in (obs.locator.note or "")
        for obs in silver
    )


def test_f1_store_usgs_reasons_do_not_deny_printed_gibbs() -> None:
    obs_dir = REPO_ROOT / "data" / "literature" / "observations-v2"
    if not obs_dir.is_dir():
        pytest.skip("migrated store not generated yet")
    bad: list[str] = []
    for source_id in _USGS_F1_FAMILIES:
        paths = iter_observation_store_paths(obs_dir, f"compilations-{source_id}.yaml")
        records_dir = (
            REPO_ROOT / "data" / "literature" / "compilations" / source_id / "records"
        )
        for path in paths:
            stored = yaml.load(
                path.read_text(encoding="utf-8"), Loader=_FAST_SAFE_YAML_LOADER
            ) or {}
            for obs in stored.get("observations") or []:
                q = ((obs.get("identity") or {}).get("quantity") or {}).get("value")
                if q != "delta_fG":
                    continue
                val = obs.get("value") or {}
                if val.get("kind") != "unavailable":
                    continue
                reason = str(val.get("unavailable_reason") or "")
                loc = obs.get("locator") or {}
                record_id = loc.get("record") or str(obs.get("observation_id") or "").split(":", 1)[-1]
                rec_path = records_dir / f"{record_id}.json"
                if not rec_path.is_file():
                    continue
                doc = json.loads(rec_path.read_text(encoding="utf-8"))
                if not _record_has_numeric_gibbs(doc):
                    continue
                if _ABSENT_DELTA_FG_CLAIM.search(reason):
                    bad.append(f"{obs.get('observation_id')} reason={reason!r}")
    assert not bad, bad[:12]


def test_f2_phase_quotes_printed_text_and_keeps_unknown(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    _copy_compilation_record(
        root,
        "robie-hemingway-fisher-1978-usgs-b1452",
        "robie-hemingway-fisher-1978-usgs-b1452-0004.json",
    )
    _copy_compilation_record(
        root,
        "hemingway-haas-robinson-1982-usgs-b1544",
        "usgs-b1544-al2sio5-reference.json",
    )
    _copy_compilation_record(
        root,
        "robie-waldbaum-1968-usgs-b1259",
        "b1259-298k-0001-silver.json",
    )
    _copy_compilation_record(
        root,
        "robie-waldbaum-1968-usgs-b1259",
        "b1259-298k-0002-ag-aqueous-ion.json",
    )
    _copy_compilation_record(
        root,
        "robie-waldbaum-1968-usgs-b1259",
        "b1259-298k-0048-li-aqueous-ion.json",
    )
    result = migrate(root, write=False)

    b1452_prefix = (
        "robie-hemingway-fisher-1978-usgs-b1452:"
        "robie-hemingway-fisher-1978-usgs-b1452-0004:"
    )
    b1452 = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(b1452_prefix)
    ]
    assert b1452
    phases = [obs.identity.species.phase for obs in b1452]
    assert all(phase.is_value and phase.value is Phase.CR for phase in phases)
    assert all(
        "not in the closed automatic map" not in (phase.reason or "")
        for phase in phases
    )
    assert all(obs.identity.species.formula == "Ag" for obs in b1452)

    b1544_prefix = (
        "hemingway-haas-robinson-1982-usgs-b1544:usgs-b1544-al2sio5-reference:"
    )
    b1544 = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(b1544_prefix)
    ]
    assert b1544
    phases = [obs.identity.species.phase for obs in b1544]
    assert all(phase.is_value and phase.value is Phase.CR for phase in phases)
    assert all(
        "not in the closed automatic map" not in (phase.reason or "")
        for phase in phases
    )
    assert all(obs.identity.species.formula == "Al2SiO5" for obs in b1544)

    silver_prefix = "robie-waldbaum-1968-usgs-b1259:b1259-298k-0001-silver:"
    silver = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(silver_prefix)
    ]
    assert silver
    phases = [obs.identity.species.phase for obs in silver]
    assert all(phase.is_value and phase.value is Phase.CR for phase in phases)
    assert all(
        "not in the closed automatic map" not in (phase.reason or "")
        for phase in phases
    )
    assert all(obs.identity.species.formula == "Ag" for obs in silver)

    aqueous_prefix = (
        "robie-waldbaum-1968-usgs-b1259:b1259-298k-0002-ag-aqueous-ion:"
    )
    aqueous = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(aqueous_prefix)
    ]
    assert aqueous
    phases = [obs.identity.species.phase for obs in aqueous]
    assert all(phase.is_value and phase.value is Phase.AQ for phase in phases)
    assert all(obs.identity.species.formula == "Ag" for obs in aqueous)

    li_prefix = "robie-waldbaum-1968-usgs-b1259:b1259-298k-0048-li-aqueous-ion:"
    lithium = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(li_prefix)
    ]
    assert lithium
    assert all(obs.identity.species.formula == "Li" for obs in lithium)
    assert all(
        obs.identity.species.phase.is_value
        and obs.identity.species.phase.value is Phase.AQ
        for obs in lithium
    )
    assert "Li aqueous" not in {
        obs.identity.species.formula for obs in lithium
    }


def test_f3_compilation_locator_names_the_record_file(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    dest = _copy_compilation_record(
        root,
        "robie-waldbaum-1968-usgs-b1259",
        "b1259-298k-0001-silver.json",
    )
    result = migrate(root, write=False)
    prefix = "robie-waldbaum-1968-usgs-b1259:b1259-298k-0001-silver:"
    silver = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(prefix)
    ]
    assert silver
    rel = dest.relative_to(root).as_posix()
    assert all(obs.locator.source_path == rel for obs in silver)
    assert dest.is_file()


def test_f3_store_every_compilation_observation_has_existing_source_path() -> None:
    obs_dir = REPO_ROOT / "data" / "literature" / "observations-v2"
    if not obs_dir.is_dir():
        pytest.skip("migrated store not generated yet")
    missing: list[str] = []
    for path in iter_observation_store_paths(obs_dir, "compilations-*.yaml"):
        stored = yaml.load(
            path.read_text(encoding="utf-8"), Loader=_FAST_SAFE_YAML_LOADER
        )
        for obs in stored.get("observations") or []:
            loc = obs.get("locator") or {}
            rel = loc.get("source_path")
            oid = obs.get("observation_id")
            if not rel:
                missing.append(f"{oid} missing source_path")
                continue
            if not (REPO_ROOT / str(rel)).is_file():
                missing.append(f"{oid} source_path {rel!r} does not exist")
    assert not missing, missing[:20]


def test_f4_antoine_and_points_and_range_restore_corroborated_quantity(
    tmp_path: Path,
) -> None:
    br72 = _extract_observation(
        "behrens-rosenblatt-1972.yaml", "NIST_BR72_arsenolite_As4O6"
    )
    state, _reason = map_quantity(
        br72.get("type"), br72.get("values"), units=br72.get("units"), row=br72
    )
    assert state.is_value and state.value is Quantity.P_SAT

    hab = _extract_observation("habermann-daane-1964.yaml", "Hab64_Yb_metal_antoine")
    state, _reason = map_quantity(
        hab.get("type"), hab.get("values"), units=hab.get("units"), row=hab
    )
    assert state.is_value and state.value is Quantity.P_SAT

    stull = _extract_observation("nist-webbook.yaml", "NIST_Stull47_As2O3_highT")
    state, _reason = map_quantity(
        stull.get("type"), stull.get("values"), units=stull.get("units"), row=stull
    )
    assert state.is_value and state.value is Quantity.P_SAT

    se = _extract_observation("nist-webbook.yaml", "NIST_Stull_Se_total_P")
    state, _reason = map_quantity(
        se.get("type"), se.get("values"), units=se.get("units"), row=se
    )
    assert state.is_unknown
    assert "total vapour pressure over a multi-species vapour" in state.reason
    assert (se.get("values") or {}).get("gas_basis") == "TOTAL_PRESSURE_not_species"

    bic = _extract_observation(
        "berkowitz-chupka-inghram-1957.yaml", "BIC57_VO_absolute_points"
    )
    state, _reason = map_quantity(
        bic.get("type"), bic.get("values"), units=bic.get("units"), row=bic
    )
    assert state.is_value and state.value is Quantity.P_SAT

    costa = _extract_observation(
        "costa-jacobson-2015.yaml", "costa_jacobson_2015_sio_olivine_kems"
    )
    state, _reason = map_quantity(
        costa.get("type"), costa.get("values"), units=costa.get("units"), row=costa
    )
    assert state.is_value and state.value is Quantity.EVAPORATION_COEFFICIENT_ALPHA

    sf04 = _extract_observation(
        "sf04-magma-companion-workbook.yaml", "sf04_workbook_tho_fe_pressure_series"
    )
    state, _reason = map_quantity(
        sf04.get("type"), sf04.get("values"), units=sf04.get("units"), row=sf04
    )
    assert state.is_value and state.value is Quantity.P_PARTIAL

    root = _write_min_tree(tmp_path)
    for fname in (
        "behrens-rosenblatt-1972.yaml",
        "habermann-daane-1964.yaml",
        "nist-webbook.yaml",
        "berkowitz-chupka-inghram-1957.yaml",
        "costa-jacobson-2015.yaml",
        "sf04-magma-companion-workbook.yaml",
    ):
        _copy_extract(root, fname)
    result = migrate(root, write=False)

    br72_obs = result.observations[
        "behrens-rosenblatt-1972::NIST_BR72_arsenolite_As4O6"
    ]
    assert quantity_token(br72_obs.identity) is Quantity.P_SAT
    assert br72_obs.identity.species.phase.value is Phase.G
    assert br72_obs.identity.species.polymorph.is_not_applicable
    assert br72_obs.value.kind is ValueKind.UNAVAILABLE
    assert "log10(P_bar) = A" in (br72_obs.value.unavailable_reason or "")

    hab_obs = result.observations["habermann-daane-1964::Hab64_Yb_metal_antoine"]
    assert quantity_token(hab_obs.identity) is Quantity.P_SAT
    assert hab_obs.value.kind is ValueKind.UNAVAILABLE
    assert "log10(P_mmHg) = A" in (hab_obs.value.unavailable_reason or "")

    stull_obs = result.observations["nist-webbook::NIST_Stull47_As2O3_highT"]
    assert quantity_token(stull_obs.identity) is Quantity.P_SAT
    assert stull_obs.value.kind is ValueKind.UNAVAILABLE
    assert "log10(P_bar) = A" in (stull_obs.value.unavailable_reason or "")

    se_obs = result.observations["nist-webbook::NIST_Stull_Se_total_P"]
    assert se_obs.identity.quantity.is_unknown
    assert "no total-vapour-pressure identity" in se_obs.identity.quantity.reason
    assert se_obs.value.kind is ValueKind.UNAVAILABLE
    assert "total vapour pressure" in (se_obs.value.unavailable_reason or "")

    bic_rows = [
        o
        for o in result.observations.values()
        if "BIC57_VO_absolute_points" in o.observation_id
    ]
    assert bic_rows
    assert all(quantity_token(o.identity) is Quantity.P_SAT for o in bic_rows)
    amounts = sorted(
        float(o.value.point)
        for o in bic_rows
        if o.value.kind is ValueKind.POINT and o.value.point is not None
    )
    series_parent = [
        o for o in bic_rows if o.value.kind is ValueKind.SERIES and o.value.series
    ]
    assert amounts == [0.116, 0.155] or (
        series_parent
        and {float(p) for _t, p in series_parent[0].value.series} == {0.116, 0.155}
    )

    costa_obs = result.observations[
        "costa-jacobson-2015::costa_jacobson_2015_sio_olivine_kems"
    ]
    assert quantity_token(costa_obs.identity) is Quantity.EVAPORATION_COEFFICIENT_ALPHA
    assert costa_obs.value.kind is ValueKind.INTERVAL
    assert costa_obs.value.interval_low == as_decimal("0.003")
    assert costa_obs.value.interval_high == as_decimal("0.036")

    sf04_rows = [
        o
        for o in result.observations.values()
        if "sf04_workbook_tho_fe_pressure_series" in o.observation_id
    ]
    assert sf04_rows
    assert all(quantity_token(o.identity) is Quantity.P_PARTIAL for o in sf04_rows)
    assert any(
        o.value.kind is ValueKind.SERIES
        or (o.value.kind is ValueKind.POINT and o.value.point is not None)
        for o in sf04_rows
    )
    assert all(
        o.evidence.class_.is_value
        and o.evidence.class_.value is EvidenceClass.MODEL_DERIVED
        for o in sf04_rows
    )
    assert all(
        o.evidence.class_.value is not EvidenceClass.MEASURED_DIRECT
        and o.evidence.class_.value is not EvidenceClass.MEASURED_REDUCED
        and o.evidence.class_.value is not EvidenceClass.MEASURED_TABULATED
        for o in sf04_rows
    )


def test_pyrolysis_yield_quantities_are_not_collapsed() -> None:
    """O2/feedstock, O2/sample, and bulk mass loss stay distinct closed tokens."""

    bulk, _reason = map_quantity(
        "rate_series",
        {"quantity": "bulk_mass_loss_wt_pct", "mass_loss_wt_pct": 1.1},
        units="wt_percent",
    )
    assert bulk.is_value and bulk.value is Quantity.MASS_LOSS_FRACTION

    sidecar, _reason = map_quantity(
        "rate_series",
        {
            "quantity": "non_condensed_mass_loss_fraction",
            "non_condensed_mass_loss_fraction": 0.0117,
        },
        units="mass_fraction",
    )
    assert sidecar.is_value and sidecar.value is Quantity.MASS_LOSS_FRACTION

    mixed, reason = map_quantity(
        "rate_series",
        {
            "quantity": "measured_oxygen_yield",
            "oxygen_mass_mg": 35,
            "mass_yield_percent": 1.05,
            "fraction_of_feedstock_oxygen_percent": 2.47,
        },
        units="as published",
    )
    assert not mixed.is_value
    assert reason and "measured_oxygen_yield" in reason

    outgassing, reason = map_quantity(
        "rate_series",
        {"quantity": "total_mass_loss", "total_mass_loss_wt_pct": 0.40},
        units="wt_percent",
    )
    assert not outgassing.is_value
    assert reason and "total_mass_loss" in reason

    summary, reason = map_quantity(
        "rate_series",
        {"quantity": "vacuum_pyrolysis_experiment_summary", "tests": []},
        units="as_published",
    )
    assert not summary.is_value
    assert reason and "vacuum_pyrolysis_experiment_summary" in reason

    model, reason = map_quantity(
        "rate_series",
        {"quantity": "oxygen_yield_wt_pct", "O2_yield_pct_of_oxide": 19.3},
        units="wt_percent",
    )
    assert not model.is_value


def test_areal_mass_loss_routes_delta_q_to_kg_per_m2(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_areal_density",
        units="mg/cm2; T C; P hPa",
        values={
            "quantity_as_printed": "delta_q",
            "method_class": "measured_direct",
            "delta_q": "5.55184",
        },
        obs_type="mass_loss",
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = result.observations["fixture-source::na_psat"]
    assert quantity_token(obs.identity) is Quantity.MASS_LOSS_AREAL_DENSITY
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("0.0555184")
    assert obs.derivation is not None
    assert obs.derivation.relation == "mg_per_cm2_to_kg_per_m2"
    assert obs.derivation.output_unit == "kg_per_m2"


@pytest.mark.parametrize(
    ("units", "expected", "relation"),
    [
        ("g/m2", "0.00555184", "g_per_m2_to_kg_per_m2"),
        ("mg/m2", "0.00000555184", "mg_per_m2_to_kg_per_m2"),
    ],
)
def test_areal_mass_loss_contradiction_matches_converter(
    tmp_path: Path, units: str, expected: str, relation: str
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_areal_density",
        units=units,
        values={
            "quantity_as_printed": "delta_q",
            "method_class": "measured_direct",
            "delta_q": "5.55184",
        },
        obs_type="mass_loss",
    )
    root = _write_min_tree(tmp_path, extract)

    result = migrate(root, write=False)
    obs = result.observations["fixture-source::na_psat"]

    assert quantity_token(obs.identity) is Quantity.MASS_LOSS_AREAL_DENSITY
    assert obs.value.point == as_decimal(expected)
    assert obs.derivation is not None
    assert obs.derivation.relation == relation


def test_fugacity_series_routes_bar_to_pa_without_partial_pressure(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    base = extract["species"]["Na"]["observations"][0]
    measured = yaml.safe_load(yaml.safe_dump(base))
    measured["observation_id"] = "measured_parent"
    measured["values"] = {
        "quantity": "pure_Psat",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "pressure_atm": 1.0,
    }
    fugacity = yaml.safe_load(yaml.safe_dump(base))
    fugacity.update(
        {
            "observation_id": "agI_cl_007_fugacity",
            "type": "fugacity_series",
            "units": "bar",
            "values": {
                "method_class": "calculated",
                "admission_status": "admitted",
                "derived_from": ["measured_parent"],
                "derivation": {
                    "relation": "agcl_agi_mass_balance",
                    "inputs": ["fixture-source::measured_parent"],
                    "output_unit": "Pa",
                },
                "series": [{"T_K": 1200.0, "fCl2_bar": "3.37E-04"}],
            },
        }
    )
    extract["species"]["Na"]["observations"] = [measured, fugacity]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(
        item
        for item in result.observations.values()
        if "agI_cl_007_fugacity" in item.observation_id
    )
    assert quantity_token(obs.identity) is Quantity.FUGACITY
    assert quantity_token(obs.identity) is not Quantity.P_PARTIAL
    assert obs.value.kind is ValueKind.POINT
    assert obs.value.point == as_decimal("33.7")
    assert obs.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
    assert obs.derivation is not None
    assert obs.derivation.relation == "agcl_agi_mass_balance"
    assert obs.derivation.output_unit == "Pa"
    original = dict(obs.derivation.parameters)["original"]
    assert original.state.value == as_decimal("3.37E-04")
    assert original.locator == obs.locator
    assert not result.validation.hard_issues


def test_sauerborn_mass_loss_points_explode_with_point_t(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="bulk_mass_loss_wt_pct",
        units="wt_percent",
        values={
            "quantity": "bulk_mass_loss_wt_pct",
            "method_class": "measured_direct",
            "points": [
                {
                    "id": "SiO2",
                    "mass_loss_wt_pct": 1.1,
                    "Tmax_C": 1400,
                    "Tmax_K": 1673.15,
                    "mass_g": 0.6719,
                    "locator": {"page": 76},
                },
                {
                    "id": "MS2",
                    "mass_loss_wt_pct": 3.2,
                    "Tmax_C": 1563,
                    "Tmax_K": 1836.15,
                    "mass_g": 0.991,
                    "locator": {"page": 88},
                },
            ],
        },
        obs_type="rate_series",
    )
    extract["species"]["Na"]["observations"][0]["regime"] = "solar_vacuum_pyrolysis"
    extract["species"]["Na"]["observations"][0]["phase"] = "l"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    points = [
        o
        for o in result.observations.values()
        if "::T=" in o.observation_id
    ]
    assert len(points) == 2
    by_value = {o.value.point: o for o in points}
    sio2 = by_value[as_decimal("0.011")]
    assert sio2.identity.species.formula == "Na"
    assert quantity_token(sio2.identity) is Quantity.MASS_LOSS_FRACTION
    assert sio2.value.kind is ValueKind.POINT
    assert float(sio2.identity.temperature_K.value) == 1673.15
    assert sio2.admission.status is AdmissionStatus.ADMITTED
    ms2 = by_value[as_decimal("0.032")]
    assert ms2.identity.species.formula == "Na"
    assert float(ms2.identity.temperature_K.value) == 1836.15
    assert ms2.admission.status is AdmissionStatus.ADMITTED


def _nested_temperature_estimate() -> dict:
    return {
        "state": {"tag": "value", "value": "926.85"},
        "locator": {"page": 2, "table": "I"},
        "inference": {
            "relation": "source_temperature_estimate",
            "inputs": ["source graph"],
            "parameters": [],
            "output_unit": "degC",
        },
    }


def _assert_temperature_source_and_conversion(observation) -> None:
    temperature = observation.point_conditions["temperature_K"]
    assert temperature.state.value == Decimal("1200")
    assert temperature.inference is not None
    assert temperature.inference.relation == "source_temperature_estimate"
    assert temperature.inference.inputs == ("source graph",)
    original = dict(temperature.inference.parameters)["original"]
    assert original.inference is not None
    assert original.inference.relation == "celsius_to_kelvin"


def test_nested_temperature_inference_survives_on_parent_observation(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["observations"][0]["values"] = {
        "quantity": "p_sat",
        "pressure_atm": 1,
        "point_conditions": {"T_C": _nested_temperature_estimate()},
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = result.observations["fixture-source::na_psat"]

    _assert_temperature_source_and_conversion(observation)


def test_nested_temperature_inference_survives_on_exploded_observation(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="mass_loss_fraction",
        units="wt_percent",
        obs_type="mass_loss",
        values={
            "quantity": "mass_loss_fraction",
            "method_class": "measured_direct",
            "points": [
                {
                    "id": "SiO2",
                    "mass_loss_wt_pct": 1.1,
                    "point_conditions": {"T_C": _nested_temperature_estimate()},
                }
            ],
        },
    )
    row = extract["species"]["Na"]["observations"][0]
    row["regime"] = "solar_vacuum_pyrolysis"
    row["phase"] = "l"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    (observation,) = [
        item for item in result.observations.values() if "::T=" in item.observation_id
    ]

    _assert_temperature_source_and_conversion(observation)


def test_robinot_measured_oxygen_yield_splits_and_keeps_t_range(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="measured_oxygen_yield",
        units="percent",
        values={
            "quantity": "measured_oxygen_yield",
            "method_class": "measured_direct",
            "oxygen_mass_mg": 35,
            "mass_yield_percent": 1.05,
            "fraction_of_feedstock_oxygen_percent": 2.47,
        },
        obs_type="rate_series",
    )
    row = extract["species"]["Na"]["observations"][0]
    row["T_range_K"] = [1473.15, 2073.15]
    row["regime"] = "solar_vacuum_pyrolysis_free_evaporation"
    row["phase"] = "g"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    rows = list(result.observations.values())
    tokens = {quantity_token(o.identity): o for o in rows}
    assert Quantity.YIELD_FRACTION in tokens
    assert Quantity.O2_YIELD in tokens
    assert Quantity.MASS_LOSS_FRACTION not in tokens
    yield_frac = tokens[Quantity.YIELD_FRACTION]
    assert yield_frac.value.kind is ValueKind.POINT
    assert yield_frac.value.point == as_decimal("0.0105")
    o2_yield = tokens[Quantity.O2_YIELD]
    assert o2_yield.value.point == as_decimal("0.0247")
    for obs in (yield_frac, o2_yield):
        assert obs.identity.temperature_K.is_unknown
        assert "no midpoint invented" in (obs.identity.temperature_K.reason or "")
        assert "1473.15" in (obs.identity.temperature_K.reason or "")
        assert obs.admission.status is AdmissionStatus.ADMITTED
        local = obs.observation_id.split("::", 1)[1]
        if "::field:" in local:
            local = local.split("::field:")[0]
        elif "::point:" in local:
            local = local.split("::point:")[0]
        assert local == "na_psat"


def test_cardiff_tests_explode_without_inventing_bound_t(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="vacuum_pyrolysis_experiment_summary",
        units="as_published",
        values={
            "quantity": "vacuum_pyrolysis_experiment_summary",
            "method_class": "measured_direct",
            "contradiction_vs_matchett_2006_table3": {
                "test_2b_mass_loss": {"cardiff_table1": "16.00%", "matchett_table3": "0.16%"},
                "resolution": "none_both_printed_this_extract_keeps_cardiff_as_printed",
            },
            "tests": [
                {
                    "test": "2b",
                    "sample": "FeTiO3",
                    "species_as_printed": "FeTiO3",
                    "Tmax_C": None,
                    "Tmax_C_as_printed": ">800",
                    "mass_loss_pct": 16.0,
                },
                {
                    "test": 3,
                    "sample": "FeTiO3",
                    "species_as_printed": "FeTiO3",
                    "Tmax_C": 700.0,
                    "mass_loss_pct": 37.0,
                },
                {
                    "test": 11,
                    "sample": "MLS-1a",
                    "Tmax_C": 1474.0,
                    "mass_loss_pct": 10.1,
                },
                {
                    "test": 12,
                    "sample": "MLS-1a",
                    "Tmax_C": 684.0,
                    "mass_loss_pct": None,
                    "mass_loss_as_printed": "-",
                },
            ],
        },
        obs_type="rate_series",
    )
    row = extract["species"]["Na"]["observations"][0]
    row["T_range_K"] = [821.15, 2140.15]
    row["regime"] = "solar_fresnel_continuously_pumped_vacuum_pyrolysis"
    row["phase"] = "l"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    points = [
        o
        for o in result.observations.values()
        if quantity_token(o.identity) is Quantity.MASS_LOSS_FRACTION
    ]
    assert len(points) == 3
    by_value = {float(o.value.point): o for o in points}
    mls = by_value[0.101]
    assert mls.identity.species.formula == "Na"
    assert float(mls.identity.temperature_K.value) == 1474.0 + 273.15
    assert mls.admission.status is AdmissionStatus.ADMITTED
    bound = by_value[0.16]
    assert bound.identity.species.formula == "FeTiO3"
    assert bound.identity.temperature_K.is_unknown
    assert bound.admission.status is AdmissionStatus.PENDING
    disagreed = by_value[0.37]
    assert disagreed.admission.status is AdmissionStatus.PENDING
    assert "16.00/37.00" in disagreed.admission.reason
    assert any(n.kind is NoticeKind.SOURCE_DISAGREEMENT for n in disagreed.notices)
    assert any(n.kind is NoticeKind.SOURCE_DISAGREEMENT for n in bound.notices)
    assert not any(n.kind is NoticeKind.SOURCE_DISAGREEMENT for n in mls.notices)


def test_partial_pressure_point_sample_is_not_species_formula(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [{"T_K": 1200.0, "p_Pa": 2.0, "sample": "12022"}],
        },
    )
    row = extract["species"]["Na"]["observations"][0]
    row["phase"] = "basaltic_silicate_melt"
    extract["species"] = {"O2": {"observations": [row]}}
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)

    observation = next(
        o
        for o in result.observations.values()
        if quantity_token(o.identity) is Quantity.P_PARTIAL
    )
    assert observation.identity.species.formula == "O2"


def test_point_sample_label_different_from_printed_species_never_infers(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [
                {"T_K": 1200.0, "p_Pa": 2.0, "sample": "Cu12.1"},
                {
                    "T_K": 1200.0,
                    "p_Pa": 3.0,
                    "sample": "Cu13.1",
                    "species_as_printed": "Cu",
                },
            ],
        },
    )
    row = extract["species"]["Na"]["observations"][0]
    extract["species"] = {"Cu": {"observations": [row]}}
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observations = [
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    ]
    assert len(observations) == 2
    assert {observation.identity.species.formula for observation in observations} == {
        "Cu"
    }


def test_bare_sample_label_equal_to_parent_species_still_infers(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [{"T_K": 1200.0, "p_Pa": 2.0, "sample": "Cu"}],
        },
    )
    row = extract["species"]["Na"]["observations"][0]
    extract["species"] = {"Cu": {"observations": [row]}}
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    )
    assert observation.identity.species.formula == "Cu"


def test_point_species_as_printed_overrides_parent_formula(tmp_path: Path) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [
                {
                    "T_K": 1200.0,
                    "p_Pa": 2.0,
                    "sample": "FeTiO3",
                    "species_as_printed": "FeTiO3",
                }
            ],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    )
    assert observation.identity.species.formula == "FeTiO3"


def test_nonformula_point_species_as_printed_keeps_formula_unknown(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [
                {
                    "T_K": 1200.0,
                    "p_Pa": 2.0,
                    "sample": "SC-4",
                    "species_as_printed": "Fo92 olivine",
                }
            ],
        },
    )
    row = extract["species"]["Na"]["observations"][0]
    extract["species"] = {"forsterite": {"observations": [row]}}
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    )
    assert observation.identity.species.formula == "unknown"


def test_species_formula_with_printed_activity_annotation_is_used(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="Pa",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "points": [
                {
                    "T_K": 1200.0,
                    "p_Pa": 2.0,
                    "species_as_printed": "Na2O Activity[c]",
                }
            ],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    observation = next(
        observation
        for observation in result.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    )
    assert observation.identity.species.formula == "Na2O"


def test_live_pyrolysis_extracts_map_distinct_yield_quantities(tmp_path: Path) -> None:
    extracts_src = REPO_ROOT / "data" / "literature" / "extracts"
    names = [
        "kems-044-robinot-2026.yaml",
        "kems-035-sauerborn-2005.yaml",
        "cardiff-2007-vacuum-pyrolysis-gsfc.yaml",
        "kems-038-matchett-2006.yaml",
        "wilkerson-2023-jsc1a-outgassing.yaml",
        "steurer-1985-vapor-phase-pyrolysis.yaml",
    ]
    dest = tmp_path / "data" / "literature" / "extracts"
    dest.mkdir(parents=True)
    (tmp_path / "data" / "literature" / "compilations").mkdir(parents=True)
    sources = []
    for name in names:
        src = extracts_src / name
        (dest / name).write_bytes(src.read_bytes())
        sources.append({"source_id": src.stem, "citation": src.stem})
    (tmp_path / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_index.v1",
                "scan": {"corpus_root": "regolith-corpus"},
                "sources": sources,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(tmp_path, write=False)
    robinot = [
        o
        for o in result.observations.values()
        if o.source_id == "kems-044-robinot-2026"
        and quantity_token(o.identity) in {Quantity.YIELD_FRACTION, Quantity.O2_YIELD}
    ]
    tokens = {quantity_token(o.identity) for o in robinot}
    assert Quantity.YIELD_FRACTION in tokens
    assert Quantity.O2_YIELD in tokens
    model_yield = [
        o
        for o in robinot
        if o.observation_id.startswith(
            "kems-044-robinot-2026::robinot_2026_o2_hsc_expected_1p37_model"
        )
    ]
    assert len(model_yield) == 1
    assert model_yield[0].identity.temperature_K.is_value
    assert model_yield[0].identity.temperature_K.value == Decimal("2073.15")
    experimental_yields = [o for o in robinot if o is not model_yield[0]]
    assert experimental_yields
    assert all(
        o.identity.temperature_K.is_unknown
        and "no midpoint invented" in (o.identity.temperature_K.reason or "")
        for o in experimental_yields
    )
    sauerborn = [
        o
        for o in result.observations.values()
        if o.source_id == "kems-035-sauerborn-2005"
        and quantity_token(o.identity) is Quantity.MASS_LOSS_FRACTION
        and o.value.kind is ValueKind.POINT
    ]
    assert {float(o.value.point) for o in sauerborn} >= {0.011, 0.026, 0.032, 0.029}
    assert all(
        o.evidence.class_.is_value
        and o.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
        for o in sauerborn
        if o.admission.status is not AdmissionStatus.SUPERSEDED
    )
    cardiff = [
        o
        for o in result.observations.values()
        if o.source_id == "cardiff-2007-vacuum-pyrolysis-gsfc"
        and quantity_token(o.identity) is Quantity.MASS_LOSS_FRACTION
        and o.value.kind is ValueKind.POINT
    ]
    cardiff_vals = {float(o.value.point) for o in cardiff}
    assert 0.101 in cardiff_vals
    assert 0.16 in cardiff_vals
    assert 0.37 in cardiff_vals
    matchett = [
        o
        for o in result.observations.values()
        if o.source_id == "kems-038-matchett-2006"
        and quantity_token(o.identity) is Quantity.MASS_LOSS_FRACTION
        and o.value.kind is ValueKind.POINT
    ]
    matchett_vals = {float(o.value.point) for o in matchett}
    assert 0.101 in matchett_vals
    assert 0.0016 in matchett_vals
    assert 0.0037 in matchett_vals
    forbidden = {
        o.source_id
        for o in result.observations.values()
        if o.source_id
        in {"wilkerson-2023-jsc1a-outgassing", "steurer-1985-vapor-phase-pyrolysis"}
        and quantity_token(o.identity)
        in {
            Quantity.MASS_LOSS_FRACTION,
            Quantity.YIELD_FRACTION,
            Quantity.O2_YIELD,
        }
    }
    assert not forbidden


def test_robinot_peak_about_is_not_invented_as_point_t(tmp_path: Path) -> None:
    """Robinot prints 'around 1800 °C' as a punctual pyrometer peak, not a hold."""

    extract = _scalar_extract(
        quantity="yield_fraction",
        units="percent",
        values={
            "quantity": "yield_fraction",
            "method_class": "measured_direct",
            "mass_yield_percent": 1.05,
            "peak_T_C_about": 1800,
            "peak_T_K_converted": 2073.15,
        },
        obs_type="rate_series",
    )
    row = extract["species"]["Na"]["observations"][0]
    row["T_range_K"] = [1473.15, 2073.15]
    row["phase"] = "g"
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    obs = next(
        o
        for o in result.observations.values()
        if quantity_token(o.identity) is Quantity.YIELD_FRACTION
    )
    assert obs.identity.temperature_K.is_unknown
    reason = obs.identity.temperature_K.reason or ""
    assert "source T_range_K [1473.15, 2073.15]; no midpoint invented" == reason
    assert obs.identity.temperature_K.value is None


def test_store_pyrolysis_yield_census_is_honest() -> None:
    from simulator.battery.migrate import observation_from_plain
    from simulator.battery.score import MEASURED_EVIDENCE, rail_for_quantity

    files = [
        REPO_ROOT / "data/literature/extracts-v2/kems-044-robinot-2026.yaml",
        REPO_ROOT / "data/literature/extracts-v2/kems-035-sauerborn-2005.yaml",
        REPO_ROOT / "data/literature/extracts-v2/cardiff-2007-vacuum-pyrolysis-gsfc.yaml",
        REPO_ROOT / "data/literature/extracts-v2/kems-038-matchett-2006.yaml",
        REPO_ROOT / "data/literature/observations-v2/vacuum_pyrolysis_measurements.yaml",
    ]
    rows = []
    for path in files:
        stored = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        for raw in stored.get("observations") or []:
            obs = observation_from_plain(raw)
            q = quantity_token(obs.identity)
            formula = obs.identity.species.formula
            if q is None:
                continue
            if rail_for_quantity(q, species_formula=formula) is Rail.PYROLYSIS_YIELD:
                rows.append(obs)
    # b261: the main join adds kems-044-robinot-2026 o2_comparable_run_1p17.
    assert len(rows) == 31
    tokens = {quantity_token(o.identity) for o in rows}
    assert Quantity.MASS_LOSS_FRACTION in tokens
    assert Quantity.YIELD_FRACTION in tokens
    assert Quantity.O2_YIELD in tokens
    candidates = [
        o
        for o in rows
        if o.evidence.class_.is_value
        and o.evidence.class_.value in MEASURED_EVIDENCE
        and o.admission.status in {AdmissionStatus.ADMITTED, AdmissionStatus.PENDING}
    ]
    assert len(candidates) == 26
    admitted = [o for o in candidates if o.admission.status is AdmissionStatus.ADMITTED]
    pending = [o for o in candidates if o.admission.status is AdmissionStatus.PENDING]
    assert len(admitted) == 22
    assert len(pending) == 4
    disagreed = [
        o
        for o in pending
        if any(n.kind is NoticeKind.SOURCE_DISAGREEMENT for n in o.notices)
    ]
    assert len(disagreed) == 4
    from simulator.battery.score import decision_band_for
    from simulator.battery.enums import SourceRelation

    assert decision_band_for(Quantity.MASS_LOSS_FRACTION, SourceRelation.INDEPENDENT) is None
    assert decision_band_for(Quantity.O2_YIELD, SourceRelation.INDEPENDENT) is None
    assert decision_band_for(Quantity.YIELD_FRACTION, SourceRelation.INDEPENDENT) is None


def test_vacuum_pyrolysis_sidecar_loads_pomeroy_not_robinot_duplicates(
    tmp_path: Path,
) -> None:
    root = _write_min_tree(tmp_path)
    sidecar = load_cached_safe_yaml(
        (REPO_ROOT / "data" / "literature" / "vacuum_pyrolysis_measurements.yaml").read_text(
            encoding="utf-8"
        )
    )
    (root / "data" / "literature" / "vacuum_pyrolysis_measurements.yaml").write_text(
        yaml.safe_dump(sidecar, sort_keys=False),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    pomeroy = result.observations[
        "pomeroy_cardiff_2006_measurements:pomeroy_non_condensed_mass_loss_fraction"
    ]
    assert quantity_token(pomeroy.identity) is Quantity.MASS_LOSS_FRACTION
    assert pomeroy.value.kind is ValueKind.POINT
    assert pomeroy.value.point == as_decimal("0.0117")
    assert float(pomeroy.identity.temperature_K.value) == 1400.0 + 273.15
    assert pomeroy.admission.status is AdmissionStatus.ADMITTED
    assert any(
        notice.kind is NoticeKind.ADMISSION_DEFAULTED for notice in pomeroy.notices
    )
    work = result.works[result.experiments[pomeroy.experiment_id].work_id]
    asset_ids = {f.asset_id for f in work.source_files.files}
    assert pomeroy.read_from in asset_ids
    assert not any(
        oid.startswith("robinot_2026_deposit_measurements:")
        for oid in result.observations
    )


def test_d032_context_rows_carried_not_observed(tmp_path: Path) -> None:
    """d-032 ruling: extract ``context`` rows reach the work record verbatim
    and never become Observation records in the v2.1 store."""
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    context_row = {
        "observation_id": "na_bench_note",
        "type": "apparatus",
        "locator": {"page": 3, "section": "experimental"},
        "phase": "gas",
        "regime": "knudsen_effusion",
        "units": "as printed",
        "values": {
            "quantity": "apparatus_note",
            "method_class": "method_only",
            "furnace": "muffle",
            "sample_mass_g": 90,
        },
    }
    extract["species"]["Na"]["context"] = [context_row]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=True)
    qualified = "fixture-source::context::na_bench_note"
    assert qualified not in result.observations
    assert not any(
        oid.endswith("::na_bench_note") for oid in result.observations
    )
    work_id = next(iter(result.context_by_work))
    carried = result.context_by_work[work_id]
    assert len(carried) == 1
    record = carried[0]
    assert record["context_id"] == qualified
    assert record["work_id"] == work_id
    assert record["source_id"] == "fixture-source"
    assert record["species"] == "Na"
    assert record["type"] == "apparatus"
    assert record["values"]["sample_mass_g"] == 90
    assert record["locator"]["page"] == 3
    # The scored row still migrates exactly as before (series explodes to points).
    assert any(
        oid.startswith("fixture-source::na_psat") for oid in result.observations
    )
    # Works payload carries the container; the store holds no observation for it.
    works_docs = [
        d
        for d in (
            load_cached_safe_yaml(p.read_text(encoding="utf-8"))
            for p in (root / "data" / "literature" / "works").glob("*.yaml")
        )
        if isinstance(d, dict)
    ]
    context_entries = [
        row for doc in works_docs for row in (doc.get("context") or [])
    ]
    assert [row["context_id"] for row in context_entries] == [qualified]
    works, experiments, observations = load_migrated_store(root)
    assert qualified not in observations
    assert not any(oid.endswith("::na_bench_note") for oid in observations)


def test_shaw_lms1_quoted_density_is_attributed_context(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path, "sublimation-kinetics-2023-minerals.yaml", write=False
    )
    context_id = (
        "sublimation-kinetics-2023-minerals::context::"
        "shaw_2023_lms1_quoted_spec_density"
    )
    assert context_id not in result.observations
    row = next(
        row
        for rows in result.context_by_work.values()
        for row in rows
        if row.get("context_id") == context_id
    )
    assert row["type"] == "characterization"
    assert row["values"]["method_class"] == "quoted_attributed"
    assert row["values"]["attribution"].startswith("Isachenkov et al. 2022")
    assert row["values"]["value_as_published"] == "3.03 g/cm3"
    assert row["values"]["density_kg_m3"] == 3030


def test_shaw_hkl_unavailable_points_do_not_require_derivation(
    tmp_path: Path,
) -> None:
    from simulator.battery.migrate import write_report

    result = _migrate_real_extract(
        tmp_path, "sublimation-kinetics-2023-minerals.yaml", write=False
    )
    parent_ids = (
        "shaw_2023_table2_fe_hkl_flux",
        "shaw_2023_table2_na_hkl_flux",
        "shaw_2023_table2_k_hkl_flux",
    )
    points = [
        observation
        for observation in result.observations.values()
        if any(
            observation.observation_id.startswith(
                f"sublimation-kinetics-2023-minerals::{parent_id}::"
            )
            for parent_id in parent_ids
        )
    ]
    assert len(points) == 21
    assert all(point.value.kind is ValueKind.UNAVAILABLE for point in points)
    assert all(point.derivation is None for point in points)
    derivation_paths = {
        f"observation[{point.observation_id}].derivation" for point in points
    }
    assert result.validation is not None
    assert not any(
        issue.path in derivation_paths for issue in result.validation.hard_issues
    )
    report_path = tmp_path / "migration-report.md"
    write_report(result, report_path)
    assert (
        "| `unavailable_missing_input:sample_area_not_printed` | 21 |"
        in report_path.read_text(encoding="utf-8")
    )


def test_real_condensed_density_points_are_at_least_100_kg_per_m3(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import CONDENSED_PHASES

    extracts = REPO_ROOT / "data" / "literature" / "extracts"
    density_sources: list[str] = []
    for source_path in sorted(extracts.glob("*.yaml")):
        source_text = source_path.read_text(encoding="utf-8")
        if re.search(r"quantity:\s*['\"]?density(?:['\"]|\b)", source_text) is None:
            continue
        source = yaml.safe_load(source_text)
        if not isinstance(source, dict):
            continue
        for body in (source.get("species") or {}).values():
            if not isinstance(body, dict):
                continue
            rows = (body.get("observations") or []) + (body.get("context") or [])
            if any(
                isinstance(row, dict)
                and isinstance(row.get("values"), dict)
                and row["values"].get("quantity") == "density"
                for row in rows
            ):
                density_sources.append(source_path.name)
                break

    assert density_sources
    migrated_density_rows = []
    for index, name in enumerate(density_sources):
        result = _migrate_real_extract(tmp_path / str(index), name, write=False)
        migrated_density_rows.extend(
            observation
            for observation in result.observations.values()
            if quantity_token(observation.identity) is Quantity.DENSITY
        )
    assert migrated_density_rows
    for observation in migrated_density_rows:
        phase = observation.identity.species.phase
        if (
            phase.is_value
            and phase.value in CONDENSED_PHASES
            and observation.value.kind is ValueKind.POINT
        ):
            assert observation.value.point >= Decimal("100"), observation.observation_id


def test_d036_equipment_fk_resolves_through_context_row(tmp_path: Path) -> None:
    """d-036 ruling: boulliung's declared experiment reaches
    ``boulliung_2025_ssas_apparatus_and_run_conditions`` BY REFERENCE.
    Equipment values are read through the FK and never copied onto the
    experiment record."""
    extract = load_cached_safe_yaml(
        (
            REPO_ROOT
            / "data/literature/extracts/boulliung-2025-mercury-volatile-metals-magmatic.yaml"
        ).read_text(encoding="utf-8")
    )
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=True)
    experiment_id = "10.1016/j.chemgeo.2025.123018::experiment::ssas-hg-volatile-series"
    context_id = (
        "boulliung-2025-mercury-volatile-metals-magmatic"
        "::context::boulliung_2025_ssas_apparatus_and_run_conditions"
    )
    experiment = result.experiments[experiment_id]
    assert experiment.equipment_context_id == context_id

    # The reference resolves against the work record's context rows, and the
    # equipment values are readable through it.
    context = load_migrated_context(root)
    row = resolve_equipment_context(experiment, context)
    assert row is not None
    assert row["context_id"] == context_id
    assert row["type"] == "laboratory_conditions"
    assert row["equipment"]["cell_material"]["value"] == "silica tube"
    assert row["equipment"]["cell_material"]["locator"] == {
        "pdf_page_index": 8,
        "section": "2.1 Experiments",
    }
    assert row["equipment"]["crucible_material"]["value"] == "alumina"
    assert row["equipment"]["crucible_material"]["locator"] == {
        "pdf_page_index": 8,
        "section": "2.1 Experiments",
    }
    assert row["equipment"]["sample_container"]["value"] == "alumina crucible"
    ampoule_volume = next(
        fact
        for fact in row["equipment"]["other_facts"]["value"]
        if fact["name"] == "ampoule_volume_m3"
    )
    assert ampoule_volume["value"] == "4.4 x 10^-6"
    assert ampoule_volume["locator"] == {
        "pdf_page_index": 9,
        "section": "2.1 Experiments",
    }
    assert row["values"]["apparatus"]["furnace"] == "muffle furnace"

    # No duplication: the experiment record carries none of the row's
    # equipment keys or values; they exist in exactly one place.
    assert experiment.apparatus is not None
    assert experiment.apparatus.cell_material_and_liner is None
    experiment_text = yaml.safe_dump(to_plain(experiment))
    for key in (
        "cell_material",
        "crucible_material",
        "sample_container",
        "ampoule_volume_m3",
        "chamber_length_cm",
        "thermocouple",
        "silica tube",
    ):
        assert key not in experiment_text
    work_file = root / "data/literature/works/10.1016_j.chemgeo.2025.123018.yaml"
    work_text = work_file.read_text(encoding="utf-8")
    assert work_text.count("ampoule_volume_m3") == 1
    work_doc = yaml.safe_load(work_text)
    assert [row["context_id"] for row in work_doc["context"]] == [
        "boulliung-2025-mercury-volatile-metals-magmatic::context::boulliung_2025_ag_trace_doping_and_comparator",
        "boulliung-2025-mercury-volatile-metals-magmatic::context::boulliung_2025_hg_oxidation_state_and_fugacity",
        "boulliung-2025-mercury-volatile-metals-magmatic::context::boulliung_2025_ssas_apparatus_and_run_conditions",
        "boulliung-2025-mercury-volatile-metals-magmatic::context::boulliung_2025_starting_material_hg_and_trace_doping",
    ]

    # The FK round-trips through the persisted store.
    _, experiments, _ = load_migrated_store(root)
    assert experiments[experiment_id].equipment_context_id == context_id
    assert experiments[experiment_id].apparatus.cell_material_and_liner is None


def test_d036_migrator_links_equipment_context_rows(tmp_path: Path) -> None:
    """Fixture-level link rules: an equipment-bearing context row that names a
    declared experiment sets the FK; a context row without equipment evidence
    does not; a second equipment row for the same experiment is a typed
    registry issue, never a silent overwrite."""
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["experiments"] = [
        {
            "experiment_id": "fixture-series",
            "method": "knudsen_effusion",
            "locator": {"page": 2, "section": "experimental"},
        }
    ]
    extract["species"]["Na"]["context"] = [
        {
            "observation_id": "apparatus_row",
            "experiment": "fixture-series",
            "type": "laboratory_conditions",
            "locator": {"page": 3, "section": "experimental"},
            "units": "as printed",
            "equipment": {"cell_material": "alumina"},
            "values": {"quantity": "apparatus_note", "method_class": "method_only"},
        },
        {
            "observation_id": "characterization_row",
            "experiment": "fixture-series",
            "type": "characterization",
            "locator": {"page": 3, "section": "experimental"},
            "units": "as printed",
            "values": {"quantity": "sample_note", "method_class": "method_only"},
        },
        {
            "observation_id": "second_apparatus_row",
            "experiment": "fixture-series",
            "type": "apparatus",
            "locator": {"page": 4, "section": "experimental"},
            "units": "as printed",
            "equipment": {"cell_material": "platinum"},
            "values": {"quantity": "apparatus_note", "method_class": "method_only"},
        },
    ]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=True)
    experiment_id = next(
        eid for eid in result.experiments if eid.endswith("::experiment::fixture-series")
    )
    experiment = result.experiments[experiment_id]
    assert experiment.equipment_context_id == "fixture-source::context::apparatus_row"
    # The row without equipment evidence is context, not an equipment record.
    assert experiment.equipment_context_id != "fixture-source::context::characterization_row"
    # The second equipment row is a typed conflict, not a silent overwrite.
    conflicts = [
        issue
        for issue in result.registry_issues
        if issue.path.endswith(".equipment_context_id")
    ]
    assert len(conflicts) == 1
    assert conflicts[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert "second_apparatus_row" in conflicts[0].detail
    assert "apparatus_row" in conflicts[0].detail
    row = resolve_equipment_context(experiment, load_migrated_context(root))
    assert row["equipment"]["cell_material"] == "alumina"


def test_d036_equipment_context_row_naming_undeclared_experiment_refuses(
    tmp_path: Path,
) -> None:
    """A context row whose ``experiment:`` names no declared experiment is a
    typed registry refusal naming the missing id — never a manufactured
    pointer."""
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["Na"]["context"] = [
        {
            "observation_id": "apparatus_row",
            "experiment": "ghost-series",
            "type": "laboratory_conditions",
            "locator": {"page": 3, "section": "experimental"},
            "units": "as printed",
            "equipment": {"cell_material": "alumina"},
            "values": {"quantity": "apparatus_note", "method_class": "method_only"},
        }
    ]
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    assert not any(
        experiment.equipment_context_id is not None
        for experiment in result.experiments.values()
    )
    issues = [
        issue
        for issue in result.registry_issues
        if issue.path == "context[fixture-source::context::apparatus_row].experiment"
    ]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert "ghost-series" in issues[0].detail


def test_d036_dangling_equipment_context_fk_refuses_typed(tmp_path: Path) -> None:
    """A stored equipment_context_id that names no context row is a typed
    refusal naming the missing id — at resolution and at validation."""
    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    works, experiments, observations = load_migrated_store(root)
    experiment = next(iter(experiments.values()))
    assert experiment.equipment_context_id is None
    # Absence is not an error: no reference resolves to None.
    assert resolve_equipment_context(experiment, {}) is None

    dangling = "fixture-source::context::absent_equipment_row"
    ghost = replace(experiment, equipment_context_id=dangling)
    with pytest.raises(UnresolvedEquipmentContextError, match=re.escape(dangling)):
        resolve_equipment_context(ghost, {})
    report = validate_corpus(
        works, [ghost], observations, residuals=None, context_rows={}
    )
    issues = [
        issue
        for issue in report.hard_issues
        if issue.path.endswith(".equipment_context_id")
    ]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert dangling in issues[0].detail
    # A store carrying the row resolves clean.
    row = {"context_id": dangling, "equipment": {"cell_material": "alumina"}}
    assert resolve_equipment_context(ghost, {dangling: row}) is row
    report = validate_corpus(
        works, [ghost], observations, residuals=None, context_rows={dangling: row}
    )
    assert not any(
        issue.path.endswith(".equipment_context_id") for issue in report.issues
    )


def test_species_rail_janaf_token_migrates_under_ledger_label(tmp_path: Path) -> None:
    """The species-rail ledger's ``source_id: janaf`` names the compilation
    compared against, not a battery work; the migrated work is the ledger
    itself, labelled ``species-rail-differential``."""
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": "janaf::Mg-001:T=1363::nasa_cea_9::delta_fG_kJ_mol",
                        "source_id": "janaf",
                        "observation_id": "Mg-001",
                        "species": "Mg",
                        "comparison_quantity": "delta_fG_kJ_mol",
                        "temperature_K": 1363,
                        "table_kJ_mol": -500.0,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    ledger_works = [
        work for work in result.works.values() if "species-rail-differential" in work.source_ids
    ]
    assert len(ledger_works) == 1
    work = ledger_works[0]
    assert work.source_ids == ("species-rail-differential",)
    assert work.citation == "species-rail-differential"
    assert all("janaf" not in candidate.source_ids for candidate in result.works.values())
    assert "janaf" not in result.aliases
    assert result.aliases["species-rail-differential"] == work.work_id
    observation = result.observations["janaf::Mg-001:T=1363::nasa_cea_9::delta_fG_kJ_mol"]
    assert observation.source_id == "species-rail-differential"
    experiment_ids = result.experiments_by_work[work.work_id]
    assert experiment_ids == [f"{work.work_id}::species-rail-differential"]


def test_committed_aliases_pin_species_rail_ledger_not_janaf() -> None:
    """The alias registry resolves the ledger label to the historical work id
    (keeping experiment ids stable) and no longer claims a ``janaf`` work."""
    from simulator.battery.migrate import load_aliases

    aliases = load_aliases()
    assert "janaf" not in aliases
    assert aliases["species-rail-differential"] == citation_hash("janaf")
    assert aliases["janaf-4th"] == aliases["nist-janaf-4th"]

def test_species_rail_pankratz_token_also_files_under_ledger_label(tmp_path: Path) -> None:
    """Comparison-compilation tokens other than janaf must not land ledger
    residuals on the real compilation work (USBM B689)."""
    root = _write_min_tree(tmp_path)
    (root / "data" / "literature" / "species_rail_differential_ledger.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "metric_units": "kJ/mol",
                "points": [
                    {
                        "key": "pankratz-1987-usbm-b689::page-0003:T=298.15::nasa_cea_9::delta_fG_kJ_mol",
                        "source_id": "pankratz-1987-usbm-b689",
                        "observation_id": "page-0003",
                        "species": "MgO",
                        "comparison_quantity": "delta_fG_kJ_mol",
                        "temperature_K": 298.15,
                        "table_kJ_mol": -500.0,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    ledger_works = [
        work for work in result.works.values()
        if "species-rail-differential" in work.source_ids
    ]
    assert len(ledger_works) == 1
    work = ledger_works[0]
    assert all(
        "pankratz-1987-usbm-b689" not in candidate.source_ids
        for candidate in result.works.values()
    )
    observation = result.observations[
        "pankratz-1987-usbm-b689::page-0003:T=298.15::nasa_cea_9::delta_fG_kJ_mol"
    ]
    assert observation.source_id == "species-rail-differential"
    assert result.experiments_by_work[work.work_id] == [
        f"{work.work_id}::species-rail-differential"
    ]

# ---------------------------------------------------------------------------
# 2026-09-22 hardening (latent, none live in the corpus): cross-work
# equipment FK refusal, extracts-v2 orphan siblings on delete/rename, and a
# typed error for duplicate context ids.
# ---------------------------------------------------------------------------


def _named_extract(source_id: str, doi: str) -> dict:
    doc = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    doc["source_id"] = source_id
    doc["source"]["doi"] = doi
    doc["source"]["citation"] = f"{source_id}, A. (2026), J 1:1, DOI {doi}"
    return doc


def _write_multi_extract_tree(root: Path, extracts: list[tuple[str, dict]]) -> Path:
    """_write_min_tree with several named extracts, each declared in INDEX."""
    _write_min_tree(root, extracts[0][1])
    extracts_dir = root / "data" / "literature" / "extracts"
    (extracts_dir / "fixture-source.yaml").unlink()
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    template = index["sources"].pop(0)
    index["sources"] = []
    for stem, doc in extracts:
        (extracts_dir / f"{stem}.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        entry = yaml.safe_load(yaml.safe_dump(template))
        entry["source_id"] = doc["source_id"]
        entry["doi"] = doc["source"]["doi"]
        entry["citation"] = doc["source"]["citation"]
        index["sources"].append(entry)
    index_path.write_text(yaml.safe_dump(index, sort_keys=False), encoding="utf-8")
    return root


def test_stale_doi_alias_is_reassigned_in_one_pass_and_then_idempotent(
    tmp_path: Path,
) -> None:
    doi = "10.1234/shared"
    owner = _named_extract("aaa-owner", doi)
    survivor = _named_extract("bbb-survivor", doi)
    root = _write_multi_extract_tree(
        tmp_path, [("aaa-owner", owner), ("bbb-survivor", survivor)]
    )
    works_dir = root / "data" / "literature" / "works"
    aliases_path = works_dir / "ALIASES.yaml"
    dump_yaml(
        {
            "schema_version": "battery_work_aliases.v1",
            "aliases": {
                "aaa-owner": "owner-work",
                "bbb-survivor": "survivor-work",
            },
        },
        aliases_path,
    )

    first = migrate(root, write=True)
    owner_work = next(
        work for work in first.works.values() if "aaa-owner" in work.source_ids
    )
    survivor_work = next(
        work for work in first.works.values() if "bbb-survivor" in work.source_ids
    )
    assert owner_work.work_id != survivor_work.work_id
    assert first.aliases[doi] == owner_work.work_id

    aliases_doc = yaml.safe_load(aliases_path.read_text(encoding="utf-8"))
    aliases_doc["aliases"]["manual-fixture-alias"] = survivor_work.work_id
    aliases_path.write_text(
        yaml.safe_dump(aliases_doc, sort_keys=False), encoding="utf-8"
    )
    (root / "data" / "literature" / "extracts" / "aaa-owner.yaml").unlink()
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index_doc = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index_doc["sources"] = [
        row for row in index_doc["sources"] if row["source_id"] != "aaa-owner"
    ]
    index_path.write_text(
        yaml.safe_dump(index_doc, sort_keys=False), encoding="utf-8"
    )

    second = migrate(root, write=True)
    surviving_work_id = next(
        work.work_id
        for work in second.works.values()
        if "bbb-survivor" in work.source_ids
    )
    second_aliases = yaml.safe_load(aliases_path.read_text(encoding="utf-8"))[
        "aliases"
    ]
    assert second_aliases[doi] == surviving_work_id
    assert second_aliases["manual-fixture-alias"] == surviving_work_id

    output_dirs = (
        works_dir,
        root / "data" / "literature" / "extracts-v2",
        root / "data" / "literature" / "observations-v2",
        root / "data" / "battery",
    )

    def output_bytes() -> dict[Path, bytes]:
        return {
            path.relative_to(root): path.read_bytes()
            for directory in output_dirs
            for path in directory.rglob("*")
            if path.is_file()
        }

    second_bytes = output_bytes()
    migrate(root, write=True)
    assert output_bytes() == second_bytes


def test_live_target_doi_alias_is_preserved_for_later_sources(tmp_path: Path) -> None:
    doi = "10.1234/shared"
    extracts = [
        ("a", _named_extract("a", doi)),
        ("b", _named_extract("b", doi)),
        ("c", _named_extract("c", "10.1234/primary")),
    ]
    root = _write_multi_extract_tree(tmp_path, extracts)
    aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    dump_yaml(
        {
            "schema_version": "battery_work_aliases.v1",
            "aliases": {"a": "A", "b": "B", "c": "C", doi: "C"},
        },
        aliases_path,
    )

    result = migrate(root, write=True)
    assert set(result.works) == {"A", "B", "C"}
    assert result.aliases[doi] == "C"
    resolved, _ = work_id_for(
        citation="New source sharing historical DOI",
        doi=doi,
        source_id="new-source",
        aliases=result.aliases,
    )
    assert resolved == "C"


def test_late_live_extract_keeps_carried_doi_alias(tmp_path: Path) -> None:
    doi = "10.1234/shared"
    extracts = [
        ("a", _named_extract("a", doi)),
        ("b", _named_extract("b", doi)),
        ("c", _named_extract("c", "10.1234/primary")),
    ]
    root = _write_multi_extract_tree(tmp_path, extracts)
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index_doc = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index_doc["sources"] = [
        row for row in index_doc["sources"] if row["source_id"] != "c"
    ]
    index_path.write_text(yaml.safe_dump(index_doc, sort_keys=False), encoding="utf-8")
    aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    dump_yaml(
        {
            "schema_version": "battery_work_aliases.v1",
            "aliases": {"a": "A", "b": "B", "c": "C", doi: "C"},
        },
        aliases_path,
    )

    result = migrate(root, write=False)

    assert "C" in result.works
    assert result.aliases[doi] == "C"


def test_late_compilation_work_keeps_carried_doi_alias(tmp_path: Path) -> None:
    doi = "10.1234/shared"
    root = _write_multi_extract_tree(
        tmp_path, [("a", _named_extract("a", "10.1234/primary"))]
    )
    manifest = (
        root
        / "data"
        / "literature"
        / "compilations"
        / "fixture"
        / "manifest.yaml"
    )
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        yaml.safe_dump(
            {
                "source_id": "compilation-source",
                "source": {"citation": "Compilation fixture"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    dump_yaml(
        {
            "schema_version": "battery_work_aliases.v1",
            "aliases": {"a": "A", "compilation-source": "COMP", doi: "COMP"},
        },
        aliases_path,
    )

    result = migrate(root, write=False)

    assert "COMP" in result.works
    assert result.aliases[doi] == "COMP"


def test_deleted_index_only_survivor_reclaims_doi_in_first_pass(tmp_path: Path) -> None:
    doi = "10.1234/shared"
    root = _write_multi_extract_tree(
        tmp_path, [("bbb-survivor", _named_extract("bbb-survivor", doi))]
    )
    (root / "data" / "literature" / "extracts" / "bbb-survivor.yaml").unlink()
    aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
    dump_yaml(
        {
            "schema_version": "battery_work_aliases.v1",
            "aliases": {
                "aaa-deleted-owner": "owner-work",
                "bbb-survivor": "survivor-work",
                doi: "owner-work",
            },
        },
        aliases_path,
    )

    result = migrate(root, write=False)

    assert set(result.works) == {"survivor-work"}
    assert result.aliases[doi] == "survivor-work"


def test_shared_doi_claimant_is_independent_of_index_order(tmp_path: Path) -> None:
    doi = "10.1234/shared"
    for carried_doi_owner in (None, "deleted-owner"):
        claimants = []
        for order in (("a", "b"), ("b", "a")):
            root = _write_multi_extract_tree(
                tmp_path / f"{carried_doi_owner}-{''.join(order)}",
                [(source_id, _named_extract(source_id, doi)) for source_id in order],
            )
            aliases_path = root / "data" / "literature" / "works" / "ALIASES.yaml"
            aliases = {"a": "A", "b": "B"}
            if carried_doi_owner is not None:
                aliases[doi] = carried_doi_owner
            dump_yaml(
                {"schema_version": "battery_work_aliases.v1", "aliases": aliases},
                aliases_path,
            )

            result = migrate(root, write=False)

            claimants.append(result.aliases[doi])

        assert claimants == ["A", "A"]


def _equipment_context_row(observation_id: str, experiment: object) -> dict:
    return {
        "observation_id": observation_id,
        "experiment": experiment,
        "type": "apparatus",
        "locator": {"page": 3, "section": "experimental"},
        "units": "as printed",
        "equipment": {"cell_material": "alumina"},
        "values": {"quantity": "apparatus_note", "method_class": "method_only"},
    }


def test_equipment_fk_refuses_a_cross_work_context_row(tmp_path: Path) -> None:
    """An equipment-bearing context row naming another work's experiment
    through a qualified ``::`` id must not set that experiment's FK. The
    registry records a typed referential_integrity refusal instead."""
    victim = _named_extract("aaa-victim", "10.1234/VICTIM")
    victim["experiments"] = [
        {
            "experiment_id": "vic-series",
            "method": "knudsen_effusion",
            "locator": {"page": 2, "section": "experimental"},
        }
    ]
    root = _write_multi_extract_tree(tmp_path, [("aaa-victim", victim)])
    victim_experiment_id = next(
        eid
        for eid in migrate(root, write=False).experiments
        if eid.endswith("::experiment::vic-series")
    )
    attacker = _named_extract("zzz-attacker", "10.1234/ATTACK")
    attacker["species"]["Na"]["context"] = [
        _equipment_context_row("evil_eq", victim_experiment_id)
    ]
    root = _write_multi_extract_tree(
        tmp_path / "run", [("aaa-victim", victim), ("zzz-attacker", attacker)]
    )
    result = migrate(root, write=True)
    experiment = result.experiments[victim_experiment_id]
    assert experiment.equipment_context_id is None
    issues = [
        issue
        for issue in result.registry_issues
        if issue.path == "context[zzz-attacker::context::evil_eq].experiment"
    ]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert victim_experiment_id in issues[0].detail
    assert experiment.work_id in issues[0].detail
    # No FK means nothing resolves to the foreign row.
    assert resolve_equipment_context(experiment, load_migrated_context(root)) is None


def test_equipment_fk_allows_a_same_work_qualified_reference(tmp_path: Path) -> None:
    """The cross-work refusal must not over-fire: two extracts aliasing one
    work (same DOI) may share an experiment through its qualified id."""
    first = _named_extract("aaa-first", "10.1234/SHARED")
    first["experiments"] = [
        {
            "experiment_id": "shared-series",
            "method": "knudsen_effusion",
            "locator": {"page": 2, "section": "experimental"},
        }
    ]
    root = _write_multi_extract_tree(tmp_path, [("aaa-first", first)])
    experiment_id = next(
        eid
        for eid in migrate(root, write=False).experiments
        if eid.endswith("::experiment::shared-series")
    )
    second = _named_extract("bbb-second", "10.1234/SHARED")
    second["species"]["Na"]["context"] = [
        _equipment_context_row("shared_apparatus", experiment_id)
    ]
    root = _write_multi_extract_tree(
        tmp_path / "run", [("aaa-first", first), ("bbb-second", second)]
    )
    result = migrate(root, write=True)
    experiment = result.experiments[experiment_id]
    assert experiment.equipment_context_id == "bbb-second::context::shared_apparatus"
    row = resolve_equipment_context(experiment, load_migrated_context(root))
    assert row["equipment"]["cell_material"] == "alumina"


def test_validate_flags_equipment_fk_work_mismatch(tmp_path: Path) -> None:
    """validate_corpus reports a stored FK whose context row belongs to a
    different work — the same invariant the migrator refuses to write."""
    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    works, experiments, observations = load_migrated_store(root)
    experiment = next(iter(experiments.values()))
    fk = "other-source::context::foreign_equipment"
    ghost = replace(experiment, equipment_context_id=fk)
    foreign_row = {
        "context_id": fk,
        "work_id": "10.9999/OTHER",
        "equipment": {"cell_material": "alumina"},
    }
    report = validate_corpus(
        works, [ghost], observations, residuals=None, context_rows={fk: foreign_row}
    )
    issues = [
        issue
        for issue in report.hard_issues
        if issue.path.endswith(".equipment_context_id")
    ]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert "10.9999/OTHER" in issues[0].detail
    assert experiment.work_id in issues[0].detail
    # A same-work row stays clean.
    own_row = dict(foreign_row, work_id=experiment.work_id)
    report = validate_corpus(
        works, [ghost], observations, residuals=None, context_rows={fk: own_row}
    )
    assert not any(
        issue.path.endswith(".equipment_context_id") for issue in report.issues
    )


def test_write_outputs_unlinks_extracts_v2_orphan_on_delete(tmp_path: Path) -> None:
    """Deleting an extract must remove its extracts-v2 sibling: extracts-v2
    has no wipe-all path, so a stale sibling would re-enter the store on
    every load."""
    keep = _named_extract("aaa-keep", "10.1234/KEEP")
    gone = _named_extract("bbb-gone", "10.1234/GONE")
    root = _write_multi_extract_tree(
        tmp_path, [("aaa-keep", keep), ("bbb-gone", gone)]
    )
    migrate(root, write=True)
    extracts_v2 = root / "data" / "literature" / "extracts-v2"
    assert (extracts_v2 / "aaa-keep.yaml").is_file()
    assert (extracts_v2 / "bbb-gone.yaml").is_file()
    (root / "data" / "literature" / "extracts" / "bbb-gone.yaml").unlink()
    migrate(root, write=True)
    assert not (extracts_v2 / "bbb-gone.yaml").exists()
    assert (extracts_v2 / "aaa-keep.yaml").is_file()
    _, _, observations = load_migrated_store(root)
    assert not any(oid.startswith("bbb-gone") for oid in observations)
    assert sum(1 for oid in observations if oid.startswith("aaa-keep")) == 2


def test_write_outputs_unlinks_extracts_v2_orphan_on_rename(tmp_path: Path) -> None:
    """Renaming an extract (same DOI, new stem and source_id) must remove the
    old extracts-v2 sibling. Experiment ids are work-scoped, so a surviving
    sibling would load the same printed data twice under two source ids."""
    old = _named_extract("bbb-old", "10.1234/SAME")
    root = _write_multi_extract_tree(tmp_path, [("bbb-old", old)])
    migrate(root, write=True)
    extracts_v2 = root / "data" / "literature" / "extracts-v2"
    assert (extracts_v2 / "bbb-old.yaml").is_file()
    (root / "data" / "literature" / "extracts" / "bbb-old.yaml").unlink()
    new = _named_extract("ccc-new", "10.1234/SAME")
    (root / "data" / "literature" / "extracts" / "ccc-new.yaml").write_text(
        yaml.safe_dump(new, sort_keys=False), encoding="utf-8"
    )
    index_path = root / "data" / "literature" / "INDEX.yaml"
    index = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    for source in index["sources"]:
        if source["source_id"] == "bbb-old":
            source["source_id"] = "ccc-new"
    index_path.write_text(yaml.safe_dump(index, sort_keys=False), encoding="utf-8")
    migrate(root, write=True)
    assert not (extracts_v2 / "bbb-old.yaml").exists()
    assert (extracts_v2 / "ccc-new.yaml").is_file()
    _, experiments, observations = load_migrated_store(root)
    old_obs = [oid for oid in observations if oid.startswith("bbb-old")]
    new_obs = [oid for oid in observations if oid.startswith("ccc-new")]
    assert old_obs == []
    assert len(new_obs) == 2
    # No double count: each loaded row resolves to a live experiment.
    assert all(observations[oid].experiment_id in experiments for oid in new_obs)


def test_duplicate_context_id_raises_typed(tmp_path: Path) -> None:
    """Two context rows under one work reusing an observation_id abort the
    run with a typed DuplicateContextIdError — never a silent last-wins row
    loss that could point an equipment FK at the wrong row."""
    extract = _named_extract("dup-ctx", "10.1234/DUP")
    extract["experiments"] = [
        {
            "experiment_id": "s",
            "method": "knudsen_effusion",
            "locator": {"page": 2, "section": "experimental"},
        }
    ]
    extract["species"]["Na"]["context"] = [_equipment_context_row("same_id", "s")]
    extract["species"]["K"] = {
        "context": [
            {
                "observation_id": "same_id",
                "type": "characterization",
                "locator": {"page": 4, "section": "experimental"},
                "units": "as printed",
                "values": {"quantity": "sample_note", "method_class": "method_only"},
            }
        ]
    }
    root = _write_multi_extract_tree(tmp_path, [("dup-ctx", extract)])
    with pytest.raises(DuplicateContextIdError, match="dup-ctx::context::same_id"):
        migrate(root, write=False)


def _bench_experiment_extract(source_id: str, doi: str, bench: str, experiment: str) -> dict:
    doc = _named_extract(source_id, doi)
    doc["benches"] = [
        {"id": bench, "identity": {"basis": "described_in_this_work"}}
    ]
    doc["experiments"] = [
        {
            "experiment_id": experiment,
            "method": "knudsen_effusion",
            "bench_id": bench,
            "locator": {"page": 2, "section": "experimental"},
        }
    ]
    return doc


def test_cross_work_bench_and_experiment_ids_are_refused(tmp_path: Path) -> None:
    """A qualified bench or experiment id from another work is not a link.

    The registry records referential_integrity and writes neither the bench
    entry nor the foreign key. The victim records stay owned by the victim.
    """
    victim = _bench_experiment_extract(
        "aaa-victim", "10.1234/VICTIM", "vic-bench", "vic-series"
    )
    root = _write_multi_extract_tree(tmp_path, [("aaa-victim", victim)])
    lifted = migrate(root, write=False)
    victim_bench_id = next(bid for bid in lifted.benches if bid.endswith("::bench::vic-bench"))
    victim_experiment_id = next(
        eid for eid in lifted.experiments if eid.endswith("::experiment::vic-series")
    )
    stolen = "10.1234/victim::bench::stolen"
    attacker = _named_extract("zzz-attacker", "10.1234/ATTACK")
    attacker["benches"] = [
        {"id": stolen, "identity": {"basis": "described_in_this_work"}}
    ]
    attacker["experiments"] = [
        {
            "experiment_id": victim_experiment_id,
            "method": "knudsen_effusion",
            "locator": {"page": 1, "section": "experimental"},
        },
        {
            "experiment_id": "atk",
            "method": "knudsen_effusion",
            "bench_id": victim_bench_id,
            "locator": {"page": 2, "section": "experimental"},
        },
    ]
    attacker["species"]["Na"]["observations"][0]["experiment"] = victim_experiment_id
    root = _write_multi_extract_tree(
        tmp_path / "run", [("aaa-victim", victim), ("zzz-attacker", attacker)]
    )
    result = migrate(root, write=False)
    assert stolen not in result.benches
    assert result.benches[victim_bench_id].work_id != next(
        exp.work_id
        for eid, exp in result.experiments.items()
        if eid.endswith("::experiment::atk")
    )
    attacker_experiment = next(
        exp for eid, exp in result.experiments.items() if eid.endswith("::experiment::atk")
    )
    assert attacker_experiment.bench_id is None
    assert victim_experiment_id not in result.experiments_by_work[attacker_experiment.work_id]
    attacker_obs = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "zzz-attacker"
    ]
    assert attacker_obs
    assert all(obs.experiment_id != victim_experiment_id for obs in attacker_obs)
    issues = [
        issue
        for issue in result.registry_issues
        if issue.reason is RefusalReason.REFERENTIAL_INTEGRITY
        and "outside work" in issue.detail
    ]
    paths = {issue.path for issue in issues}
    assert f"bench[{stolen}]" in paths
    assert any(path.endswith(".bench_id") and "atk" in path for path in paths)
    assert any(path.startswith("observation[zzz-attacker::") and path.endswith(".experiment") for path in paths)
    assert any(path == f"experiment[{victim_experiment_id}]" for path in paths)
    assert all(victim_bench_id in issue.detail or stolen in issue.detail or victim_experiment_id in issue.detail for issue in issues)


def test_same_work_qualified_bench_and_experiment_resolve(tmp_path: Path) -> None:
    """Two extracts of one work may name that work's bench and experiment
    by the qualified id. The cross-work refusal must not fire."""
    first = _bench_experiment_extract(
        "aaa-first", "10.1234/SHARED", "shared-bench", "shared-series"
    )
    root = _write_multi_extract_tree(tmp_path, [("aaa-first", first)])
    lifted = migrate(root, write=False)
    bench_id = next(bid for bid in lifted.benches if bid.endswith("::bench::shared-bench"))
    experiment_id = next(
        eid for eid in lifted.experiments if eid.endswith("::experiment::shared-series")
    )
    second = _named_extract("bbb-second", "10.1234/SHARED")
    second["experiments"] = [
        {
            "experiment_id": "second-series",
            "method": "knudsen_effusion",
            "bench_id": bench_id,
            "locator": {"page": 3, "section": "experimental"},
        }
    ]
    second["species"]["Na"]["observations"][0]["experiment"] = experiment_id
    root = _write_multi_extract_tree(
        tmp_path / "run", [("aaa-first", first), ("bbb-second", second)]
    )
    result = migrate(root, write=False)
    second_experiment = next(
        exp for eid, exp in result.experiments.items() if eid.endswith("::experiment::second-series")
    )
    assert second_experiment.bench_id == bench_id
    assert result.benches[bench_id].work_id == second_experiment.work_id
    second_obs = [
        obs for obs in result.observations.values() if obs.source_id == "bbb-second"
    ]
    assert second_obs
    assert all(obs.experiment_id == experiment_id for obs in second_obs)
    assert not any("outside work" in issue.detail for issue in result.registry_issues)


def test_validate_flags_cross_work_bench_and_observation(tmp_path: Path) -> None:
    """A hand-edited store whose bench or experiment belongs to another work
    is the same referential_integrity failure the migrator refuses to write."""
    root = _write_min_tree(tmp_path)
    migrate(root, write=True)
    works, experiments, observations = load_migrated_store(root)
    experiment = next(iter(experiments.values()))
    related = [
        obs for obs in observations.values() if obs.experiment_id == experiment.experiment_id
    ]
    obs = related[0]
    foreign_bench = Bench(
        id="10.9999/OTHER::bench::foreign",
        work_id="10.9999/OTHER",
        identity=BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
    )
    mismatched = replace(experiment, bench_id=foreign_bench.id)
    report = validate_corpus(
        works,
        [mismatched],
        related,
        benches={foreign_bench.id: foreign_bench},
    )
    bench_issues = [
        issue
        for issue in report.hard_issues
        if issue.path.endswith(".bench_id") and "belongs to work" in issue.detail
    ]
    assert len(bench_issues) == 1
    assert bench_issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert "10.9999/OTHER" in bench_issues[0].detail
    assert experiment.work_id in bench_issues[0].detail
    own_bench = replace(foreign_bench, id="own-bench", work_id=experiment.work_id)
    report = validate_corpus(
        works,
        [replace(experiment, bench_id=own_bench.id)],
        related,
        benches={own_bench.id: own_bench},
    )
    assert not any(
        issue.path.endswith(".bench_id") and "belongs to work" in issue.detail
        for issue in report.issues
    )

    own = next(work for work in works.values() if obs.source_id in work.source_ids)
    foreign_work = replace(
        own, work_id="10.9999/OTHER", source_ids=("other-source",), doi="10.9999/OTHER"
    )
    foreign_exp = replace(
        experiment,
        experiment_id="10.9999/OTHER::experiment::foreign",
        work_id=foreign_work.work_id,
    )
    ghost = replace(obs, experiment_id=foreign_exp.experiment_id)
    report = validate_corpus(
        [own, foreign_work], [experiment, foreign_exp], [ghost]
    )
    obs_issues = [
        issue
        for issue in report.hard_issues
        if issue.path.endswith(".experiment_id") and "belongs to work" in issue.detail
    ]
    assert len(obs_issues) == 1
    assert obs_issues[0].reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert foreign_work.work_id in obs_issues[0].detail
    assert own.work_id in obs_issues[0].detail
    report = validate_corpus(works, experiments, observations)
    assert not any("belongs to work" in issue.detail for issue in report.issues)
def test_g4_compilation_record_path_predicate() -> None:
    assert is_compilation_record_path(
        "data/literature/compilations/robie-hemingway-fisher-1978-usgs-b1452/"
        "records/robie-hemingway-fisher-1978-usgs-b1452-0003.json"
    )
    assert not is_compilation_record_path(
        "data/literature/compilations/janaf/tables/Al-001.yaml"
    )
    assert not is_compilation_record_path("ocr/missing.md")
    assert not is_compilation_record_path("raw/source/file.pdf")


def test_g4_compilation_record_registers_index_asset(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path)
    dest = _copy_compilation_record(
        root,
        "robie-hemingway-fisher-1978-usgs-b1452",
        "robie-hemingway-fisher-1978-usgs-b1452-0003.json",
    )
    result = migrate(root, write=False)
    rel = dest.relative_to(root).as_posix()
    asset_id = compilation_record_asset_id(rel)
    obs_list = [
        obs
        for oid, obs in result.observations.items()
        if "robie-hemingway-fisher-1978-usgs-b1452-0003" in oid
    ]
    assert obs_list
    assert all(obs.read_from == asset_id for obs in obs_list)
    assert all(obs.locator.source_path == rel for obs in obs_list)
    assert not any(
        "has no matching INDEX asset" in (entry.why or "") for entry in result.queue
    )
    works = [
        work
        for work in result.works.values()
        if "robie-hemingway-fisher-1978-usgs-b1452" in work.source_ids
    ]
    assert len(works) == 1
    assets = {f.asset_id: f for f in works[0].source_files.files}
    assert asset_id in assets
    assert assets[asset_id].role is AssetRole.COMPILATION_RECORD
    assert assets[asset_id].path == rel
    assert all(obs.read_from in assets for obs in obs_list)


def test_g4_compilation_record_asset_mutation_proof(tmp_path: Path) -> None:
    from simulator.battery import migrate as migrate_mod

    root = _write_min_tree(tmp_path)
    dest = _copy_compilation_record(
        root,
        "robie-hemingway-fisher-1978-usgs-b1452",
        "robie-hemingway-fisher-1978-usgs-b1452-0003.json",
    )
    rel = dest.relative_to(root).as_posix()

    live = migrate(root, write=False)
    live_obs = next(
        obs
        for oid, obs in live.observations.items()
        if "robie-hemingway-fisher-1978-usgs-b1452-0003" in oid
    )
    assert live_obs.read_from == compilation_record_asset_id(rel)
    assert not any(
        "has no matching INDEX asset" in (entry.why or "") for entry in live.queue
    )

    saved = migrate_mod.is_compilation_record_path
    migrate_mod.is_compilation_record_path = lambda _path: False  # type: ignore[assignment]
    try:
        mutant = migrate(root, write=False)
        assert any(
            "has no matching INDEX asset" in (entry.why or "") for entry in mutant.queue
        )
        mutant_obs = next(
            obs
            for oid, obs in mutant.observations.items()
            if "robie-hemingway-fisher-1978-usgs-b1452-0003" in oid
        )
        assert str(mutant_obs.read_from).startswith("unknown")
    finally:
        migrate_mod.is_compilation_record_path = saved

    restored = migrate(root, write=False)
    restored_obs = next(
        obs
        for oid, obs in restored.observations.items()
        if "robie-hemingway-fisher-1978-usgs-b1452-0003" in oid
    )
    assert restored_obs.read_from == compilation_record_asset_id(rel)
    assert not any(
        "has no matching INDEX asset" in (entry.why or "") for entry in restored.queue
    )


def test_g4_choose_read_from_compilation_does_not_fall_through_to_pdf() -> None:
    from simulator.battery.records import Locator, SourceFile, SourceFiles, Work, State

    work = Work(
        work_id="w",
        citation="c",
        source_ids=("robie-hemingway-fisher-1978-usgs-b1452",),
        source_files=SourceFiles(
            corpus_repo="regolith-corpus",
            corpus_commit=State.unknown("test"),
            files=(
                SourceFile(
                    asset_id="pdf:robie-hemingway-fisher-1978-usgs-b1452",
                    role=AssetRole.PDF,
                    path="raw/robie-hemingway-fisher-1978-usgs-b1452/file.pdf",
                    sha256=State.unknown("test"),
                ),
                SourceFile(
                    asset_id="unknown:robie-hemingway-fisher-1978-usgs-b1452",
                    role=AssetRole.PDFTOTEXT,
                    path="unknown",
                    sha256=State.unknown("test"),
                ),
            ),
        ),
    )
    locator = Locator(
        source_path=(
            "data/literature/compilations/robie-hemingway-fisher-1978-usgs-b1452/"
            "records/robie-hemingway-fisher-1978-usgs-b1452-0003.json"
        )
    )
    read_from = choose_read_from(work, locator)
    assert str(read_from).startswith("unknown")
    assert not str(read_from).startswith("pdf:")


def test_residue_component_quantity_aliases_keep_printed_values_and_missing_cells() -> None:
    from decimal import Decimal

    from simulator.battery.enums import QUANTITY_UNITS, Quantity
    from simulator.battery.migrate import map_quantity, select_declared_source

    cases = (
        (
            "open_furnace_residue_composition_vs_time",
            "residue_ppm",
            "ppm by mass in quenched glass",
            "759.6",
        ),
        (
            "residue_composition_vs_time",
            "Al2O3_wt_pct",
            "wt % (100% normalized) as published",
            "3.57",
        ),
    )
    assert QUANTITY_UNITS[Quantity.RESIDUE_COMPONENT_COMPOSITION] == "subtype_defined"
    for legacy_quantity, field, units, printed_value in cases:
        payload = {"quantity": legacy_quantity, field: printed_value}
        quantity, reason = map_quantity("rate_series", payload, units=units)
        assert quantity.is_value and quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        assert reason is None

        selected = select_declared_source(quantity.value, units, payload)
        assert selected.available
        assert selected.field_name == field
        assert selected.amount == Decimal(printed_value)

        missing = select_declared_source(quantity.value, units, {field: None})
        assert not missing.available
        assert "null" in (missing.reason or "")


def test_residue_series_scores_every_parseable_printed_oxide(
    tmp_path: Path,
) -> None:
    from simulator.battery.migrate import _mass_loss_oxide_map_from_mapping

    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-026-markova-1984.yaml").read_text(
            encoding="utf-8"
        )
    )
    row = next(
        observation
        for observation in source["species"]["SiO2"]["observations"]
        if observation.get("observation_id")
        == "markova_1984_table2_residual_melt_VI_lherzolite"
    )
    row["values"]["series"] = [
        {
            "T_C": 1475,
            "mass_loss_pct": "1.46",
            "SiO2_wt_pct": "44.4",
            "TiO2_wt_pct": "1.23",
            "Na2O_wt_pct": "0.44",
        }
    ]
    assert _mass_loss_oxide_map_from_mapping(row["values"]["series"][0]) == {
        "SiO2": Decimal("44.4"),
        "TiO2": Decimal("1.23"),
        "Na2O": Decimal("0.44"),
    }
    migrated = _migrate_real_extract(
        tmp_path, "kems-026-markova-1984.yaml", extract_doc=source
    )
    cells = {
        observation.identity.species.formula: observation.value.point
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.observation_id.startswith(
            "kems-026-markova-1984::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
        and observation.identity.species.formula in {"SiO2", "TiO2", "Na2O"}
        and observation.value.kind is ValueKind.POINT
    }
    assert cells == {
        "SiO2": Decimal("44.4"),
        "TiO2": Decimal("1.23"),
        "Na2O": Decimal("0.44"),
    }


def test_unparseable_residue_oxide_field_is_a_typed_refusal(
    tmp_path: Path,
) -> None:
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-026-markova-1984.yaml").read_text(
            encoding="utf-8"
        )
    )
    row = next(
        observation
        for observation in source["species"]["SiO2"]["observations"]
        if observation.get("observation_id")
        == "markova_1984_table2_residual_melt_VI_lherzolite"
    )
    row["values"]["series"] = [
        {"T_C": 1475, "SiO2_wt_pct": "44.4", "UnobtainiumO2_wt_pct": "0.2"}
    ]
    migrated = _migrate_real_extract(
        tmp_path, "kems-026-markova-1984.yaml", extract_doc=source
    )
    issues = [
        issue
        for issue in migrated.validation.issues
        if "UnobtainiumO2_wt_pct" in issue.path
    ]
    assert len(issues) == 1
    assert issues[0].reason is RefusalReason.INVALID_SOURCE
    assert "parseable oxide formula" in issues[0].detail


def test_ivanova_residue_ordinal_ids_keep_their_printed_components(
    tmp_path: Path,
) -> None:
    source_id = "ivanova-2018-spinel-rich-cai-evaporation"
    migrated = _migrate_real_extract(tmp_path, f"{source_id}.yaml")
    stored_payload = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts-v2" / f"{source_id}.yaml").read_text(
            encoding="utf-8"
        )
    )
    stored = [
        observation_from_plain(row)
        for row in stored_payload["observations"]
        if row["identity"]["quantity"].get("value")
        == "residue_component_composition"
    ]
    actual = [
        observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]

    def by_id(observations):
        return {
            observation.observation_id: (
                observation.identity.species.formula,
                observation.value.point,
            )
            for observation in observations
        }

    expected_by_id = by_id(stored)
    assert len(expected_by_id) == 32
    assert by_id(actual) == expected_by_id


def test_appended_residue_oxide_does_not_move_ordinal_component_ids(
    tmp_path: Path,
) -> None:
    source_id = "ivanova-2018-spinel-rich-cai-evaporation"
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts" / f"{source_id}.yaml").read_text(
            encoding="utf-8"
        )
    )
    row = next(
        observation
        for observation in source["species"]["CaO"]["observations"]
        if observation.get("observation_id")
        == "ivanova_2018_table1_residue_composition"
    )
    for point in row["values"]["series"]:
        point["TiO2_wt_pct"] = "1.11"
    migrated = _migrate_real_extract(
        tmp_path, f"{source_id}.yaml", extract_doc=source
    )
    stored_payload = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts-v2" / f"{source_id}.yaml").read_text(
            encoding="utf-8"
        )
    )
    stored_silica = {
        row["observation_id"]: (
            row["identity"]["species"]["formula"],
            Decimal(row["value"]["point"]),
        )
        for row in stored_payload["observations"]
        if row["identity"]["quantity"].get("value")
        == "residue_component_composition"
        and row["identity"]["species"]["formula"] == "SiO2"
    }
    migrated_silica = {
        observation.observation_id: (
            observation.identity.species.formula,
            observation.value.point,
        )
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.identity.species.formula == "SiO2"
    }
    migrated_titania = [
        observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.identity.species.formula == "TiO2"
    ]
    assert len(stored_silica) == 8
    assert migrated_silica == stored_silica
    assert len(migrated_titania) == 8
    assert all(obs.value.point == Decimal("1.11") for obs in migrated_titania)
    assert len({obs.observation_id for obs in migrated_titania}) == 8
    assert all(
        "::field:TiO2:row:" in obs.observation_id for obs in migrated_titania
    )
    assert not (set(stored_silica) & {obs.observation_id for obs in migrated_titania})


def test_quantity_absent_activity_row_is_not_misclassified_as_residue(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import AdmissionStatus

    source_id = "kang-2007-sio2-activity-cas-low-silica"
    migrated = _migrate_real_extract(tmp_path, f"{source_id}.yaml")
    activity = [
        observation
        for observation in migrated.observations.values()
        if observation.observation_id.endswith(
            "::kang_2007_t2_sample_301_sio2_activity"
        )
    ]
    assert len(activity) == 1
    assert activity[0].identity.quantity.is_value
    assert activity[0].identity.quantity.value is Quantity.ACTIVITY
    assert activity[0].value.point == Decimal("0.00102")
    assert activity[0].admission.status is AdmissionStatus.ADMITTED


def test_markova_residue_default_admission_survives_printed_composition_maps(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import AdmissionStatus

    source_id = "kems-026-markova-1984"
    migrated = _migrate_real_extract(tmp_path, f"{source_id}.yaml")
    residue = [
        observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert len(residue) == 110
    assert all(obs.admission.status is AdmissionStatus.ADMITTED for obs in residue)
    assert all(
        obs.admission.reason
        and obs.admission.reason.startswith("admission_defaulted:")
        and "d-056" in obs.admission.reason
        for obs in residue
    )
    stored_payload = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts-v2" / f"{source_id}.yaml").read_text(
            encoding="utf-8"
        )
    )
    stored_mass_loss = [
        observation_from_plain(row)
        for row in stored_payload["observations"]
        if row["identity"]["quantity"].get("value") == "mass_loss_fraction"
    ]
    migrated_mass_loss = [
        observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    ]
    def by_series_temperature(observations):
        # The content hash in the observation id changes when a temperature
        # step gains point conditions. Pair the printed loss on series and
        # temperature; that is the value the store still holds.
        keyed = {}
        for observation in observations:
            series = (
                "VI"
                if "residual_melt_VI_lherzolite" in observation.observation_id
                else "V"
            )
            temperature = observation.identity.temperature_K
            temperature_key = (
                temperature.value
                if temperature is not None and temperature.is_value
                else None
            )
            keyed[(series, temperature_key)] = (
                observation.value.point,
                observation.admission.status,
                observation.admission.reason,
            )
        return keyed

    stored_by_step = by_series_temperature(stored_mass_loss)
    migrated_by_step = by_series_temperature(migrated_mass_loss)
    assert len(stored_mass_loss) == 24
    assert len(migrated_mass_loss) == 24
    # A repeated series and temperature would drop a row from the map.
    assert len(stored_by_step) == 24
    assert len(migrated_by_step) == 24
    assert migrated_by_step == stored_by_step

def test_residue_series_oxide_columns_are_migrated_or_documented() -> None:
    residue_fields = set(
        QUANTITY_SOURCE_FIELDS[Quantity.RESIDUE_COMPONENT_COMPOSITION]
    )
    non_component_reasons = {
        "VF_wt_pct": "vaporized mass fraction, not a residue oxide component"
    }
    suffixes = ("_wt_pct", "_mol_pct", "_mole_pct", "_mol_percent")

    def visit(node: object, seen: set[int]) -> None:
        if isinstance(node, dict):
            if id(node) in seen:
                return
            seen.add(id(node))
            values = node.get("values")
            if isinstance(values, dict):
                quantity, _ = map_quantity(
                    str(node.get("type") or "rate_series"),
                    values,
                    units=str(node.get("units") or ""),
                )
                if (
                    quantity.is_value
                    and quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
                ):
                    rows = [values]
                    series = values.get("series")
                    if isinstance(series, list):
                        rows.extend(row for row in series if isinstance(row, dict))
                    for row in rows:
                        for field, value in row.items():
                            if not str(field).lower().endswith(suffixes):
                                continue
                            if isinstance(value, (dict, list)):
                                continue
                            # These keys pin examples in the extract; they are not table columns.
                            if str(field).startswith("pin_"):
                                continue
                            if field not in residue_fields:
                                assert non_component_reasons.get(field), (
                                    f"unmapped residue column {field!r}"
                                )
            for child in node.values():
                visit(child, seen)
        elif isinstance(node, list):
            if id(node) in seen:
                return
            seen.add(id(node))
            for child in node:
                visit(child, seen)

    extracts = REPO_ROOT / "data" / "literature" / "extracts"
    for path in extracts.glob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        if "residue_composition" not in text:
            continue
        visit(yaml.safe_load(text), set())


def _wang_residue_cell_extract(field: str, value: str, observation_id: str) -> dict:
    source_id = "wang-2001-solar-melt-evaporation-residues"
    sample_locator = {
        "page": 4,
        "published_page": 482,
        "table": "1",
        "row": "SC12",
    }
    temperature_locator = {
        "page": 6,
        "published_page": 484,
        "table": "2",
        "row": "SC12",
    }
    return {
        "source_id": source_id,
        "source": {
            "citation": "Wang et al. (2001), Geochimica et Cosmochimica Acta 65(3)",
            "doi": "10.1016/S0016-7037(00)00529-9",
        },
        "species": {
            "SiO2": {
                "observations": [
                    {
                        "observation_id": observation_id,
                        "type": "composition_series",
                        "locator": sample_locator,
                        "phase": "l",
                        "units": "wt%",
                        "values": {
                            "quantity": "residue_composition_vs_time",
                            "method_class": "measured_direct",
                            "series": [
                                {
                                    "sample": "SC12",
                                    "T_C": "1400",
                                    "t_min": "0",
                                    "VF_wt_pct": "0.38",
                                    field: value,
                                    "locator": sample_locator,
                                    "point_conditions": {
                                        "temperature_K": {
                                            "state": {
                                                "tag": "value",
                                                "value": "1673.15",
                                            },
                                            "locator": temperature_locator,
                                        },
                                        "time_min": {
                                            "state": {"tag": "value", "value": "0"},
                                            "locator": temperature_locator,
                                        },
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        },
    }


def _migrate_wang_residue_cell(
    tmp_path: Path,
    *,
    field: str,
    formula: str,
    value: Decimal,
    observation_id: str,
) -> None:
    source_id = "wang-2001-solar-melt-evaporation-residues"
    result = _migrate_real_extract(
        tmp_path / field,
        f"{source_id}.yaml",
        extract_doc=_wang_residue_cell_extract(field, str(value), observation_id),
    )
    matching = [
        observation
        for observation in result.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.identity.species.formula == formula
    ]
    assert len(matching) == 1
    observation = matching[0]
    assert observation.value.point == value
    assert observation.identity.temperature_K.is_value
    assert observation.identity.temperature_K.value == Decimal("1673.15")
    assert observation.point_conditions is not None
    for key in ("temperature_K", "time_min"):
        condition = observation.point_conditions[key]
        assert condition.state.is_value
        assert condition.locator is not None
        assert condition.locator.page == 6
        assert condition.locator.table == "2"
    assert observation.point_conditions["temperature_K"].state.value == Decimal(
        "1673.15"
    )
    assert observation.point_conditions["time_min"].state.value == Decimal("0")


def test_wang_tio2_residue_cell_migrates_with_temperature_and_conditions(
    tmp_path: Path,
) -> None:
    # Wang et al. (2001), Table 1, SC12 electron-microprobe TiO2 cell: 0.097 wt%.
    _migrate_wang_residue_cell(
        tmp_path,
        field="TiO2_wt_pct",
        formula="TiO2",
        value=Decimal("0.097"),
        observation_id="wang_2001_table1_electron_microprobe_residue_compositions",
    )


def test_wang_wo3_residue_cell_migrates_with_temperature_and_conditions(
    tmp_path: Path,
) -> None:
    # Wang et al. (2001), Table 1, SC12 ion-microprobe WO3 cell: 0.010 wt%.
    _migrate_wang_residue_cell(
        tmp_path,
        field="WO3_wt_pct",
        formula="WO3",
        value=Decimal("0.010"),
        observation_id="wang_2001_table1_ion_microprobe_residue_compositions",
    )


def test_residue_series_keeps_legacy_no_temperature_point_ids(
    tmp_path: Path,
) -> None:
    source_id = "ivanova-2018-spinel-rich-cai-evaporation"
    result = _migrate_real_extract(
        tmp_path / source_id,
        f"{source_id}.yaml",
    )
    observation = result.observations[
        f"{source_id}::ivanova_2018_table1_residue_composition::point:6"
    ]

    assert observation.identity.quantity.is_value
    assert observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    assert observation.identity.species.formula == "SiO2"
    assert observation.value.point == Decimal("27.17")
def test_residue_identity_uses_only_printed_fo2_from_row_or_experiment(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import profile_for

    log_fO2 = {
        "state": {"tag": "value", "value": "-0.68"},
        "locator": {
            "source_path": "raw/sugawara-1999-fixture.pdf",
            "page": 5,
            "published_page": 429,
            "table": "2",
            "row_label": "m48313",
            "column_header": "Log fO2",
        },
    }

    def migrate_fixture(*, row_fO2: bool, experiment_fO2: bool, label: str):
        document = deepcopy(FIXTURE_EXTRACT)
        document["source_id"] = "sugawara-1999-residue-fixture"
        document["source"]["citation"] = "Sugawara-like synthetic residue row"
        document["experiments"] = [
            {
                "experiment_id": "m48313",
                "conditions": {"log_fO2": deepcopy(log_fO2)}
                if experiment_fO2
                else {},
            }
        ]
        observation = {
            "observation_id": f"residue-{label}",
            "experiment": "m48313",
            "type": "residue_component_composition",
            "locator": {
                "source_path": "raw/sugawara-1999-fixture.pdf",
                "page": 5,
                "published_page": 429,
                "table": "2",
                "row_label": "m48313",
            },
            "units": "wt%",
            "phase": "glass",
            "values": {
                "quantity": "residue_component_composition",
                "method_class": "measured_direct",
                "FeO_wt_pct": "12.59",
                "T_C": "1199",
                "duration_h_as_published": "48",
                "total_pressure_atm": "1",
                "composition_wt_pct": {
                    "SiO2": "43.47",
                    "Al2O3": "14.43",
                    "FeO": "20.34",
                    "MgO": "5.70",
                    "CaO": "14.11",
                    "Na2O": "1.95",
                },
            },
        }
        if row_fO2:
            observation["point_conditions"] = {
                "fO2_log": deepcopy(log_fO2),
            }
        document["species"] = {"FeO": {"observations": [observation]}}
        return _migrate_real_extract(
            tmp_path / label,
            "sugawara-1999-residue-fixture.yaml",
            extract_doc=document,
        )

    expected_pa = Decimal("20892.96130854039483122233736")
    for label, row_fO2, experiment_fO2 in (
        ("row", True, False),
        ("experiment", False, True),
    ):
        result = migrate_fixture(
            row_fO2=row_fO2, experiment_fO2=experiment_fO2, label=label
        )
        observation = next(
            row
            for row in result.observations.values()
            if row.source_id == "sugawara-1999-residue-fixture"
            and row.identity.quantity.is_value
            and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        )
        assert observation.identity.fO2_Pa.is_value
        assert observation.identity.fO2_Pa.value == expected_pa
        assert observation.identity.temperature_K.value == Decimal("1472.15")
        printed_condition = observation.point_conditions["fO2_log"]
        assert printed_condition.state.value == Decimal("-0.68")
        assert printed_condition.locator.table == "2"
        assert "fO2_Pa" in profile_for(observation.identity).required

    missing = migrate_fixture(
        row_fO2=False, experiment_fO2=False, label="unprinted"
    )
    observation = next(
        row
        for row in missing.observations.values()
        if row.source_id == "sugawara-1999-residue-fixture"
        and row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    assert observation.identity.fO2_Pa.is_unknown
    assert observation.identity.temperature_K.value == Decimal("1472.15")
    outcome = identity_equal(observation.identity, observation.identity)
    assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "fO2_Pa" in outcome.fields


def test_bare_log_convention_pins_existing_iw_window() -> None:
    from simulator.battery.migrate import _bare_log_convention

    accepted, notice = _bare_log_convention(Decimal("-12"), Decimal("1600"))
    assert accepted.is_value
    # 10^-12 bar × 100000 Pa/bar, pinned before the admission rule changes.
    assert accepted.value == Decimal("1e-7")
    assert notice == (
        "fO2 reference state not printed; 1 bar convention assumed "
        "(1 atm alternative: +0.0057 dex)"
    )

    rejected, rejection_notice = _bare_log_convention(
        Decimal("-0.68"), Decimal("1600")
    )
    assert rejected.is_unknown
    assert rejected.reason == (
        "fO2 reference scale not printed (absolute vs buffer-relative)"
    )
    assert rejection_notice is None


def test_bare_log_accepts_printed_air_atmosphere() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(
        Decimal("-0.68"), Decimal("1600"), printed_atmospheres=("air",)
    )
    assert decision.state.is_value
    assert decision.state.value == Decimal("20892.96130854039483122233736")
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert "expected log10(fO2/bar)=-0.6789" in decision.notice_reason
    assert "matched 1 bar total-pressure anchor" in decision.notice_reason
    assert "bar-vs-atm unit ambiguity (0.0057 dex)" in decision.notice_reason


def test_bare_log_air_at_one_bar_uses_the_bar_frame() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision
    from simulator.battery.oxygen_identity import log10_fo2_to_pa

    decision = _bare_log_frame_decision(
        Decimal("-0.68"),
        Decimal("1600"),
        printed_atmospheres=("air",),
        total_pressure_pa=Decimal("100000"),
    )

    assert decision.state.is_value
    assert decision.state.value == log10_fo2_to_pa(
        Decimal("-0.68"), Decimal("100000")
    )
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert "expected log10(fO2/bar)=-0.6789" in decision.notice_reason
    assert "matched bar frame" in decision.notice_reason


def test_raw_oxygen_pressure_inequality_is_retained_through_migration(
    tmp_path: Path,
) -> None:
    extract = _scalar_extract(
        quantity="partial_pressure",
        units="atm",
        obs_type="partial_pressure",
        values={
            "quantity": "partial_pressure",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "series": [
                {
                    "T_K": 1200,
                    "pressure_atm": "1e-6",
                    "oxygen_partial_pressure": {
                        "value": "< 1e-12",
                        "units": "atm",
                        "locator": {"page": 2, "table": "I"},
                    },
                }
            ],
        },
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        row
        for row in result.observations.values()
        if quantity_token(row.identity) is Quantity.P_PARTIAL
    )

    condition = observation.point_conditions["fO2_log"]
    assert condition.state.is_value
    value = condition.state.value
    assert value.kind is ValueKind.BOUND
    assert value.bound_operator == "<"
    pressure_pa, _trail = convert_pressure_to_pa(Decimal("1e-12"), "atm")
    assert pressure_pa is not None
    expected = (pressure_pa / Decimal("100000")).log10()
    assert value.bound_value == expected
    assert condition.inference.output_unit == "log10(fO2/bar)"
    assert "units=atm" in condition.inference.inputs


def test_bare_log_accepts_printed_pure_oxygen_at_one_atmosphere() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(
        Decimal("0.00"),
        Decimal("1600"),
        printed_atmospheres=("O2 100.0 × 200 SCCM",),
    )
    assert decision.state.is_value
    assert decision.state.value == Decimal("100000")
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert "expected log10(fO2/bar)=+0.0000" in decision.notice_reason
    assert "matched 1 bar total-pressure anchor" in decision.notice_reason


def test_bare_log_accepts_explicit_one_atmosphere_pure_oxygen_anchor() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision
    from simulator.battery.oxygen_identity import log10_fo2_to_pa

    printed_log = Decimal("0.0057")
    decision = _bare_log_frame_decision(
        printed_log,
        Decimal("1600"),
        printed_atmospheres=("pure O2 at 1 atm",),
    )

    assert decision.state.is_value
    assert decision.state.value == log10_fo2_to_pa(
        printed_log, Decimal("100000")
    )
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert "expected log10(fO2/bar)=+0.0057" in decision.notice_reason
    assert "matched atm frame at P_total=1.01325 bar" in decision.notice_reason


@pytest.mark.parametrize(
    "gas_as_printed",
    [
        "CO2 82.200 × 100.00 SCCM + CO 1.000 × 1.00 SCCM",
        "H2O 275.400 × 100.00 SCCM + H2 1.000 × 1.00 SCCM",
    ],
)
def test_bare_log_accepts_printed_gas_mix_from_full_balance_band(
    gas_as_printed: str,
) -> None:
    from simulator.battery.enums import Authority, NoticeKind
    from simulator.battery.migrate import (
        _bare_log_frame_decision,
        _janaf_gas_formation_inputs,
    )
    from simulator.battery.oxygen_identity import (
        _printed_sccm_gas_mixture,
    )
    from simulator.chemistry.offgas_fo2 import (
        _full_balance_fo2_with_janaf_band,
        load_buffer_polynomials,
    )

    mix = _printed_sccm_gas_mixture(gas_as_printed)
    assert mix is not None
    species_mol, precision = mix
    gibbs, gas_constant = _janaf_gas_formation_inputs(
        ("CO", "CO2", "H2", "H2O", "O2"), Decimal("1682.15")
    )
    expected, _cea, band = _full_balance_fo2_with_janaf_band(
        {name: float(amount) for name, amount in species_mol.items()},
        1682.15,
        gibbs,
        gas_constant,
        load_buffer_polynomials(),
        initial_total_pressure_bar=1.01325,
        relative_precision=precision,
    )

    decision = _bare_log_frame_decision(
        Decimal(str(expected.log10_fO2)),
        Decimal("1682.15"),
        printed_atmospheres=(gas_as_printed,),
        total_pressure_pa=Decimal("101325"),
    )

    assert decision.state.is_value
    assert decision.state.value.is_finite()
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert decision.notice_authority is Authority.CERTIFIED
    assert f"full_balance_cea_janaf_and_mix_band={band}" in decision.notice_band
    assert "expected JANAF full-balance log10(fO2/bar)=" in decision.notice_reason


@pytest.mark.parametrize(
    ("atmosphere", "couple", "oxidised", "reduced"),
    (
        (
            "CO2 1.000 × 1.00 SCCM + CO 1.000 × 1.00 SCCM",
            "CO",
            "CO2",
            "CO",
        ),
        (
            "H2O 1.000 × 1.00 SCCM + H2 1.000 × 1.00 SCCM",
            "H2",
            "H2O",
            "H2",
        ),
    ),
)
def test_direct_printed_gas_couple_below_cea_domain_is_extrapolated(
    atmosphere: str, couple: str, oxidised: str, reduced: str
) -> None:
    from simulator.battery.enums import Authority, NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision
    from simulator.battery.oxygen_identity import _printed_sccm_gas_mixture
    from simulator.chemistry.offgas_fo2 import (
        _couple_log10_fO2,
        _log10_K_couple,
        load_buffer_polynomials,
    )

    temperature_K = 199.0
    polynomials = load_buffer_polynomials()
    mix = _printed_sccm_gas_mixture(atmosphere)
    assert mix is not None
    species_mol, _precision = mix
    expected = _couple_log10_fO2(
        float(species_mol[oxidised] / species_mol[reduced]),
        _log10_K_couple(
            polynomials, couple, temperature_K, allow_extrapolation=True
        ),
    )

    decision = _bare_log_frame_decision(
        Decimal(str(expected)),
        Decimal(str(temperature_K)),
        printed_atmospheres=(atmosphere,),
        total_pressure_pa=Decimal("100000"),
    )

    assert decision.state.is_value
    assert decision.notice_kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
    assert decision.notice_authority is Authority.EXTRAPOLATED
    assert any(
        "extrapolat" in notice.reason and f"{oxidised}/{reduced}" in notice.reason
        for notice in decision.notices
    )


def test_bare_log_direct_couple_mismatch_is_refused_as_possible_misprint() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(
        Decimal("-0.30"),
        Decimal("1682.15"),
        printed_atmospheres=("CO2 51.0 × 200 SCCM + CO 5.1 × 10 SCCM",),
        total_pressure_pa=Decimal("101325"),
    )

    assert decision.state.is_unknown
    assert decision.state.reason.startswith("gas_mix_fo2_band_mismatch:")
    assert not any(
        notice.kind is NoticeKind.PROBABLE_SOURCE_MISPRINT
        for notice in decision.notices
    )


def test_gas_couple_without_janaf_refuses_without_fabricating_a_band(monkeypatch) -> None:
    from simulator.battery.generators import janaf
    from simulator.battery.migrate import _bare_log_frame_decision

    def missing_table(_formula, _temperature):
        raise ValueError("no JANAF gas table")

    monkeypatch.setattr(janaf, "_janaf_gas_formation_gibbs_J_per_mol", missing_table)
    decision = _bare_log_frame_decision(
        Decimal("-0.68"),
        Decimal("1682.15"),
        printed_atmospheres=(
            "CO2 82.200 × 100.00 SCCM + CO 1.000 × 1.00 SCCM",
        ),
        total_pressure_pa=Decimal("101325"),
    )

    assert decision.state.is_unknown
    assert "gas_mix_fo2_band_unavailable" in decision.state.reason


def test_bare_log_mismatch_is_refused_and_noticed() -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(
        Decimal("-0.30"), Decimal("1600"), printed_atmospheres=("air",)
    )
    assert decision.state.is_unknown
    assert len(decision.notices) == 1
    assert decision.notices[0].kind is NoticeKind.PROBABLE_SOURCE_MISPRINT
    assert "possible source misprint" in decision.notices[0].reason


def test_bare_log_without_printed_atmosphere_stays_frame_ambiguous() -> None:
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(Decimal("-0.30"), Decimal("1600"))
    assert decision.state.is_unknown
    assert decision.state.reason == (
        "fO2 reference scale not printed (absolute vs buffer-relative)"
    )
    assert decision.notices == ()


def test_bare_log_above_total_pressure_ceiling_is_refused() -> None:
    from simulator.battery.migrate import _bare_log_frame_decision

    decision = _bare_log_frame_decision(
        Decimal("0.01"),
        Decimal("1600"),
        printed_atmospheres=("pure O2",),
        total_pressure_pa=Decimal("101325"),
    )
    assert decision.state.is_unknown
    assert "total-pressure pO2 ceiling" in decision.state.reason


def test_kc89_printed_air_admits_48_rows_and_keeps_four_reducing_rows(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import NoticeKind

    source_id = "kress-carmichael-1989-lime-iron-silicate-redox"
    result = _migrate_real_extract(tmp_path / source_id, f"{source_id}.yaml")
    rows = [row for row in result.observations.values() if row.source_id == source_id]
    bare = [
        row
        for row in rows
        if row.point_conditions
        and "fO2_log" in row.point_conditions
        and row.point_conditions["fO2_log"].state.is_value
    ]

    def table1_run_id(row) -> str:
        return row.observation_id.split("::", 1)[1].split("_")[2]

    air = [
        row
        for row in bare
        if row.point_conditions["fO2_log"].state.value == Decimal("-0.68")
    ]
    assert len({table1_run_id(row) for row in air}) == 48
    assert all(row.identity.fO2_Pa.is_value for row in air)
    assert all(
        any(
            notice.kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
            for notice in row.notices
        )
        for row in air
    )

    reducing = [row for row in bare if row not in air]
    assert {table1_run_id(row) for row in reducing} == {"93A", "98B", "99A", "101A"}
    assert all(row.identity.fO2_Pa.is_value for row in reducing)
    assert all(
        not any(
            notice.kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
            for notice in row.notices
        )
        for row in reducing
    )


def test_residue_series_resolves_printed_oxygen_once_at_final_identity(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import Quantity

    log_fO2 = {
        "state": {"tag": "value", "value": "-0.68"},
        "locator": {"page": 5, "table": "2", "column_header": "Log fO2"},
    }

    def migrate_series(
        label: str,
        *,
        row_conditions: dict | None = None,
        experiment_conditions: dict | None = None,
        unbuffered: bool = False,
        parent_ratio: bool = False,
    ):
        document = deepcopy(FIXTURE_EXTRACT)
        document["source_id"] = "sugawara-1999-residue-series-fixture"
        document["source"]["citation"] = "Sugawara-like synthetic residue series"
        document["experiments"] = [
            {
                "experiment_id": "m48313",
                "conditions": experiment_conditions or {},
            }
        ]
        values = {
            "quantity": "residue_component_composition",
            "method_class": "measured_direct",
            "series": [
                {
                    "T_C": "1199",
                    "t_min": "48",
                    "run_id": "m48313",
                    "residue_ppm": "12.59",
                    "point_conditions": row_conditions or {},
                }
            ],
        }
        if parent_ratio:
            values.update(
                {
                    "po2_over_pK_as_published": "0.226",
                    "P_K_atm_as_published": "1e-6",
                    "oxygen_partial_pressure": {
                        "value": "9e-7",
                        "units": "atm",
                        "locator": {"page": 5, "table": "2"},
                    },
                }
            )
        if unbuffered:
            values["fO2_control"] = {"during_run": "none"}
        document["species"] = {
            "FeO": {
                "observations": [
                    {
                        "observation_id": f"residue-series-{label}",
                        "experiment": "m48313",
                        "type": "residue_component_composition",
                        "locator": {
                            "source_path": "raw/sugawara-1999-fixture.pdf",
                            "page": 5,
                            "table": "2",
                        },
                        "phase": "glass",
                        "units": "ppm",
                        "values": values,
                    }
                ]
            }
        }
        result = _migrate_real_extract(
            tmp_path / label,
            "sugawara-1999-residue-series-fixture.yaml",
            extract_doc=document,
        )
        return next(
            observation
            for observation in result.observations.values()
            if observation.identity.quantity.is_value
            and observation.identity.quantity.value
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and observation.point_conditions is not None
            and "time_min" in observation.point_conditions
        )

    row_log = migrate_series(
        "row-log", row_conditions={"fO2_log": deepcopy(log_fO2)}
    )
    assert row_log.identity.fO2_Pa.value == Decimal(
        "20892.96130854039483122233736"
    )

    row_pressure = migrate_series(
        "row-pressure",
        row_conditions={
            "oxygen_partial_pressure": {
                "value": "0.2",
                "units": "bar",
                "locator": {"page": 5, "table": "2"},
            }
        },
    )
    assert row_pressure.identity.fO2_Pa.value == Decimal("20000")

    inherited_log = migrate_series(
        "experiment-log",
        experiment_conditions={"log_fO2": deepcopy(log_fO2)},
    )
    assert inherited_log.identity.fO2_Pa.value == Decimal(
        "20892.96130854039483122233736"
    )

    atm_log_fO2 = {
        "state": {"tag": "value", "value": "-13.9"},
        "units": "log10(atm)",
        "locator": {"page": 5, "table": "2", "column_header": "Log fO2"},
    }
    expected_atm_pa = Decimal("1.275606173500439925962071498E-9")
    row_atm_log = migrate_series(
        "row-atm-log", row_conditions={"fO2_log": deepcopy(atm_log_fO2)}
    )
    experiment_atm_log = migrate_series(
        "experiment-atm-log",
        experiment_conditions={"log_fO2": deepcopy(atm_log_fO2)},
    )
    assert row_atm_log.identity.fO2_Pa.value == expected_atm_pa
    assert experiment_atm_log.identity.fO2_Pa.value == expected_atm_pa

    unbuffered_row_log = migrate_series(
        "unbuffered-row-log",
        row_conditions={"fO2_log": deepcopy(log_fO2)},
        unbuffered=True,
    )
    assert unbuffered_row_log.identity.fO2_Pa.value == Decimal(
        "20892.96130854039483122233736"
    )

    no_oxygen = migrate_series("no-oxygen")
    assert no_oxygen.identity.fO2_Pa.is_unknown

    parent_ratio = migrate_series("parent-ratio", parent_ratio=True)
    assert parent_ratio.identity.fO2_Pa.is_unknown
    assert "fO2_Pa" not in (parent_ratio.point_conditions or {})


def test_residue_identity_rejects_disagreeing_derived_ratio_oxygen(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import Quantity

    document = deepcopy(FIXTURE_EXTRACT)
    document["source_id"] = "residue-rejected-derived-oxygen-fixture"
    document["experiments"] = [{"experiment_id": "run-1", "conditions": {}}]
    document["species"] = {
        "FeO": {
            "observations": [
                {
                    "observation_id": "residue-derived-ratio",
                    "experiment": "run-1",
                    "type": "residue_component_composition",
                    "locator": {"page": 5, "table": "2"},
                    "phase": "glass",
                    "units": "wt%",
                    "values": {
                        "quantity": "residue_component_composition",
                        "method_class": "measured_direct",
                        "FeO_wt_pct": "12.59",
                        "T_C": "1199",
                        "po2_over_pK_as_published": "0.226",
                        "P_K_atm_as_published": "1e-6",
                        "oxygen_partial_pressure": {
                            "value": "9e-7",
                            "units": "atm",
                            "locator": {"page": 5, "table": "2"},
                        },
                    },
                }
            ]
        }
    }
    result = _migrate_real_extract(
        tmp_path,
        "residue-rejected-derived-oxygen-fixture.yaml",
        extract_doc=document,
    )
    observation = next(
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    assert observation.identity.fO2_Pa.is_unknown


def test_hashimoto_row_left_live_diagnostics_are_final(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-015-hashimoto-1983.yaml")
    left_live = [
        entry
        for entry in result.queue
        if entry.why and "row left live" in entry.why
    ]
    contradicted = [
        entry
        for entry in left_live
        if entry.observation_id in result.observations
        and result.observations[entry.observation_id].admission.status
        is AdmissionStatus.SUPERSEDED
    ]
    assert contradicted == []
    assert len(left_live) == 0


def test_residue_component_source_phase_outputs_are_pinned(tmp_path: Path) -> None:
    from simulator.battery.enums import Quantity

    expected = {
        "kems-015-hashimoto-1983": Phase.L,
        "kems-012-sossi-2019": Phase.GLASS,
    }
    for source_id, phase in expected.items():
        result = _migrate_real_extract(tmp_path / source_id, f"{source_id}.yaml")
        rows = [
            row
            for row in result.observations.values()
            if row.source_id == source_id
            and row.identity.quantity.is_value
            and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and row.value.point is not None
        ]
        assert rows
        assert {row.identity.species.phase.value for row in rows} == {phase}


def test_residue_store_write_files_cells_under_their_extract_sources(
    tmp_path: Path,
) -> None:
    expected_counts = {
        "kems-012-sossi-2019": 903,
        "kems-015-hashimoto-1983": 120,
    }
    for source_id, expected_count in expected_counts.items():
        _migrate_real_extract(
            tmp_path / source_id,
            f"{source_id}.yaml",
            write=True,
        )
        store = tmp_path / source_id / "tree" / "data" / "literature"
        source_file = store / "extracts-v2" / f"{source_id}.yaml"
        payload = yaml.safe_load(source_file.read_text(encoding="utf-8"))
        cells = [
            row
            for row in payload["observations"]
            if row["source_id"] == source_id
            and row["identity"]["quantity"].get("value")
            == "residue_component_composition"
            and row["value"].get("point") is not None
            and row["admission"]["status"] != "superseded"
        ]

        assert len(cells) == expected_count
        assert all(row["source_id"] == source_id for row in cells)
        assert not (store / "observations-v2" / "CO2_sccm.yaml").exists()


def test_residue_battery_ready_counts_one_cell_per_printed_component(
    tmp_path: Path,
) -> None:
    from collections import Counter

    from simulator.battery.enums import AdmissionStatus, Phase, Quantity
    from simulator.battery.score import ScoreContext, comparison_candidates

    expected = {
        "kems-012-sossi-2019": {
            "Mn": 43,
            "Ti": 43,
            "Sc": 43,
            "V": 43,
            "Zr": 43,
            "La": 43,
            "Gd": 43,
            "Yb": 43,
            "Cr": 43,
            "Na": 43,
            "K": 43,
            "Rb": 43,
            "Zn": 43,
            "Li": 43,
            "Cu": 43,
            "Ga": 43,
            "Ge": 43,
            "Mo": 43,
            "Ag": 43,
            "Cd": 43,
            "Pb": 43,
        },
        "kems-015-hashimoto-1983": {
            "SiO2": 24,
            "Al2O3": 24,
            "FeO": 24,
            "MgO": 24,
            "CaO": 24,
        },
    }
    for source_id, component_counts in expected.items():
        result = _migrate_real_extract(tmp_path / source_id, f"{source_id}.yaml")
        live = [
            obs
            for obs in result.observations.values()
            if obs.source_id == source_id
            and obs.identity.quantity.is_value
            and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and obs.value.point is not None
            and obs.admission.status is not AdmissionStatus.SUPERSEDED
        ]
        assert Counter(obs.identity.species.formula for obs in live) == component_counts

        context = ScoreContext(
            works=result.works,
            experiments=result.experiments,
            observations=result.observations,
        )
        ready = [
            obs
            for obs in comparison_candidates(context)
            if obs.source_id == source_id
            and obs.identity.quantity.is_value
            and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        ]
        assert Counter(obs.identity.species.formula for obs in ready) == component_counts
        assert len(ready) == sum(component_counts.values())


def test_residue_cells_keep_run_identity_and_printed_conditions(
    tmp_path: Path,
) -> None:
    from collections import Counter
    from decimal import Decimal

    from simulator.battery.enums import AdmissionStatus, Phase, Quantity
    from simulator.battery.identity import profile_for
    from simulator.battery.migrate import wt_pct_to_mole_fraction

    sossi_id = "kems-012-sossi-2019"
    sossi = _migrate_real_extract(tmp_path / "sossi", f"{sossi_id}.yaml")
    sossi_source = yaml.safe_load(
        (REPO_ROOT / "data" / "literature" / "extracts" / f"{sossi_id}.yaml")
        .read_text(encoding="utf-8")
    )
    expected_sossi = Counter()
    expected_sossi_conditions = {}
    for formula, species in sossi_source["species"].items():
        for source_obs in species.get("observations", []):
            obs_id = source_obs.get("observation_id", "")
            if not (obs_id.endswith("_quoted_20260906") or "_residue_ppm_run_" in obs_id):
                continue
            values = source_obs.get("values", {})
            series = values.get("series") if isinstance(values, dict) else None
            if not isinstance(series, list):
                continue
            for item in series:
                if not isinstance(item, dict) or item.get("residue_ppm") is None:
                    continue
                run_id = str(item["run_id"]).strip().removesuffix("*").strip()
                run_id = run_id.casefold().replace("/", "-")
                temperature = (
                    Decimal(str(item["T_K"]))
                    if item.get("T_K") is not None
                    else Decimal(str(item["T_C"])) + Decimal("273.15")
                )
                time_min = Decimal(str(item["t_min"]))
                run_key = (formula, temperature, time_min, f"sossi-2019-run-{run_id}")
                expected_sossi[run_key] += 1
                fo2 = item["log10_fO2"]
                if isinstance(fo2, dict):
                    assert fo2["units"] == "log10(bar)"
                    fo2 = fo2["value"]
                expected_sossi_conditions[run_key] = (
                    Decimal(str(fo2)),
                    Decimal(str(values["starting_measured_ppm"])),
                )

    sossi_rows = [
        obs
        for obs in sossi.observations.values()
        if obs.source_id == sossi_id
        and obs.identity.quantity.is_value
        and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and obs.value.point is not None
        and obs.admission.status is not AdmissionStatus.SUPERSEDED
    ]
    contaminated = Counter(
        row.identity.species.formula
        for row in sossi_rows
        if any("contaminated, excluded by the authors" in n.reason for n in row.notices)
    )
    assert contaminated == {"Na": 33, "K": 33}
    assert sum(
        any("excluded by the authors from the Li analysis" in n.reason for n in row.notices)
        for row in sossi_rows if row.identity.species.formula == "Li"
    ) == 33
    assert sum(
        any("in-sample comparison" in n.reason for n in row.notices)
        for row in sossi_rows if row.identity.species.formula == "Rb"
    ) == 43
    actual_sossi = Counter()
    for obs in sossi_rows:
        assert obs.identity.species.phase.is_value
        assert obs.identity.species.phase.value is Phase.GLASS
        conditions = obs.point_conditions or {}
        actual_sossi[
            (
                obs.identity.species.formula,
                conditions["temperature_K"].state.value,
                conditions["time_min"].state.value,
                obs.experiment_id.split("::experiment::")[-1],
            )
        ] += 1
        run_key = (
            obs.identity.species.formula,
            conditions["temperature_K"].state.value,
            conditions["time_min"].state.value,
            obs.experiment_id.split("::experiment::")[-1],
        )
        expected_fO2, expected_starting = expected_sossi_conditions[run_key]
        assert conditions["fO2_log"].state.value == expected_fO2
        assert conditions["starting_component_ppm"].state.value == expected_starting
        starting_locator = conditions["starting_component_ppm"].locator
        assert starting_locator is not None
        assert starting_locator.page == 53
        assert starting_locator.table == "1"
        assert starting_locator.source_path == (
            "raw/kems-012-sossi-2019/kems-012-sossi-2019.pdf"
        )
        expected_pressure = sossi.experiments[obs.experiment_id].pressure_environment.total_pressure_Pa
        assert conditions["total_pressure_Pa"].state == expected_pressure.state
        identity = obs.identity
        source_experiment = next(
            row
            for row in sossi_source["experiments"]
            if row["experiment_id"].endswith(run_key[3])
        )
        expected_start_composition = {
            oxide: Decimal(str(amount))
            for oxide, amount in source_experiment["sample"]["printed_composition"]["state"]["value"].items()
        }
        # The source reports five major oxides totaling 99.75 wt%, within b-704's 95–102 interval.
        assert (
            sum(expected_start_composition.values(), Decimal("0"))
            == Decimal("99.75")
        )
        assert identity.composition.is_value
        assert identity.composition.value.amount_basis is AmountBasis.MASS_PERCENT
        assert identity.composition.value.basis == "printed_oxides"
        assert dict(identity.composition.value.components) == expected_start_composition
        assert identity.temperature_K.value == run_key[1]
        assert identity.sample_mass_kg.value == Decimal(
            source_experiment["sample"]["mass_kg"]["state"]["value"]["point"]
        )
        assert identity.exposure.value.duration_s.value == run_key[2] * Decimal("60")
        assert identity.total_pressure_Pa.value == Decimal("101325")
        # Golden pin for the existing printed-log-to-Pa conversion before it
        # is shared with redox identity binding.  -0.68 log10(bar) is the
        # published value for the first Sossi 2019 table-2 residue row.
        if expected_fO2 == Decimal("-0.68"):
            assert identity.fO2_Pa.value == Decimal("20892.96130854039483122233736")
        else:
            assert identity.fO2_Pa.value == Decimal("100000") * (
                Decimal(10) ** expected_fO2
            )
        assert "experiment_id" not in profile_for(identity).required
        assert obs.experiment_id.endswith(f"::experiment::{run_key[3]}")
        assert profile_for(identity).required == frozenset(
            {
                "temperature_K",
                "subtype",
                "composition",
                "exposure",
                "total_pressure_Pa",
                "sample_mass_kg",
                "fO2_Pa",
            }
        )
        for key in (
            "temperature_K",
            "time_min",
            "fO2_log",
            "starting_component_ppm",
            "total_pressure_Pa",
            "atmosphere",
        ):
            assert key in conditions
            assert conditions[key].locator is not None
        atmosphere = conditions["atmosphere"]
        assert atmosphere.state.is_unknown
        assert "CO" in atmosphere.locator.note and "CO2" in atmosphere.locator.note
    assert actual_sossi == expected_sossi
    assert len(sossi_rows) == 903

    hashimoto_id = "kems-015-hashimoto-1983"
    hashimoto = _migrate_real_extract(
        tmp_path / "hashimoto", f"{hashimoto_id}.yaml"
    )
    _assert_superseded_targets_are_live(hashimoto)
    for row_label, run_id in (("c3-(2)", "17c3-2"), ("c5-(1)", "17c5-1")):
        old = next(
            obs
            for obs in hashimoto.observations.values()
            if obs.observation_id.startswith(
                f"{hashimoto_id}::hashimoto_1983_table3_cao_residue_series::T=1973.15:row={row_label}:"
            )
        )
        target = hashimoto.observations[old.admission.superseded_by]
        assert target.observation_id.startswith(
            f"{hashimoto_id}::hashimoto_1983_table3_residue_composition_series_quoted__run_{run_id}::T=1973.15:row={row_label}:"
        )
        assert target.admission.status in {
            AdmissionStatus.ADMITTED, AdmissionStatus.PENDING
        }
    hashimoto_source = _extract_observations(f"{hashimoto_id}.yaml")
    run_sources = {}
    for source_obs in hashimoto_source:
        source_id = source_obs.get("observation_id", "")
        run_id = source_obs.get("experiment")
        if not source_id.startswith(
            "hashimoto_1983_table3_residue_composition_series_quoted__run_"
        ) or not isinstance(run_id, str):
            continue
        values = source_obs.get("values", {})
        series = values.get("series") if isinstance(values, dict) else None
        if isinstance(series, list) and series:
            run_sources[run_id] = (values, series[0])

    hashimoto_rows = [
        obs
        for obs in hashimoto.observations.values()
        if obs.source_id == hashimoto_id
        and obs.identity.quantity.is_value
        and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and obs.value.point is not None
        and obs.admission.status is not AdmissionStatus.SUPERSEDED
    ]
    expected_hashimoto = Counter()
    for run_id, (values, item) in run_sources.items():
        temperature = Decimal(str(item["T_K"]))
        time_min = Decimal(str(item["t_min"]))
        for field in ("SiO2_wt_pct", "Al2O3_wt_pct", "FeO_wt_pct", "MgO_wt_pct", "CaO_wt_pct"):
            if item.get(field) is not None:
                expected_hashimoto[
                    (field.removesuffix("_wt_pct"), run_id, temperature, time_min)
                ] += 1
    actual_hashimoto = Counter()
    for obs in hashimoto_rows:
        assert obs.identity.species.phase.is_value
        assert obs.identity.species.phase.value is Phase.L
        conditions = obs.point_conditions or {}
        run_id = obs.experiment_id.split("::experiment::")[-1]
        actual_hashimoto[
            (
                obs.identity.species.formula,
                run_id,
                conditions["temperature_K"].state.value,
                conditions["time_min"].state.value,
            )
        ] += 1
        values, item = run_sources[run_id]
        for key in (
            "starting_composition",
            "fO2_control",
            "pressure_on_throw_Torr",
            "total_pressure_Pa",
            "atmosphere",
        ):
            assert key in conditions
            assert conditions[key].state.is_value
            assert conditions[key].locator is not None
        starting = values["composition_wt_pct"]
        assert conditions["starting_composition"].state.value == {
            oxide: format(Decimal(str(amount)), "f")
            for oxide, amount in starting.items()
            if oxide != "locator"
        }
        fO2 = values["fO2_control"]
        assert conditions["fO2_control"].state.value == fO2["during_run"]
        assert conditions["atmosphere"].state.value == fO2["note"]
        expected_pressure = hashimoto.experiments[obs.experiment_id].pressure_environment.total_pressure_Pa
        assert conditions["total_pressure_Pa"].state == expected_pressure.state
        identity = obs.identity
        experiment = hashimoto.experiments[obs.experiment_id]
        expected_start = wt_pct_to_mole_fraction(
            {
                oxide: Decimal(str(amount))
                for oxide, amount in starting.items()
                if oxide != "locator"
            }
        )
        assert identity.composition.is_value
        assert identity.composition.value.components == expected_start.components
        assert identity.composition.value.proxy_flag is None
        component_value = item[f"{identity.species.formula}_wt_pct"]
        assert obs.value.point == Decimal(str(component_value))
        assert identity.temperature_K.value == conditions["temperature_K"].state.value
        assert identity.sample_mass_kg.value == Decimal("0.0001")
        assert identity.exposure.value.duration_s.value == conditions["time_min"].state.value * Decimal("60")
        from simulator.battery.records import ApproxPressure, BandBasis

        pressure_band = identity.total_pressure_Pa.value
        assert isinstance(pressure_band, ApproxPressure)
        assert pressure_band.point == experiment.pressure_environment.total_pressure_Pa.state.value.point
        assert pressure_band.band_basis is BandBasis.HALF_DECADE_ORDER_OF_MAGNITUDE
        assert pressure_band.low < pressure_band.point < pressure_band.high
        assert identity.fO2_Pa.is_not_applicable
        assert identity.fO2_Pa.reason == "oxygen_unbuffered_vacuum"
        assert run_id == obs.experiment_id.split("::experiment::")[-1]
        source_vf = item.get("VF_wt_pct")
        if source_vf is None:
            assert "VF_wt_pct" not in conditions
        else:
            assert conditions["VF_wt_pct"].state.value == Decimal(str(source_vf))
            assert conditions["VF_wt_pct"].locator == obs.locator
        pressure = values["pressure_on_throw_Torr"]
        temperature_c = item["T_C"]
        source_pressure = pressure["by_T_C"].get(temperature_c)
        if source_pressure is None:
            source_pressure = pressure["by_T_C"].get(str(temperature_c))
        assert conditions["pressure_on_throw_Torr"].state.value["value"] == format(
            Decimal(str(source_pressure)), "f"
        )
    assert actual_hashimoto == expected_hashimoto
    assert len(hashimoto_rows) == 120


def test_residue_identity_subtypes_preserve_printed_basis(tmp_path: Path) -> None:
    from simulator.battery.enums import AdmissionStatus, Quantity
    from simulator.battery.identity import profile_for

    expected_subtypes = {
        "kems-012-sossi-2019": "element_ppm_by_mass",
        "kems-015-hashimoto-1983": "oxide_wt_percent",
    }
    for source_id, expected_subtype in expected_subtypes.items():
        result = _migrate_real_extract(tmp_path / source_id, f"{source_id}.yaml")
        cells = [
            obs
            for obs in result.observations.values()
            if obs.source_id == source_id
            and obs.identity.quantity.is_value
            and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and obs.value.point is not None
            and obs.admission.status is not AdmissionStatus.SUPERSEDED
        ]
        assert cells
        assert all(
            obs.identity.subtype is not None
            and obs.identity.subtype.is_value
            and obs.identity.subtype.value == expected_subtype
            and "subtype" in profile_for(obs.identity).required
            for obs in cells
        )


def test_residue_series_emits_numeric_component_cells_with_component_identity(
    tmp_path: Path,
) -> None:
    from decimal import Decimal

    from simulator.battery.enums import Quantity, Rail
    from simulator.battery.score import ScoreContext, comparison_candidates, rail_for_quantity

    def rows(result, source_id: str):
        return [
            obs
            for obs in result.observations.values()
            if obs.source_id == source_id
            and obs.identity.quantity.is_value
            and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        ]

    sossi_id = "kems-012-sossi-2019"
    sossi = _migrate_real_extract(tmp_path / "sossi", f"{sossi_id}.yaml")
    sossi_rows = rows(sossi, sossi_id)
    assert len(sossi_rows) == 1081
    sossi_series_rows = [
        obs
        for obs in sossi_rows
        if obs.point_conditions is not None and "time_min" in obs.point_conditions
    ]
    assert len(sossi_series_rows) == 1075
    assert all(
        obs.point_conditions is not None
        and {"total_pressure_Pa", "atmosphere"} <= set(obs.point_conditions)
        and obs.point_conditions["total_pressure_Pa"].state.is_value
        and obs.point_conditions["total_pressure_Pa"].state.value.point
        == Decimal("101325")
        for obs in sossi_series_rows
    )
    sossi_context = ScoreContext(
        works=sossi.works,
        experiments=sossi.experiments,
        observations=sossi.observations,
    )
    sossi_candidates = [
        obs
        for obs in comparison_candidates(sossi_context)
        if obs.source_id == sossi_id
        and obs.identity.quantity.is_value
        and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert sossi_candidates
    assert all(
        rail_for_quantity(obs.identity.quantity.value, species_formula=obs.identity.species.formula)
        is Rail.RESIDUE_COMPOSITION
        for obs in sossi_candidates
    )
    sossi_mn = next(
        obs
        for obs in sossi_rows
        if obs.identity.species.formula == "Mn"
        and obs.value.point == Decimal("759.6")
        and "sossi_2019_mn_table2_open_furnace_residue_ppm_quoted_20260906" in obs.observation_id
        and obs.point_conditions is not None
        and obs.point_conditions["time_min"].state.value == Decimal("15")
        and obs.point_conditions["fO2_log"].state.value == Decimal("-0.68")
    )
    assert sossi_mn.derivation is not None
    assert sossi_mn.derivation.output_unit == "ppm by mass in quenched glass (as published Table 2)"
    assert sossi_mn.locator is not None
    assert {"temperature_K", "time_min", "fO2_log", "starting_component_ppm"} <= set(
        sossi_mn.point_conditions or {}
    )
    assert sossi_mn.point_conditions is not None
    assert sossi_mn.point_conditions["total_pressure_Pa"].state.value.point == Decimal("101325")
    atmosphere = sossi_mn.point_conditions["atmosphere"]
    assert atmosphere.state.is_unknown
    assert atmosphere.locator is not None
    assert "CO" in atmosphere.locator.note and "CO2" in atmosphere.locator.note

    hashimoto_id = "kems-015-hashimoto-1983"
    hashimoto = _migrate_real_extract(
        tmp_path / "hashimoto", f"{hashimoto_id}.yaml"
    )
    hashimoto_rows = rows(hashimoto, hashimoto_id)
    from collections import Counter

    assert Counter(obs.identity.species.formula for obs in hashimoto_rows) == {
        # Seven series rows explicitly have null for every oxide; absence
        # stays absent rather than becoming a component observation.
        "SiO2": 144,
        "Al2O3": 144,
        "FeO": 72,
        "MgO": 144,
        "CaO": 144,
    }
    assert all(
        obs.point_conditions is not None
        and {"total_pressure_Pa", "atmosphere"} <= set(obs.point_conditions)
        and obs.point_conditions["total_pressure_Pa"].state.is_value
        for obs in hashimoto_rows
    )
    hashimoto_context = ScoreContext(
        works=hashimoto.works,
        experiments=hashimoto.experiments,
        observations=hashimoto.observations,
    )
    hashimoto_candidates = [
        obs
        for obs in comparison_candidates(hashimoto_context)
        if obs.source_id == hashimoto_id
        and obs.identity.quantity.is_value
        and obs.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert hashimoto_candidates
    assert all(
        rail_for_quantity(obs.identity.quantity.value, species_formula=obs.identity.species.formula)
        is Rail.RESIDUE_COMPOSITION
        for obs in hashimoto_candidates
    )
    row_cells = {
        obs.identity.species.formula: obs.value.point
        for obs in hashimoto_rows
        if obs.value.point is not None
        and "row=c3-(2)" in obs.observation_id
        and obs.point_conditions is not None
        and obs.point_conditions.get("temperature_K") is not None
        and obs.point_conditions["temperature_K"].state.value == Decimal("1973.15")
        and obs.point_conditions.get("time_min") is not None
        and obs.point_conditions["time_min"].state.value == Decimal("16.7")
    }
    assert row_cells == {
        "SiO2": Decimal("39.09"),
        "Al2O3": Decimal("3.57"),
        "FeO": Decimal("27.92"),
        "MgO": Decimal("26.32"),
        "CaO": Decimal("3.09"),
    }
    for obs in hashimoto_rows:
        assert obs.derivation is not None
        assert obs.derivation.output_unit == "wt % (100% normalized) as published"
        assert obs.locator is not None
        assert {"temperature_K", "time_min"} <= set(obs.point_conditions or {})
    hashimoto_start = next(
        obs
        for obs in hashimoto_rows
        if obs.identity.species.formula == "SiO2"
        and "row=c3-(2)" in obs.observation_id
        and obs.point_conditions is not None
        and obs.point_conditions["temperature_K"].state.value == Decimal("1973.15")
        and obs.point_conditions["time_min"].state.value == Decimal("16.7")
    )
    assert {
        "temperature_K",
        "time_min",
        "starting_composition",
        "atmosphere",
        "fO2_control",
        "pressure_on_throw_Torr",
    } <= set(hashimoto_start.point_conditions or {})
    assert hashimoto_start.point_conditions["starting_composition"].state.value == {
        "SiO2": "35.43",
        "Al2O3": "3.16",
        "FeO": "35.04",
        "MgO": "23.84",
        "CaO": "2.53",
    }
    assert hashimoto_start.point_conditions["fO2_control"].state.value == "none"
    assert "vacuum runs" in hashimoto_start.point_conditions["atmosphere"].state.value
    pressure = hashimoto_start.point_conditions["pressure_on_throw_Torr"].state.value
    assert pressure["value"] == "0.00015"
    assert pressure["units"] == "Torr"
    assert pressure["kind"] == "about_nominal_by_temperature"


def _same_work_observation_duplicate_pairs(observations: list[dict]) -> list[tuple[str, str, str]]:
    """Return equal admitted values for one work that came from separate extracts."""
    grouped: dict[tuple[object, ...], list[dict]] = {}

    def canonical(value: object) -> object:
        if isinstance(value, dict):
            if value.get("tag") == "value":
                return canonical(value.get("value"))
            return tuple(sorted((key, canonical(item)) for key, item in value.items()))
        if isinstance(value, list):
            return tuple(canonical(item) for item in value)
        if value is None:
            return None
        try:
            return Decimal(str(value))
        except Exception:
            return value

    for obs in observations:
        if (obs.get("admission") or {}).get("status") not in {"admitted", "pending"}:
            continue
        identity = obs.get("identity") or {}
        quantity = canonical(identity.get("quantity"))
        species = (identity.get("species") or {}).get("formula")
        temperature_state = identity.get("temperature_K") or {}
        if isinstance(temperature_state, dict) and temperature_state.get("tag") != "value":
            continue
        temperature = canonical(temperature_state)
        value = obs.get("value") or {}
        value_payload = {key: item for key, item in value.items() if key not in {"kind", "approximate"}}
        experiment_id = str(obs.get("experiment_id") or "")
        work_id = experiment_id.split("::", 1)[0]
        source_id = str(obs.get("source_id") or "")
        if not all((quantity, species, temperature is not None, value_payload, work_id, source_id)):
            continue
        grouped.setdefault(
            (work_id, quantity, species, temperature, canonical(value_payload)), []
        ).append(obs)

    pairs: list[tuple[str, str, str]] = []
    for (work_id, *_), members in grouped.items():
        for index, left in enumerate(members):
            for right in members[index + 1 :]:
                if left.get("source_id") == right.get("source_id"):
                    continue
                left_id = str(left.get("observation_id") or "")
                right_id = str(right.get("observation_id") or "")
                left_parents = left.get("derived_from") or []
                right_parents = right.get("derived_from") or []
                if isinstance(left_parents, str):
                    left_parents = [left_parents]
                if isinstance(right_parents, str):
                    right_parents = [right_parents]
                if left_id in right_parents or right_id in left_parents:
                    continue
                pairs.append((work_id, left_id, right_id))
    return sorted(pairs)


def test_literature_store_has_no_duplicate_values_across_extracts() -> None:
    roots = (
        REPO_ROOT / "data" / "literature" / "extracts-v2",
        REPO_ROOT / "data" / "literature" / "observations-v2",
    )
    observations: list[dict] = []
    summary = load_observation_store_summary(REPO_ROOT)
    for root in roots:
        for path in iter_observation_store_paths(root):
            if compilation_family_from_store_path(path) is not None:
                _account_compilation_shard(path, summary)
                continue
            stored = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.CSafeLoader)
            if isinstance(stored, dict):
                observations.extend(stored.get("observations") or [])
    duplicates = _same_work_observation_duplicate_pairs(observations)
    # b-677 retired the 17-row secondary extract and linked its two remaining
    # KEMS/REF-014 overlaps as derived, so no independent duplicate pairs remain.
    expected_fedkin_duplicates = []
    assert duplicates == expected_fedkin_duplicates, duplicates


def test_duplicate_guard_catches_measured_copy_but_not_ulp_or_different_value() -> None:
    owner = {
        "observation_id": "owner::row",
        "experiment_id": "10.1234/example::owner",
        "source_id": "owner",
        "identity": {
            "quantity": {"tag": "value", "value": "evaporation_coefficient_alpha"},
            "species": {"formula": "Fe"},
            "temperature_K": {"tag": "value", "value": "2073"},
        },
        "value": {"kind": "point", "point": "0.25", "approximate": False},
        "admission": {"status": "admitted"},
    }
    duplicate = {
        **owner,
        "observation_id": "secondary::row",
        "experiment_id": "10.1234/example::secondary",
        "source_id": "secondary",
        "evidence": {"class": {"tag": "value", "value": "measured_direct"}},
    }
    assert _same_work_observation_duplicate_pairs([owner, duplicate]) == [
        ("10.1234/example", "owner::row", "secondary::row")
    ]

    duplicate["derived_from"] = ["owner::row"]
    assert _same_work_observation_duplicate_pairs([owner, duplicate]) == []
    duplicate.pop("derived_from")

    # A precise decimal difference well below displayed precision is not equality.
    duplicate["value"] = {
        "kind": "point",
        "point": "0.2500000000000000000000000001",
        "approximate": False,
    }
    assert _same_work_observation_duplicate_pairs([owner, duplicate]) == []

    duplicate["value"] = {"kind": "point", "point": "0.3", "approximate": False}
    assert _same_work_observation_duplicate_pairs([owner, duplicate]) == []


def test_transition_point_non_mapping_row_migrates_without_crashing(
    tmp_path: Path,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    row = extract["species"]["Na"]["observations"][0]
    row["type"] = "transition_point"
    row["units"] = "K"
    row["values"] = {
        "quantity": "transition_temperature",
        "points": [1200],
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)

    assert len(result.observations) == 1
    observation = next(iter(result.observations.values()))
    assert quantity_token(observation.identity) is Quantity.TRANSITION_TEMPERATURE
    assert observation.value.kind is ValueKind.UNAVAILABLE


def test_fusion_quantities_migrate_with_phase_transition_identity(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    observations = extract["species"]["Na"]["observations"]
    observations.extend(
        [
            {
                "observation_id": "na_fusion_temperature",
                "type": "transition_point",
                "locator": {"table": "4", "row": "Na"},
                "phase": "cr",
                "units": "K",
                "values": {"quantity": "transition_temperature", "T_m_K": 1200},
            },
            {
                "observation_id": "na_heat_of_fusion",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "4", "row": "Na", "column": "ΔH_f"},
                "phase": "cr",
                "units": "kJ mol−1",
                "values": {
                    "quantity": "heat_of_fusion",
                    "delta_H_fus_kJ_mol-1": 12.5,
                },
            },
            {
                "observation_id": "na_entropy_of_fusion",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "4", "row": "Na", "column": "ΔS_f"},
                "phase": "cr",
                "units": "J mol−1 K−1",
                "values": {
                    "quantity": "entropy_of_fusion",
                    "delta_S_fus_J_mol-1_K-1": 18.0,
                },
            },
            {
                "observation_id": "na_heat_content",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "3", "row": "Na"},
                "phase": "l",
                "per": "mol_species",
                "units": "kJ/mol",
                "values": {
                    "quantity": "H_minus_H298",
                    "enthalpy_increment": 2.0,
                    "T_K": 500,
                    "standard_pressure_Pa": 100000,
                },
            },
            {
                "observation_id": "na_heat_content_reference",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "3", "row": "Na"},
                "phase": "l",
                "per": "mol_species",
                "standard_state": "heat content relative to 298.15 K",
                "units": "kJ/mol",
                "values": {
                    "quantity": "H_minus_H298",
                    "enthalpy_increment": 3.0,
                    "T_K": 600,
                    "standard_pressure_Pa": 100000,
                },
            },
            {
                "observation_id": "na_heat_content_reference_phase",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "3", "row": "Na"},
                "phase": "l",
                "per": "mol_species",
                "units": "kJ/mol",
                "values": {
                    "quantity": "H_minus_H298",
                    "enthalpy_increment": 4.0,
                    "T_K": 700,
                    "standard_pressure_Pa": 100000,
                    "method": "The enthalpy reference is the glass at 298.15 K.",
                },
            },
            {
                "observation_id": "na_heat_content_column_reference",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {
                    "table": "3",
                    "row": "Na",
                    "column": "H_T-H_298",
                },
                "phase": "l",
                "per": "mol_species",
                "units": "kJ/mol",
                "values": {
                    "quantity": "H_minus_H298",
                    "enthalpy_increment": 5.0,
                    "T_K": 800,
                    "standard_pressure_Pa": 100000,
                },
            },
            {
                "observation_id": "na_heat_content_printed_relation",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "3", "row": "Na"},
                "phase": "l",
                "per": "mol_species",
                "units": "kJ/mol",
                "values": {
                    "quantity": "H_minus_H298",
                    "enthalpy_increment": 6.0,
                    "T_K": 900,
                    "standard_pressure_Pa": 100000,
                    "quantity_as_printed": "H1373(L) minus H298(S)",
                    "printed_relation": "H1373(L) − H298(S) = 209.5",
                },
            },
        ]
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    by_id = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
    }

    for observation_id, quantity, expected_value in (
        ("na_heat_of_fusion", Quantity.ENTHALPY_OF_FUSION, Decimal("12.5")),
        ("na_entropy_of_fusion", Quantity.ENTROPY_OF_FUSION, Decimal("18.0")),
    ):
        observation = by_id[observation_id]
        identity = observation.identity
        assert quantity_token(identity) is quantity
        assert observation.value.kind is ValueKind.POINT
        assert observation.value.point == expected_value
        assert identity.species.formula == "Na"
        assert identity.species.phase.is_value
        assert identity.species.phase.value is Phase.CR
        assert identity.temperature_K is not None
        assert identity.temperature_K.is_unknown
        assert identity.subtype is not None
        assert identity.subtype.value == "solid_to_liquid"
        assert identity.species.polymorph is not None
        assert identity.species.polymorph.is_unknown
        assert identity.species.polymorph.reason == "source does not state polymorph"
        identity_outcome = identity_equal(identity, identity)
        assert identity_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
        if observation.point_conditions is not None:
            temperature = observation.point_conditions.get("temperature_K")
            assert temperature is None or temperature.state.is_unknown

    heat_content = by_id["na_heat_content"]
    assert quantity_token(heat_content.identity) is Quantity.H_MINUS_H298
    assert heat_content.value.kind is ValueKind.POINT
    assert heat_content.value.point == Decimal("2.0")
    assert heat_content.identity.subtype is not None
    assert heat_content.identity.subtype.is_unknown
    incomplete = identity_equal(heat_content.identity, heat_content.identity)
    assert incomplete.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert incomplete.fields == ("subtype",)

    reference = by_id["na_heat_content_reference"]
    assert reference.identity.subtype is not None
    assert reference.identity.subtype.value == "H(T)-H(298.15 K)"
    assert (
        identity_equal(reference.identity, reference.identity).kind
        is IdentityEqualKind.EQUAL
    )

    reference_phase = by_id["na_heat_content_reference_phase"]
    assert reference_phase.identity.subtype is not None
    assert reference_phase.identity.subtype.value == (
        "H(T)-H(298.15 K); reference phase: glass"
    )

    column_reference = by_id["na_heat_content_column_reference"]
    assert column_reference.identity.subtype is not None
    assert column_reference.identity.subtype.value == "H(T)-H(298 K)"

    printed_relation = by_id["na_heat_content_printed_relation"]
    assert printed_relation.identity.subtype is not None
    assert printed_relation.identity.subtype.value == (
        "H(T)-H(298 K); reference phase: solid"
    )

    from simulator.battery.migrate import _enthalpy_increment_subtype

    assert _enthalpy_increment_subtype(
        {"locator": {"column": "H_T-H_298"}},
        {"series": [{"T_K": 298.15, "enthalpy_increment": 0}]},
    ) == "H(T)-H(298.15 K)"


@pytest.mark.parametrize(
    ("obs", "values"),
    [
        (
            {"reference_phase": "liquid"},
            {
                "reference_temperature_K": 298,
                "quantity_as_printed": "H1373(L) minus H298(S)",
            },
        ),
        (
            {},
            {
                "reference_temperature_K": 298,
                "quantity_as_printed": "H1373(L) minus H298(S)",
                "printed_relation": "H1373(L) minus H298(L) = 209.5",
            },
        ),
        (
            {},
            {
                "method": "Reference is the glass at 298 K.",
                "quantity_as_printed": "H1373(L) minus H298(S)",
            },
        ),
    ],
    ids=("explicit-vs-relation", "relation-vs-relation", "method-vs-relation"),
)
def test_enthalpy_increment_conflicting_reference_phases_remain_unknown(
    obs: dict[str, object], values: dict[str, object]
) -> None:
    from simulator.battery.migrate import _enthalpy_increment_subtype

    assert _enthalpy_increment_subtype(obs, values) is None


def test_fusion_temperature_join_preserves_matching_melting_point(tmp_path: Path) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["SiO2"] = {
        "observations": [
            {
                "observation_id": "alpha_quartz_melting_point",
                "type": "transition_point",
                "locator": {"table": "7", "row": "SiO2"},
                "phase": "cr",
                "condensed_form": {"polymorph": "alpha_quartz"},
                "units": "K",
                "values": {
                    "quantity": "transition_temperature",
                    "property_kind": "melting_point",
                    "phase_from": "alpha quartz",
                    "phase_to": "liquid",
                    "value_K": 1200,
                },
            },
            {
                "observation_id": "alpha_quartz_heat_of_fusion",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "7", "row": "SiO2", "column": "delta_H_f"},
                "phase": "cr",
                "crystal_phase_as_stated": "alpha quartz",
                "condensed_form": {"polymorph": "alpha_quartz"},
                "units": "kJ/mol",
                "values": {
                    "quantity": "heat_of_fusion",
                    "delta_H_fus_kJ_mol-1": 12.5,
                },
            },
        ]
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    fusion = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith("::alpha_quartz_heat_of_fusion")
    )

    assert fusion.identity.temperature_K is not None
    assert fusion.identity.temperature_K.value == Decimal("1200")
    temperature = fusion.point_conditions["temperature_K"]
    assert temperature.state.value == Decimal("1200")
    assert temperature.locator is not None
    assert temperature.locator.table == "7"


@pytest.mark.parametrize(
    "property_kind,phase_from,phase_to,transition_polymorph,fusion_polymorph,temperature_K",
    [
        (
            "solid_solid_transition",
            "alpha quartz",
            "beta quartz",
            "alpha_quartz",
            "alpha_quartz",
            846,
        ),
        (
            "melting_point",
            "alpha quartz",
            "liquid",
            "alpha_quartz",
            "tridymite",
            1200,
        ),
    ],
)
def test_fusion_temperature_requires_melting_and_matching_crystal_identity(
    tmp_path: Path,
    property_kind: str,
    phase_from: str,
    phase_to: str,
    transition_polymorph: str,
    fusion_polymorph: str,
    temperature_K: int,
) -> None:
    extract = yaml.safe_load(yaml.safe_dump(FIXTURE_EXTRACT))
    extract["species"]["SiO2"] = {
        "observations": [
            {
                "observation_id": "alpha_to_beta_quartz_transition",
                "type": "transition_point",
                "locator": {"table": "7", "row": "SiO2"},
                "phase": "cr",
                "condensed_form": {"polymorph": transition_polymorph},
                "units": "K",
                "values": {
                    "quantity": "transition_temperature",
                    "property_kind": property_kind,
                    "phase_from": phase_from,
                    "phase_to": phase_to,
                    "value_K": temperature_K,
                },
            },
            {
                "observation_id": "alpha_quartz_heat_of_fusion",
                "type": "heat_capacity_and_heat_content_series",
                "locator": {"table": "7", "row": "SiO2", "column": "delta_H_f"},
                "phase": "cr",
                "crystal_phase_as_stated": fusion_polymorph,
                "condensed_form": {"polymorph": fusion_polymorph},
                "units": "kJ/mol",
                "values": {
                    "quantity": "heat_of_fusion",
                    "delta_H_fus_kJ_mol-1": 12.5,
                },
            },
        ]
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    fusion = next(
        obs
        for obs in result.observations.values()
        if obs.observation_id.endswith("::alpha_quartz_heat_of_fusion")
    )

    assert fusion.identity.temperature_K is not None
    assert fusion.identity.temperature_K.is_unknown
    if fusion.point_conditions is not None:
        temperature = fusion.point_conditions.get("temperature_K")
        assert temperature is None or temperature.state.is_unknown
def test_stolyarova_1995_printed_compositions_reach_migrated_observations(
    tmp_path: Path,
) -> None:
    from collections import Counter

    from simulator.battery.identity import Identity
    from simulator.battery.score import (
        ScoreContext,
        comparison_candidates,
        rail_for_quantity,
    )

    source_id = "stolyarova-1995-cao-alumina-kems"
    result = _migrate_real_extract(
        tmp_path, "stolyarova-1995-cao-alumina-kems.yaml"
    )
    rows = [obs for obs in result.observations.values() if obs.source_id == source_id]
    pressure_rows = [
        obs
        for obs in rows
        if isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
    ]

    assert len(rows) == 56
    assert len(pressure_rows) == 50
    for obs in pressure_rows:
        assert obs.identity.species.phase.is_value
        assert obs.identity.species.phase.value is Phase.G
        assert obs.identity.temperature_K.is_value
        assert obs.identity.temperature_K.value == Decimal("1933")
        assert obs.identity.composition is not None
        assert obs.identity.composition.is_value
        condition = obs.point_conditions["composition"]
        assert condition.state.is_value
        assert condition.locator is not None
        assert condition.locator.page == 2
        assert condition.locator.published_page == 687
        assert condition.locator.table == "2"
        assert "binary complement" in condition.locator.note
        assert condition.state.value == obs.identity.composition.value
        assert obs.identity.fO2_Pa.is_unknown
        assert obs.identity.total_pressure_Pa.is_unknown
        assert (
            obs.identity.total_pressure_Pa.reason
            == "in_cell_total_pressure_not_derivable"
        )

    ca_0143 = next(
        obs
        for obs in pressure_rows
        if "stolyarova_1995_ca_partial_pressure_table2" in obs.observation_id
        and obs.point_conditions["composition"].state.value.components[0][1]
        == Decimal("0.143")
    )
    assert dict(ca_0143.identity.composition.value.components) == {
        "CaO": Decimal("0.143"),
        "Al2O3": Decimal("0.857"),
    }

    al_0000 = next(
        obs
        for obs in pressure_rows
        if "stolyarova_1995_al_partial_pressure_table2" in obs.observation_id
        and obs.point_conditions["composition"].state.value.components[0][1]
        == Decimal("0.000")
    )
    assert dict(al_0000.identity.composition.value.components) == {
        "CaO": Decimal("0.000"),
        "Al2O3": Decimal("1.000"),
    }

    figure_rows = [obs for obs in rows if "figure_only" in obs.observation_id]
    activities = [
        obs
        for obs in figure_rows
        if "activity_fig1" in obs.observation_id
    ]
    assert len(figure_rows) == 6
    assert all(obs.value.kind is ValueKind.UNAVAILABLE for obs in figure_rows)
    assert len(activities) == 2

    candidates = [
        obs
        for obs in comparison_candidates(
            ScoreContext(
                works=result.works,
                experiments=result.experiments,
                observations=result.observations,
            )
        )
        if obs.source_id == source_id
    ]
    rails = Counter(
        str(
            rail_for_quantity(
                quantity_token(obs.identity),
                species_formula=obs.identity.species.formula,
            )
        )
        for obs in candidates
    )
    assert len(candidates) == 50
    assert rails == {"vapour": 50}
    assert sum(
        obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
        for obs in candidates
    ) == 0


def test_stolyarova_1995_oxygen_routes_keep_typed_reactions_without_invented_parents(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import Identity

    source_id = "stolyarova-1995-cao-alumina-kems"
    extract_path = (
        REPO_ROOT / "data/literature/extracts/stolyarova-1995-cao-alumina-kems.yaml"
    )
    extract = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    result = _migrate_real_extract(
        tmp_path, "stolyarova-1995-cao-alumina-kems.yaml", write=False
    )
    oxygen_rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id == source_id
        and isinstance(obs.identity, Identity)
        and obs.identity.species.formula in {"O", "O2"}
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
    ]
    eqn1_rows = [
        obs for obs in oxygen_rows
        if "stolyarova_1995_o_partial_pressure_eqn1_table2" in obs.observation_id
    ]
    eqn2_rows = [
        obs for obs in oxygen_rows
        if "stolyarova_1995_o_partial_pressure_eqn2_table2" in obs.observation_id
    ]
    o2_rows = [
        obs for obs in oxygen_rows
        if "stolyarova_1995_o2_partial_pressure_table2" in obs.observation_id
    ]
    assert (len(eqn1_rows), len(eqn2_rows), len(o2_rows)) == (9, 8, 9)

    for observation_id in (
        "stolyarova_1995_o_partial_pressure_eqn1_table2",
        "stolyarova_1995_o_partial_pressure_eqn2_table2",
        "stolyarova_1995_o2_partial_pressure_table2",
    ):
        source_observation = next(
            observation
            for species in extract["species"].values()
            for observation in species["observations"]
            if observation["observation_id"] == observation_id
        )
        assert "derived_from" not in source_observation
        assert "inputs" not in source_observation["derivation"]
        raw_inputs = source_observation["derivation"]["raw_inputs"]
        assert raw_inputs["state"]["value"] == "not_printed"
        assert raw_inputs["locator"]

    expected_reactions = (
        (eqn1_rows, {"MoO3", "MoO2", "O"}),
        (eqn2_rows, {"AlO", "Al", "O"}),
        (o2_rows, {"O2", "O"}),
    )
    for rows, species in expected_reactions:
        for obs in rows:
            reaction = obs.identity.reaction
            assert reaction is not None and reaction.is_value
            assert {term.species.formula for term in reaction.value.terms} == species
            assert not obs.derived_from
            assert obs.derivation is not None
            # Migrated pressures carry an atm_to_Pa conversion derivation.
            # It must not invent a pressure-observation parent.
            assert all(
                not parent.startswith(f"{source_id}::")
                for parent in obs.derivation.inputs
            )

    for rows in (eqn1_rows, eqn2_rows, o2_rows):
        assert all(
            obs.evidence.class_.is_value
            and obs.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
            for obs in rows
        )


def test_stolyarova_1995_composition_mutation_removes_identity_map(
    tmp_path: Path,
) -> None:
    source_id = "stolyarova-1995-cao-alumina-kems"
    name = "stolyarova-1995-cao-alumina-kems.yaml"
    source = REPO_ROOT / "data" / "literature" / "extracts" / name
    extract = yaml.safe_load(source.read_text(encoding="utf-8"))
    first = extract["species"]["Ca"]["observations"][0]["values"]["points"][0]
    del first["composition_mol"]

    root = tmp_path / "mutant"
    extracts = root / "data" / "literature" / "extracts"
    extracts.mkdir(parents=True)
    (root / "data" / "literature" / "compilations").mkdir(parents=True)
    (extracts / name).write_text(yaml.safe_dump(extract, sort_keys=False), encoding="utf-8")
    (root / "data" / "literature" / "INDEX.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_index.v1",
                "sources": [
                    {
                        "source_id": source_id,
                        "citation": extract["source"]["citation"],
                        "doi": extract["source"].get("doi"),
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    result = migrate(root, write=False)
    mutated = next(
        obs
        for obs in result.observations.values()
        if obs.source_id == source_id
        and "stolyarova_1995_ca_partial_pressure_table2::T=1933" in obs.observation_id
        and obs.point_conditions["composition"].state.value.components[0][1]
        == Decimal("0.143")
    )
    assert mutated.point_conditions["composition"].state.is_value
    assert mutated.identity.composition.is_unknown


def test_stolyarova_1991_printed_compositions_reach_migrated_observations(
    tmp_path: Path,
) -> None:
    from simulator.battery.identity import Identity

    result = _migrate_real_extract(
        tmp_path, "kems-053-stolyarova-1991.yaml", write=False
    )
    rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "kems-053-stolyarova-1991"
    ]
    table_rows = [
        obs
        for obs in rows
        if obs.locator is not None
        and obs.locator.table in {"Ia", "Ib", "IIa", "IIb"}
        and obs.point_conditions
        and "composition" in obs.point_conditions
    ]
    assert len(table_rows) == 130
    for obs in table_rows:
        assert isinstance(obs.identity, Identity)
        assert obs.identity.composition is not None
        assert obs.identity.composition.is_value
        assert obs.identity.temperature_K.is_value
        condition = obs.point_conditions["composition"]
        assert condition.state.is_value
        assert condition.locator is not None
        assert "CaO=1-X(SiO2)" in condition.locator.note
        assert "T_C is derived as T_K−273.15" in condition.locator.note
        assert dict(obs.identity.composition.value.components) == dict(
            condition.state.value.components
        )
        expected_temperature = Decimal(
            "1993" if obs.locator.table == "Ia" else "1933"
        )
        assert obs.identity.temperature_K.value == expected_temperature

    ca = next(
        obs
        for obs in table_rows
        if "stolyarova_1991_ca_partial_pressure_1993k_complete_evaporation"
        in obs.observation_id
        and "Printed X(SiO2)=0.44" in obs.point_conditions["composition"].locator.note
    )
    assert dict(ca.identity.composition.value.components) == {
        "CaO": Decimal("0.56"),
        "SiO2": Decimal("0.44"),
    }

    ion_current_rows = [obs for obs in rows if "_ion_comparison" in obs.observation_id]
    assert len(ion_current_rows) == 36
    assert all(obs.identity.species.phase.value is Phase.G for obs in ion_current_rows)

    pressure_rows = [
        obs
        for obs in table_rows
        if obs.identity.quantity.value is Quantity.P_PARTIAL
    ]
    assert pressure_rows
    assert all(obs.identity.fO2_Pa.is_unknown for obs in pressure_rows)
    assert all(obs.identity.total_pressure_Pa.is_unknown for obs in pressure_rows)


def test_stolyarova_1991_atomic_oxygen_is_quoted_from_equilibrium_1(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "kems-053-stolyarova-1991.yaml", write=False
    )
    rows = [
        obs
        for obs in result.observations.values()
        if obs.source_id == "kems-053-stolyarova-1991"
        and "stolyarova_1991_o_atomic_partial_pressure_1933k_equilibrium"
        in obs.observation_id
    ]

    assert len(rows) == 9
    work_id = next(
        work_id
        for work_id, work in result.works.items()
        if "kems-053-stolyarova-1991" in work.source_ids
    )
    assert any(
        row.get("observation_id") == "stolyarova_1991_printed_equilibrium_1"
        for row in result.context_by_work[work_id]
    )
    context = next(
        row
        for row in result.context_by_work[work_id]
        if row.get("observation_id") == "stolyarova_1991_printed_equilibrium_1"
    )
    assert context["values"]["equation_as_printed"] == "(WO3) = (WO2) + (O)"
    assert context["values"]["description"] == (
        "P_O is calculated from measured WO2 and WO3 partial pressures and the "
        "equilibrium constant for the printed gas reaction (WO3) = (WO2) + "
        "(O), Eq. [1]; numerical WO2/WO3 input pressures are not tabulated."
    )
    assert Counter(row.value.point for row in rows) == Counter(
        Decimal(value)
        for value in (
            "0.000101325",
            "0.000101325",
            "0.000101325",
            "0.000101325",
            "0.000101325",
            "0.00006890100",
            "0.00006890100",
            "0.00007498050",
            "0.0000678877500000000101325",
        )
    )
    for obs in rows:
        # quoted_attributed drops the equilibrium source derivation. The
        # printed atm value still converts to Pa.
        assert obs.derivation is not None
        assert obs.derivation.relation == "atm_to_Pa"
        assert obs.derivation.output_unit == "Pa"
        assert obs.derived_from is None
        assert obs.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        assert obs.evidence.attribution == (
            "Authors' atomic-oxygen pressure reduction from KEMS measurements using the printed equilibrium relation (1); WO2 and WO3 inputs are not tabulated."
        )


def test_stolyarova_1991_composition_map_mutation_removes_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    module = sys.modules[__name__]
    mutated_root = tmp_path / "mutated_repo"
    extracts = mutated_root / "data" / "literature" / "extracts"
    extracts.mkdir(parents=True)
    original = REPO_ROOT / "data" / "literature" / "extracts" / (
        "kems-053-stolyarova-1991.yaml"
    )
    shutil.copyfile(original, extracts / original.name)
    document = yaml.safe_load(original.read_text(encoding="utf-8"))
    point = document["species"]["Ca"]["observations"][0]["values"]["points"][0]
    point.pop("composition_mol")
    (extracts / original.name).write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setattr(module, "REPO_ROOT", mutated_root)

    result = _migrate_real_extract(tmp_path / "migration", original.name, write=False)
    mutated = next(
        obs
        for obs in result.observations.values()
        if obs.source_id == "kems-053-stolyarova-1991"
        and "stolyarova_1991_ca_partial_pressure_1993k_complete_evaporation"
        in obs.observation_id
        and "T=1993.00" in obs.observation_id
        and obs.identity.composition.is_unknown
        and obs.point_conditions["composition"].state.is_value
    )
    assert mutated.identity.composition.reason == "no composition mapped from source"

def test_shornikov_1994_printed_mullite_composition_reaches_every_point(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import Phase, Quantity

    source_id = "shornikov-1994-mullite-kems"
    result = _migrate_real_extract(
        tmp_path / source_id, f"{source_id}.yaml"
    )
    rows = [obs for obs in result.observations.values() if obs.source_id == source_id]
    assert len(rows) == 41
    assert result.validation is not None
    assert len(result.validation.hard_issues) == 0
    assert all("::T=" in obs.observation_id for obs in rows)

    named = {
        "shornikov_1994_al2o3_activity_1833k": Decimal("1833"),
        "shornikov_1994_sio2_activity_2033k": Decimal("2033"),
    }
    found_named: set[str] = set()
    for obs in rows:
        identity = obs.identity
        composition = identity.composition
        assert composition is not None and composition.is_value, obs.observation_id
        assert composition.value.basis == "derived_from_formula"
        assert composition.value.amount_basis.value == "mole_fraction"
        assert composition.value.components == (
            ("Al2O3", Decimal("0.6")),
            ("SiO2", Decimal("0.4")),
        )
        conditions = obs.point_conditions or {}
        assert conditions["composition"].state.value == composition.value
        assert conditions["composition"].locator is not None
        assert identity.temperature_K is not None and identity.temperature_K.is_value
        assert identity.temperature_K.value == conditions["temperature_K"].state.value
        assert conditions["temperature_K"].locator is not None
        for row_id, temperature in named.items():
            if row_id in obs.observation_id:
                found_named.add(row_id)
                assert identity.temperature_K.value == temperature
        if identity.quantity.value is Quantity.P_PARTIAL:
            assert identity.species.phase.is_value
            assert identity.species.phase.value is Phase.G
            assert identity.fO2_Pa.is_unknown
            assert identity.total_pressure_Pa.is_unknown
        elif "_activity_" in obs.observation_id:
            assert identity.quantity.value is Quantity.ACTIVITY
            assert identity.species.phase.is_value
            assert identity.species.phase.value is Phase.CR
            if "shornikov_1994_al2o3_activity_1833k" in obs.observation_id:
                assert obs.value.point == Decimal("1.05")
            elif "shornikov_1994_sio2_activity_2033k" in obs.observation_id:
                assert obs.value.point == Decimal("0.17")

    assert found_named == set(named)


def test_ohara_1987_printed_compositions_reach_migrated_observations(
    tmp_path: Path,
) -> None:
    from simulator.diagnostic_helpers.binary_pot_scoring import (
        feto_fe2_fe3_to_feo_fe2o3_moles,
    )
    from simulator.battery.stable_ids import series_row_extra

    source_id = "kems-058-ohara-1987"
    result = _migrate_real_extract(tmp_path, f"{source_id}.yaml", write=False)
    rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source_id
    ]
    table1 = [
        observation
        for observation in rows
        if observation.locator is not None and observation.locator.table == "1"
    ]
    pressures = [
        observation
        for observation in table1
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
    ]
    ion_currents = [
        observation
        for observation in table1
        if quantity_token(observation.identity) is Quantity.ION_INTENSITY_RATIO
    ]
    for observation in pressures + ion_currents:
        temperature = observation.identity.temperature_K
        assert temperature is not None and temperature.is_value
        assert temperature.value == Decimal("1643.0")
        assert observation.point_conditions is not None
        point_temperature = observation.point_conditions["temperature_K"]
        assert point_temperature.state.is_value
        assert point_temperature.state.value == Decimal("1643.0")
        assert point_temperature.inference is None

    assert all(
        observation.identity.fO2_Pa is not None
        and observation.identity.fO2_Pa.is_unknown
        and observation.identity.total_pressure_Pa is not None
        and observation.identity.total_pressure_Pa.is_unknown
        for observation in pressures
    )
    for observation in pressures:
        condition = observation.point_conditions["composition"]
        assert condition.locator is not None
        if observation.identity.composition.is_value:
            assert condition.state.is_value
            assert condition.locator.table == "2"
            assert "sample " in (condition.locator.note or "")
        else:
            assert condition.state.is_unknown
            assert condition.locator.table == "1"
    sample20_pressures = [
        observation
        for observation in pressures
        if observation.identity.composition is not None
        and observation.identity.composition.is_unknown
    ]
    for observation in sample20_pressures:
        condition = observation.point_conditions["composition"]
        assert condition.state.is_unknown
        assert "sample 20" in (condition.state.reason or "")
        assert condition.locator is not None and condition.locator.table == "1"

    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.G
        for observation in ion_currents
    )
    current_conditions = [
        observation.point_conditions["composition"] for observation in ion_currents
    ]
    assert all(
        condition.locator is not None and condition.locator.table == "2"
        for condition in current_conditions
        if condition.state.is_value
    )
    current_sample20 = [
        condition for condition in current_conditions if condition.state.is_unknown
    ]
    assert "sample 20" in (current_sample20[0].state.reason or "")

    table2 = [
        observation
        for observation in rows
        if observation.locator is not None and observation.locator.table == "2"
    ]
    assert all(
        observation.identity.composition is not None
        and observation.identity.composition.is_value
        and observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
        and observation.identity.temperature_K.value == Decimal("1643.0")
        for observation in table2
    )
    assert all(
        observation.point_conditions is not None
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].state.value
        == Decimal("1643.0")
        and observation.point_conditions["temperature_K"].inference is None
        for observation in table2
    )
    assert all(
        sum(observation.identity.composition.value.as_map().values())
        == pytest.approx(Decimal("1"))
        for observation in table2
    )
    table2_compositions = {
        int(observation.observation_id.rsplit("_", 1)[-1]):
        observation.identity.composition.value
        for observation in table2
    }
    source_observations = _extract_observations(f"{source_id}.yaml")
    table2_source_rows = [
        source["values"]["row"]
        for source in source_observations
        if source.get("locator", {}).get("table") == "2"
        and isinstance(source.get("values", {}).get("row"), dict)
        and "sample_no" in source["values"]["row"]
    ]
    assert sorted(table2_compositions) == sorted(
        int(source_row["sample_no"]) for source_row in table2_source_rows
    )

    expected_table2_compositions = {}
    for source_row in table2_source_rows:
        sample_number = int(source_row["sample_no"])
        printed_moles = {
            key.removesuffix("_mol_percent"): as_decimal(value)
            for key, value in source_row.items()
            if key.endswith("_mol_percent") and key != "FetO_mol_percent"
        }
        n_feo, n_fe2o3 = feto_fe2_fe3_to_feo_fe2o3_moles(
            source_row["FetO_mol_percent"], source_row["Fe2_over_Fe3"]
        )
        printed_moles["FeO"] = as_decimal(n_feo)
        printed_moles["Fe2O3"] = as_decimal(n_fe2o3)
        total_moles = sum(printed_moles.values())
        expected_table2_compositions[sample_number] = {
            component: amount / total_moles
            for component, amount in printed_moles.items()
        }
    for sample_number, expected_composition in expected_table2_compositions.items():
        assert table2_compositions[sample_number].as_map() == pytest.approx(
            expected_composition
        ), f"Table 2 composition does not match printed sample {sample_number}"
    pressure_rows_by_species = {
        "PO": "ohara_1987_table1_partial_pressures_1643k",
        "PO2": "ohara_1987_po2_table1_partial_pressure",
        "P2": "ohara_1987_p2_table1_partial_pressure",
    }
    pressure_source_rows = {
        formula: next(
            row["values"]["rows"]
            for row in source_observations
            if row.get("observation_id") == source_observation_id
        )
        for formula, source_observation_id in pressure_rows_by_species.items()
    }
    current_source_rows = next(
        row["values"]["rows"]
        for row in source_observations
        if row.get("observation_id") == "ohara_1987_table1_ion_current_ratios_1643k"
    )

    def assert_row_composition_matches_sample(observations, source_rows) -> None:
        matched_sample_numbers = []
        for observation in observations:
            matching_rows = [
                row
                for row in source_rows
                if observation.observation_id.endswith(
                    series_row_extra(row, include_locator=False)
                )
            ]
            assert len(matching_rows) == 1
            sample_number = int(matching_rows[0]["sample_no"])
            matched_sample_numbers.append(sample_number)
            condition = observation.point_conditions["composition"]
            if sample_number in table2_compositions:
                expected_composition = table2_compositions[sample_number]
                if quantity_token(observation.identity) is Quantity.P_PARTIAL:
                    assert observation.identity.composition.value == expected_composition, (
                        f"pressure composition does not match source sample {sample_number}"
                    )
                else:
                    assert observation.identity.composition.is_not_applicable
                assert condition.state.value == expected_composition
                assert condition.locator.table == "2"
                assert f"sample {sample_number}" in condition.locator.note
            else:
                assert sample_number == 20
                if quantity_token(observation.identity) is Quantity.P_PARTIAL:
                    assert observation.identity.composition.is_unknown
                else:
                    assert observation.identity.composition.is_not_applicable
                assert condition.state.is_unknown
                assert condition.locator.table == "1"
                assert "sample 20" in condition.locator.note
        assert sorted(matched_sample_numbers) == sorted(
            int(row["sample_no"]) for row in source_rows
        )

    for formula, source_rows in pressure_source_rows.items():
        assert_row_composition_matches_sample(
            [
                observation
                for observation in pressures
                if observation.identity.species.formula == formula
            ],
            source_rows,
        )
    assert_row_composition_matches_sample(ion_currents, current_source_rows)

    sample19 = next(
        observation
        for observation in table2
        if observation.observation_id.endswith("sample_19")
    )
    assert set(sample19.identity.composition.value.as_map()) == {
        "P2O5",
        "FeO",
        "Fe2O3",
        "CaO",
        "SiO2",
    }

    figure_rows = [
        observation
        for observation in rows
        if "figure_only" in observation.observation_id
    ]
    assert len(figure_rows) == 3
    assert all(observation.value.kind is ValueKind.UNAVAILABLE for observation in figure_rows)
    assert all(
        observation.admission.status is AdmissionStatus.REJECTED
        for observation in figure_rows
    )
    assert all(
        observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.FIGURE_ONLY
        for observation in figure_rows
    )
    assert all(
        observation.admission.reason == "figure_not_digitized"
        for observation in figure_rows
    )
    assert all(observation.value.kind is not ValueKind.POINT for observation in figure_rows)
    # No closed quantity token represents L_P; preserve its typed unavailable refusal.
    figure3 = next(
        observation for observation in figure_rows if "fig3" in observation.observation_id
    )
    assert figure3.identity.quantity.is_unknown


def test_ohara_1987_sample_swap_mutation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = "kems-058-ohara-1987"
    name = f"{source_id}.yaml"
    mutated = yaml.safe_load(
        (REPO_ROOT / "data" / "literature" / "extracts" / name).read_text(
            encoding="utf-8"
        )
    )
    pressure_parent = next(
        row
        for block in mutated["species"].values()
        for row in block.get("observations", [])
        if row.get("observation_id") == "ohara_1987_table1_partial_pressures_1643k"
    )
    sample2, sample3 = pressure_parent["values"]["rows"][1:3]
    for key in ("composition_mol", "point_conditions"):
        sample2[key], sample3[key] = sample3[key], sample2[key]

    mutation_root = tmp_path / "mutation-repository"
    extract_dir = mutation_root / "data" / "literature" / "extracts"
    extract_dir.mkdir(parents=True)
    (extract_dir / name).write_text(
        yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", mutation_root)

    with pytest.raises(AssertionError, match="source sample 2"):
        test_ohara_1987_printed_compositions_reach_migrated_observations(
            tmp_path / "mutated-migration"
        )


def test_ohara_1987_point_condition_locator_mutation_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = "kems-058-ohara-1987"
    name = f"{source_id}.yaml"
    mutation_note = "mutation locator proves explicit row condition is read"
    source_path = REPO_ROOT / "data" / "literature" / "extracts" / name
    mutated = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    source_parent = next(
        row
        for block in mutated["species"].values()
        for row in block.get("observations", [])
        if row.get("observation_id") == "ohara_1987_table1_partial_pressures_1643k"
    )
    for key in ("T_range_K", "T_K", "temperature_K"):
        source_parent.pop(key, None)
    source_parent["values"].pop("T_K", None)
    source_parent["values"].pop("T_C_as_printed", None)
    target_row = next(
        row
        for row in source_parent["values"]["rows"]
        if row.get("sample_no") == 1
    )
    target_row.pop("T_K", None)
    target_row["point_conditions"]["composition"]["locator"]["note"] = mutation_note

    mutation_root = tmp_path / "mutation-repository"
    extract_dir = mutation_root / "data" / "literature" / "extracts"
    extract_dir.mkdir(parents=True)
    (extract_dir / name).write_text(
        yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", mutation_root)
    result = _migrate_real_extract(tmp_path / "migration", name, write=False)
    row_observations = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source_id
        and observation.observation_id.startswith(
            f"{source_id}::ohara_1987_table1_partial_pressures_1643k::T="
        )
    ]
    assert len(row_observations) == 20
    converted_row = next(
        observation
        for observation in row_observations
        if observation.point_conditions is not None
        and observation.point_conditions["composition"].locator is not None
        and observation.point_conditions["composition"].locator.note == mutation_note
    )
    assert converted_row.identity.temperature_K.value == Decimal("1643.15")
    assert all(
        observation.identity.temperature_K is not None
        and observation.identity.temperature_K.is_value
        and observation.identity.temperature_K.value == Decimal("1643.0")
        for observation in row_observations
        if observation is not converted_row
    )
    mutated_conditions = [
        observation
        for observation in row_observations
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
        and observation.point_conditions is not None
        and observation.point_conditions["composition"].locator is not None
        and observation.point_conditions["composition"].locator.note == mutation_note
    ]
    assert len(mutated_conditions) == 1
    assert mutated_conditions[0].point_conditions["composition"].state.is_value
def _kambayashi_table4_compositions(doc: dict) -> dict[int, dict[str, Decimal]]:
    from decimal import ROUND_HALF_UP

    from simulator.accounting.formulas import parse_formula

    table4 = next(
        observation
        for observation in doc["species"]["P2O5"]["observations"]
        if observation["observation_id"]
        == "kambayashi_1985_table4_feto_p2o5_compositions"
    )
    oxides = ("P2O5", "FeO", "Fe2O3")
    molar_masses = {
        oxide: Decimal(str(parse_formula(oxide).molar_mass_g_per_mol()))
        for oxide in oxides
    }
    expected = {}
    for row in table4["values"]["rows"]:
        moles = {
            oxide: Decimal(str(row[f"{oxide}_wt_percent"])) / molar_masses[oxide]
            for oxide in oxides
        }
        total = sum(moles.values())
        p2o5 = (moles["P2O5"] / total).quantize(
            Decimal("0.000000000001"), rounding=ROUND_HALF_UP
        )
        feo = (moles["FeO"] / total).quantize(
            Decimal("0.000000000001"), rounding=ROUND_HALF_UP
        )
        expected[int(row["sample_no"])] = {
            "P2O5": p2o5,
            "FeO": feo,
            "Fe2O3": Decimal("1") - p2o5 - feo,
        }
    return expected


def _assert_kambayashi_sample_associations(doc: dict, result) -> None:
    source_id = "kems-057-kambayashi-1985"
    samples = _kambayashi_table4_compositions(doc)

    def source_observation(observation_id: str) -> dict:
        return next(
            observation
            for species in doc["species"].values()
            for observation in species["observations"]
            if observation["observation_id"] == observation_id
        )

    def migrated_rows(observation_id: str):
        prefix = f"{source_id}::{observation_id}::"
        return [
            observation
            for key, observation in result.observations.items()
            if key.startswith(prefix)
        ]

    def assert_composition_condition(observation, expected, source_table):
        located = (observation.point_conditions or {}).get("composition")
        assert located is not None and located.state.is_value
        assert dict(located.state.value.components) == expected
        assert located.locator is not None
        assert located.locator.table == source_table

    def assert_temperature(observation, row, table):
        expected = Decimal(str(row["T_C"])) + Decimal("273.15")
        located = (observation.point_conditions or {}).get("temperature_K")
        assert located is not None and located.state.is_value
        assert located.state.value == expected
        assert located.locator is not None
        assert located.locator.table == table

    # Table 3 has no sample number: its printed X_P2O5 cell identifies each
    # binary composition and is independent of the composition locator.
    for observation_id in (
        "kambayashi_1985_table3_pbo_p2o5_ion_current_ratios_1300c",
        "kambayashi_1985_pbo_table3_ion_current_ratios_1300c",
    ):
        source = source_observation(observation_id)
        rows = source["values"]["rows"]
        migrated = migrated_rows(observation_id)
        assert len(migrated) == len(rows) == 3
        for observation, row in zip(migrated, rows, strict=True):
            x_p2o5 = Decimal(str(row["X_P2O5"]))
            expected = {"PbO": Decimal("1") - x_p2o5, "P2O5": x_p2o5}
            assert_composition_condition(observation, expected, "3")
            assert_temperature(observation, {"T_C": 1300}, "3")
            assert observation.identity.species.phase.is_value
            assert observation.identity.species.phase.value is Phase.G

    table4_id = "kambayashi_1985_table4_feto_p2o5_compositions"
    table4_rows = source_observation(table4_id)["values"]["rows"]
    migrated = migrated_rows(table4_id)
    assert len(migrated) == len(table4_rows) == 8
    for observation, row in zip(migrated, table4_rows, strict=True):
        expected = samples[int(row["sample_no"])]
        assert_composition_condition(observation, expected, "4")
        assert observation.identity.composition is not None
        assert observation.identity.composition.is_value
        assert dict(observation.identity.composition.value.components) == expected

    sample_linked_series = (
        ("kambayashi_1985_table5_feto_p2o5_ion_current_ratios", "5", False),
        ("kambayashi_1985_table6_partial_pressures_and_dg", "6", True),
        ("kambayashi_1985_po2_table6_partial_pressure", "6", True),
        ("kambayashi_1985_p2_table6_partial_pressure", "6", True),
        ("kambayashi_1985_table7_raoultian_a_p2o5", "7", True),
    )
    for observation_id, table, composition_is_identity in sample_linked_series:
        source_rows = source_observation(observation_id)["values"]["rows"]
        migrated = migrated_rows(observation_id)
        assert len(migrated) == len(source_rows)
        for observation, row in zip(migrated, source_rows, strict=True):
            # Bind by the printed sample_no and row order; do not use the
            # composition locator under test to choose the expected sample.
            expected = samples[int(row["sample_no"])]
            assert_composition_condition(observation, expected, "4")
            assert_temperature(observation, row, table)
            if composition_is_identity:
                assert observation.identity.composition is not None
                assert observation.identity.composition.is_value
                assert dict(observation.identity.composition.value.components) == expected
            if observation_id in {
                "kambayashi_1985_po2_table6_partial_pressure",
                "kambayashi_1985_p2_table6_partial_pressure",
            }:
                assert observation.identity.fO2_Pa is not None
                assert observation.identity.fO2_Pa.is_unknown
                assert observation.identity.fO2_Pa.reason == "no fO2_Pa mapped from source"
                assert observation.identity.total_pressure_Pa is not None
                assert observation.identity.total_pressure_Pa.is_unknown
                assert observation.identity.total_pressure_Pa.reason == (
                    "in_cell_total_pressure_not_derivable"
                )


def test_kambayashi_printed_compositions_and_conditions_reach_observations(
    tmp_path: Path,
) -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-057-kambayashi-1985.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    result = _migrate_real_extract(
        tmp_path, "kems-057-kambayashi-1985.yaml", write=False
    )
    _assert_kambayashi_sample_associations(doc, result)

    figure_quantities = {
        "kambayashi_1985_fig2_pbo_p2o5_ion_ratios_figure_only": Quantity.ION_INTENSITY_RATIO,
        "kambayashi_1985_fig3_time_dependence_figure_only": Quantity.ION_INTENSITY_RATIO,
        "kambayashi_1985_fig4_time_dependence_figure_only": Quantity.ION_INTENSITY_RATIO,
        "kambayashi_1985_fig5_temperature_dependence_figure_only": Quantity.ION_INTENSITY_RATIO,
        "kambayashi_1985_fig6_henrian_a_p2o5_figure_only": Quantity.ACTIVITY,
        "kambayashi_1985_fig7_raoultian_activities_figure_only": Quantity.ACTIVITY,
        "kambayashi_1985_feto_raoultian_gibbs_duhem_fig7_figure_only": Quantity.ACTIVITY,
        "kambayashi_1985_fig8_ion_current_vs_1T_figure_only": Quantity.ION_INTENSITY,
    }
    for observation_id, quantity in figure_quantities.items():
        observation = result.observations[
            f"kems-057-kambayashi-1985::{observation_id}"
        ]
        assert quantity_token(observation.identity) is quantity
        assert observation.value.kind is ValueKind.UNAVAILABLE
        assert observation.value.unavailable_reason == "figure_not_digitized"
        assert observation.value.point is None
        assert observation.admission.status is AdmissionStatus.REJECTED
        assert observation.evidence.class_.is_value
        assert observation.evidence.class_.value is EvidenceClass.FIGURE_ONLY
        assert observation.locator is not None
        assert "bound_not_point_ordering" in observation.locator.note


@pytest.mark.parametrize(
    ("filename", "observation_ids", "expected_class", "expected_count"),
    [
        (
            "busemann-2000-phase-q-noble-gases.yaml",
            ("busemann_2000_table3_he_quoted_prior_work",),
            EvidenceClass.QUOTED_ATTRIBUTED,
            8,
        ),
        (
            "kems-020-hastie-1981-nbsir.yaml",
            ("hastie_1981_table2_k_logP_coefficients_quoted_20260906",),
            EvidenceClass.MODEL_DERIVED,
            17,
        ),
        (
            "kems-118-yamamoto-1983.yaml",
            ("yamamoto_1983_table6_comparison",),
            EvidenceClass.QUOTED_UNATTRIBUTED,
            7,
        ),
        (
            "kems-190-wu-1993.yaml",
            (
                "wu_1993_table1_mgo_compiled_thermochemistry",
                "wu_1993_table1_sio2_compiled_thermochemistry",
            ),
            EvidenceClass.COMPILATION_ASSESSED,
            6,
        ),
    ],
)
def test_exploded_rows_keep_parent_evidence_outside_author_estimates(
    tmp_path: Path,
    filename: str,
    observation_ids: tuple[str, ...],
    expected_class: EvidenceClass,
    expected_count: int,
) -> None:
    result = _migrate_real_extract(tmp_path / Path(filename).stem, filename)
    observations = [
        observation
        for observation in result.observations.values()
        if any(
            f"::{observation_id}::" in observation.observation_id
            for observation_id in observation_ids
        )
    ]

    assert len(observations) == expected_count
    assert {observation.evidence.class_.value for observation in observations} == {
        expected_class
    }

    if filename == "busemann-2000-phase-q-noble-gases.yaml":
        source_row = next(
            row
            for row in _extract_observations(filename)
            if row.get("observation_id") == observation_ids[0]
        )
        expected_attribution = source_row["values"]["attribution"]
        assert expected_attribution
        assert {
            observation.evidence.attribution for observation in observations
        } == {expected_attribution}
