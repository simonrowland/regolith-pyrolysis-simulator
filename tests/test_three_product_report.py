"""Tests for E6a north-star product-class classifier.

Pins:
1. The expanded output shape preserves the original 5 canonical
   buckets (metals+O2 / silica / mixed glass / rump / unclassified)
   and adds product-specific convenience views.
2. Metal/O2 sums match the canonical METAL_PRODUCT_SPECIES list.
3. Stage 3 capture reads SiO + SiO2 collected_kg.
4. Defensive: missing methods / empty product_ledger don't raise.
5. End-to-end on real sim — full classification round-trips
   product_ledger() without losing or duplicating mass.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator.account_ids import (
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_CLASS,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_LABEL,
    OXYGEN_BUBBLER_EXTERNAL_VENTED_ACCOUNT,
)
from simulator.accounting import resolve_species_formula
from simulator.accounting.queries import (
    AccountingQueries,
    TERMINAL_RUMP_CLASS_TOLERANCE_PCT,
)
from simulator.backends import BackendSelectionPolicy
from simulator.session import SimSession, SimSessionConfig
from simulator.three_product_report import (
    METAL_PRODUCT_SPECIES,
    O2_PRODUCT_SPECIES,
    PURE_SILICA_GLASS_SPECIES,
    build_product_story,
    classify_products,
    product_story_extracted_kg,
)


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _load(name: str) -> dict:
    with (DATA_DIR / name).open() as f:
        return yaml.safe_load(f) or {}


def _config(**overrides) -> SimSessionConfig:
    values = {
        "feedstock_id": "lunar_mare_low_ti",
        "feedstocks": _load("feedstocks.yaml"),
        "setpoints": _load("setpoints.yaml"),
        "vapor_pressures": _load("vapor_pressures.yaml"),
        "campaign": "C2A",
        "backend_name": "internal-analytical",
        "backend_policy": BackendSelectionPolicy.RUNNER_STRICT,
    }
    values.update(overrides)
    return SimSessionConfig(**values)


def test_external_bubbler_vent_is_counted_once_and_excluded_from_product_o2():
    sim = SimSession().start(_config(campaign="C0")).simulator
    external_o2_mol = 10.0
    sim.atom_ledger.load_external_mol(
        OXYGEN_BUBBLER_EXTERNAL_VENTED_ACCOUNT,
        {"O2": external_o2_mol},
        source="externally supplied O2 vent",
        material_origin="reagent",
    )

    story = build_product_story(
        sim, terminal_rump_by_species=sim._terminal_rump_by_species(),
    )

    # Premise: external inlet O2 is an escaped reagent stream, not melt-derived
    # product. Algebra: 10 mol O2 * 31.998 g/mol = 0.31998 kg; the explicit external
    # account is appended once because OXYGEN_VENTED_ACCOUNTS contains only
    # melt offgas. Units are kg. Limit: this report partition does not alter
    # the yield ledger's separate non-product offgas_vented classification.
    external_o2_kg = external_o2_mol * resolve_species_formula(
        "O2", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    # The story is a display and rounds to 0.01 kg; the partition is exact.
    assert story["escaped_to_vacuum"]["species_kg"]["O2"] == round(external_o2_kg, 2)
    assert story["oxygen"]["class_total_kg"] == pytest.approx(
        0.0, rel=0.0, abs=1.0e-12
    )
    partition = AccountingQueries(sim).oxygen_terminal_partition_kg()
    assert partition["external_bubbler_vented"] == pytest.approx(
        external_o2_kg, rel=0.0, abs=1.0e-12
    )
    assert partition["vented"] == pytest.approx(0.0, rel=0.0, abs=1.0e-12)
    assert partition["total"] == pytest.approx(external_o2_kg, rel=0.0, abs=1.0e-12)


# ---------------------------------------------------------------------------
# 1. Output shape
# ---------------------------------------------------------------------------

def test_classifier_returns_documented_5_bucket_shape():
    """The classifier MUST return the documented expanded dict while
    preserving the original 5 canonical buckets for downstream
    consumers (E6b runner CLI, web UI, log scrapers)."""
    session = SimSession().start(_config(campaign="C2A"))
    result = classify_products(session.simulator)
    canonical_buckets = {
        'metals_plus_O2',
        'pure_silica_glass',
        'industrial_mixed_glass',
        'refractory_ceramic_rump',
        'unclassified',
    }
    additive_buckets = {
        'ingots_metals',
        'unrecovered_metal_phase',
        'oxygen',
        'glass',
        'captured_volatiles',
        'process_inventory_spent_reductant',
        'alkali_cartridge_solid_residue',
    }
    assert canonical_buckets <= result.keys()
    assert set(result.keys()) == canonical_buckets | additive_buckets
    # Each bucket carries a ``class_total_kg`` (or for unclassified,
    # ``total_kg``) so the operator can sum across classes.
    for bucket in (
        'metals_plus_O2', 'pure_silica_glass',
        'industrial_mixed_glass', 'refractory_ceramic_rump',
        'ingots_metals', 'unrecovered_metal_phase', 'oxygen', 'glass',
        'captured_volatiles', 'alkali_cartridge_solid_residue',
    ):
        assert 'class_total_kg' in result[bucket]
        assert isinstance(result[bucket]['class_total_kg'], float)
        assert result[bucket]['class_total_kg'] >= 0.0


# ---------------------------------------------------------------------------
# 2. Metals + O2 species coverage
# ---------------------------------------------------------------------------

def test_metals_plus_o2_uses_canonical_species_list():
    """The metals product class iterates METAL_PRODUCT_SPECIES
    (canonical list). O2 is read directly. Sanity check that the
    canonical lists match what the docstring + CLAUDE.md describe."""
    assert 'Na' in METAL_PRODUCT_SPECIES
    assert 'Fe' in METAL_PRODUCT_SPECIES
    assert 'Si' in METAL_PRODUCT_SPECIES
    assert 'Al' in METAL_PRODUCT_SPECIES
    # SiO is NOT here — it's a gas-phase silicate oxide, mapped to
    # the silica-glass class.
    assert 'SiO' not in METAL_PRODUCT_SPECIES
    assert 'SiO2' not in METAL_PRODUCT_SPECIES
    # O2 is its own surface.
    assert O2_PRODUCT_SPECIES == ('O2',)


def test_metals_total_excludes_o2():
    """``metals_total_kg`` carries the metal-only sum; ``O2_kg`` is
    separate. ``class_total_kg`` = metals + O2 (the full class 1
    bookkeeping per CLAUDE.md § 5)."""
    sim = SimpleNamespace(
        product_ledger=lambda: {
            'Fe': 5.0, 'Na': 1.0, 'O2': 2.0,
            'SomeOxide': 0.5,  # → unclassified
        },
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    assert result['metals_plus_O2']['metals_total_kg'] == 6.0
    assert result['metals_plus_O2']['O2_kg'] == 2.0
    assert result['metals_plus_O2']['class_total_kg'] == 8.0


# ---------------------------------------------------------------------------
# 3. Pure silica glass: Stage 3 capture
# ---------------------------------------------------------------------------

def test_native_cleanup_is_inventory_but_extracted_same_species_remains_product():
    native_metals = {'Fe': 2.0, 'Ni': 3.0}
    sim = SimpleNamespace(
        product_ledger=lambda: {'Fe': 5.0, 'Ni': 3.0, 'Co': 0.5},
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(metal_alloy_kg=native_metals),
        ),
    )

    result = classify_products(sim)

    assert result['metals_plus_O2']['metals_kg'] == {'Fe': 3.0, 'Co': 0.5}
    assert result['ingots_metals']['class_total_kg'] == 3.5
    assert result['unclassified']['kg_by_species'] == native_metals
    assert result['unclassified']['total_kg'] == 5.0
    assert result['ingots_metals']['class_total_kg'] + result['unclassified']['total_kg'] == 8.5


def test_stage_accepted_metals_are_products_and_phase_remainder_is_inventory():
    from simulator.accounting.queries import CONDENSATION_TRAIN_ACCOUNT

    from simulator.three_product_report import _metal_product_accounting

    class Ledger:
        accounts = {
            'terminal.drain_tap_material': {'Fe': 2.0},
            CONDENSATION_TRAIN_ACCOUNT: {'Fe': 1.5, 'Na': 0.6, 'K': 0.2},
            'process.metal_phase': {'Si': 5.0, 'Fe': 3.0},
            'process.metal_phase_float_layer': {'Al': 0.75},
        }

        def project_account_kg(self, account):
            return dict(self.accounts.get(account, {}))

    stage_keys = [
        'stage_0_hot_duct',
        '',
        'stage_2_cr_oxide_harvest',
        '',
        'stage_4_alkali_mg_cyclone',
        'stage_5_vortex_dust_filter',
        'stage_6_turbine_compressor',
        'stage_7_accumulator',
        'stage_4b_k_trap',
    ]
    sim = SimpleNamespace(
        atom_ledger=Ledger(),
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(metal_alloy_kg={}),
        ),
        train=SimpleNamespace(
            stages=[
                SimpleNamespace(stage_key=key, stage_number=(4 if i == 8 else i))
                for i, key in enumerate(stage_keys)
            ],
        ),
        _stage_collection_kg_by_source={
            (CONDENSATION_TRAIN_ACCOUNT, 1, 'Fe'): 1.5,
            (CONDENSATION_TRAIN_ACCOUNT, 4, 'Na'): 0.6,
            (CONDENSATION_TRAIN_ACCOUNT, 8, 'K'): 0.2,
            ('process.metal_phase', 3, 'Si'): 1.0,
        },
    )

    result = _metal_product_accounting(sim, products={})

    assert result['species_kg'] == {
        'Fe': 3.5,
        'K': 0.2,
        'Na': 0.6,
        'Si': 1.0,
    }
    assert result['source_accounts_by_species']['Fe'] == [
        {'account': 'process.condensation_train', 'kg': 1.5},
        {'account': 'terminal.drain_tap_material', 'kg': 2.0},
    ]
    assert result['unrecovered_metal_phase_kg'] == {
        'Al': 0.75,
        'Fe': 3.0,
        'Si': 4.0,
    }
    assert result['unrecovered_metal_phase_sources_by_species']['Al'] == [
        {'account': 'process.metal_phase_float_layer', 'kg': 0.75},
    ]
    classification = classify_products(sim)
    assert classification['unrecovered_metal_phase'] == {
        'species_kg': {'Al': 0.75, 'Fe': 3.0, 'Si': 4.0},
        'source_accounts_by_species': {
            'Al': [
                {'account': 'process.metal_phase_float_layer', 'kg': 0.75},
            ],
            'Fe': [{'account': 'process.metal_phase', 'kg': 3.0}],
            'Si': [{'account': 'process.metal_phase', 'kg': 4.0}],
        },
        'class_total_kg': 7.75,
    }


def test_unrecovered_only_metal_is_not_duplicated_by_aggregate_projection():
    sim = SimSession().start(_config(campaign='C0')).simulator
    sim.atom_ledger.load_external_mol(
        'process.metal_phase_float_layer',
        {'Al': 4.0},
        material_origin='feedstock',
    )

    account_projection = sim.atom_ledger.project_account_kg(
        'process.metal_phase_float_layer'
    )
    aggregate_projection = sim.product_ledger()
    assert aggregate_projection['Al'] == account_projection['Al']

    result = classify_products(sim)
    assert result['unrecovered_metal_phase']['species_kg']['Al'] == (
        account_projection['Al']
    )
    assert result['unclassified']['kg_by_species'].get('Al', 0.0) == 0.0


def test_mixed_source_aluminum_inventory_is_reconciled_by_account():
    from simulator.account_ids import (
        METAL_FLOAT_LAYER_ACCOUNT,
        TERMINAL_DRAIN_TAP_ACCOUNT,
    )
    from simulator.accounting.queries import CONDENSATION_TRAIN_ACCOUNT

    sim = SimSession().start(_config(campaign='C0')).simulator
    for account, amount_mol in (
        (TERMINAL_DRAIN_TAP_ACCOUNT, 1.0),
        (CONDENSATION_TRAIN_ACCOUNT, 2.0),
        (METAL_FLOAT_LAYER_ACCOUNT, 3.0),
    ):
        sim.atom_ledger.load_external_mol(
            account, {'Al': amount_mol}, material_origin='feedstock',
        )

    source_kg = {
        account: sim.atom_ledger.project_account_kg(account)['Al']
        for account in (
            TERMINAL_DRAIN_TAP_ACCOUNT,
            CONDENSATION_TRAIN_ACCOUNT,
            METAL_FLOAT_LAYER_ACCOUNT,
        )
    }
    inventory_kg = sim.product_ledger()['Al']
    result = classify_products(sim)

    assert result['ingots_metals']['species_kg']['Al'] == source_kg[
        TERMINAL_DRAIN_TAP_ACCOUNT
    ]
    assert result['unrecovered_metal_phase']['species_kg']['Al'] == source_kg[
        METAL_FLOAT_LAYER_ACCOUNT
    ]
    assert result['unclassified']['kg_by_species']['Al'] == source_kg[
        CONDENSATION_TRAIN_ACCOUNT
    ]
    assert sum((
        result['ingots_metals']['species_kg']['Al'],
        result['unrecovered_metal_phase']['species_kg']['Al'],
        result['unclassified']['kg_by_species']['Al'],
    )) == pytest.approx(inventory_kg, rel=0.0, abs=1e-15)


def test_c0_native_cleanup_does_not_produce_ingots_before_any_step():
    sim = SimSession().start(_config(campaign='C0')).simulator
    result = classify_products(sim)

    assert sim.record.initial_inventory.metal_alloy_kg['Ni'] > 0.0
    assert sim.record.initial_inventory.metal_alloy_kg['Co'] > 0.0
    assert result['ingots_metals']['class_total_kg'] == 0.0
    for species, kg in sim.record.initial_inventory.metal_alloy_kg.items():
        assert result['unclassified']['kg_by_species'][species] == pytest.approx(kg)

def test_silica_glass_reads_stage_3_collected_kg():
    """The Stage 3 fused-silica baffles surface is
    ``train.stages[3].collected_kg``. The classifier sums SiO + SiO2
    entries there."""
    stage_3 = SimpleNamespace(collected_kg={'SiO': 3.0, 'SiO2': 1.0})
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[None, None, None, stage_3]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    assert result['pure_silica_glass']['stage_3_capture_kg'] == 4.0
    assert result['pure_silica_glass']['stage_3_kg_by_species'] == {
        'SiO': 3.0, 'SiO2': 1.0,
    }


def test_silica_glass_capture_is_unavailable_when_stage_3_is_missing():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)

    silica = result['pure_silica_glass']
    assert silica['stage_3_capture_kg'] is None
    assert silica['class_total_kg'] is None
    assert silica['flag']['status'] == 'unavailable'
    assert silica['flag']['reason'] == 'stage_3_missing'
    assert silica['stage_3_kg_by_species'] == {}
    assert result['glass']['class_total_kg'] is None
    assert result['glass']['pure_silica_glass_kg'] is None


@pytest.mark.parametrize(
    ('stage_3', 'reason'),
    [
        (SimpleNamespace(), 'stage_3_collection_missing'),
        (SimpleNamespace(collected_kg=None), 'stage_3_collection_missing'),
        (SimpleNamespace(collected_kg=[]), 'stage_3_collection_malformed'),
    ],
)
def test_silica_glass_capture_is_unavailable_when_stage_3_collection_is_unknown(
    stage_3, reason
):
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[None, None, None, stage_3]),
        atom_ledger=None,
    )
    result = classify_products(sim)

    silica = result['pure_silica_glass']
    assert silica['stage_3_capture_kg'] is None
    assert silica['class_total_kg'] is None
    assert silica['flag']['status'] == 'unavailable'
    assert silica['flag']['reason'] == reason
    assert result['glass']['pure_silica_glass_kg'] is None


def test_silica_glass_capture_is_zero_when_stage_3_exists_with_no_collection():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(
            stages=[None, None, None, SimpleNamespace(collected_kg={})],
        ),
        atom_ledger=None,
    )
    result = classify_products(sim)

    silica = result['pure_silica_glass']
    assert silica['stage_3_capture_kg'] == 0.0
    assert 'flag' not in silica
    assert result['pure_silica_glass']['stage_3_kg_by_species'] == {}


def test_glass_aggregate_keeps_computed_zero_when_capture_is_unqualified():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[None, None, None, SimpleNamespace(
            collected_kg={'SiO2': 4.5},
        )]),
        record=SimpleNamespace(snapshots=[]),
        _last_evaporation_flux_diagnostic={
            'missing_transport_parameters': {
                'Si': {
                    'policy': 'fail_loud_missing_transport_parameters',
                    'refusal_type': 'EvaporationFluxConfigurationError',
                    'reason': 'missing Si transport row',
                    'parent_oxide': 'SiO2',
                    'status': 'unavailable',
                },
            },
        },
    )

    result = classify_products(sim)

    silica = result['pure_silica_glass']
    assert silica['stage_3_capture_kg'] == 4.5
    assert silica['class_total_kg'] == 0.0
    assert silica['status'] == 'partial'
    glass = result['glass']
    assert glass['class_total_kg'] == 0.0
    assert glass['pure_silica_glass_kg'] == 0.0
    assert glass['species_kg'] == {}
    assert glass['status'] == 'partial'
    assert glass['excluded'] == silica['excluded']


@pytest.mark.parametrize(
    ('events', 'verdict', 'outcome'),
    [
        ([], 'authoritative', 'non_product'),
        (['release'], 'authoritative', 'non_product'),
        (['hold', 'release'], 'authoritative', 'authoritative_product'),
        (
            ['hold', 'release'],
            'status_bearing_non_authoritative',
            'flagged_product',
        ),
        (['hold', 'release'], 'missing', 'uncertified_numeric_product'),
        (['hold', 'incidental'], 'authoritative', 'non_product'),
        (['incidental', 'hold', 'release'], 'authoritative', 'non_product'),
        (['hold', 'release', 'incidental'], 'authoritative', 'non_product'),
    ],
)
def test_silica_product_separates_executed_switch_from_evidence_certification(
    events, verdict, outcome
):
    authority = {
        'species_id': 'SiO',
        'pressure': {'kind': 'value', 'pa': 1.0},
        'flux': {'kind': 'eligible'},
        'verdict_status': verdict,
        'certification_ceiling': 'validated_point',
        'validation_status': 'validated',
        'is_flux_active': True,
    }
    if verdict == 'status_bearing_non_authoritative':
        authority.update({
            'authority_level': 'extrapolated',
            'valid_range_K': [1400.0, 2200.0],
            'reason': 'outside certified SiO source band',
        })
    snapshots = [
        SimpleNamespace(
            c2a_staged_gas={
                'stage_name': 'sio_window' if event == 'release' else 'alkali_early_fe',
                'gas_cover_mode': 'po2_hold' if event == 'hold' else 'pn2_sweep',
            },
            condensed_by_stage_species_delta=(
                {} if event == 'hold' else {(3, 'SiO2'): 1.0}
            ),
            evap_flux=SimpleNamespace(
                carrier_authority_by_species=(
                    {} if verdict == 'missing' else {'SiO': authority}
                ),
            ),
        )
        for event in events
    ]
    captured_kg = float(max(1, sum(event != 'hold' for event in events)))
    sim = SimpleNamespace(
        train=SimpleNamespace(stages=[None, None, None, SimpleNamespace(
            collected_kg={'SiO2': captured_kg},
        )]),
        record=SimpleNamespace(snapshots=snapshots),
    )

    result = classify_products(sim)

    silica = result['pure_silica_glass']
    expected_product_kg = {
        'non_product': 0.0,
        'authoritative_product': captured_kg,
        'flagged_product': captured_kg,
        'uncertified_numeric_product': captured_kg,
    }[outcome]
    expected_capture_kg = captured_kg
    expected_species = {'SiO2': captured_kg}
    assert silica['stage_3_capture_kg'] == expected_capture_kg
    assert silica['stage_3_kg_by_species'] == expected_species
    assert silica['class_total_kg'] == expected_product_kg
    assert result['glass']['class_total_kg'] == expected_product_kg
    assert result['glass']['species_kg'] == (
        {'SiO2': captured_kg}
        if outcome in {
            'authoritative_product', 'flagged_product',
            'uncertified_numeric_product',
        }
        else {}
    )
    if outcome == 'flagged_product':
        assert silica['flag'] == {
            'status': 'flagged prediction',
            'authority': 'extrapolated',
            'band': [1400.0, 2200.0],
            'reason': 'outside certified SiO source band',
        }
    elif outcome == 'uncertified_numeric_product':
        assert silica['flag']['status'] == 'unavailable'
    else:
        assert 'flag' not in silica


def test_captured_volatiles_include_condensation_train_account():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=SimpleNamespace(
            project_account_kg=lambda acct: {
                'terminal.offgas': {'H2O': 1.0, 'O2': 2.0},
                'process.condensation_train': {'H2O': 3.0, 'CO': 4.0},
            }.get(acct, {})
        ),
    )

    result = classify_products(sim)

    assert result['captured_volatiles']['kg_by_species'] == {
        'CO': 4.0,
        'H2O': 3.0,
    }
    assert result['captured_volatiles']['class_total_kg'] == pytest.approx(7.0)


def test_spent_reductant_residue_surfaces_as_process_inventory_bucket():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=SimpleNamespace(
            project_account_kg=lambda acct: {
                'process.cleaned_melt': {'CaO': 1.0},
                'process.spent_reductant_residue': {'Na2O': 2.5},
            }.get(acct, {})
        ),
        _terminal_rump_by_species=lambda: {'CaO': 1.0},
    )

    result = classify_products(sim)

    assert result['process_inventory_spent_reductant'] == {
        'kg_by_species': {'Na2O': 2.5},
        'class_total_kg': 2.5,
        'account': 'process.spent_reductant_residue',
        'disposition': 'process_inventory_spent_reductant',
    }
    assert result['refractory_ceramic_rump']['rump_kg_by_species'] == {'CaO': 1.0}
    assert 'Na2O' not in result['refractory_ceramic_rump']['rump_kg_by_species']
    assert 'Na2O' not in result['unclassified']['kg_by_species']


def _residue_capture_sim():
    """Metal-phase Fe, residue Fe/SiO2/MgO, and train Na. No stage routing."""
    accounts = {
        'process.metal_phase': {'Fe': 6.0},
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT: {
            'Fe': 4.0,
            'SiO2': 3.0,
            'MgO': 1.0,
        },
        'process.condensation_train': {'Na': 2.0},
    }

    class Ledger:
        def project_account_kg(self, account):
            return dict(accounts.get(account, {}))

        def mol_by_account(self):
            return {}

    sim = SimpleNamespace(
        atom_ledger=Ledger(),
        train=SimpleNamespace(stages=[]),
        _unspent_additive_reagents_kg=lambda: {},
        record=SimpleNamespace(
            snapshots=(),
            initial_inventory=SimpleNamespace(metal_alloy_kg={}),
            feedstock_key='fixture',
            feedstock_label='Fixture',
            batch_mass_kg=16.0,
        ),
    )
    sim.product_ledger = lambda: AccountingQueries(sim).product_ledger()
    return sim


def test_product_ledger_keeps_residue_out_of_the_flat_map():
    """70d1a4090 pinned Fe == 10 by merging residue Fe into the flat key.

    Readers of that key treat it as the metal product, so residue metal
    counted as ingots. The flat map is separated products only: metal-phase
    Fe stays 6 kg, and residue Fe/SiO2/MgO stay off it.
    """
    products = _residue_capture_sim().product_ledger()

    assert products['Fe'] == pytest.approx(6.0)
    assert products['Na'] == pytest.approx(2.0)
    assert 'SiO2' not in products
    assert 'MgO' not in products


def test_residue_is_captured_once_as_its_own_class():
    sim = _residue_capture_sim()
    result = classify_products(sim)
    residue = result[ALKALI_CARTRIDGE_SOLID_RESIDUE_CLASS]

    assert residue['label'] == ALKALI_CARTRIDGE_SOLID_RESIDUE_LABEL
    assert residue['kg_by_species'] == {'Fe': 4.0, 'MgO': 1.0, 'SiO2': 3.0}
    assert residue['class_total_kg'] == pytest.approx(8.0)
    assert residue['account'] == ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
    assert residue['disposition'] == 'captured_unseparated'
    assert result['ingots_metals']['species_kg'].get('Fe', 0.0) == 0.0
    assert result['metals_plus_O2']['metals_kg'].get('Fe', 0.0) == 0.0
    assert result['unrecovered_metal_phase']['species_kg']['Fe'] == pytest.approx(6.0)
    assert result['captured_volatiles']['kg_by_species'] == {}
    for species in ('Fe', 'SiO2', 'MgO'):
        assert species not in result['unclassified']['kg_by_species']
    # The flat Fe key is separated metal only. Adding the class total
    # to it would count residue Fe a second time, as an ingot.
    assert sim.product_ledger()['Fe'] == pytest.approx(6.0)
    assert (
        result['ingots_metals']['species_kg'].get('Fe', 0.0)
        + result['unrecovered_metal_phase']['species_kg']['Fe']
        + residue['kg_by_species']['Fe']
    ) == pytest.approx(10.0)

    story = build_product_story(
        sim,
        terminal_rump_by_species={},
        classification=result,
    )
    assert story[ALKALI_CARTRIDGE_SOLID_RESIDUE_CLASS]['species_kg'] == {
        'Fe': 4.0,
        'MgO': 1.0,
        'SiO2': 3.0,
    }
    assert story[ALKALI_CARTRIDGE_SOLID_RESIDUE_CLASS]['class_total_kg'] == (
        pytest.approx(8.0)
    )
    assert story['metal_ingots']['species_kg'].get('Fe', 0.0) == 0.0
    assert story['unrecovered_metal_phase']['species_kg']['Fe'] == pytest.approx(6.0)
    for species in ('Fe', 'MgO', 'SiO2'):
        assert species not in story['unrecovered_process_inventory']['species_kg']
    qualified_kg = product_story_extracted_kg({
        'metal_ingots': story['metal_ingots']['species_kg'],
        'glass': story['glass']['species_kg'],
        'oxygen': story['oxygen']['species_kg'],
        'captured_volatiles': story['captured_volatiles']['species_kg'],
    })
    assert qualified_kg == pytest.approx(0.0)


def test_ledgerless_classifier_does_not_mint_residue_ingots():
    """Without project_account_kg, recovered metal is the flat map.

    Residue Fe is not in that map, so it does not become an ingot.
    """
    separated = _residue_capture_sim().product_ledger()
    sim = SimpleNamespace(
        product_ledger=lambda: separated,
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(metal_alloy_kg={}),
        ),
    )

    result = classify_products(sim)

    assert result['ingots_metals']['species_kg'].get('Fe', 0.0) == pytest.approx(6.0)
    assert result['metals_plus_O2']['metals_kg'].get('Fe', 0.0) == pytest.approx(6.0)
    assert result[ALKALI_CARTRIDGE_SOLID_RESIDUE_CLASS]['class_total_kg'] == (
        pytest.approx(0.0)
    )
    for species in ('SiO2', 'MgO'):
        assert species not in result['ingots_metals']['species_kg']
        assert species not in result['unclassified']['kg_by_species']


def test_runner_metal_yields_omit_residue_mass():
    from simulator.accounting import AtomLedger
    from simulator.accounting.queries import AccountingQueries
    from simulator.runner import build_per_hour_summary
    from simulator.state import HourSnapshot

    ledger = AtomLedger()
    ledger.load_external(
        'process.metal_phase',
        {'Fe': 6.0},
        source='metal phase',
        material_origin='feedstock',
    )
    ledger.load_external(
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
        {'Fe': 4.0, 'SiO2': 3.0, 'MgO': 1.0},
        source='stage-4 cartridge solids',
        material_origin='feedstock',
    )
    ledger.load_external(
        'process.condensation_train',
        {'Na': 2.0},
        source='condensation train',
        material_origin='feedstock',
    )
    sim = SimpleNamespace(
        atom_ledger=ledger,
        _unspent_additive_reagents_kg=lambda: {},
        record=SimpleNamespace(snapshots=()),
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
    )
    sim.product_ledger = lambda: AccountingQueries(sim).product_ledger()
    summary = build_per_hour_summary(sim, HourSnapshot())

    assert summary['metal_yields_kg']['Fe'] == pytest.approx(6.0)
    assert summary['product_ledger_kg_at_hour']['Fe'] == pytest.approx(6.0)
    assert summary['product_ledger_kg_at_hour'] == summary['metal_yields_kg']
    for species in ('Si', 'Mg', 'Cr', 'Mn'):
        assert species not in summary['metal_yields_kg']


def test_cost_allocation_inputs_omit_residue_mass():
    from simulator.cost_ledger import _cost_allocation_product_inputs

    inputs = _cost_allocation_product_inputs(
        _residue_capture_sim().product_ledger()
    )

    assert inputs[('terminal.product', 'Fe')] == pytest.approx(6.0)
    assert inputs[('terminal.product', 'Na')] == pytest.approx(2.0)
    assert ('terminal.product', 'SiO2') not in inputs
    assert ('terminal.product', 'MgO') not in inputs
    assert sum(
        kg for (_account, species), kg in inputs.items() if species == 'Fe'
    ) == pytest.approx(6.0)


def test_optimizer_species_kg_fallback_omits_residue_mass():
    from simulator.optimize.objective import (
        ObjectiveComputationError,
        _metric_value,
    )

    sim = _residue_capture_sim()
    products = sim.product_ledger()

    assert _metric_value('Fe_kg', sim, products, {}) == pytest.approx(6.0)
    for metric in ('Si_kg', 'Mg_kg'):
        with pytest.raises(ObjectiveComputationError, match='not available'):
            _metric_value(metric, sim, products, {})


# ---------------------------------------------------------------------------
# 4. Refractory ceramic rump
# ---------------------------------------------------------------------------

def test_rump_reads_terminal_rump_method():
    """The classifier prefers ``_terminal_rump_by_species`` when
    available (the canonical surface). Empty dict / missing method
    is the no-rump degenerate."""
    sim_with_rump = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
        _terminal_rump_by_species=lambda: {'CaO': 5.0, 'REE_oxides': 0.5},
    )
    result = classify_products(sim_with_rump)
    assert result['refractory_ceramic_rump']['rump_total_kg'] == 5.5
    assert (
        result['refractory_ceramic_rump']['rump_kg_by_species']
        == {'CaO': 5.0, 'REE_oxides': 0.5}
    )


def test_rump_ree_enrichment_extent_is_ledger_derived_not_fitted():
    class Ledger:
        @staticmethod
        def project_account_kg(account):
            return (
                {'CaO': 48.0, 'REE_oxides': 2.0}
                if account == 'process.cleaned_melt'
                else {}
            )

    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=Ledger(),
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(
                melt_oxide_kg={'CaO': 98.0, 'REE_oxides': 2.0}
            )
        ),
        _terminal_rump_by_species=lambda: {'CaO': 48.0, 'REE_oxides': 2.0},
    )

    extent = classify_products(sim)['refractory_ceramic_rump'][
        'ree_enrichment_extent'
    ]

    assert extent['source_ids'] == ['REF-056', 'REF-057']
    assert extent['ree_retention_fraction'] == pytest.approx(1.0)
    assert extent['mass_removal_extent_fraction'] == pytest.approx(0.5)
    assert extent['initial_ree_oxides_wt_pct'] == pytest.approx(2.0)
    assert extent['terminal_ree_oxides_wt_pct'] == pytest.approx(4.0)
    assert extent['ree_enrichment_factor'] == pytest.approx(2.0)


def test_rump_ree_enrichment_aggregates_split_inert_lanthanide_oxides():
    class Ledger:
        @staticmethod
        def project_account_kg(account):
            return (
                {'SiO2': 48.0, 'La2O3': 1.2, 'Ce2O3': 0.8}
                if account == 'process.cleaned_melt'
                else {}
            )

    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=Ledger(),
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(
                melt_oxide_kg={'SiO2': 98.0},
                inert_melt_components_kg={'La2O3': 1.2, 'Ce2O3': 0.8},
            )
        ),
        _terminal_rump_by_species=lambda: {
            'SiO2': 48.0,
            'La2O3': 1.2,
            'Ce2O3': 0.8,
        },
    )

    rump = classify_products(sim)['refractory_ceramic_rump']
    extent = rump['ree_enrichment_extent']

    assert rump['rump_refractory_oxides_kg'] == pytest.approx(2.0)
    assert rump['rump_silicate_residual_kg'] == pytest.approx(48.0)
    assert extent['initial_ree_oxides_kg'] == pytest.approx(2.0)
    assert extent['terminal_ree_oxides_kg'] == pytest.approx(2.0)
    assert extent['ree_retention_fraction'] == pytest.approx(1.0)
    assert extent['initial_ree_oxides_wt_pct'] == pytest.approx(2.0)
    assert extent['terminal_ree_oxides_wt_pct'] == pytest.approx(4.0)
    assert extent['ree_enrichment_factor'] == pytest.approx(2.0)


def test_rump_ree_extent_excludes_c7_credit_and_aluminate_product():
    class Ledger:
        @staticmethod
        def project_account_kg(account):
            return {
                'process.cleaned_melt': {'CaO': 48.0, 'REE_oxides': 2.0},
                'process.c7_al_credit': {'Al': 100.0},
                'terminal.slag': {'Ca3Al2O6': 25.0},
            }.get(account, {})

    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=Ledger(),
        record=SimpleNamespace(
            initial_inventory=SimpleNamespace(
                melt_oxide_kg={'CaO': 98.0, 'REE_oxides': 2.0}
            )
        ),
        _terminal_rump_by_species=lambda: {
            'CaO': 48.0,
            'REE_oxides': 2.0,
            'Al': 100.0,
            'Ca3Al2O6': 25.0,
        },
    )

    extent = classify_products(sim)['refractory_ceramic_rump'][
        'ree_enrichment_extent'
    ]

    assert extent['terminal_ree_oxides_wt_pct'] == pytest.approx(4.0)
    assert extent['mass_removal_extent_fraction'] == pytest.approx(0.5)
    assert extent['ree_enrichment_factor'] == pytest.approx(2.0)


def test_rump_surfaces_nonzero_other_bucket_and_mass_closes():
    """The terminal rump report must not hide the accounting ``other`` bucket."""
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
        _terminal_rump_by_species=lambda: {
            'CaO': 4.0,
            'SiO2': 1.0,
            'Fe': 0.5,
            'NaCl': 0.25,
        },
        _terminal_rump_by_class=lambda: {
            'refractory_oxides': 4.0,
            'silicate_residual': 1.0,
            'unextracted_metals': 0.5,
            'other': 0.25,
        },
    )

    result = classify_products(sim)
    bucket = result['refractory_ceramic_rump']

    assert bucket['rump_total_kg'] == pytest.approx(5.75)
    assert bucket['class_total_kg'] == pytest.approx(4.0)
    assert bucket['rump_refractory_oxides_kg'] == pytest.approx(4.0)
    assert bucket['rump_silicate_residual_kg'] == pytest.approx(1.0)
    assert bucket['rump_unextracted_metals_kg'] == pytest.approx(0.5)
    assert bucket['rump_other_kg'] == pytest.approx(0.25)

    surfaced_total_kg = (
        bucket['rump_refractory_oxides_kg']
        + bucket['rump_silicate_residual_kg']
        + bucket['rump_unextracted_metals_kg']
        + bucket['rump_other_kg']
    )
    error_pct = abs(surfaced_total_kg - bucket['rump_total_kg']) / (
        bucket['rump_total_kg']
    ) * 100.0
    assert error_pct <= TERMINAL_RUMP_CLASS_TOLERANCE_PCT

    assert bucket['rump_refractory_oxides_kg'] > 0.0
    assert bucket['rump_silicate_residual_kg'] > 0.0
    assert bucket['rump_unextracted_metals_kg'] > 0.0
    assert bucket['rump_other_kg'] > 0.0
    assert (
        bucket['rump_refractory_oxides_kg']
        != bucket['rump_unextracted_metals_kg']
    )
    assert bucket['rump_unextracted_metals_kg'] != bucket['rump_other_kg']


def test_rump_zero_when_method_missing():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    assert result['refractory_ceramic_rump']['rump_total_kg'] == 0.0


# ---------------------------------------------------------------------------
# 5. Industrial mixed glass: early-tap detection
# ---------------------------------------------------------------------------

def test_mixed_glass_zero_by_default_even_with_cleaned_melt():
    """Per evening-4commits review P2 #2: ``cleaned_melt`` at any
    mid-run tick is NOT a mixed-glass product — it's the melt
    sitting in the crucible waiting for the next campaign. The
    classifier MUST default to zero for this bucket unless the
    operator explicitly declares early-tap intent."""
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=SimpleNamespace(
            project_account_kg=lambda acct: (
                {'SiO2': 100.0, 'Al2O3': 20.0}
                if acct == 'process.cleaned_melt' else {}
            ),
        ),
    )
    result = classify_products(sim)
    # Default behaviour: mixed-glass bucket zeroed — operator hasn't
    # declared early-tap intent.
    assert (
        result['industrial_mixed_glass']['mixed_melt_residual_kg']
        == 0.0
    )
    assert (
        result['industrial_mixed_glass']['early_tap_mode'] is False
    )


def test_mixed_glass_counts_cleaned_melt_only_in_early_tap_mode():
    """With ``early_tap_mode=True``, the cleaned_melt residual IS
    the mixed-glass product (operator has chosen to tap before
    C5/C6). 100 + 20 = 120 kg residual melt → 120 kg mixed-glass
    when the explicit intent flag is on."""
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=SimpleNamespace(
            project_account_kg=lambda acct: (
                {'SiO2': 100.0, 'Al2O3': 20.0}
                if acct == 'process.cleaned_melt' else {}
            ),
        ),
    )
    result = classify_products(sim, early_tap_mode=True)
    assert (
        result['industrial_mixed_glass']['mixed_melt_residual_kg']
        == 120.0
    )
    assert (
        result['industrial_mixed_glass']['early_tap_mode'] is True
    )


# ---------------------------------------------------------------------------
# 6. Defensive: empty / degenerate inputs
# ---------------------------------------------------------------------------

def test_classifier_handles_empty_product_ledger():
    """A fresh sim with no products at all returns the empty-but-
    well-formed shape — no exceptions."""
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    assert result['metals_plus_O2']['class_total_kg'] == 0.0
    assert result['pure_silica_glass']['stage_3_capture_kg'] is None
    assert result['pure_silica_glass']['class_total_kg'] is None
    assert result['pure_silica_glass']['flag']['reason'] == 'stage_3_missing'
    assert result['glass']['pure_silica_glass_kg'] is None
    assert result['refractory_ceramic_rump']['class_total_kg'] == 0.0
    assert result['unclassified']['total_kg'] == 0.0


def test_classifier_handles_missing_product_ledger_method():
    """A sim-like object with no ``product_ledger`` method falls
    back to empty dict."""
    sim = SimpleNamespace(
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    # Missing Stage 3 is unavailable; the unrelated empty classes remain zero.
    for bucket in (
        'metals_plus_O2',
        'industrial_mixed_glass', 'refractory_ceramic_rump',
    ):
        assert result[bucket]['class_total_kg'] == 0.0
    assert result['pure_silica_glass']['stage_3_capture_kg'] is None
    assert result['pure_silica_glass']['class_total_kg'] is None
    assert result['pure_silica_glass']['flag']['reason'] == 'stage_3_missing'
    assert result['glass']['class_total_kg'] is None
    assert result['glass']['pure_silica_glass_kg'] is None


def test_classifier_handles_non_coercible_product_kg():
    """Defensive: a product entry with a non-coercible kg gets
    skipped, not raised."""
    sim = SimpleNamespace(
        product_ledger=lambda: {
            'Fe': 5.0,
            'BadEntry': 'not a number',
            'AnotherBad': None,
        },
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    # Fe surfaces; bad entries skipped.
    assert result['metals_plus_O2']['metals_kg']['Fe'] == 5.0
    assert 'BadEntry' not in result['unclassified']['kg_by_species']


# ---------------------------------------------------------------------------
# 7. End-to-end: real sim integration
# ---------------------------------------------------------------------------

def test_classifier_end_to_end_on_short_c2a_run():
    """Drive a SimSession through a short C2A run; classify the
    result. The output is well-formed; we don't assert specific
    masses (those depend on the recipe + are E1b territory)."""
    session = SimSession().start(_config(campaign="C2A"))
    sim = session.simulator
    for _ in range(4):
        sim.step()
    result = classify_products(sim)
    # All buckets present + finite.
    assert all(
        isinstance(result[bucket]['class_total_kg'], float)
        and result[bucket]['class_total_kg'] >= 0.0
        for bucket in (
            'metals_plus_O2', 'pure_silica_glass',
            'industrial_mixed_glass', 'refractory_ceramic_rump',
        )
    )


def test_classifier_unclassified_bin_catches_unknown_species():
    """Future-proofing: if a new species lands in product_ledger
    that the canonical lists don't cover, it MUST surface in the
    'unclassified' bin so operators see the mapping gap."""
    sim = SimpleNamespace(
        product_ledger=lambda: {
            'NewExoticHalide': 2.5,  # not in any canonical list
            'Fe': 1.0,
        },
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )
    result = classify_products(sim)
    assert result['unclassified']['kg_by_species'] == {
        'NewExoticHalide': 2.5,
    }
    assert result['unclassified']['total_kg'] == 2.5
    # Fe still maps correctly to metals.
    assert result['metals_plus_O2']['metals_kg']['Fe'] == 1.0
