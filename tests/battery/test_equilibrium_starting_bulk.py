"""Starting bulk is the engine input for equilibrium phase composition.

A closed-system experiment's printed starting composition is the system
composition. The analysed glass is the measurement, not that input.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery.enums import AmountBasis, Authority, NoticeKind, Quantity
from simulator.battery.identity import profile_for
from simulator.battery.migrate import migrate, wt_pct_to_mole_fraction
from tests.battery.test_migrate import _migrate_real_extract, _write_min_tree


REPO = Path(__file__).resolve().parents[2]
_OXIDES = (
    ("SiO2", "50.5"),
    ("TiO2", "0.9"),
    ("Al2O3", "16.0"),
    ("FeOT", "9.0"),
    ("MnO", "0.2"),
    ("MgO", "9.6"),
    ("CaO", "10.2"),
    ("P2O5", "0.2"),
    ("Na2O", "2.7"),
    ("K2O", "0.7"),
)
_GLASS_AL2O3 = "18.25"


def _initial(oxides: tuple[tuple[str, str], ...] = _OXIDES, **sample_fields: object) -> dict:
    sample: dict = {
        "initial_composition": {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [[name, amount] for name, amount in oxides],
                },
            },
            "locator": {"page": 2, "table": "1", "row": "A"},
        }
    }
    sample.update(sample_fields)
    return sample


def _extract(
    sample: dict,
    *,
    quantity: str = "equilibrium_phase_composition",
    component: str = _GLASS_AL2O3,
    method: str | None = None,
    value_field: str = "component_amount",
    formula: str = "Al2O3",
) -> dict:
    experiment: dict = {"experiment_id": "run-1", "sample": sample}
    if method is not None:
        experiment["method"] = method
    values = {
        "quantity": quantity,
        "phase_label": "glass",
        "basis": "wt_percent",
        "T_C": 1030,
        value_field: component,
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "point_conditions": {
            "total_pressure_Pa": {
                "state": {"tag": "value", "value": "201000000"},
                "locator": {"page": 4, "table": "2"},
            },
            "fO2_log": {
                "state": {"tag": "value", "value": "-4.31"},
                "locator": {"page": 4, "table": "2"},
            },
        },
    }
    return {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {"citation": "Fixture, A. (2026), Test Journal 1:1"},
        "experiments": [experiment],
        "species": {
            formula: {
                "observations": [
                    {
                        "observation_id": "glass-al",
                        "experiment": "run-1",
                        "type": "concentration_series",
                        "units": "wt.%",
                        "locator": {"page": 6, "table": "3"},
                        "values": values,
                    }
                ]
            }
        },
    }


def _migrate_fixture(tmp_path: Path, document: dict):
    root = _write_min_tree(tmp_path, extract=document)
    return migrate(root, write=False).observations["fixture-source::glass-al"]


def _starting_mole_fraction():
    return wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in _OXIDES}
    )


def test_closed_starting_bulk_becomes_identity_not_the_glass(tmp_path: Path) -> None:
    observation = _migrate_fixture(tmp_path, _extract(_initial()))
    composition = observation.identity.composition
    assert composition is not None and composition.is_value
    assert composition.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert composition.value.components == _starting_mole_fraction().components
    assert observation.value.point == Decimal(_GLASS_AL2O3)
    assert all(
        amount != Decimal(_GLASS_AL2O3)
        for _name, amount in composition.value.components
    )
    reasons = [notice.reason for notice in observation.notices]
    assert not any(reason.startswith("open_system_starting_bulk:") for reason in reasons)
    assert not any(
        reason.startswith("anhydrous_starting_bulk_omits_h2o:") for reason in reasons
    )
    assert any(
        notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
        for notice in observation.notices
    )


def test_open_system_carries_the_bulk_and_flags_it(tmp_path: Path) -> None:
    observation = _migrate_fixture(
        tmp_path,
        _extract(_initial(), method="langmuir_free_evaporation"),
    )
    composition = observation.identity.composition
    assert composition is not None and composition.is_value
    assert composition.value.components == _starting_mole_fraction().components
    open_notices = [
        notice
        for notice in observation.notices
        if notice.reason.startswith("open_system_starting_bulk:")
    ]
    assert len(open_notices) == 1
    assert "langmuir_free_evaporation" in open_notices[0].reason
    assert open_notices[0].kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert open_notices[0].band == "open_system_starting_bulk"


def test_open_crucible_text_is_a_typed_notice(tmp_path: Path) -> None:
    sample = _initial(
        container={
            "state": {"tag": "value", "value": "open crucible"},
            "locator": {"page": 2},
        }
    )
    observation = _migrate_fixture(tmp_path, _extract(sample))
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value
    assert any(
        notice.reason == "open_system_starting_bulk: open crucible"
        for notice in observation.notices
    )


def test_anhydrous_note_flags_omitted_water(tmp_path: Path) -> None:
    sample = _initial()
    sample["initial_composition"]["locator"]["note"] = (
        "Table 1 starting material, wt%, normalized to 100% anhydrous."
    )
    observation = _migrate_fixture(tmp_path, _extract(sample))
    composition = observation.identity.composition
    assert composition is not None and composition.is_value
    assert composition.value.components == _starting_mole_fraction().components
    assert "H2O" not in dict(composition.value.components)
    notices = [
        notice
        for notice in observation.notices
        if notice.reason.startswith("anhydrous_starting_bulk_omits_h2o:")
    ]
    assert len(notices) == 1
    assert "identity.composition omits H2O" in notices[0].reason
    assert notices[0].kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert notices[0].band == "anhydrous_starting_bulk_omits_h2o"
    assert not any(
        notice.reason.startswith("open_system_starting_bulk:")
        for notice in observation.notices
    )


def test_missing_starting_bulk_stays_missing(tmp_path: Path) -> None:
    observation = _migrate_fixture(tmp_path, _extract({}))
    composition = observation.identity.composition
    assert composition is None or not composition.is_value


def test_dash_in_starting_bulk_is_not_zero(tmp_path: Path) -> None:
    oxides = tuple(
        (name, "-" if name == "MnO" else amount) for name, amount in _OXIDES
    )
    observation = _migrate_fixture(tmp_path, _extract(_initial(oxides)))
    composition = observation.identity.composition
    # A printed dash is retained as a missing major oxide and refuses the
    # starting composition; it is never interpreted as zero wt%.
    assert composition is not None and composition.is_unknown
    assert "missing major oxides: MnO" in composition.reason


def test_residue_row_does_not_take_the_starting_bulk(tmp_path: Path) -> None:
    document = _extract(
        _initial(),
        quantity="residue_component_composition",
        value_field="SiO2_wt_pct",
        component="35.1",
        formula="SiO2",
    )
    observation = _migrate_fixture(tmp_path, document)
    assert observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    composition = observation.identity.composition
    if composition is not None and composition.is_value:
        assert composition.value.components != _starting_mole_fraction().components


def test_cacciatore_starting_bulk_reaches_every_glass_row(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "cacciatore-zajacz-2026-v-sc-oxybarometer.yaml",
        write=False,
    )
    rows = [
        observation
        for observation in result.observations.values()
        if observation.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    ]
    assert len(rows) == 682
    with_composition = [
        observation
        for observation in rows
        if observation.identity.composition is not None
        and observation.identity.composition.is_value
    ]
    assert len(with_composition) == 682
    for observation in rows:
        assert observation.identity.temperature_K is not None
        assert observation.identity.temperature_K.is_value
        conditions = observation.point_conditions or {}
        assert conditions["total_pressure_Pa"].state.is_value
        assert conditions["fO2_log"].state.is_value
        assert not any(
            notice.reason.startswith("open_system_starting_bulk:")
            for notice in observation.notices
        )
        anhydrous = [
            notice
            for notice in observation.notices
            if notice.reason.startswith("anhydrous_starting_bulk_omits_h2o:")
        ]
        assert len(anhydrous) == 1
        assert "identity.composition omits H2O" in anhydrous[0].reason
        assert anhydrous[0].band == "anhydrous_starting_bulk_omits_h2o"
        composition = observation.identity.composition.value
        assert "H2O" not in {name for name, _amount in composition.components}
        assert composition.amount_basis is AmountBasis.MOLE_FRACTION
        assert observation.value.point not in {
            amount for _name, amount in composition.components
        }

    shown = (
        (
            "cacciatore-zajacz-2026-v-sc-oxybarometer::"
            "cacciatore-zajacz-2026-v-sc-oxybarometer_e1_0_ii_h2_a_f_glass_al2o3",
            "Al2O3",
            Decimal("16.0"),
            Decimal("18.25"),
        ),
        (
            "cacciatore-zajacz-2026-v-sc-oxybarometer::"
            "cacciatore-zajacz-2026-v-sc-oxybarometer_e1_0_ii_h2_a_f_glass_sio2",
            "SiO2",
            Decimal("50.5"),
            Decimal("52.08"),
        ),
        (
            "cacciatore-zajacz-2026-v-sc-oxybarometer::"
            "cacciatore-zajacz-2026-v-sc-oxybarometer_e4_4_h2_b_glass_sio2",
            "SiO2",
            Decimal("60.8"),
            Decimal("61.54"),
        ),
    )
    for observation_id, oxide, starting_wt, glass_wt in shown:
        observation = result.observations[observation_id]
        assert observation.value.point == glass_wt
        starting = {
            name: Decimal(amount) for name, amount in _table1_wt(observation)
        }
        assert starting[oxide] == starting_wt
        expected = wt_pct_to_mole_fraction(starting)
        assert observation.identity.composition.value.components == expected.components
        assert glass_wt != starting_wt


def _table1_wt(observation) -> tuple[tuple[str, str], ...]:
    """Printed wt% retained on the starting-bulk derivation, not a second formula."""

    located = (observation.point_conditions or {}).get("composition")
    derivation = located.inference if located is not None else None
    assert derivation is not None
    weights = {}
    prefix = "original_"
    suffix = "_wt_pct"
    for name, parameter in derivation.parameters:
        if not (name.startswith(prefix) and name.endswith(suffix)):
            continue
        oxide = name[len(prefix) : -len(suffix)]
        weights[oxide] = str(parameter.state.value)
    assert weights
    return tuple(weights.items())


def test_gorojovsky_rows_do_not_gain_the_anhydrous_notice() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/gorojovsky-wood-2026-sulfur-crustal.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    ]
    assert len(rows) == 936
    assert not any(
        notice.reason.startswith("anhydrous_starting_bulk_omits_h2o:")
        for observation in rows
        for notice in observation.notices
    )
    gorojovsky = next(
        observation
        for observation in rows
        if observation.observation_id.endswith("::t2-r002-al2o3")
    )
    assert gorojovsky.identity.composition is not None
    assert gorojovsky.identity.composition.is_value
    assert "locator" not in dict(gorojovsky.identity.composition.value.components)


def test_evans_closed_phase_profile_requires_composition() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/evans-2009-sulfur-mn-ni-w-xanes.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    evans = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.startswith(
            "evans-2009-sulfur-mn-ni-w-xanes::evans_2009_2c_al_composition::T=1673.15:row=b231205p1:"
        )
    )

    assert evans.identity.quantity.is_value
    assert evans.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    assert "composition" in profile_for(evans.identity).required
    assert evans.identity.composition is not None
    assert evans.identity.composition.is_unknown
    assert evans.identity.composition.reason == "no composition mapped from source"
    assert evans.point_conditions["composition"].state.is_unknown
    assert evans.point_conditions["composition"].state.reason == "not_published"


def test_inoue_elemental_assay_keeps_composition_context_out_of_identity() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/inoue-1991-n-s-partition-cao-al2o3.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    assay = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.endswith(
            "::inoue_1991_n_s_partition_cao_al2o3_p002_t01_r05_c03"
        )
    )

    assert assay.identity.quantity.is_value
    assert assay.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    assert assay.identity.composition is not None
    assert assay.identity.composition.is_not_applicable
    assert assay.point_conditions["composition"].state.is_unknown


def test_unknown_quantity_does_not_infer_identity_composition_from_assay_map() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/kang-2007-sio2-activity-cas-low-silica.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    assay = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.endswith(
            "::kang_2007_t2_sample_309_cu_assay"
        )
    )

    assert assay.identity.quantity.is_unknown
    assert assay.identity.composition is None


def test_ivanova_table_starting_composition_is_source_backed() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/ivanova-2018-spinel-rich-cai-evaporation.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    ivanova = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.endswith(
            "::ivanova_2018_table1_residue_composition::point:0"
        )
    )
    starting = (ivanova.point_conditions or {}).get("starting_composition")

    assert starting is not None
    # Pin updated: Table 1, physical p. 1, 5aN-3 at 0 min prints this exact
    # four-oxide starting composition; the former refusal treated its map as prose.
    assert starting.state.is_value
    assert starting.state.value == {
        "MgO": Decimal("16.02"),
        "Al2O3": Decimal("37.72"),
        "SiO2": Decimal("33.71"),
        "CaO": Decimal("12.56"),
    }
    assert starting.locator is not None
    assert starting.locator.page == 1
    assert starting.locator.table == "1"
    assert starting.locator.record == "5aN-3"
    assert starting.locator.source_sha256 == (
        "8a0f1ed3c4073a5d4e28813a4abf40136be29cba7a8dc6c7fe5e7d2ad763ca4f"
    )
    assert starting.locator.note == (
        "Table 1 identifies the measured 5aN-3 (0 min) row as the starting "
        "composition; values are wt% as printed."
    )


def test_wang_2001_residue_keeps_the_starting_charge_contextual() -> None:
    from simulator.battery.migrate import Migrator

    extract = REPO / "data/literature/extracts/wang-2001-solar-melt-evaporation-residues.yaml"
    migrator = Migrator(root=REPO, index={}, aliases={})
    migrator._migrate_extract(extract)
    migrator.finalize()
    residues = [
        observation
        for observation in migrator.result.observations.values()
        if observation.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and "sc12" in observation.observation_id.casefold()
    ]
    assert residues
    starting = wt_pct_to_mole_fraction(
        {
            "MgO": Decimal("24.8"),
            "Al2O3": Decimal("2.46"),
            "SiO2": Decimal("33.8"),
            "CaO": Decimal("2.04"),
            "TiO2": Decimal("0.110"),
            "FeO": Decimal("36.7"),
        }
    )
    for observation in residues:
        composition = observation.identity.composition
        if composition is None or not composition.is_value:
            continue
        assert composition.value.components != starting.components
        assert composition.value.proxy_flag != "initial_charge_only"


_BLANK_REASON = (
    "Table 1 leaves the initial-composition cell blank for this sample group."
)


def test_explicit_unknown_wins_over_shared_starting_bulk(tmp_path: Path) -> None:
    """A printed blank stays unknown. A row without one still takes the bulk.

    Both rows share one experiment starting composition. The blank row prints
    that cell as unknown. The other row does not print a composition, so the
    shared bulk is its starting composition.
    """

    document = _extract(_initial())
    document["species"]["Al2O3"]["observations"].append(
        {
            "observation_id": "glass-blank",
            "experiment": "run-1",
            "type": "concentration_series",
            "units": "wt.%",
            "locator": {"page": 6, "table": "3", "row": "blank"},
            "point_conditions": {
                "initial_composition_as_published": {
                    "state": {"tag": "unknown", "reason": _BLANK_REASON},
                    "locator": {"page": 2, "table": "1", "row": "blank"},
                },
                "composition": {
                    "state": {"tag": "unknown", "reason": _BLANK_REASON},
                    "locator": {"page": 2, "table": "1", "row": "blank"},
                },
            },
            "values": {
                "quantity": "equilibrium_phase_composition",
                "phase_label": "glass",
                "basis": "wt_percent",
                "T_C": 1100,
                "component_amount": "19.00",
                "method_class": "measured_direct",
                "admission_status": "admitted",
            },
        }
    )
    root = _write_min_tree(tmp_path, extract=document)
    result = migrate(root, write=False)
    filled = result.observations["fixture-source::glass-al"]
    blank = result.observations["fixture-source::glass-blank"]
    starting = _starting_mole_fraction()
    assert filled.identity.composition is not None
    assert filled.identity.composition.is_value
    assert filled.identity.composition.value.components == starting.components
    for field in ("initial_composition_as_published", "composition"):
        state = blank.point_conditions[field].state
        assert state.is_unknown
        assert state.reason == _BLANK_REASON
    identity = blank.identity.composition
    assert identity is not None and identity.is_unknown
    assert identity.reason == _BLANK_REASON


def test_partial_equilibrium_phase_child_refusal_keeps_green_parent_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "equilibrium_phase_composition"
    values.pop("component_amount")
    parent_initial_charge = dict(_OXIDES)
    parent_initial_charge["SiO2"] = "49.5"
    parent_initial_charge["MgO"] = "10.6"
    values["composition_role"] = "initial_charge_only"
    values["composition_wt_pct"] = parent_initial_charge
    values["points"] = [
        {
            "T_C": 1030,
            "component_amount": _GLASS_AL2O3,
            "composition_wt_pct": {
                "SiO2": "50.5",
                "Al2O3": _GLASS_AL2O3,
            },
        }
    ]

    root = _write_min_tree(tmp_path, extract=document)
    result = migrate(root, write=False)
    children = [
        observation
        for observation in result.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    ]
    assert len(children) == 1
    child = children[0]
    identity_composition = child.identity.composition
    assert identity_composition is not None and identity_composition.is_value
    # Green keeps the parent initial charge in identity; the refused child map
    # belongs only in point_conditions for an equilibrium-phase row.
    expected_charge = wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in parent_initial_charge.items()}
    )
    assert identity_composition.value.components == expected_charge.components
    assert identity_composition.value.basis == expected_charge.basis
    assert identity_composition.value.amount_basis is expected_charge.amount_basis
    assert identity_composition.value.proxy_flag == "initial_charge_only"

    measured_composition = child.point_conditions["composition"]
    assert measured_composition.state.is_unknown
    assert "kept sum=68.75 wt%" in (measured_composition.state.reason or "")


def test_missing_major_equilibrium_child_keeps_green_parent_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "equilibrium_phase_composition"
    values.pop("component_amount")
    parent_initial_charge = dict(_OXIDES)
    values["composition_role"] = "initial_charge_only"
    values["composition_wt_pct"] = parent_initial_charge
    values["points"] = [
        {
            "T_C": 1030,
            "component_amount": _GLASS_AL2O3,
            "composition_wt_pct": {
                "SiO2": "50",
                "MgO": "50",
                "Al2O3": None,
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    child = next(
        observation
        for observation in result.observations.values()
        if "::T=1303" in observation.observation_id
    )
    identity_composition = child.identity.composition
    assert identity_composition is not None and identity_composition.is_value
    # Green keeps the parent X0 identity when the child has a blank major
    # oxide; the closure refusal stays on the child point condition.
    expected_charge = wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in parent_initial_charge.items()}
    )
    assert identity_composition.value.components == expected_charge.components
    child_composition = child.point_conditions["composition"]
    assert child_composition.state.is_unknown
    assert "missing major oxides: Al2O3" in child_composition.state.reason


def test_ambiguous_feot_mass_loss_child_keeps_green_unknown_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "mass_loss_fraction"
    values.pop("component_amount")
    values["mass_loss_fraction"] = "0.2"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["points"] = [
        {
            "T_C": 1030,
            "mass_loss_fraction": "0.2",
            "composition_wt_pct": {
                "SiO2": "50",
                "FeO": "25",
                "FeOT": "25",
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    child = next(
        observation
        for observation in result.observations.values()
        if "::T=1303" in observation.observation_id
    )
    identity_composition = child.identity.composition
    assert identity_composition is not None and identity_composition.is_unknown
    # Green routes its preexisting ambiguous-FeOT refusal to identity even
    # for mass-loss rows, replacing the parent's valid starting composition.
    assert "ambiguous total iron components: FeOT with FeO" in (
        identity_composition.reason or ""
    )


def test_negative_equilibrium_child_keeps_green_unknown_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "equilibrium_phase_composition"
    values.pop("component_amount")
    values["composition_role"] = "initial_charge_only"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["points"] = [
        {
            "T_C": 1030,
            "component_amount": _GLASS_AL2O3,
            "composition_wt_pct": {"SiO2": "101", "MgO": "-1"},
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    child = next(
        observation
        for observation in result.observations.values()
        if "::T=1303" in observation.observation_id
    )
    identity_composition = child.identity.composition
    assert identity_composition is not None and identity_composition.is_unknown
    # Green rejects negative oxide amounts and replaces this parent's identity
    # with the row's typed refusal.
    assert "negative or non-finite amount" in (
        identity_composition.reason or ""
    )


def test_ambiguous_feot_activity_child_keeps_green_unknown_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "activity"
    values.pop("component_amount")
    values["activity"] = "0.2"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["points"] = [
        {
            "T_C": 1030,
            "activity": "0.2",
            "composition_wt_pct": {
                "SiO2": "50",
                "FeO": "25",
                "FeOT": "25",
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    child = next(
        observation
        for observation in result.observations.values()
        if "::T=1303" in observation.observation_id
    )
    identity_composition = child.identity.composition
    assert identity_composition is not None and identity_composition.is_unknown
    # Green replaces the valid parent with its preexisting ambiguous-FeOT
    # refusal for activity rows too.
    assert "ambiguous total iron components: FeOT with FeO" in (
        identity_composition.reason or ""
    )


def test_partial_mass_map_refusal_preserves_equal_valued_mole_datum(
    tmp_path: Path,
) -> None:
    document = _extract(_initial())
    values = document["species"]["Al2O3"]["observations"][0]["values"]
    values["quantity"] = "equilibrium_phase_composition"
    values.pop("component_amount")
    values["composition_role"] = "datum_state"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["points"] = [
        {
            "T_C": 1030,
            "component_amount": _GLASS_AL2O3,
            "composition_mol": {"SiO2": "0.5", "Al2O3": "0.5"},
            "composition_wt_pct": {
                "SiO2": "50.5",
                "Al2O3": _GLASS_AL2O3,
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    child = next(iter(result.observations.values()))
    assert child.identity.composition is not None
    # Green keeps the child's explicit 0.5/0.5 mole map in identity even though
    # its parallel partial mass-percent point map is refused by m1.
    assert child.identity.composition.is_value
    assert child.identity.composition.value.basis == "printed_mole_fraction"
    assert dict(child.identity.composition.value.components) == {
        "SiO2": Decimal("0.5"),
        "Al2O3": Decimal("0.5"),
    }
    point_composition = child.point_conditions["composition"]
    assert point_composition.state.is_unknown
    assert "kept sum=68.75 wt%" in (point_composition.state.reason or "")


def test_partial_pressure_refusal_replaces_green_point_map_identity(
    tmp_path: Path,
) -> None:
    document = _extract(_initial(), component="0.000001")
    observation = document["species"]["Al2O3"]["observations"][0]
    observation["units"] = "Pa"
    values = observation["values"]
    values["quantity"] = "p_partial"
    values.pop("component_amount")
    values["p_Pa"] = "0.000001"
    values["composition_role"] = "initial_charge_only"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["series"] = [
        {
            "T_C": 1030,
            "p_Pa": "0.000001",
            "composition_wt_pct": {
                "SiO2": "50.5",
                "Al2O3": _GLASS_AL2O3,
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    observation = next(iter(result.observations.values()))
    assert observation.identity.composition is not None
    # Green writes the converted P_PARTIAL point map into identity; m1 refuses
    # that same target when its 68.75 wt% kept total fails closure.
    assert observation.identity.composition.is_unknown
    assert "kept sum=68.75 wt%" in (observation.identity.composition.reason or "")
    point_composition = observation.point_conditions["composition"]
    assert point_composition.state.is_unknown
    assert "kept sum=68.75 wt%" in (point_composition.state.reason or "")


def test_partial_pressure_refusal_replaces_undeclared_measured_parent_map(
    tmp_path: Path,
) -> None:
    document = _extract({}, quantity="p_partial", component="0.000001")
    observation = document["species"]["Al2O3"]["observations"][0]
    observation["units"] = "Pa"
    values = observation["values"]
    values.pop("component_amount")
    values["p_Pa"] = "0.000001"
    values["composition_wt_pct"] = dict(_OXIDES)
    values["series"] = [
        {
            "T_C": 1030,
            "p_Pa": "0.000001",
            "composition_wt_pct": {
                "SiO2": "50.5",
                "Al2O3": _GLASS_AL2O3,
            },
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    observation = next(iter(result.observations.values()))
    # Green writes the P_PARTIAL child map into identity even when the parent
    # has an undeclared-role measured map; closure refusal replaces that target.
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert "kept sum=68.75 wt%" in (observation.identity.composition.reason or "")
    point_composition = observation.point_conditions["composition"]
    assert point_composition.state.is_unknown
    assert "kept sum=68.75 wt%" in (point_composition.state.reason or "")


def test_partial_pressure_accepted_datum_replaces_parent_starting_map(
    tmp_path: Path,
) -> None:
    document = _extract(
        _initial((
            ("SiO2", "50"),
            ("MgO", "50"),
        )),
        quantity="p_partial",
        component="0.000001",
    )
    observation = document["species"]["Al2O3"]["observations"][0]
    observation["units"] = "Pa"
    values = observation["values"]
    values.pop("component_amount")
    values["p_Pa"] = "0.000001"
    values["composition_role"] = "initial_charge_only"
    values["series"] = [
        {
            "T_C": 1030,
            "p_Pa": "0.000001",
            "composition_role": "datum_state",
            "composition_wt_pct": {"SiO2": "75", "MgO": "25"},
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract=document), write=False)
    observation = next(iter(result.observations.values()))
    expected = wt_pct_to_mole_fraction(
        {"SiO2": Decimal("75"), "MgO": Decimal("25")}
    )
    # Green replaces the 50/50 parent with the accepted 75/25 datum map.
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value
    assert observation.identity.composition.value == expected
    point_composition = observation.point_conditions["composition"]
    assert point_composition.state.is_value
    assert point_composition.state.value == expected


def test_slag_only_starting_bulk_is_a_flagged_bridge(tmp_path: Path) -> None:
    sample = _initial()
    sample["initial_composition"]["locator"]["note"] = (
        "row_label=15; column_header=initial slag composition, wt%; "
        "table_context=initial metal and slag columns"
    )
    observation = _migrate_fixture(tmp_path, _extract(sample))
    notices = [
        notice
        for notice in observation.notices
        if notice.band == "slag_only_starting_bulk_metal_ratio_unprinted"
    ]
    assert len(notices) == 1
    assert notices[0].authority is Authority.BRIDGE
    assert "no metal/slag mass ratio is reported" in notices[0].reason


@pytest.mark.parametrize(
    ("state", "expected_reason"),
    (
        (
            {"tag": "value", "value": "ΔNa/(Na_init·t) = 1.18"},
            "source-located Na loss rate",
        ),
        (
            {
                "tag": "unknown",
                "reason": "dash in printed Na-loss column; no numeric rate",
            },
            "default=no evaporation correction",
        ),
    ),
    ids=("printed-rate", "printed-dash-default"),
)
def test_source_located_na_loss_characterization_flags_bulk(
    tmp_path: Path, state: dict, expected_reason: str
) -> None:
    sample = _initial(
        characterization={
            "state": state,
            "locator": {
                "page": 7,
                "table": "3",
                "note": (
                    "row_label=103; column_header=ΔNa/(Na_init·t); "
                    f"printed_cell={'—' if state['tag'] == 'unknown' else '1.18'}"
                ),
            },
        }
    )
    observation = _migrate_fixture(tmp_path, _extract(sample))
    notices = [
        notice
        for notice in observation.notices
        if notice.band == "open_system_starting_bulk"
    ]
    assert len(notices) == 1
    assert expected_reason in notices[0].reason
