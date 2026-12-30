"""
Regolith Pyrolysis Simulator — Simulation Engine
================================================

★ TIER 1: CHEMIST-READABLE ★

This file runs the hour-by-hour step() loop that models the Oxygen
Shuttle pyrometallurgical process. Shared constants, enums, and dataclasses live in simulator.state.
Thermodynamic equilibrium, evaporation, and extraction campaign helpers live
in focused mixin modules and are composed here. State symbols are re-exported
from this module for compatibility with older imports.

The Oxygen Shuttle extracts metals + O₂ from regolith in six campaigns:

    C0   Vacuum bakeoff       — CHNOPS volatiles released, native Fe₀ separated
    C0b  P-cleanup (optional) — mild oxidative hold volatilises phosphorus
    C2A  pN₂ adaptive ramp    — Na/K/Fe/SiO co-extraction under inert sweep
    C2B  pO₂-managed Fe       — Fe-only pyrolysis preserving CMAS glass
    C3   Alkali shuttle       — Na/K metallothermic polish for Ti, residual Fe
    C4   Mg selective pyrolysis — Mg vapor extraction under managed pO₂
    C5   Limited MRE          — Molten regolith electrolysis (Si, Ti at ≤1.6 V)
    C6   Mg thermite          — Al extraction via Mg → Al₂O₃ thermite

Two condensation trains branch from the crucible:
    Volatiles train (C0/C0b) — sealed by gate valve after devolatilisation
    Metals train (C2A onward) — public stages 0-7 from
        CondensationTrain.create_default(), used by this module's
        PyrolysisSimulator.__init__ and load_batch:
        0 Hot Duct (IR) → 1 Fe Condenser → 2 Cr Oxide Harvester →
        3 SiO Zone → 4 Na collector → 4b K cold trap → 5 Vortex Dust Filter →
        6 Turbine-Compressor → 7 Turbine Outlet Monitor.
        4b is appended on the stage list; route() visits it between 4 and 5.
        Stage 7 of that default train has no target species. The O₂
        accumulator in the units list is OverheadGas.O2_stored_kg, not
        a condensation stage of that default train.

Units:
    Temperature     °C
    Amount          mol in AtomLedger; kg only at external projections
    Pressure        mbar (overhead), bar (O₂ accumulator)
    Time            hours (simulation timestep = 1 h)
    Energy          kWh (electrical only; solar-thermal assumed)
    Evaporation     kg/hr (Hertz-Knudsen flux × surface area)
    Vapor pressure  Pa (Antoine → converted as needed)
"""

from __future__ import annotations

import inspect
import copy
import gc
from collections import deque
from dataclasses import asdict, dataclass, field, is_dataclass, replace
import logging
import math
from numbers import Real
from pathlib import Path
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Literal,
    Mapping,
    NotRequired,
    Optional,
    Sequence,
    TypedDict,
    Tuple,
)

from engines.antoine import (
    _AntoineCoefficientRefusal,
    _antoine_log10_pressure,
    _read_antoine_coefficients,
)
from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    C0_FORECAST_ENGINE_NAMES,
    canonical_backend_name,
)
from simulator.run_diagnostics import (
    guard_run_diagnostic,
)

class RefusalStateSnapshotError(TypeError):
    """Typed refusal when rollback state contains an unsupported proxy graph."""


class _C0ForecastSulfsatRefusal(RuntimeError):
    """Typed refusal if a detached C0 forecast reaches the live SulfSat gate."""

    prediction_status = 'unavailable_forecast_sulfsat'


class _C0ForecastContextRefusal(RuntimeError):
    """Typed forecast-construction refusal carrying its exception detail."""

    def __init__(
        self,
        exception: Exception,
        *,
        prediction_status: str = 'unavailable_forecast_context',
    ) -> None:
        source = exception.__cause__ or exception
        message = str(source)
        self.prediction_status = prediction_status
        self.detail = {
            'exception_class': type(source).__name__,
            'exception_message': message,
        }
        super().__init__(f'{type(source).__name__}: {message}')


class _RefusalSnapshotHistoryPrefix:
    """O(1) rollback view of committed history with a copied mutable tail.

    ``BatchRecord.snapshots`` is only appended to by the core loop; committed
    entries are read but never mutated by later hours.  Holding a prefix view
    avoids recursively copying the complete hourly history before every step.
    Condensation operating history additionally permits edits to its last row,
    which is copied eagerly while the older, recursively frozen prefix is shared.
    A terminal refusal materializes the prefix before the rollback consumer is
    called, so restored state still owns an ordinary list with identical
    ordered content.
    """

    __slots__ = ('_source', '_length', '_memo', '_tail')

    def __init__(
        self, source: list[Any], memo: Dict[int, Any], *, mutable_tail: int = 0,
    ) -> None:
        self._source = source
        self._length = max(0, len(source) - mutable_tail)
        self._memo = memo
        self._tail: list[Any] = []
        memo[id(source)] = self
        if mutable_tail:
            self._tail = _deepcopy_refusal_state(source[self._length:], memo)

    def __len__(self) -> int:
        return self._length + len(self._tail)

    def __iter__(self):
        for index in range(self._length):
            yield self._source[index]
        yield from self._tail

    def materialize(self) -> list[Any]:
        # Terminal refusal is the cold path: pay the legacy copy cost here so
        # restored history remains detached from HourSnapshot objects already
        # returned to callers.  Reuse the live-frontier memo to retain any
        # cross-object aliases the eager whole-state deepcopy preserved.
        materialized: list[Any] = []
        self._memo[id(self._source)] = materialized
        materialized.extend(
            _deepcopy_refusal_state(self._source[:self._length], self._memo)
        )
        materialized.extend(self._tail)
        return materialized

    def release(self) -> None:
        """Break the prefix↔memo cycle once the attempted hour resolves."""

        memo = self._memo
        self._memo = {}
        memo.clear()


class _RefusalSnapshotInsertedMapping:
    """Rollback view of the committed yield rows.

    Capture key/value references at the start of the hour so rollback can
    discard inserted keys and restore overwritten values. Terminal refusal
    deep-copies those references into an owned dict; successful steps keep
    the committed values shared.
    """

    __slots__ = ('_source', '_items', '_memo')

    def __init__(self, source: dict[Any, Any], memo: Dict[int, Any]) -> None:
        self._source = source
        self._items = tuple(source.items())
        self._memo = memo
        memo[id(source)] = self

    def materialize(self) -> dict[Any, Any]:
        materialized: dict[Any, Any] = {}
        self._memo[id(self._source)] = materialized
        for key, item in self._items:
            # Match dict deepcopy's value-before-key order.
            copied_item = _deepcopy_refusal_value(item, self._memo)
            copied_key = _deepcopy_refusal_value(key, self._memo)
            materialized[copied_key] = copied_item
        return materialized

    def release(self) -> None:
        """Break the prefix↔memo cycle once the attempted hour resolves."""

        memo = self._memo
        self._memo = {}
        memo.clear()


def _share_append_only_refusal_history(
    history: Any,
    memo: Dict[int, Any],
    *,
    mutable_tail: int,
    freeze_committed: bool,
) -> None:
    """Share an append-only list with the hour-start refusal snapshot.

    Operating history freezes each newly committed row once, walking
    backward until a ``MappingProxyType``, because later hours must not
    alias a nested dict in a committed row. Fog, stage-bulk, and cold-spot
    rows stay plain dicts: product readers consume those objects, and
    replacing them with proxies changes the ledger digest. Their lists are
    still shared. The snapshot is taken at hour start, and the only in-hour
    rewrite is a tail truncation back to a length at or after that start.
    ``load_batch`` slice-assigns cold spots outside this window.
    """

    if not isinstance(history, list):
        return
    if freeze_committed:
        from simulator.trace import _freeze_value

        last_committed = len(history) - mutable_tail - 1
        for index in range(last_committed, -1, -1):
            if isinstance(history[index], MappingProxyType):
                break
            history[index] = _freeze_value(history[index])
    memo[id(history)] = _RefusalSnapshotHistoryPrefix(
        history, memo, mutable_tail=mutable_tail,
    )


def _materialize_refusal_snapshot_history(state: Mapping[str, Any]) -> None:
    """Replace internal history views with the detached rollback payload."""

    record = state.get('record')
    history = getattr(record, 'snapshots', None)
    if isinstance(history, _RefusalSnapshotHistoryPrefix):
        record.snapshots = history.materialize()
    model = state.get('_condensation_model')
    for name in (
        'operating_history',
        'vapour_fog_history',
        'stage_bulk_gas_history',
        'cold_spot_history',
    ):
        history = getattr(model, name, None)
        if isinstance(history, _RefusalSnapshotHistoryPrefix):
            setattr(model, name, history.materialize())
    inserted = state.get('_yield_disposition_ledger_snapshots')
    if isinstance(inserted, _RefusalSnapshotInsertedMapping):
        state['_yield_disposition_ledger_snapshots'] = inserted.materialize()


_REFUSAL_MISSING = object()
# deepcopy's atomic dispatch returns these exact built-in scalar types as-is.
# Retain inline checks at list items, tuple items, dict keys and dict values:
# a helper call per leaf costs more across ~5 million leaves per 24 h run.
_REFUSAL_IMMUTABLE_LEAF_TYPES = frozenset({
    type(None), bool, int, float, complex, str, bytes,
})


# These owners retain their identity across rollback.
_TERMINAL_REFUSAL_LIVE_ROOT_NAMES = frozenset({
    'backend',
    '_sulfsat_gate',
    '_base_species_formula_registry',
    'species_formula_registry',
    '_chem_registry',
    'vapour_rail_catalog',
    'cost_ledger',
})
# The ledger has a dedicated snapshot, and the chemistry kernel is rebuilt.
_TERMINAL_REFUSAL_SNAPSHOT_SEPARATE_ROOT_NAMES = (
    _TERMINAL_REFUSAL_LIVE_ROOT_NAMES | frozenset({'atom_ledger', '_chem_kernel'})
)

# Retain only roots with an audited owner boundary. `setpoints` is a private
# constructor copy; its readers and CondensationModel.apply_setpoints_overrides
# read it, while CampaignManager receives the separate constructor argument.
# `feedstocks` is a private copy read through .get and feedstock validators.
# `vapor_pressure_catalog_data` is compiled read-only and copied by
# CondensationModel; `vapor_pressures` is an independent legacy projection
# consumed by readers/providers that make their own projection. `materials`
# is a private copy that CondensationModel copies again. `lab_geometry` is a
# frozen LabGeometry returned by parse_lab_geometry and only read to derive
# pipe segments.
#
# The retained `_last_*` roots below are scalar leaves or replacement-based
# diagnostics, with four dict writers that mutate only fresh per-hour roots.
# In evaporation.py, _project_condensed_stage_collection mutates aliases of
# `_last_condensed_by_stage_species_delta` and `_last_impurity_delta`, and
# _record_wall_deposit_delta mutates an alias of
# `_last_wall_deposit_by_segment_species_delta`; _step_one_hour replaces all
# three with `{}` before those writers run. `_update_extraction_completeness`
# updates `_last_extraction_completeness_diagnostic` after its per-hour reset
# and after assigning a newly built dict. The old entry roots are never passed
# to these writers. Other diagnostic producers build local values and assign
# the root; scalar telemetry roots cannot be mutated. Unknown roots and mutable
# model state stay deep-copied.
#
# These three mutable roots are intentionally absent from the retained set:
# _record_phase_context_diagnostic writes through an alias into the entry map;
# _scale_c0_joint_release and _commit_pending_subsolidus_release mutate the
# saved bakeout map through local aliases; the freeze-gate writer adds keys to
# its map in place. Keep all three entry values independently copied on refusal.
_TERMINAL_REFUSAL_RETAINED_ROOT_NAMES = frozenset({
    'setpoints',
    'feedstocks',
    'vapor_pressure_catalog_data',
    'vapor_pressures',
    'materials',
    'lab_geometry',
    '_last_actual_ramp',
    '_last_backend_diagnostics',
    '_last_backend_error',
    '_last_backend_status',
    '_last_bleed_cold_train_capacity',
    '_last_c3_na_hold_adjustment',
    '_last_c4_refusal_diagnostic',
    '_last_c6_refusal_diagnostic',
    '_last_c7_diagnostic',
    '_last_c7_refusal_diagnostic',
    '_last_campaign_summary',
    '_last_char_contamination_diagnostic',
    '_last_char_feo_reduction_diagnostic',
    '_last_char_lance_diagnostic',
    '_last_condensed_by_stage_species_delta',
    '_last_evaporation_flux_diagnostic',
    '_last_extraction_completeness_diagnostic',
    '_last_fe_redox_respeciation_diagnostic',
    '_last_high_t_melt_activity',
    '_last_imcc_activity_shadow',
    '_last_impurity_delta',
    '_last_melt_redox_liquid_fraction_diagnostic',
    '_last_melt_redox_liquidus_gate_diagnostic',
    '_last_melt_regime_diagnostic',
    '_last_metal_phase_stratification_diagnostic',
    '_last_native_fe_partition_diagnostic',
    '_last_native_fe_saturation_event',
    '_last_nominal_ramp',
    '_last_o2_bubbler_diagnostic',
    '_last_organics_source',
    '_last_out_of_domain_diagnostics',
    '_last_overhead_gas_equilibrium',
    '_last_overlap_evaporation_diagnostic',
    '_last_partial_melt_offgassing_diagnostic',
    '_last_reduced_real_cache_state',
    '_last_shuttle_refusal_diagnostic',
    '_last_target_inventory_diagnostic',
    '_last_throttle_reason',
    '_last_vapor_pressure_diagnostic',
    '_last_vapor_pressures_source',
    '_last_vapour_batch_flux_overlay',
    '_last_vapour_batch_report',
    '_last_vapour_batch_resolve_error',
    '_last_wall_deposit_by_segment_species_delta',
})


def _mappingproxy_referent(proxy: MappingProxyType) -> Any:
    referents = [
        item
        for item in gc.get_referents(proxy)
        if isinstance(item, (dict, MappingProxyType))
    ]
    if len(referents) != 1:
        raise RefusalStateSnapshotError(
            'mappingproxy rollback snapshot requires exactly one '
            f'mapping referent; found {len(referents)}'
        )
    return referents[0]


def _deepcopy_refusal_list(
    value: list[Any], memo: Dict[int, Any],
) -> list[Any]:
    copied: list[Any] = []
    memo[id(value)] = copied
    copied.extend(
        item
        if (
            type(item) in _REFUSAL_IMMUTABLE_LEAF_TYPES
            and id(item) not in memo
        )
        else _deepcopy_refusal_value(item, memo)
        for item in value
    )
    return copied


def _deepcopy_refusal_tuple(
    value: tuple[Any, ...], memo: Dict[int, Any],
) -> tuple[Any, ...]:
    copied_items = [
        item
        if (
            type(item) in _REFUSAL_IMMUTABLE_LEAF_TYPES
            and id(item) not in memo
        )
        else _deepcopy_refusal_value(item, memo)
        for item in value
    ]
    try:
        return memo[id(value)]
    except KeyError:
        pass
    if any(
        original is not copied
        for original, copied in zip(value, copied_items)
    ):
        return tuple(copied_items)
    return value


def _deepcopy_refusal_dict(
    value: dict[Any, Any], memo: Dict[int, Any],
) -> dict[Any, Any]:
    copied = memo.get(id(value), _REFUSAL_MISSING)
    if copied is _REFUSAL_MISSING:
        copied = {}
        memo[id(value)] = copied
    for key, item in value.items():
        # Match dict deepcopy's RHS-before-target order: a value's __deepcopy__
        # can memoize a replacement for this key before its copy is resolved.
        copied_item = (
            item
            if (
                type(item) in _REFUSAL_IMMUTABLE_LEAF_TYPES
                and id(item) not in memo
            )
            else _deepcopy_refusal_value(item, memo)
        )
        copied_key = (
            key
            if (
                type(key) in _REFUSAL_IMMUTABLE_LEAF_TYPES
                and id(key) not in memo
            )
            else _deepcopy_refusal_value(key, memo)
        )
        copied[copied_key] = copied_item
    return copied


def _deepcopy_refusal_mappingproxy(
    proxy: MappingProxyType,
    memo: Dict[int, Any],
) -> MappingProxyType:
    """Copy a mapping-proxy chain after the local copier reaches it."""
    proxy_chain: list[MappingProxyType] = []
    chain_ids: set[int] = set()
    backing: Any = proxy
    while isinstance(backing, MappingProxyType):
        backing_id = id(backing)
        if backing_id in memo:
            break
        if backing_id in chain_ids:
            raise RefusalStateSnapshotError(
                'mappingproxy rollback snapshot has a referent cycle'
            )
        chain_ids.add(backing_id)
        proxy_chain.append(backing)
        backing = _mappingproxy_referent(backing)

    if isinstance(backing, MappingProxyType):
        copied_referent = memo[id(backing)]
        base_backing = None
    elif isinstance(backing, dict):
        backing_id = id(backing)
        copied_referent = memo.get(backing_id, _REFUSAL_MISSING)
        if copied_referent is _REFUSAL_MISSING:
            copied_referent = {}
            memo[backing_id] = copied_referent
            base_backing = backing
        else:
            base_backing = None
    else:
        raise RefusalStateSnapshotError(
            'mappingproxy rollback snapshot requires a dict backing'
        )

    # Install every proxy before copying backing entries. This preserves cycles
    # and aliases when a backing dict points back to any proxy layer.
    for layer in reversed(proxy_chain):
        copied_referent = MappingProxyType(copied_referent)
        memo[id(layer)] = copied_referent
    if base_backing is not None:
        _deepcopy_refusal_dict(base_backing, memo)
    return memo[id(proxy)]


def _deepcopy_refusal_reconstruct(
    value: Any,
    memo: Dict[int, Any],
    reducer_result: Any,
) -> Any:
    if isinstance(reducer_result, str):
        return value
    return copy._reconstruct(
        value,
        memo,
        *reducer_result,
        deepcopy=_deepcopy_refusal_value,
    )


def _deepcopy_refusal_value(value: Any, memo: Dict[int, Any]) -> Any:
    """Deep-copy one value while keeping mapping-proxy dispatch local."""
    # copy.deepcopy has no per-call dispatch argument. Mirror its recursive
    # container/reduce paths here so nested proxies use this same memo without
    # changing copy._deepcopy_dispatch for other threads.
    value_id = id(value)
    copied = memo.get(value_id, _REFUSAL_MISSING)
    if copied is not _REFUSAL_MISSING:
        return copied

    if isinstance(value, MappingProxyType):
        copied = _deepcopy_refusal_mappingproxy(value, memo)
    else:
        cls = type(value)
        copier = copy._deepcopy_dispatch.get(cls)
        # Python 3.14 stores atomic types separately; older versions dispatch
        # them through _deepcopy_atomic. Neither path mutates the dispatch map.
        atomic_copier = getattr(copy, '_deepcopy_atomic', None)
        if cls in getattr(copy, '_atomic_types', ()):
            copied = value
        elif atomic_copier is not None and copier is atomic_copier:
            copied = copier(value, memo)
        elif copier is copy._deepcopy_list:
            copied = _deepcopy_refusal_list(value, memo)
        elif copier is copy._deepcopy_tuple:
            copied = _deepcopy_refusal_tuple(value, memo)
        elif copier is copy._deepcopy_dict:
            copied = _deepcopy_refusal_dict(value, memo)
        elif copier is copy._deepcopy_method:
            copied = type(value)(
                value.__func__,
                _deepcopy_refusal_value(value.__self__, memo),
            )
        elif copier is not None:
            copied = copier(value, memo)
        elif issubclass(cls, type):
            copied = value
        else:
            copier = getattr(value, '__deepcopy__', None)
            if copier is not None:
                copied = copier(memo)
            else:
                reductor = copy.dispatch_table.get(cls)
                if reductor is not None:
                    reducer_result = reductor(value)
                else:
                    reductor = getattr(value, '__reduce_ex__', None)
                    if reductor is not None:
                        reducer_result = reductor(4)
                    else:
                        reductor = getattr(value, '__reduce__', None)
                        if reductor is None:
                            raise copy.Error(
                                'un(deep)copyable object of type %s' % cls
                            )
                        reducer_result = reductor()
                copied = _deepcopy_refusal_reconstruct(
                    value, memo, reducer_result,
                )

    if copied is not value:
        memo[value_id] = copied
        copy._keep_alive(value, memo)
    return copied


def _deepcopy_refusal_state(value: Any, memo: Dict[int, Any]) -> Any:
    """Deep-copy rollback state while retaining immutable mapping views."""
    try:
        return _deepcopy_refusal_value(value, memo)
    except RefusalStateSnapshotError:
        raise
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        # Multiple inheritance can make a process-control signal an Exception
        # too. Preserve control flow at the snapshot boundary.
        raise
    except Exception as exc:
        # Do not format the caught exception: its __str__/__repr__ is part of
        # the adversarial snapshot graph and may itself raise.
        raise RefusalStateSnapshotError(
            'unsupported rollback snapshot graph'
        ) from exc

from simulator.account_ids import (
    ALKALI_CARTRIDGE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    C7_AL_CREDIT_ACCOUNT,
    CHROMIUM_CONDENSED_OXIDE_ACCOUNT,
    CONDENSATION_RETAINED_HOLDUP_ACCOUNT,
    METAL_BOTTOM_POOL_ACCOUNT,
    METAL_FLOAT_LAYER_ACCOUNT,
    OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
    OXYGEN_BUBBLER_EXTERNAL_VENTED_ACCOUNT,
    METAL_PHASE_ACCOUNT,
    OXYGEN_MELT_OFFGAS_ACCOUNT,
    OXYGEN_MELT_OFFGAS_VENTED_ACCOUNT,
    OXYGEN_MELT_OFFGAS_CAPTURED_ACCOUNT,
    OXYGEN_MRE_ANODE_ACCOUNT,
    OXYGEN_SPECIES,
    OXYGEN_STAGE0_ACCOUNT,
    OXYGEN_STORED_ACCOUNTS,
    OXYGEN_VENTED_ACCOUNTS,
    SOLID_CHAR_CARBON_ACCOUNT,
    SPENT_REDUCTANT_RESIDUE_ACCOUNT,
)
from simulator.accounting import (
    AccountPolicy,
    AccountingQueries,
    AccountingError,
    AtomLedger,
    LedgerTransition,
    MATERIAL_ORIGINS,
    MaterialOriginError,
    coerce_species_formula,
    load_species_formulas,
    resolve_species_formula,
)
from simulator.accounting.ledger import (
    KNOWN_LEDGER_ACCOUNTS,
    KNOWN_LEDGER_ACCOUNT_PREFIXES,
    snapshot_atom_ledger,
)
from simulator.condensation_routing import (
    designated_stage_number,
    target_species_for_stage_number,
)
from simulator.cost_ledger import CostImportContext, CostLedger
from simulator.feedstock_guard import assert_feedstock_loadable
from simulator.feedstock_composition import (
    fe_metal,
    feot_equivalent_moles,
    iron_oxide_values,
    normalize_component_masses_kg,
    resolve_feedstock_composition,
)
from simulator.environment import DEFAULT_VACUUM_FLOOR_BAR, feedstock_body
from simulator.fe_redox import (
    D498_PRESUMED_MELT_MINIMUM_T_C,
    LiquidFeODomain,
    RedoxState,
    d497_held_curve_identity_decision,
    _non_absolute_redox_state_kwargs,
    redox_state_cache_identity_matches,
    _reanchor_redox_state,
    calphad_ferrous_feo_activity_diagnostic,
    feot_equivalent_wt_pct,
    floor_vacuum_pressure_bar,
    intrinsic_melt_fO2,
    KRESS91_LIQUID_CALIBRATION_MIN_T_C,
    kress91_ln_fO2_temperature_delta,
    kress91_split,
    melt_mol_fractions_for_kress91,
    normalize_redox_state,
)
from simulator.oxygen_buffers import (
    delta_iw_log10,
    feo_iw_log10_fO2_bar,
    legacy_iw_log10_fO2_bar,
)
from simulator.melt_regime import (
    MeltRegime,
    liquid_fraction_invalidity,
    melt_regime,
)
from simulator.config_flags import bool_feature_flag
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.lab_geometry import LabGeometryError, parse_lab_geometry
from simulator.lab_schedule import LabScheduleValidationError, interpolate_schedule_points
from simulator.accounting.completeness import (
    CompletionContractBlocked,
    DEFAULT_RESIDUAL_SPECIES_BY_TARGET,
    TargetExtractionCompleteness,
    aggregate_extraction_completeness,
    completion_contracts_for_campaign,
    extraction_completeness_by_target,
    vapor_contract_completeness,
)
from simulator.accounting.stage0_inventory import (
    STAGE0_RELEASE_KINETICS,
    depletion_record,
    initial_c0_gas_inventory_kg,
)
from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL
from simulator.alphamelts_reference_pressure import (
    alphamelts_condensed_phase_pressure_bar,
    annotate_alphamelts_reference_pressure,
)
from simulator.state import (
    BOLTZMANN,
    FARADAY,
    GAS_CONSTANT,
    STEFAN_BOLTZMANN,
    Atmosphere,
    BatchRecord,
    CampaignPhase,
    EVAPORATION_ROUTE_PHASES,
    MRE_ANODE_OXYGEN_PHASES,
    CondensationStage,
    CondensationTrain,
    DecisionPoint,
    DecisionType,
    clamp_stir_factor,
    EnergyRecord,
    EvaporationFlux,
    HourSnapshot,
    METAL_SPECIES,
    MOLAR_MASS,
    MeltState,
    OxygenReservoirState,
    OXIDE_SPECIES,
    OXIDE_TO_METAL,
    OverheadGas,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    ProcessInventory,
    STOICH_RATIOS,
)
from simulator.vapour_rail.batch import FluxActivationContext
from simulator.equilibrium import EquilibriumMixin
from simulator.evaporation import (
    EvaporationFluxRefusal,
    EvaporationMixin,
    _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
    _VAPOUR_BATCH_NO_DEBITING_PRESSURE_OUTCOME,
    attach_evaluated_transport_pO2,
    attach_pre_evaporation_melt_oxide_kg,
    attach_wall_supply_interval_physical_zero,
    evaporation_flux_for_campaign_hour,
    note_pre_evaporation_melt_oxide_kg,
    pressure_vapour_evaluation_consumed,
    publish_wall_supply_on_flux,
    remember_evaluated_transport_pO2,
)
from simulator.extraction import ExtractionMixin
from simulator.melt_backend.base import (
    InternalAnalyticalBackend,
    MeltCompositionError,
)
from simulator.melt_backend.sulfsat import (
    SulfSatGate,
    SulfurSaturationResult,
)
from simulator.chemistry.kernel.dto import (
    BACKEND_STATUS_PRECEDENCE,
    BackendStatusRanked,
)
from simulator.chemistry.kernel import (
    DEFAULT_LIQUID_FRACTION_PROVIDER,
    ChemistryIntent,
    ChemistryKernel,
    IntentRequest,
    IntentResult,
    IntentResultStatusError,
    LedgerTransitionProposal,
    OXYGEN_SINK_CHANNEL_MODE_KEY,
    ProviderRegistry,
    ProviderUnavailableError,
    normalize_chemistry_kernel_config,
    normalize_oxygen_sink_channel_mode,
)
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    PA_PER_BAR,
)

if TYPE_CHECKING:
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity
from simulator.chemistry.melt_activity import normalize_high_t_melt_activity
from simulator.high_t_melt_activity import (
    aggregate_high_t_melt_activity_run_notice,
    aggregate_high_t_melt_activity_table_fallback_run_notice,
    record_high_t_melt_activity_fallback,
)
# BuiltinVaporPressureProvider is imported lazily inside
# _build_chemistry_kernel: simulator/__init__.py -> simulator.core ->
# engines.builtin.vapor_pressure -> simulator.chemistry.kernel ->
# simulator.* would re-enter this module mid-init. Deferring the import
# to first kernel build breaks the cycle.

# ============================================================================
# SECTIONS 1-3: CONSTANTS, ENUMS, AND STATE MODELS
# ============================================================================
# Moved to simulator.state. Imported above and re-exported from this module for
# compatibility with existing callers that import state symbols from core.py.

# ============================================================================
# SECTION 4: SIMULATION ENGINE
# ============================================================================

_PRESERVE_REFERENCE_T_K = object()
_VALID_DECISION_CHOICES = {
    DecisionType.ROOT_BRANCH: ('pyrolysis', 'mre_baseline'),
    DecisionType.PATH_AB: ('A', 'A_staged', 'B'),
    DecisionType.BRANCH_ONE_TWO: ('two', 'one'),
    DecisionType.TI_RETENTION: ('retain', 'extract'),
    DecisionType.C6_PROCEED: ('yes', 'no'),
    DecisionType.C7_PROCEED: ('yes', 'no'),
}
_RESOLVE_MELT_REDOX_GATE_AUTHORITY = object()
_MELT_REDOX_GATE_PIN_DISPOSITIONS = frozenset(
    {'live', 'memo-hit'}
)
# Distinct from a resolved curve of None (gate read in progress). The FeO
# domain reads a curve the hour already resolved. It must not start a
# liquidus solve, and it must not treat a missing read as below.
_LIQUID_FEO_GATE_NOT_ESTABLISHED = object()
_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN = 256
DEGRADED_PATH_ENGAGEMENT_KEYS = (
    'vapour_pressure_extrapolation',
    'condensation_antoine_extrapolation',
    'capture_budget_regularizer',
    'transport_d_ab_proxy',
    'unmeasured_alpha_evaporation_fallback',
    'pipe_m_avg_fallback',
)


def _deep_merge_condenser_geometry(
    base: Mapping[str, Any],
    override: Mapping[str, Any],
) -> Dict[str, Any]:
    """Deep-merge one condenser geometry layer with override precedence."""

    merged = copy.deepcopy(dict(base or {}))
    for key, value in dict(override or {}).items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge_condenser_geometry(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _canonicalize_condenser_geometry_stage_keys(
    config: Mapping[str, Any],
) -> Dict[str, Any]:
    from simulator.overhead import canonical_stage_area_key

    if not isinstance(config, Mapping):
        raise ValueError('condenser_geometry must be a mapping')
    resolved = copy.deepcopy(dict(config or {}))
    for stage_map_key in (
        'stage_area_ratios',
        'stage_area_ratio_sources',
        'stage_hydraulic_diameter_m',
    ):
        raw_stage_map = resolved.get(stage_map_key)
        if not isinstance(raw_stage_map, Mapping):
            continue
        canonical_stage_map: Dict[str, Any] = {}
        for stage, value in raw_stage_map.items():
            canonical_stage_map[canonical_stage_area_key(stage)] = (
                copy.deepcopy(value)
            )
        resolved[stage_map_key] = canonical_stage_map
    return resolved


# The ranked members come from the vocabulary's owner (dto.py) rather than being
# restated here; 'invalid' is this module's own addition and is NOT a ranked
# backend status, so it is unioned on rather than folded into the owner's tuple.
# Restating the ranked tokens here is what test_backend_status_owner flags, and
# the reason it could not be avoided before is that dto.py exported the ORDERING
# but no TYPE -- so a caller needing the type had nowhere to get it.
_MeltRedoxLiquidusStatus = BackendStatusRanked | Literal['invalid']


class _NoAdmissibleLiquidusAuthorityNotice(TypedDict):
    type: Literal['no_admissible_liquidus_authority']
    status: Literal['action_withheld']
    reason: Literal['no_admissible_liquidus_authority']
    message: str
    held_curve_rejection: Literal['identity_mismatch', 'no_matching_held_curve']
    kress_floor_rejection: Literal['out_of_domain']
    current_magemin_identity: Dict[str, Any] | None
    held_magemin_identity: Dict[str, Any] | None
    current_redox_state_identity: Dict[str, Any] | None
    held_redox_state_identity: Dict[str, Any] | None
    composition_wt_pct: Dict[str, float]
    temperature_C: float


class _PresumedMeltAboveFerricOxideMeltingNotice(TypedDict):
    type: Literal['presumed_melt_above_ferric_oxide_melting']
    status: Literal['flagged_extrapolation']
    authority: Literal['extrapolated']
    reason: Literal['d498_uncertified_ferric_oxide_melting_threshold']
    composition_wt_pct: Dict[str, float]
    temperature_C: float
    uncertified_threshold_temperature_C: float
    threshold_is_certified: Literal[False]
    rejected_candidates: list[Dict[str, Any]]


class _TotalPressureCeilingForcedFeReductionNotice(TypedDict):
    type: Literal[
        'total_pressure_ceiling_forced_fe_reduction_without_liquidus_authority'
    ]
    status: Literal['flagged_extrapolation']
    authority: Literal['extrapolated']
    reason: Literal['no admissible liquidus authority']
    temperature_C: float
    log10_total_pressure_bar: float
    stored_log10_fO2_before: float
    stored_log10_fO2_before_forced_reduction: float
    fe2o3_reduced_mol: float
    o2_routed_to_overhead_mol: float
    model: Literal['Kress91']
    why: Literal['no_admissible_liquidus_authority']
    phase_scope: NotRequired[str]


class _TotalPressureFo2CeilingAppliedDiagnostic(TypedDict):
    type: Literal['total_pressure_fo2_ceiling_applied']
    status: Literal['applied', 'unmet']
    stored_log10_fO2_before: float
    stored_log10_fO2_after: float
    log10_total_pressure_bar: float
    o2_routed_to_overhead_mol: float
    fe_split_withheld_by_d496: bool
    flags: list[str]
    fe2o3_reduced_mol: NotRequired[float]
    buffer_o2_routed_to_overhead_mol: NotRequired[float]
    fe_split_o2_routed_to_overhead_mol: NotRequired[float]
    fe_split_initially_withheld_by_d496: NotRequired[bool]
    temperature_C: NotRequired[float]
    model: NotRequired[Literal['Kress91']]
    reason: NotRequired[str]
    excess_o2_to_headspace_mol: NotRequired[float]
    liquidus_authority_notice: NotRequired[
        _TotalPressureCeilingForcedFeReductionNotice
    ]


@dataclass(frozen=True)
class _MeltRedoxLiquidusFloorFallback:
    source: str
    reason: str
    liquidus_status: _MeltRedoxLiquidusStatus
    verdict_identity: MAGEMinDomainIdentity | None = field(
        default=None,
        compare=False,
        repr=False,
    )
    redox_state_identity: RedoxState | None = field(
        default=None,
        compare=False,
        repr=False,
    )


def _liquidus_engine_exceptions() -> tuple[type[BaseException], ...]:
    """Return the engine failures eligible for liquidus floor fallback.

    Membership is the ThermoEngine owner's declared tuple. This helper
    only exists so the freeze-gate catch can union it with the provider
    errors; it does not restate the types.
    """
    from engines.alphamelts.thermoengine import (
        DECLARED_THERMOENGINE_FAILURE_TYPES,
    )

    return DECLARED_THERMOENGINE_FAILURE_TYPES


def _liquidus_status_from_freeze_gate_exception(
    exc: BaseException,
) -> _MeltRedoxLiquidusStatus:
    """Classify a freeze-gate curve failure without grepping prose.

    Typed provider and liquidus-sample statuses win. A provider-unavailable
    signal may also carry the accumulated ``status=<token>`` trace from
    upstream IntentResult statuses; preserve those tokens rather than
    treating anything other than ``not_converged`` as engine-absence.
    ``not_converged`` is preserved when present: rewriting it to
    ``out_of_domain`` drops the non-convergence mark.
    """
    if isinstance(exc, ProviderUnavailableError):
        status = getattr(exc, 'status', None)
        if status in BACKEND_STATUS_PRECEDENCE:
            return status  # type: ignore[return-value]

    from simulator.melt_backend.liquidus import LiquidusSampleError

    if isinstance(exc, LiquidusSampleError):
        sample_status = str(exc.status)
        if sample_status in BACKEND_STATUS_PRECEDENCE:
            return sample_status  # type: ignore[return-value]
        return 'unavailable'

    from engines.alphamelts.thermoengine import (
        DECLARED_THERMOENGINE_FAILURE_TYPES,
        thermoengine_failure_disposition_from_exception,
    )

    if isinstance(exc, DECLARED_THERMOENGINE_FAILURE_TYPES):
        mapped = thermoengine_failure_disposition_from_exception(exc).status
        if mapped == 'out_of_domain':
            return 'out_of_domain'
        if mapped == 'not_converged':
            return 'not_converged'
        return 'unavailable'

    text = str(exc)
    tokens = tuple(
        token
        for token in BACKEND_STATUS_PRECEDENCE
        if f'status={token}' in text
    )
    if 'not_converged' in tokens:
        return 'not_converged'
    if 'out_of_domain' in tokens:
        return 'out_of_domain'
    return 'unavailable'


_MeltRedoxGateAuthority = (
    Mapping[str, Any] | _MeltRedoxLiquidusFloorFallback | None
)


def _melt_redox_gate_authority_is_pin_candidate(
    authority: Any,
) -> bool:
    if not (
        isinstance(authority, Mapping)
        and authority.get('disposition')
        in _MELT_REDOX_GATE_PIN_DISPOSITIONS
        and isinstance(authority.get('curve'), Mapping)
    ):
        return False
    return True


STAGE0_GAS_COMPONENTS = {
    'h2o', 'co2', 'co_co2', 'organics', 'ch4_nh3_hcn',
    'nh3', 'hcn', 'c', 'carbon_content', 'carbonaceous_organic', 'hydrocarbons',
    'organics_hydrocarbons', 'co_ch4_propellant', 'nh3_hcn',
    'o2_extra',
}
STRICT_STAGE0_FORMULA_COMPONENTS = {
    'organics',
    'hydrocarbons',
    'organics_hydrocarbons',
    'carbonaceous_organic',
}
STAGE0_SALT_COMPONENTS = {
    'clo4', 'so3', 'salt', 'salts',
    'perchlorate', 'perchlorates', 'sulfate', 'sulfates',
}
STAGE0_CHLORIDE_SALT_COMPONENTS = {
    'cl', 'nacl', 'kcl', 'halide', 'halides', 'nacl_kcl_salts',
}
# CaF2/MgF2 survive furnace T; HF-route defluorination (SiO2 + steam) is out-of-scope.
STAGE0_REFRACTORY_FLUORIDE_COMPONENTS = {
    'caf2', 'mgf2', 'fluorite',
}
STAGE0_VOLATILE_FLUORIDE_COMPONENTS = {
    'naf', 'fluoride', 'fluorides',
}
STAGE0_UNMODELED_NITRATE_MARKERS = frozenset({
    'nitrate', 'nitrates', 'no3',
})
STAGE0_CHLORIDE_SALT_ACCOUNT = 'terminal.stage0_chloride_salt_phase'
STAGE0_CHLORIDE_SALT_DISPOSITION = (
    'separated_chloride_salt_fouling_risk'
)
# Competing Stage-0 vapor channels keyed by the authentic condensed salt
# reservoir.  Association carriers share their monomer reservoir and are
# normalized as one group before any ledger debit (the b-134 sum-once rule).
STAGE0_FOULANT_CARRIERS_BY_SOURCE = {
    'KCl': ('KCl', 'K2Cl2'),
    'NaCl': ('NaCl', 'Na2Cl2'),
}
STAGE0_CARBONATE_COMPONENTS = frozenset({
    'carbonate', 'carbonates', 'carbonate_salts',
    'mgco3', 'caco3', 'feco3', 'na2co3', 'k2co3',
})
STAGE0_CATION_SULFATE_COMPONENTS = frozenset({
    'caso4', 'mgso4', 'feso4',
})
STAGE0_CATION_SULFATE_OXIDE_PRODUCTS = {
    'CaSO4': 'CaO',
    'MgSO4': 'MgO',
    'FeSO4': 'Fe2O3',
}
STAGE0_CATION_SULFATE_OXIDE_STOICH = {
    'CaSO4': {'feed': 1.0, 'C': 1.0, 'oxide': 1.0, 'SO2': 1.0, 'CO': 1.0},
    'MgSO4': {'feed': 1.0, 'C': 1.0, 'oxide': 1.0, 'SO2': 1.0, 'CO': 1.0},
    'FeSO4': {'feed': 2.0, 'C': 1.0, 'oxide': 1.0, 'SO2': 2.0, 'CO': 1.0},
}
STAGE0_CATION_SULFATE_SULFIDE_PRODUCTS = {
    'CaSO4': 'CaS',
    'MgSO4': 'MgS',
    'FeSO4': 'FeS',
}
STAGE0_CATION_SULFATE_SULFIDE_STOICH = {
    'CaSO4': {'feed': 1.0, 'C': 4.0, 'sulfide': 1.0, 'CO': 4.0},
    'MgSO4': {'feed': 1.0, 'C': 4.0, 'sulfide': 1.0, 'CO': 4.0},
    'FeSO4': {'feed': 1.0, 'C': 4.0, 'sulfide': 1.0, 'CO': 4.0},
}
STAGE0_CARBONATE_METAL_OXIDE_STOICH = (
    ('Mg', 'MgO', 1.0),
    ('Ca', 'CaO', 1.0),
    ('Fe', 'FeO', 1.0),
    ('Na', 'Na2O', 2.0),
    ('K', 'K2O', 2.0),
)
STAGE0_SULFIDE_COMPONENTS = {
    's', 'fes', 'fes_troilite', 'troilite', 'oldhamite', 'sulfide',
    'sulfides',
}
STAGE0_METAL_ALLOY_COMPONENTS = {
    'fe', 'ni', 'co', 'metallic_feni', 'feni', 'fe_ni', 'fe_ni_co',
    'fe_ni_alloy', 'metal', 'metals', 'alloy', 'alloys',
    'p', 'phosphorus', 'phosphide', 'phosphides',
}
STAGE0_TERMINAL_SLAG_COMPONENTS = {
    'zro2', 'ree', 'ree_oxide', 'ree_oxides', 'rare_earths',
    'rare_earth_oxide', 'rare_earth_oxides', 'th', 'tho2', 'u', 'uo2',
    'unreported_loi_residual', 'unreported_residual', 'loi_residual',
}
FO2_BUFFER_ACCOUNT = 'reservoir.fo2_buffer'
FE_REDOX_OXYGEN_SOURCE_OVERHEAD = 'overhead_gas'
FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER = 'fo2_buffer'
FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS = (
    'evaporative_metal_loss_internal'
)
WALL_DEPOSIT_ACCOUNT = 'process.wall_deposit'
KRESS_CARMICHAEL_1991_REFERENCE = (
    'Kress and Carmichael 1991 Contrib Mineral Petrol 108:82-92 '
    'doi:10.1007/BF00307328'
)
FLOW_MASS_ACCOUNTS = (
    'process.cleaned_melt',
    C7_AL_CREDIT_ACCOUNT,
    SPENT_REDUCTANT_RESIDUE_ACCOUNT,
    SOLID_CHAR_CARBON_ACCOUNT,
    'process.raw_feedstock',
    # Retained C0 subsolidus hosts and their solid oxide coproducts stay
    # here through the bake. Paths that debit these accounts during seed
    # leave them empty, so those snapshots are unchanged.
    'process.stage0_salt_feed',
    'process.stage0_foulant',
    'process.condensation_train',
    # The Stage-4 freeze-out cartridge and its melt-out solid residue hold
    # ledger mass, so the flow balance has to count them.
    ALKALI_CARTRIDGE_ACCOUNT,
    ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    CONDENSATION_RETAINED_HOLDUP_ACCOUNT,
    WALL_DEPOSIT_ACCOUNT,
    *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    'process.overhead_gas',
    'process.metal_phase',
    METAL_BOTTOM_POOL_ACCOUNT,
    METAL_FLOAT_LAYER_ACCOUNT,
    'process.reagent_inventory',
    'terminal.offgas',
    'terminal.stage0_salt_phase',
    STAGE0_CHLORIDE_SALT_ACCOUNT,
    'terminal.stage0_sulfide_matte',
    'terminal.drain_tap_material',
    'terminal.slag',
    CHROMIUM_CONDENSED_OXIDE_ACCOUNT,
    OXYGEN_STAGE0_ACCOUNT,
    OXYGEN_MELT_OFFGAS_ACCOUNT,
    OXYGEN_MELT_OFFGAS_VENTED_ACCOUNT,
    OXYGEN_MELT_OFFGAS_CAPTURED_ACCOUNT,
    OXYGEN_MRE_ANODE_ACCOUNT,
    OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
    OXYGEN_BUBBLER_EXTERNAL_VENTED_ACCOUNT,
    'terminal.stage0_residual_carbonate_carbon',
    'terminal.stage0_residual_refractory_carbon',
)
FLOW_MASS_EXCLUDED_ACCOUNTS = (
    'process.stage0_carbonate_feed',
    'process.stage0_perchlorate_feed',
    'process.stage0_volatile_feed',
)
BACKEND_REACTIVE_ACCOUNTS = (
    'process.cleaned_melt',
    SPENT_REDUCTANT_RESIDUE_ACCOUNT,
    'process.metal_phase',
    'process.overhead_gas',
)
BACKEND_LEDGER_TRANSITION_NAMES = (
    'factsage_equilibrium_phase_update',
)
BACKEND_ACCOUNT_SCOPED_ONLY = (
    'process.metal_phase',
    'process.overhead_gas',
)
OXYGEN_MOLAR_MASS_KG_PER_MOL = MOLAR_MASS[OXYGEN_SPECIES] / 1000.0
# Premise (owner-ratified t-325 / REF-020 NIST-JANAF/Chase 1998): the C/CO
# Ellingham line lies below Fe/FeO above ~700 C, so FeO + C -> Fe + CO is
# thermodynamically favorable at melt temperatures. Algebra: 1:1 molar
# (FeO + C = Fe + CO). Unit check: mol FeO * 0.055845 kg/mol = kg Fe.
# Sanity: 1 t feed at 3.5 wt% C with Sephton floor f_refractory=0.39 yields
# ~1.136 kmol char and at most ~63.5 kg Fe (owner brief ~80 kg Fe/t is the
# CI-scale order-of-magnitude check, not a free threshold).
FEO_CHAR_REDUCTION_MIN_T_C = 700.0
CHAR_SPECIES = 'C'
CHAR_LANCE_BASIS_CO2 = 'C_plus_O2_to_CO2'
CHAR_LANCE_BASIS_CO = 'C_plus_half_O2_to_CO'
OXYGEN_ACCOUNTING_TOLERANCE_KG = 1e-9
OXYGEN_RESERVOIR_NOOP_MOL = 1e-15
# Coarse absolute ferric-fraction tripwire until SSO-R ch2 re-speciation
# samples implied and ledger speciation at the same boundary.
# TODO(SSO-R ch2 re-speciation): replace with the final respeciation gate.
FERRIC_DIVERGENCE_WARNING_THRESHOLD = 0.05
TERMINAL_RUMP_ACCOUNTS = (
    'process.cleaned_melt',
    'terminal.slag',
)
TERMINAL_RUMP_SILICATE_RESIDUAL = frozenset({'SiO2'})
TERMINAL_RUMP_UNEXTRACTED_METALS = frozenset({'Fe', 'Ni', 'Co', 'Mn'})
# TERMINAL_RUMP_CLASS_TOLERANCE_PCT: single source is simulator/accounting/queries.py
# (BUG-026 / SC-09 — removed an unused duplicate that previously lived here).
DEFAULT_OVERHEAD_HEADSPACE_CONFIG = {
    'enabled': False,
    'volume_m3': None,
    'temperature_model': 'melt',
    'temperature_offset_K': None,
    'bleed_model': 'poiseuille',
    'conductance_kg_s': None,
    'conductance_kg_s_per_bar': None,
    'downstream_pressure_bar': None,
    'liner_temperature_C': 1500.0,
}
DEFAULT_FREEZE_GATE_CONFIG = {
    'enabled': False,
}
KNUDSEN_NOT_APPLICABLE_ZERO_OVERHEAD_FLOW = 'not-applicable-zero-overhead-flow'
BACKEND_FALLBACK_EXCEPTIONS = (RuntimeError, ImportError)
STAGE0_DEFAULT_TEMP_RANGE_C = (20.0, 950.0)
STAGE0_CARBON_CLEANUP_TEMP_RANGE_C = (20.0, 1050.0)
STAGE0_FOULANT_PHASE1_TEMP_C = 1050.0
STAGE0_FOULANT_PHASE1_OVERHEAD_BAR = 0.2
STAGE0_FOULANT_PHASE2_TEMP_C = 1350.0
STAGE0_FOULANT_PHASE2_OVERHEAD_BAR = 0.001
DEFAULT_CARBONACEOUS_MELT_KG_PER_TONNE = 725.0

# Local sulfur atomic mass (g/mol) used as the numerator of the Stage 0
# S_input_ppm carrier fractions below. This is a five-significant-figure
# conventional value 32.065. It is not the project's already-loaded
# NIST/CIAAW-abridged table: ATOMIC_WEIGHTS_G_PER_MOL["S"] is 32.06
# (simulator.accounting.formulas; pinned by
# tests/test_physics_ground_truth.py at 32.06 ± 0.01). The previous
# "kept local to avoid importing the periodic-table mass table at
# module load" rationale is not a load constraint of this module: this
# file already imports simulator.accounting, which exports that table.
# CIAAW's current Ar(S) is the interval [32.059, 32.076] (since 2009);
# both 32.065 and 32.06 sit inside it.
#
# Premise: S_input_ppm is an order-of-magnitude seed for the SulfSat
# gate; S_frac = M_S / M_carrier.
# Algebra (this local M_S): SO3=32.065/80.063, SO4=32.065/96.062,
#   FeS=32.065/87.911, CaS=32.065/72.143, elemental S=1.
# Units: (g/mol) / (g/mol) = dimensionless mass fraction.
# Sanity: FeS=0.36474 (~= 0.36); SO3=0.40050 (~= 32/80 = 0.40).
# Denominators vs ATOMIC_WEIGHTS O=15.999, Fe=55.845, Ca=40.078 plus
# this local M_S: CaS matches 72.143 exactly; SO3/SO4/FeS sit 0.001
# g/mol above the derived sums 80.062 / 96.061 / 87.910. The 0.001
# remainder is unestablished.
# The fractions dict hardcodes 32.065 rather than reading this name.
_SULFUR_ATOMIC_MASS_G_PER_MOL = 32.065
_SULFUR_FRACTION_BY_CARRIER = {
    'SO3': 32.065 / 80.063,
    'SO4': 32.065 / 96.062,
    'FeS': 32.065 / 87.911,
    'CaS': 32.065 / 72.143,
    'S': 1.0,
}


def _pt0_determinism_store_for(owner: Any) -> Any | None:
    pt0_store = getattr(owner, '_pt0_store', None)
    if callable(pt0_store):
        return pt0_store()
    return getattr(owner, '_pt0_determinism_store', None)


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PoisonedHourState:
    """Failure state for an hour aborted after ledger commits."""

    hour: int
    committed_transition_count: int
    aborting_exception_summary: str
    aborting_exception_type: type[BaseException] | None = None


class PoisonedHourError(RuntimeError):
    """Raised when retry would replay a partially committed hour."""

    def __init__(self, state: PoisonedHourState):
        self.state = state
        super().__init__(
            f'simulator hour {state.hour} is poisoned after '
            f'{state.committed_transition_count} ledger transition(s) committed '
            f'before abort ({state.aborting_exception_summary}); retry refused; '
            'create a fresh simulator or reload the batch'
        )


class MeltHeadspaceProjectionError(RuntimeError):
    """Authoritative chemistry requested a missing headspace projection."""


def _feedstock_surface_pressure_mbar(feedstock: Mapping[str, Any]) -> float:
    environment = feedstock.get('environment', {}) or {}
    surface_pressure = feedstock.get('surface_pressure_mbar')
    environment_surface_pressure = environment.get('surface_pressure_mbar')

    def _validated_surface_pressure(value: Any, field: str) -> float:
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError(f"{field} must be numeric")
        pressure_mbar = float(value)
        if not math.isfinite(pressure_mbar) or pressure_mbar < 0.0:
            raise ValueError(f"{field} must be finite and nonnegative")
        return pressure_mbar

    validated_surface_pressure = None
    if surface_pressure not in (None, ''):
        validated_surface_pressure = _validated_surface_pressure(
            surface_pressure,
            'surface_pressure_mbar',
        )
    validated_environment_pressure = None
    if environment_surface_pressure not in (None, ''):
        validated_environment_pressure = _validated_surface_pressure(
            environment_surface_pressure,
            'environment.surface_pressure_mbar',
        )
    return float(
        validated_surface_pressure
        or validated_environment_pressure
        or 0.0
    )


def read_high_t_melt_activity_fallback_notice(
    sim: Any,
) -> dict[str, Any] | None:
    reader = getattr(sim, 'high_t_melt_activity_run_notice', None)
    if not callable(reader):
        return None
    notice = reader()
    if not isinstance(notice, Mapping) or not notice:
        return None
    return dict(notice)


def _publish_vapor_pressure_kernel_result(
    host: Any,
    result: Any,
    diagnostic: Mapping[str, Any],
    *,
    consumed_transport_pO2_bar: float | None,
    kernel_warnings: tuple[str, ...] | str = (),
    backend_vp: Mapping[str, Any],
    backend_sources: Mapping[str, Any],
) -> dict[str, Any]:
    """Publish one accepted VAPOR_PRESSURE result to equilibrium state."""
    diagnostic = dict(diagnostic)
    if kernel_warnings:
        additions = (
            (kernel_warnings,)
            if isinstance(kernel_warnings, str)
            else tuple(kernel_warnings)
        )
        existing = diagnostic.get('kernel_vapor_pressure_warnings')
        if not isinstance(existing, list):
            existing = [existing] if existing is not None else []
        existing.extend(additions)
        diagnostic['kernel_vapor_pressure_warnings'] = existing
    backend_vp = dict(backend_vp)
    backend_sources = dict(backend_sources)
    diagnostic['backend_vapor_pressures_source'] = dict(backend_sources)
    diagnostic['backend_vapor_pressures_Pa'] = dict(backend_vp)

    kernel_vp = diagnostic.get('vapor_pressures_Pa') or {}
    if kernel_vp or (
        diagnostic.get('status') == 'ok'
        and 'vapor_pressures_Pa' in diagnostic
    ):
        kernel_source = PyrolysisSimulator._kernel_vapor_pressure_source(
            diagnostic
        )
        kernel_sources = diagnostic.get('vapor_pressures_source')
        if not isinstance(kernel_sources, Mapping):
            kernel_sources = {}
        merged_vp = dict(kernel_vp)
        merged_sources = {
            str(species): str(
                kernel_sources.get(species)
                or kernel_sources.get(str(species))
                or kernel_source
            )
            for species in merged_vp
        }
        thermoengine_confirmed = []
        for species, kernel_value in kernel_vp.items():
            if backend_sources.get(species) != 'thermoengine':
                continue
            if species not in backend_vp:
                continue
            if not PyrolysisSimulator._vapor_pressure_values_agree(
                backend_vp[species], kernel_value
            ):
                continue
            merged_sources[str(species)] = 'thermoengine'
            thermoengine_confirmed.append(str(species))
        result.vapor_pressures_Pa = merged_vp
        result.vapor_pressures_source = merged_sources
        diagnostic['vapor_pressures_source'] = dict(merged_sources)
        diagnostic['thermoengine_vapor_pressures_confirmed'] = tuple(
            sorted(thermoengine_confirmed)
        )

    high_t_activity = diagnostic.get('high_t_melt_activity') or {}
    host._last_high_t_melt_activity = dict(high_t_activity)
    parent_activities = high_t_activity.get('selected_parent_activities')
    kernel_activities = parent_activities or diagnostic.get('activities') or {}
    if kernel_activities:
        result.activity_coefficients = dict(kernel_activities)
        if parent_activities:
            result.diagnostics = {
                **(getattr(result, 'diagnostics', {}) or {}),
                'activities_provider': high_t_activity[
                    'selected_parent_activities_provider'
                ],
                'activity_provenance': high_t_activity[
                    'selected_parent_activity_provenance'
                ],
                'activities_standard_state': high_t_activity[
                    'selected_parent_activities_standard_state'
                ],
            }
    host._last_vapor_pressures_source = dict(
        getattr(result, 'vapor_pressures_source', {}) or {}
    )
    co2_diagnostic = getattr(
        host, '_headspace_co2_dissociation_diagnostic', {}
    )
    if co2_diagnostic:
        diagnostic['co2_dissociation'] = dict(co2_diagnostic)
    # The d-401 stamp moves with this accepted publication.
    remember_evaluated_transport_pO2(
        host,
        pressure_vapour_evaluation_consumed(
            diagnostic,
            dispatch_pO2_bar=consumed_transport_pO2_bar,
        ),
    )
    host._last_vapor_pressure_diagnostic = diagnostic
    note_high_t_fallback = getattr(
        host, '_note_high_t_melt_activity_fallback', None
    )
    if callable(note_high_t_fallback):
        note_high_t_fallback(
            diagnostic.get('high_t_melt_activity'),
            diagnostic.get('vapor_pressure_numerator_provenance'),
        )
    return diagnostic


class PyrolysisSimulator(EquilibriumMixin, EvaporationMixin, ExtractionMixin):
    """
    Hour-by-hour simulator for the Oxygen Shuttle process.

    This is the main simulation engine.  It manages:
    - Melt state evolution (composition, temperature)
    - Evaporation kinetics (Hertz-Knudsen with stirring)
    - Condensation routing (8-stage train)
    - Overhead gas dynamics and turbine control
    - Energy tracking
    - Campaign progression and endpoint detection
    - Decision points (Path A/B, Branch One/Two)

    Usage:
        sim = PyrolysisSimulator(backend, setpoints, feedstocks)
        sim.load_batch('lunar_mare_low_ti', mass_kg=1000)
        sim.start_campaign(CampaignPhase.C0)
        while not sim.is_complete():
            snapshot = sim.step()
            # ... update UI with snapshot ...
            if sim.pending_decision:
                decision = sim.pending_decision
                sim.apply_decision(decision.decision_type, chosen_option)
    """

    def __init__(
        self,
        melt_backend,
        setpoints: dict,
        feedstocks: dict,
        vapor_pressures: dict,
        *,
        materials: dict | None = None,
        allow_lab_geometry_temperature_profiles: bool = False,
    ):
        """
        Args:
            melt_backend: A MeltBackend instance (AlphaMELTS,
                          internal-analytical, etc.)
                          for thermodynamic equilibrium calculations.
            setpoints:    Campaign parameters loaded from setpoints.yaml.
                          May contain a top-level ``chemistry_kernel``
                          block whose ``allow_fallback_vapor`` flag
                          permits an explicitly registered vapor-pressure
                          fallback. Builtin Antoine/Ellingham is the
                          default pressure provider; VapoRock is diagnostic-only;
                          the flag defaults to ``False`` (loud
                          :class:`ProviderUnavailableError` instead of
                          silent fallback).
            feedstocks:   Feedstock compositions from feedstocks.yaml.
            vapor_pressures: Antoine parameters from vapor_pressures.yaml.
            materials: Material surface/liner data from materials.yaml.
        """
        self.backend = melt_backend
        self._last_backend_error = ''
        # Per-call outcome of EquilibriumResult evaluations
        # ('ok' / 'not_converged' / 'out_of_domain' / 'unavailable').
        # The latest value is a UI diagnostic; the history lets batch
        # evaluation classify a candidate that hit a real backend domain edge.
        self._last_backend_status = 'ok'
        self._backend_status_history: list[str] = []
        self._feedstock_fe_redox_split_unknown = False
        self._last_backend_diagnostics: Dict[str, Any] = {}
        self._last_out_of_domain_diagnostics: Dict[str, Any] = {}
        self._engine_commissioning_steps: list[dict[str, Any]] = []
        self._sulfur_saturation_steps: list[dict[str, Any]] = []
        self._last_vapor_pressures_source: dict[str, str] = {}
        self._backend_failed = False
        self._stage0_carbon_cleanup_specs: list[dict] = []
        self._stage0_carbon_allocation_notices: list[dict] = []
        self._stage0_carbonate_decomposition_specs: list[dict] = []
        self._stage0_perchlorate_cleanup_specs: list[dict] = []
        self._stage0_foulant_diagnostics: list[dict] = []
        self._foulant_diagnostics_enabled: bool = True
        # SULFUR_SATURATION_GATE intent (PySulfSat). Lazy-probe: when
        # the optional [sulfur] extra is absent, the gate stays
        # un-initialised and ``is_available()`` returns False, which
        # causes the Stage 0 + post-equilibrium hooks below to record
        # an 'unavailable' result and fall back to builtin partitioning.
        # The gate itself never emits a LedgerTransition (binding spec
        # §4 — it is a diagnostic gate, not a writer).
        self._sulfsat_gate = SulfSatGate()
        self._sulfsat_gate.initialize({})
        # Latest SulfurSaturationResult captured by either the Stage 0
        # hook (``_record_stage0_sulfsat_result``) or the post-equilibrium
        # hook in ``_get_equilibrium``. Available to the UI / diagnostics
        # without forcing a recompute. None until the first call.
        self._last_sulfur_saturation_result: SulfurSaturationResult | None = None
        self.setpoints = copy.deepcopy(setpoints)
        self.feedstocks = copy.deepcopy(feedstocks)
        from simulator.vapour_rail.catalog import compile_vapour_rail_catalog

        retained_catalog_payload = getattr(
            vapor_pressures, "catalog_payload", None
        )
        self.vapor_pressure_catalog_data = copy.deepcopy(
            retained_catalog_payload
            if retained_catalog_payload is not None
            else vapor_pressures
        )
        # VR-6/VR-11: compile request rules with the U0 manifest. Evaporation
        # consumes VapourBatch for channel/refusal/set authority; the typed
        # pre-RG seam supplies equilibrium-backend effective pressure values
        # until t-499's activity-corrected catalog evaluator lands.
        self.vapour_rail_catalog = (
            compile_vapour_rail_catalog(self.vapor_pressure_catalog_data)
            if self.vapor_pressure_catalog_data.get("schema_version") == 2
            else None
        )
        self.vapor_pressures = (
            self.vapour_rail_catalog.legacy_view()
            if self.vapour_rail_catalog is not None
            else copy.deepcopy(dict(vapor_pressures))
        )
        self.materials = copy.deepcopy(materials) if materials is not None else None
        self.lab_geometry = parse_lab_geometry(
            self.setpoints.get("lab_geometry"),
            allow_temperature_profiles=allow_lab_geometry_temperature_profiles,
        )
        self._base_species_formula_registry = self._load_species_formula_registry()
        self.species_formula_registry = dict(self._base_species_formula_registry)
        self.atom_ledger = self._new_atom_ledger()
        self.cost_ledger = CostLedger(
            import_context=CostImportContext.from_config(
                self.setpoints.get('cost_model')
            )
        )

        # --- Chemistry-engine kernel ---
        # Per F-B6 (Cluster B cleanup): the kernel facade is built lazily
        # by :meth:`_seed_atom_ledger` (triggered from :meth:`load_batch`).
        # Constructing it at __init__ time against an empty ledger was a
        # wasted build whose shadow trace baseline did not match the one
        # the post-load_batch kernel started with (only _seed_atom_ledger
        # called ``clear_shadow_trace``).  The provider registry IS
        # lifetime-scoped and stays here -- it persists across batches
        # and is reused by every kernel rebuild.
        #
        # Any dispatch attempt before ``load_batch`` raises (see
        # :meth:`_require_chem_kernel`).
        self._chem_registry: ProviderRegistry = ProviderRegistry()
        self._chem_kernel: Optional[ChemistryKernel] = None
        # VAPOR_PRESSURE authority is builtin Antoine/Ellingham.
        # VapoRock is retained as a diagnostic shadow only; it must not
        # provide the pressure dict consumed by evaporation.
        kernel_config = normalize_chemistry_kernel_config(
            setpoints.get('chemistry_kernel', {}) or {}
        )
        self._liquid_fraction_provider = kernel_config.get(
            'liquid_fraction_provider', DEFAULT_LIQUID_FRACTION_PROVIDER,
        )
        self.oxygen_sink_channel_mode = normalize_oxygen_sink_channel_mode(
            kernel_config.get(OXYGEN_SINK_CHANNEL_MODE_KEY)
        )
        # Codex challenge pre-0.5.1 P2 (2026-05-27): a plain ``bool(...)``
        # coerces the strings ``"false"``, ``"no"``, ``"0"`` to True
        # (any non-empty string is truthy in Python). Setpoints come
        # from YAML which preserves intended bool types, but a
        # programmatic setpoints patch or a hand-typed
        # config can easily pass a string here -- silently opting the
        # run into fallback mode against operator intent. Explicit
        # string-aware coercion: known false-y strings are False; bool
        # values pass through; anything else falls back to ``bool(...)``
        # for backward compat with int/list/dict overrides.
        _fallback_raw = kernel_config.get('allow_fallback_vapor', False)
        if isinstance(_fallback_raw, str):
            self._allow_fallback_vapor: bool = (
                _fallback_raw.strip().lower()
                not in {'', 'false', '0', 'no', 'off', 'none'}
            )
        else:
            self._allow_fallback_vapor: bool = bool(_fallback_raw)
        # F-A4: counter for CONDENSATION_ROUTE (and other) dispatches
        # where the kernel returned ``transition is None``.  A replay
        # tool sees how many no-op dispatches happened without polluting
        # the planner's shadow trace.  Reset by ``_seed_atom_ledger``.
        self._chem_no_op_dispatch_count: int = 0
        # Parity flag from the VAPOR_PRESSURE flip in
        # \goal BUILTIN-ENGINE-EXTRACTION (#7). The shadow comparator
        # that validated builtin-vs-kernel parity across a full smoke run
        # was removed at flip time (the kernel IS the new authoritative
        # source — comparing against itself is moot). The flag stays True
        # as a permanent documentation marker that the flip has landed
        # and subsequent intent flips can rely on the kernel path here.
        self._kernel_vapor_pressure_parity: Dict[str, Any] = {
            'clean': True,
            'first_discrepancy': None,
        }
        self._overhead_headspace_config = (
            self._resolve_overhead_headspace_config()
        )
        self._overhead_condenser_geometry_config = (
            self._resolve_condenser_geometry_config()
        )
        self._freeze_gate_config = self._resolve_freeze_gate_config()
        self._freeze_gate_liquid_fraction_cache: Optional[Dict[str, Any]] = None
        self._freeze_gate_last_good_curve = None
        self._freeze_gate_held_curve_record = None
        self._freeze_gate_liquid_fraction_curve_memo: Dict[
            tuple,
            Dict[str, Any],
        ] = {}
        self._freeze_gate_curve_in_progress: bool = False
        self._last_freeze_gate_diagnostic: Dict[str, Any] = {}
        self._last_melt_redox_liquidus_gate_diagnostic: Dict[str, Any] = {}
        self._last_melt_redox_liquid_fraction_diagnostic: Dict[str, Any] = {}
        self._melt_redox_liquidus_gate_fallback_diagnostics: deque[
            Dict[str, Any]
        ] = deque(maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN)
        self._melt_redox_liquidus_gate_fallback_hourly: deque[
            Dict[str, Any]
        ] = deque(maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN)
        self._melt_redox_liquidus_gate_fallback_count = 0
        self._degraded_path_engagement: Dict[str, Dict[str, Any]] = {}
        self._last_metal_phase_stratification_diagnostic: Dict[str, Any] = {}
        # Identity-only carry copied from committed pool accounts before their
        # temporary legacy-physics restore. It never owns or mutates mass.
        self._metal_phase_stratification_prior_pools_mol: Dict[str, Any] = {}
        self._melt_redox_gate_authority_this_tick: object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        )
        self._melt_redox_gate_authority_tick_hour: int | None = None
        self._melt_redox_gate_authority_tick_verdict_identity = None
        self._liquid_feo_resolved_curve_replay_key: bytes | None = None
        self._liquid_feo_resolved_curve_redox_state: RedoxState | None = None
        self._poisoned_hour: PoisonedHourState | None = None
        self._last_overhead_gas_equilibrium: Dict[str, Any] = {}
        self._last_vapor_pressure_diagnostic: Dict[str, Any] = {}
        # Transport pO2 the latest vapour evaluation consumed. The
        # snapshot reservoir is refreshed after the bleed and is not
        # this value (d-401).
        self._evaluated_transport_pO2_bar: float | None = None
        self._evaluated_transport_pO2_recorded: bool = False
        self._last_evaporation_flux_diagnostic: Dict[str, Any] = {}
        self._last_partial_melt_offgassing_diagnostic: Dict[str, Any] = {}
        # b-149 silent-zero class: typed zero_because notes (diagnostic only).
        self._silent_zero_notes: list = []
        # VR-11 instrumentation: exact-key batch + flux overlay report.
        self._last_vapour_batch: Any = None
        self._last_vapour_batch_report: Dict[str, Any] | None = None
        self._last_vapour_batch_flux_overlay: Dict[str, Any] = {}
        self._last_vapour_batch_resolve_error: Dict[str, Any] = {}
        self._last_imcc_activity_shadow: Dict[str, Any] = {}
        # t-568 diagnostic capture is default-off. A diagnostic harness may
        # opt in and supply reviewed TierAEngineInput objects by component.
        self._melt_activity_shadow_enabled: bool = False
        self._melt_activity_engine_inputs: Dict[str, Any] = {}
        imcc_activity_shadow = self.setpoints.get("imcc_activity_shadow", False)
        if not isinstance(imcc_activity_shadow, bool):
            raise ValueError("imcc_activity_shadow must be bool")
        self._imcc_activity_shadow_enabled: bool = imcc_activity_shadow
        self._high_t_melt_activity = normalize_high_t_melt_activity(
            self.setpoints.get("high_t_melt_activity", "openimcc")
        )
        self._last_high_t_melt_activity: Dict[str, Any] = {}
        self._high_t_melt_activity_fallback_steps: list[Dict[str, Any]] = []
        self._high_t_melt_activity_table_fallback_ticks: Dict[int, set[str]] = {}
        self._last_extraction_completeness_diagnostic: Dict[str, Any] = {}
        self._last_target_inventory_diagnostic: Dict[str, Any] = {}
        self._target_inventory_by_hour: list[Dict[str, Any]] = []
        self._target_inventory_depletion_hour: int | str | None = None
        self._stage0_bakeout_reserved_carbon_kg = 0.0
        self._subsolidus_committed_kg_hr_by_species: Dict[str, float] = {}
        self._subsolidus_pending_release = None
        self._subsolidus_handed_off = False
        self._last_subsolidus_bakeout: Dict[str, Any] = {}
        self._subsolidus_bakeout_by_hour: list[Dict[str, Any]] = []
        self._pending_c0_forecast_adjustment_notices: list[
            Dict[str, Any]
        ] = []
        self._last_overlap_evaporation_diagnostic: Dict[str, Any] = {}
        self._feedstock_recovered_reagent_kg_by_species: Dict[str, float] = {}
        self._non_feedstock_reagent_element_kg_by_account: Dict[
            str, Dict[str, float]
        ] = {}
        self._redox_source_terms_this_hr: Dict[str, float] = {}
        self._redox_source_notices_this_hr: list[Dict[str, Any]] = []
        self._redox_source_context_this_hr: Dict[str, Any] = {}
        self._redox_source_delta_ln_this_hr = 0.0
        self._pt0_determinism_store: Any | None = None
        self._last_reduced_real_cache_state: str | None = None
        self._rump_expectation_warnings: list[str] = []
        # Shuttle-physics-gate refusals: the post-V1c JANAF Ellingham +
        # S1b shuttle T-acceptance gate refuses K→FeO at any practical
        # melt T and Na→FeO above the 1181.5 °C crossover.  When the
        # engine returns ``status='refused'`` the extraction caller
        # records the structured diagnostic here so the recipe's
        # silent no-op cannot mask an invalid operating regime.
        # Autoreview r3 P2 (2026-05-27): the prior code treated any
        # transition-less kernel result the same -- benign skip and
        # thermodynamic refusal were indistinguishable.
        self._last_shuttle_refusal_diagnostic: Dict[str, Any] = {}
        self._shuttle_refusal_history: list[Dict[str, Any]] = []
        self._last_c4_refusal_diagnostic: Dict[str, Any] = {}
        self._c4_campaign_refused = False
        self._last_c6_refusal_diagnostic: Dict[str, Any] = {}
        self._c6_campaign_refused = False
        self._last_c3_na_hold_adjustment: Dict[str, Any] = {}

        # --- Current state ---
        self.melt = MeltState()
        self.inventory = ProcessInventory()
        self.train = CondensationTrain.create_default(self.setpoints)
        self.overhead = OverheadGas()
        self._melt_headspace_composition_mbar: Dict[str, float] = {}

        # --- Batch record ---
        self.record = BatchRecord()
        self.energy_electrical_plus_evaporation_cumulative_kWh = 0.0
        self.energy_cumulative_breakdown_kWh: Dict[str, float] = {}
        self.oxygen_cumulative_kg = 0.0
        self._last_condensed_by_stage_species_delta: Dict[
            Tuple[int, str], float] = {}
        self._stage_collection_kg_by_source: Dict[
            Tuple[str, int, str], float
        ] = {}
        self._stage_routed_metal_ledger_kg: Dict[
            Tuple[str, int], float
        ] = {}
        self._last_wall_deposit_by_segment_species_delta: Dict[
            Tuple[str, str], float] = {}
        self._last_impurity_delta: Dict[Tuple[int, str], float] = {}
        self._last_native_fe_partition_diagnostic: Dict[str, Any] = {}
        self._last_native_fe_saturation_event: Dict[str, Any] = {}
        self._native_fe_vapor_residual_capacity_mol_this_hr: float | None = None

        # --- Gas train feedback state ---
        self.O2_vented_cumulative_kg = 0.0      # Total O₂ vented to vacuum
        self.O2_stored_cumulative_kg = 0.0      # Total O₂ in accumulator
        self._mre_anode_O2_kg_this_hr = 0.0
        self._o2_bubbler_injected_kg = 0.0
        self._o2_bubbler_absorbed_kg = 0.0
        self._o2_bubbler_passthrough_kg = 0.0
        self._o2_bubbler_vented_kg = 0.0
        self._o2_bubbler_overhead_passthrough_pending_kg = 0.0
        self._o2_bubbler_external_o2_in_overhead_mol = 0.0
        self._o2_bubbler_injected_cumulative_kg = 0.0
        self._o2_bubbler_absorbed_cumulative_kg = 0.0
        self._o2_bubbler_passthrough_cumulative_kg = 0.0
        self._o2_bubbler_vented_cumulative_kg = 0.0
        self._last_o2_bubbler_diagnostic: Dict[str, Any] = {
            'status': 'ok',
            'reason': 'not_run',
        }
        self._last_nominal_ramp = 0.0           # Campaign ramp before throttle
        self._last_actual_ramp = 0.0            # Ramp after throttle applied
        self._last_throttle_reason = ''         # Why ramp was throttled

        # --- Alkali shuttle state (C3) ---                      [THERMO-5]
        # The shuttle uses recovered Na/K (from C2A evaporation + additives)
        # as a thermochemical reductant.  Each inject-bakeout cycle:
        #   Inject:  2K(g) + FeO(melt) → K₂O(melt) + Fe(l)
        #   Bakeout: K₂O(melt) → 2K(g) + ½O₂(g)
        #   Net:     FeO → Fe + ½O₂   (K recycled)
        self.shuttle_K_inventory_kg = 0.0       # K available for injection
        self.shuttle_Na_inventory_kg = 0.0      # Na available for injection
        self.shuttle_cycle_K = 0                # Current K inject-bakeout cycle
        self.shuttle_cycle_Na = 0               # Current Na inject-bakeout cycle
        self._shuttle_injected_this_hr = 0.0    # For snapshot
        self._shuttle_reduced_this_hr = 0.0     # Oxide reduced this hour
        self._shuttle_metal_this_hr = 0.0       # Metal produced this hour
        self._shuttle_phase = ''                # 'inject' or 'bakeout'

        # --- Mg thermite state (C6) ---                         [THERMO-7]
        # Mg thermite reduction of Al₂O₃:
        #   3Mg(l) + Al₂O₃(melt) → 3MgO(slag) + 2Al(l)
        # Back-reduction cascade (if Si present):
        #   4Al(l) + 3SiO₂(melt) → 2Al₂O₃ + 3Si(l)
        self.thermite_Mg_inventory_kg = 0.0     # Mg available from additives
        self._activated_additive_reagents = set()
        self._thermite_Al2O3_reduced_this_hr = 0.0
        self._thermite_Al_produced_this_hr = 0.0
        self._thermite_Mg_consumed_this_hr = 0.0

        # --- MRE electrolysis state (C5 / MRE_BASELINE) ---
        self._mre_metals_this_hr: Dict[str, float] = {}
        self._mre_voltage_V = 0.0
        self._mre_current_A = 0.0
        self._mre_effective_current_A = 0.0
        self._mre_energy_this_hr = 0.0
        self._mre_decomposition_voltage_status_by_oxide: Dict[str, str] = {}
        self._mre_uncertified_yield: Dict[str, Any] = {}
        self._mre_ellingham_ladder_diagnostic: Dict[str, Any] = {}
        self._mre_effective_voltage_margin_V_by_oxide: Dict[str, float] = {}
        self._mre_effective_voltage_margin_temperature_C: float | None = None
        self._mre_voltage_step_idx = 0
        self._mre_hold_hours = 0
        self._mre_rung_ever_effective = False
        self._mre_voltage_sequence: list = []

        # --- User-configurable parameters ---
        self.c4_max_temp_C = 1670.0             # Max T for C4 Mg pyrolysis

        # --- Campaign manager ---
        from simulator.campaigns import CampaignManager
        self.campaign_mgr = CampaignManager(setpoints)
        self.campaign_mgr.apply_collection_route(self.melt, self.train)

        # --- Subsystem models (lazy imports to avoid circular deps) ---
        self._condensation_model = None
        self._overhead_model = None
        self._energy_tracker = None
        self._electrolysis_model = None
        self._equipment = None

        # --- Decision state ---
        self.pending_decision: Optional[DecisionPoint] = None
        self.paused_for_decision = False

        # --- Campaign summary tracking (for stage completion snapshots) ---
        self._campaign_start_hour = 0
        self._campaign_start_mass = 0.0
        self._campaign_start_composition: Dict[str, float] = {}
        self._campaign_start_condensation: Dict[str, float] = {}
        self._campaign_start_electrical_plus_evaporation_energy = 0.0
        self._campaign_start_O2 = 0.0
        self._c0_start_train_alkali_kg = 0.0
        self._last_campaign_summary: Optional[dict] = None

    # ------------------------------------------------------------------
    # PT-0 reduced-real determinism proof hook
    # ------------------------------------------------------------------

    def configure_pt0_determinism_store(self, store: Any | None) -> None:
        self._pt0_determinism_store = store

    def _pt0_store(self) -> Any | None:
        return getattr(self, "_pt0_determinism_store", None)

    # ------------------------------------------------------------------
    # Lazy-loaded subsystem models
    # ------------------------------------------------------------------

    @property
    def condensation_model(self):
        self.campaign_mgr.apply_collection_route(self.melt, self.train)
        if self._condensation_model is None:
            from simulator.condensation import CondensationModel
            # 0.5.4.1 review-cluster-C (P2 #1, 2026-05-28):
            # build the CondensationModel first, then apply the
            # setpoints YAML overrides ONTO THE INSTANCE rather
            # than the module-level fallback dict. This isolates
            # multi-tenant sims so a per-SID web session or a
            # per-run runner can use distinct setpoints without
            # cross-contamination. Replaces the prior
            # ``apply_setpoints_condensation_temperature_overrides``
            # module-mutation call.
            self._condensation_model = CondensationModel(
                self.train,
                vapor_pressure_data=self.vapor_pressure_catalog_data,
                wall_temperature_C=self.overhead_model.pipe_temperature_C,
                materials=self.materials,
                species_formula_registry=self.species_formula_registry,
            )
            self._condensation_model.apply_setpoints_overrides(
                self.setpoints
            )
            if self.lab_geometry is not None:
                self._condensation_model.configure_lab_geometry(
                    self.lab_geometry
                )
        # Include all retained vapor, including parcels absent from fresh flux.
        self._condensation_model.retained_vapor_mol = dict(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas'))
        self._condensation_model.retained_supply_projection = copy.deepcopy(
            self.atom_ledger.last_physical_mol_projection)
        return self._condensation_model

    @property
    def overhead_model(self):
        if self._overhead_model is None:
            from simulator.overhead import OverheadGasModel
            self._overhead_model = OverheadGasModel(
                self._overhead_headspace_config,
                condenser_geometry_config=self._overhead_condenser_geometry_config,
                degraded_path_engagement_recorder=(
                    self._record_degraded_path_engagement
                ),
                species_formula_registry=getattr(
                    self, "species_formula_registry", {}
                ),
            )
        return self._overhead_model

    @property
    def energy_tracker(self):
        if self._energy_tracker is None:
            from simulator.energy import EnergyTracker
            self._energy_tracker = EnergyTracker()
        return self._energy_tracker

    @property
    def electrolysis_model(self):
        if self._electrolysis_model is None:
            from simulator.electrolysis import ElectrolysisModel
            self._electrolysis_model = ElectrolysisModel()
        return self._electrolysis_model

    # ------------------------------------------------------------------
    # Batch lifecycle
    # ------------------------------------------------------------------

    def load_batch(self, feedstock_key: str, mass_kg: float = 1000.0,
                   additives_kg: Optional[Dict[str, float]] = None):
        """
        Load a batch of regolith into the crucible.

        Converts the feedstock's wt% composition into absolute kg
        and initialises the melt state at room temperature.

        Args:
            feedstock_key:  Key in feedstocks dict (e.g., 'lunar_mare_low_ti')
            mass_kg:        Total mass of regolith loaded (kg)
            additives_kg:   Optional dict of additive masses (e.g., {'Na': 5.0})
        """
        fs = self.feedstocks.get(feedstock_key)
        if fs is None:
            raise ValueError(f"Unknown feedstock: {feedstock_key}")
        assert_feedstock_loadable(feedstock_key, fs)

        if isinstance(mass_kg, bool):
            raise ValueError("batch mass_kg must be finite and > 0")
        mass_value = float(mass_kg)
        if not math.isfinite(mass_value) or mass_value <= 0.0:
            raise ValueError("batch mass_kg must be finite and > 0")

        additives = dict(additives_kg or {})
        for species, raw_kg in additives.items():
            if isinstance(raw_kg, bool):
                raise ValueError(
                    f"additive {species!r} mass must be finite and non-negative"
                )
            additive_kg = float(raw_kg)
            if not math.isfinite(additive_kg) or additive_kg < 0.0:
                raise ValueError(
                    f"additive {species!r} mass must be finite and non-negative"
                )
            additives[species] = additive_kg
        self._validate_feedstock_composition_declarations(fs)
        self._validate_stage0_preload_declarations(fs, mass_value, additives)
        ledger_additives = dict(additives)

        previous_registry = self.species_formula_registry
        previous_carbonate_specs = self._stage0_carbonate_decomposition_specs
        previous_foulant_diagnostics = self._stage0_foulant_diagnostics
        self.species_formula_registry = self._registry_for_feedstock(fs)
        # Must be set before _build_process_inventory so Stage-0 oxidation
        # can look up the Sephton refractory-C partition for this feed.
        self._batch_feedstock_key = str(feedstock_key)
        try:
            inventory = self._build_process_inventory(
                fs, mass_value, feedstock_key=feedstock_key,
            )
        except Exception:
            self.species_formula_registry = previous_registry
            self._stage0_carbonate_decomposition_specs = previous_carbonate_specs
            self._stage0_foulant_diagnostics = previous_foulant_diagnostics
            raise
        self._feedstock_fe_redox_split_unknown = (
            resolve_feedstock_composition(fs).fe_redox_split_unknown
        )

        self._activated_additive_reagents = set()
        self.atom_ledger = self._new_atom_ledger()
        self._freeze_gate_last_good_curve = None
        self._freeze_gate_held_curve_record = None
        self._yield_disposition_ledger_snapshots = {}
        self._feedstock_recovered_reagent_kg_by_species = {}
        self._non_feedstock_reagent_element_kg_by_account = {}
        self.inventory = inventory
        self._vapour_batch_identity = int(
            getattr(self, '_vapour_batch_identity', 0) or 0
        ) + 1
        self._stage0_carbon_cleanup_specs = []
        self._stage0_carbonate_decomposition_specs = []
        self._stage0_perchlorate_cleanup_specs = []
        self._last_char_lance_diagnostic: Dict[str, Any] = {}
        self._last_char_feo_reduction_diagnostic: Dict[str, Any] = {}
        self._last_char_contamination_diagnostic: Dict[str, Any] = {}
        self._last_organics_source: Dict[str, Any] = {}
        required_carbon_kg = self.inventory.carbon_reductant_required_kg
        if (
            required_carbon_kg > 1e-12
            and float(additives.get('C', 0.0)) + 1e-12 < required_carbon_kg
        ):
            raise AccountingError(
                f"{fs.get('label', feedstock_key)} requires "
                f"{required_carbon_kg:.6g} kg C reductant for Stage 0 "
                "carbon cleanup; supply additives_kg={'C': ...}"
            )
        self._apply_stage0_carbon_reductant_reactions(fs, ledger_additives)
        self._apply_stage0_perchlorate_reactions(fs)
        self._seed_atom_ledger(feedstock_key, fs, ledger_additives)
        self._project_cleaned_melt_from_atom_ledger()
        # NOTE: ``_seed_atom_ledger`` now rebuilds ``self._chem_kernel``
        # to point at the freshly created ledger (the STAGE0_PRETREATMENT
        # intent flip needs the kernel up BEFORE the Stage 0 cleanup
        # transitions are recorded -- so the rebuild moved into
        # ``_seed_atom_ledger`` directly after the ``_new_atom_ledger``
        # reset).  Provider registry persists; only the kernel facade
        # is rebuilt per batch.
        self._last_backend_error = ''
        self._last_backend_status = 'ok'
        self._backend_status_history = []
        self._last_backend_diagnostics = {}
        self._last_out_of_domain_diagnostics = {}
        self._engine_commissioning_steps = []
        self._sulfur_saturation_steps = []
        self._backend_failed = False

        self.melt.temperature_C = 25.0
        self.melt.atmosphere = Atmosphere.HARD_VACUUM
        environment = fs.get('environment', {}) or {}
        self.melt.ambient_pressure_mbar = _feedstock_surface_pressure_mbar(fs)
        self.melt.ambient_atmosphere = str(
            fs.get('atmosphere')
            or environment.get('atmosphere')
            or '')
        self.melt.body = feedstock_body(fs)
        self.melt.p_total_mbar = self.melt.ambient_pressure_mbar
        self.melt.pO2_mbar = 0.0
        base_intrinsic_fO2_log = self._compute_intrinsic_melt_fO2()
        self.melt.fO2_log = base_intrinsic_fO2_log
        self.melt.melt_fO2_log = base_intrinsic_fO2_log
        self.melt.campaign = CampaignPhase.IDLE
        self.melt.hour = 0
        self.melt.campaign_hour = 0
        self.melt.update_total_mass()

        # Reset condensation train
        self.train = CondensationTrain.create_default(self.setpoints)
        self.campaign_mgr.apply_collection_route(self.melt, self.train)
        if self._condensation_model is not None:
            self._condensation_model.train = self.train
            self._condensation_model.last_stage3_route_diagnostic = {}
            self._condensation_model.cold_spot_history[:] = [
                item for item in self._condensation_model.cold_spot_history
                if 'stage3_route' not in item]
        self.overhead = OverheadGas()
        self._melt_headspace_composition_mbar = {}
        self._last_overhead_gas_equilibrium = {}
        self._last_vapor_pressure_diagnostic = {}
        self._headspace_co2_dissociation_diagnostic = {}
        self._last_vapour_batch = None
        self._last_vapour_batch_report = None
        self._last_vapour_batch_flux_overlay = {}
        self._last_vapour_batch_resolve_error = {}
        self._vapour_batch_hour_availability = None
        self._last_imcc_activity_shadow = {}
        self._last_high_t_melt_activity = {}
        self._high_t_melt_activity_fallback_steps = []
        self._high_t_melt_activity_table_fallback_ticks = {}
        self._last_target_inventory_diagnostic = {}
        self._target_inventory_by_hour = []
        self._target_inventory_depletion_hour = None
        self._subsolidus_committed_kg_hr_by_species = {}
        self._subsolidus_pending_release = None
        self._subsolidus_handed_off = False
        self._last_subsolidus_bakeout = {}
        self._subsolidus_bakeout_by_hour = []
        self.campaign_mgr.last_c0_exit = None
        self.campaign_mgr.c0_first_melt_backstop = False
        self._last_native_fe_partition_diagnostic = {}
        self._last_native_fe_saturation_event = {}
        self._last_fe_redox_respeciation_diagnostic = {}
        self._last_melt_redox_liquidus_gate_diagnostic = {}
        self._last_melt_redox_liquid_fraction_diagnostic = {}
        self._native_fe_vapor_residual_capacity_mol_this_hr = None
        self._rump_expectation_warnings = []
        self._last_shuttle_refusal_diagnostic = {}
        self._shuttle_refusal_history = []
        self._last_c4_refusal_diagnostic = {}
        self._c4_campaign_refused = False
        self._last_c6_refusal_diagnostic = {}
        self._c6_campaign_refused = False
        self._last_c3_na_hold_adjustment = {}
        self._c3_alkali_credit_drawn_kg_by_species = {}
        self._equipment = None
        self._configure_overhead_headspace()
        self._configure_freeze_gate()
        self._refresh_oxygen_reservoir_without_exchange(
            melt_intrinsic_fO2_log=base_intrinsic_fO2_log,
            reference_T_K=None,
        )

        # Record
        self.record = BatchRecord(
            liquid_fraction_provider=self._liquid_fraction_provider,
            feedstock_key=feedstock_key,
            feedstock_label=fs.get('label', feedstock_key),
            batch_mass_kg=mass_kg,
            additives_kg=additives,
            initial_inventory=self.inventory.copy(),
        )
        self.energy_electrical_plus_evaporation_cumulative_kWh = 0.0
        self.energy_cumulative_breakdown_kWh = {}
        self._energy_tracker = None
        self.oxygen_cumulative_kg = 0.0
        self.O2_vented_cumulative_kg = 0.0
        self.O2_stored_cumulative_kg = 0.0
        self._mre_anode_O2_kg_this_hr = 0.0
        self._o2_bubbler_injected_kg = 0.0
        self._o2_bubbler_absorbed_kg = 0.0
        self._o2_bubbler_passthrough_kg = 0.0
        self._o2_bubbler_vented_kg = 0.0
        self._o2_bubbler_overhead_passthrough_pending_kg = 0.0
        self._o2_bubbler_external_o2_in_overhead_mol = 0.0
        self._o2_bubbler_injected_cumulative_kg = 0.0
        self._o2_bubbler_absorbed_cumulative_kg = 0.0
        self._o2_bubbler_passthrough_cumulative_kg = 0.0
        self._o2_bubbler_vented_cumulative_kg = 0.0
        self._last_o2_bubbler_diagnostic = {
            'status': 'ok',
            'reason': 'not_run',
        }
        self._last_nominal_ramp = 0.0
        self._last_actual_ramp = 0.0
        self._last_throttle_reason = ''

        # Reset shuttle state
        self.shuttle_K_inventory_kg = 0.0
        self.shuttle_Na_inventory_kg = 0.0
        self.shuttle_cycle_K = 0
        # Reset thermite state
        self.thermite_Mg_inventory_kg = 0.0
        self.shuttle_cycle_Na = 0
        self._shuttle_injected_this_hr = 0.0
        self._shuttle_reduced_this_hr = 0.0
        self._shuttle_metal_this_hr = 0.0
        self._shuttle_phase = ''
        self._c7_al_credit_input_kg = 0.0
        self._c7_al_credit_funded = False
        self._last_c7_diagnostic = {}
        self._last_c7_refusal_diagnostic = {}
        self._c7_product_report = {}
        self._c7_aluminothermic_applied = False
        self._c7_ca_shuttle_applied = False
    @staticmethod
    def _load_species_formula_registry() -> dict:
        catalog = Path(__file__).resolve().parents[1] / 'data' / 'species_catalog.yaml'
        from simulator.yaml_cache import load_cached_safe_yaml

        payload = load_cached_safe_yaml(catalog.read_text(encoding='utf-8')) or {}
        # VR-3 collision-only gas IDs close the catalog namespace but remain
        # dormant until manifest request rules land. Do not let those metadata
        # rows perturb the live formula-registry identity or physical outputs.
        payload['species'] = [
            row
            for row in payload.get('species', [])
            if not (
                isinstance(row, Mapping)
                and str(row.get('id', '')).endswith('_gas')
                and row.get('direct_vapour_flux') is False
            )
        ]
        return load_species_formulas(payload)

    def _registry_for_feedstock(self, feedstock: Mapping[str, Any]) -> dict:
        registry = dict(self._base_species_formula_registry)
        for species, entry in self._feedstock_formula_entries(feedstock).items():
            registry[species] = coerce_species_formula(
                species,
                self._expand_feedstock_formula_entry(species, entry, registry),
            )
        return registry

    @staticmethod
    def _feedstock_formula_entries(
        feedstock: Mapping[str, Any]
    ) -> Dict[str, Mapping[str, Any]]:
        entries: Dict[str, Mapping[str, Any]] = {}
        for section_name in (
            'species_formulas',
            'formula_inventory',
            'stage0_formula_inventory',
        ):
            section = feedstock.get(section_name) or {}
            if not isinstance(section, Mapping):
                raise ValueError(f'{section_name} must be a mapping')
            for species, entry in section.items():
                if not isinstance(entry, Mapping):
                    raise ValueError(
                        f'{section_name}.{species} must be a mapping')
                entries[str(species)] = entry
        return entries

    @staticmethod
    def _expand_feedstock_formula_entry(
        species: str,
        entry: Mapping[str, Any],
        registry: Mapping[str, Any],
    ) -> Dict[str, Any]:
        expanded = dict(entry)
        template = (
            expanded.pop('template_formula', None)
            or expanded.pop('template', None)
            or expanded.pop('generic_formula', None)
        )
        has_formula = any(
            key in expanded
            for key in (
                'atoms',
                'elements',
                'formula',
                'atom_mass_fractions',
                'element_mass_fractions',
            )
        )
        if template:
            template_key = str(template)
            template_formula = registry.get(template_key)
            if template_formula is None:
                raise ValueError(
                    f'{species} formula template {template_key!r} is not '
                    'declared in data/species_catalog.yaml'
                )
            if not has_formula:
                expanded['atoms'] = dict(template_formula.elements)
            expanded.setdefault(
                'estimated',
                bool(getattr(template_formula, 'estimated', False)),
            )
            expanded.setdefault(
                'source',
                getattr(template_formula, 'source', ''),
            )
            expanded.setdefault(
                'requires_feedstock_metadata',
                bool(getattr(template_formula, 'requires_feedstock_metadata', False)),
            )
        return expanded

    @staticmethod
    def _positive_species_kg(values: Mapping[str, float]) -> Dict[str, float]:
        return {
            str(species): float(kg)
            for species, kg in values.items()
            if float(kg) > 1e-12
        }

    def _backend_account_policies(self) -> tuple[AccountPolicy, ...]:
        provider = getattr(self.backend, 'ledger_account_policies', None)
        if not callable(provider):
            return ()
        return tuple(provider())

    def _reagent_account_policies(self) -> tuple[AccountPolicy, ...]:
        return (
            AccountPolicy.reservoir(
                FO2_BUFFER_ACCOUNT,
                credit_limit_kg_by_species={OXYGEN_SPECIES: 1e15},
            ),
            AccountPolicy.reservoir(
                'reservoir.reagent.C',
                credit_limit_kg_by_species={'C': 1e15},
            ),
            AccountPolicy.reservoir(
                'reservoir.reagent.Na',
                credit_limit_kg_by_species={'Na': 1e15},
            ),
            AccountPolicy.reservoir(
                'reservoir.reagent.K',
                credit_limit_kg_by_species={'K': 1e15},
            ),
        )

    def _new_atom_ledger(self) -> AtomLedger:
        return AtomLedger(
            registry=self.species_formula_registry,
            account_policies=(
                self._backend_account_policies()
                + self._reagent_account_policies()
            ),
            allowed_accounts=KNOWN_LEDGER_ACCOUNTS,
            allowed_account_prefixes=KNOWN_LEDGER_ACCOUNT_PREFIXES,
        )

    # ------------------------------------------------------------------
    # F-B7: Table-driven builtin provider registration.
    #
    # Each row is ``(import_module, class_name, [intents],
    # needs_vapor_pressures, doc)``.  Mirrors the kernel-authoritative
    # builtin intents wired by ``\goal BUILTIN-ENGINE-EXTRACTION`` (#7);
    # the ordering matches the historical straight-line block so any
    # reviewer diff stays stable.  Adding a builtin engine = one new row
    # here; no changes to ``_build_chemistry_kernel`` itself.
    #
    # VAPOR_PRESSURE stays out of this table only because it needs the
    # simulator-owned vapor_pressures.yaml payload. It is still builtin
    # authoritative; VapoRock is wired separately as a diagnostic
    # shadow. See ``_register_vapor_pressure_pair``. The fourteen providers in
    # this table plus the separately wired builtin vapor-pressure provider are
    # the released builtin registration surface.
    #
    # ``needs_vapor_pressures`` is retained for forward-compatibility
    # in case a future authoritative builtin needs the same
    # simulator-owned data; today no row sets it.  Everything in this
    # table is stateless and consumes per-call inputs via control_inputs.
    # ------------------------------------------------------------------
    _BUILTIN_PROVIDER_REGISTRATIONS: tuple[
        tuple[str, str, tuple[ChemistryIntent, ...], bool, str], ...
    ] = (
        (
            'engines.builtin.evaporation_flux',
            'BuiltinEvaporationFluxProvider',
            (ChemistryIntent.EVAPORATION_FLUX,),
            False,
            'EVAPORATION_FLUX -- Hertz-Knudsen-Langmuir per-species '
            'flux (READ-ONLY).',
        ),
        (
            'engines.builtin.evaporation_transition',
            'BuiltinEvaporationTransitionProvider',
            (ChemistryIntent.EVAPORATION_TRANSITION,),
            False,
            'EVAPORATION_TRANSITION -- AUTHORITATIVE: debits '
            'cleaned_melt, credits overhead_gas + condensation_train.',
        ),
        (
            'engines.builtin.condensation_route',
            'BuiltinCondensationRouteProvider',
            (ChemistryIntent.CONDENSATION_ROUTE,),
            False,
            'CONDENSATION_ROUTE -- AUTHORITATIVE: debits overhead_gas, '
            'credits condensation_train with SiO disproportionation.',
        ),
        (
            'engines.builtin.electrolysis_step',
            'BuiltinElectrolysisStepProvider',
            (ChemistryIntent.ELECTROLYSIS_STEP,),
            False,
            'ELECTROLYSIS_STEP -- AUTHORITATIVE: MRE Nernst/Faraday; '
            'debits cleaned_melt, credits metal_phase + '
            'terminal.oxygen_mre_anode_stored.',
        ),
        (
            'engines.builtin.metallothermic_step',
            'BuiltinMetallothermicStepProvider',
            (ChemistryIntent.METALLOTHERMIC_STEP,),
            False,
            'METALLOTHERMIC_STEP -- AUTHORITATIVE: Na/K shuttle + Mg '
            'thermite (single intent, three reaction families).',
        ),
        (
            'engines.builtin.ca_aluminothermic_step',
            'BuiltinCaAluminothermicStepProvider',
            (ChemistryIntent.CA_ALUMINOTHERMIC_STEP,),
            False,
            'CA_ALUMINOTHERMIC_STEP -- AUTHORITATIVE: optional C7 Ca '
            'aluminothermy + dedicated Ca capture.',
        ),
        (
            'engines.builtin.native_fe_saturation',
            'BuiltinNativeFeSaturationProvider',
            (ChemistryIntent.NATIVE_FE_SATURATION,),
            False,
            'NATIVE_FE_SATURATION -- AUTHORITATIVE: FeO -> Fe + 0.5 O2 '
            'pre-storm native-metal exsolution.',
        ),
        (
            'engines.builtin.native_fe_metallic_tap',
            'BuiltinNativeFeMetallicTapProvider',
            (ChemistryIntent.NATIVE_FE_METALLIC_TAP,),
            False,
            'NATIVE_FE_METALLIC_TAP -- AUTHORITATIVE: partitions existing '
            'process.metal_phase Fe between drain tap and vapor.',
        ),
        (
            'engines.builtin.fe_redox_respeciation',
            'BuiltinFeRedoxRespeciationProvider',
            (ChemistryIntent.FE_REDOX_RESPECIATION,),
            False,
            'FE_REDOX_RESPECIATION -- AUTHORITATIVE: 2FeO + 0.5O2 '
            '<-> Fe2O3 cleaned-melt repartition from scalar Kress91 fO2.',
        ),
        (
            'engines.builtin.stage0_pretreatment',
            'BuiltinStage0PretreatmentProvider',
            (ChemistryIntent.STAGE0_PRETREATMENT,),
            False,
            'STAGE0_PRETREATMENT -- AUTHORITATIVE: volatile/salt/'
            'sulfide/halide cleanup (single intent, four reaction '
            'families).',
        ),
        (
            'engines.builtin.overhead_gas_equilibrium',
            'BuiltinOverheadGasEquilibriumProvider',
            (ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM,),
            False,
            'OVERHEAD_GAS_EQUILIBRIUM -- READ-ONLY: finite headspace '
            'partial pressures from process.overhead_gas.',
        ),
        (
            'engines.builtin.overhead_bleed',
            'BuiltinOverheadBleedProvider',
            (ChemistryIntent.OVERHEAD_BLEED,),
            False,
            'OVERHEAD_BLEED -- AUTHORITATIVE: pure-move routing from '
            'overhead_gas to terminal offgas / melt-offgas O2 bins.',
        ),
        (
            'engines.builtin.oxygen_bubbler',
            'BuiltinOxygenBubblerProvider',
            (ChemistryIntent.OXYGEN_BUBBLER,),
            False,
            'OXYGEN_BUBBLER -- AUTHORITATIVE: unabsorbed bubbler O2 '
            'moves from reservoir.fo2_buffer to process.overhead_gas.',
        ),
        (
            'engines.builtin.oxygen_reservoir_exchange',
            'BuiltinOxygenReservoirExchangeProvider',
            (ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,),
            False,
            'OXYGEN_RESERVOIR_EXCHANGE -- AUTHORITATIVE: pure O2 move '
            'between reservoir.fo2_buffer and process.overhead_gas.',
        ),
        (
            'engines.builtin.backend_equilibrium',
            'BuiltinBackendEquilibriumProvider',
            (ChemistryIntent.BACKEND_EQUILIBRIUM,),
            False,
            'BACKEND_EQUILIBRIUM -- AUTHORITATIVE: validates existing '
            'backend LedgerTransition objects before kernel commit.',
        ),
    )

    def _build_chemistry_kernel(self) -> ChemistryKernel:
        """Construct the kernel pointing at the current ledger + registry.

        Rebuilt on every ``load_batch`` because the simulator re-creates
        ``self.atom_ledger`` per batch (the species-formula registry can
        also change with feedstock). The provider registry persists for
        the lifetime of the simulator; only the kernel facade is rebuilt.

        F-B7 (Cluster B): replaces the prior 7-call straight-line
        ``register_idempotent`` block with the
        :data:`_BUILTIN_PROVIDER_REGISTRATIONS` table.  Same provider
        set, same registration order, same authority -- the table is
        the single source of truth so a new builtin engine adds one
        row instead of a new ``register_idempotent`` call.

        Each ``register_idempotent`` invocation is a no-op on subsequent
        batches once the simulator has registered the provider for the
        intent (the registry persists; only the kernel facade is rebuilt
        per batch).  Conflicting authoritative registrations for an
        intent still raise -- idempotence covers "same provider, same
        authority", never silent provider swaps.
        """

        # Lazy imports break the package-init cycle (see header comment
        # on the chemistry-kernel imports above): doing the imports
        # inside the loop keeps the registration table the single
        # source of truth for which builtins exist.
        import importlib

        for (
            module_path,
            class_name,
            intents,
            needs_vapor_pressures,
            _doc,
        ) in self._BUILTIN_PROVIDER_REGISTRATIONS:
            provider_cls = getattr(
                importlib.import_module(module_path), class_name)
            if class_name == 'BuiltinCondensationRouteProvider':
                provider = provider_cls(
                    wall_deposit_accounts=(
                        self._condensation_route_wall_deposit_accounts()
                    )
                )
            else:
                provider = (
                    provider_cls(self.vapor_pressures)
                    if needs_vapor_pressures
                    else provider_cls()
                )
            self._chem_registry.register_idempotent(provider, list(intents))

        # VAPOR_PRESSURE is wired separately from the builtin-registration
        # loop because it needs simulator-owned vapor_pressures.yaml and
        # a VapoRock diagnostic shadow.
        self._register_vapor_pressure_pair()

        # Register the AlphaMELTS diagnostic provider when the active
        # backend is an AlphaMELTSBackend (\goal ALPHAMELTS-DIAGNOSTIC-GATE,
        # #8). The provider wraps the today-hook adapter; if the user has
        # selected a different backend (internal-analytical / FactSAGE /
        # MAGEMin / VapoRock)
        # nothing is registered for SILICATE_LIQUIDUS / SILICATE_EQUILIBRIUM
        # and the kernel raises ProviderUnavailableError for those intents
        # -- the equilibrium call site at simulator/equilibrium.py guards
        # the dispatch on registry membership.
        self._register_alphamelts_provider_if_available()
        # Register the MAGEMin SHADOW provider for the same two intents
        # (\goal MAGEMIN-SHADOW-PARITY, #9).  Only registered when an
        # authoritative provider already exists for the intent -- the
        # registry's shadow slot is fine without authority, but a shadow
        # with no authoritative counterpart can never run (the planner
        # raises ProviderUnavailableError on dispatch), so we save the
        # work and avoid a misleading "shadow registered" surface in
        # the trace.
        self._register_magemin_shadow_if_available()

        # Goal #10 and FG4: thread per-intent fallback opt-ins into the
        # kernel. VAPOR_PRESSURE fallback stays config-gated; the freeze
        # gate's scalar liquid-fraction intent opts into its explicit
        # MAGEMin fallback slot because that intent exists only to answer
        # the gate's narrow liquid_fraction(T) question.
        allow_fallback = {ChemistryIntent.GATE_LIQUID_FRACTION}
        if self._allow_fallback_vapor:
            allow_fallback.add(ChemistryIntent.VAPOR_PRESSURE)
        allow_fallback_intents: frozenset[ChemistryIntent] = frozenset(
            allow_fallback
        )

        return ChemistryKernel(
            ledger=self.atom_ledger,
            registry=self._chem_registry,
            species_formula_registry=self.species_formula_registry,
            allow_fallback_intents=allow_fallback_intents,
            oxygen_sink_channel_mode=self.oxygen_sink_channel_mode,
        )

    def _condensation_route_wall_deposit_accounts(self) -> tuple[str, ...]:
        if self.lab_geometry is None:
            return ()
        return self.lab_geometry.wall_deposit_accounts

    def _register_vapor_pressure_pair(self) -> None:
        """Wire builtin-authoritative VAPOR_PRESSURE plus VapoRock shadow.

        Builtin Antoine/Ellingham owns the pressure surface consumed by
        evaporation. VapoRock runs as a diagnostic shadow when available
        and may return non-authoritative/empty diagnostics without
        blocking the authoritative builtin result.

        Both registrations are idempotent: ``_build_chemistry_kernel``
        is rebuilt per batch but the registry persists for the lifetime
        of the simulator, so the second batch's call is a no-op.  A
        conflicting registration (e.g. a different VapoRock build
        registered under the same provider_id) raises -- silent swaps
        are forbidden, matching the rest of the kernel posture.
        """

        from engines.builtin.vapor_pressure import (
            BuiltinVaporPressureProvider,
        )
        from engines.vaporock import VapoRockProvider

        builtin_provider = self._chem_registry.authoritative_for(
            ChemistryIntent.VAPOR_PRESSURE
        )
        if not isinstance(builtin_provider, BuiltinVaporPressureProvider):
            builtin_provider = BuiltinVaporPressureProvider(
                self.vapor_pressure_catalog_data
            )
            self._chem_registry.register_idempotent(
                builtin_provider,
                [ChemistryIntent.VAPOR_PRESSURE],
            )

        # VapoRockProvider accepts the same payload for wiring
        # compatibility. Its full-speciation diagnostic is not filtered;
        # the builtin result remains the authoritative pressure dict
        # even when VapoRock reports non_authoritative or empty diagnostics.
        if not any(
            isinstance(provider, VapoRockProvider)
            for provider in self._chem_registry.shadows_for(
                ChemistryIntent.VAPOR_PRESSURE
            )
        ):
            vaporock_provider = VapoRockProvider(
                vapor_pressure_data=self.vapor_pressures,
            )
            self._chem_registry.register_idempotent(
                vaporock_provider,
                [ChemistryIntent.VAPOR_PRESSURE],
                shadow=True,
            )

    def build_vapour_batch(
        self,
        *,
        temperature_K: float | None = None,
        process_phase: str | None = None,
        stage: str | None = None,
        total_pressure_Pa: float | None = None,
        fO2_bar: float | None = None,
        source_reaction_activities: Mapping[str, float] | None = None,
        source_reaction_activity_provider: str | None = None,
        source_reaction_activity_evidence_refs: Mapping[str, str] | None = None,
        source_reaction_activity_standard_states: Mapping[str, Any] | None = None,
        source_reaction_activity_provenance: Mapping[
            str, Mapping[str, Any]
        ] | None = None,
        source_reaction_fO2_bar: float | None = None,
        source_reaction_fO2_log10: float | None = None,
        source_reaction_activity_pressure_bar: float | None = None,
        source_reaction_redox_model_id: str | None = None,
        source_reaction_composition_wt_pct: Mapping[str, float] | None = None,
        melt_activity_shadow_enabled: bool = False,
        melt_activity_engine_inputs: Mapping[str, Any] | None = None,
        provider_candidates_by_species: dict | None = None,
        flux_activation_context: FluxActivationContext | None = None,
        liquid_feo_domain: Any = None,
    ):
        """Exact-key vapour batch via VR-6 request builder + refusal closure.

        VR-11: evaporation consumes this surface for channel refusal,
        eligibility, and active-set authority. Before RG-1, effective pressure
        values cross the named flux seam outside catalog/request state; the
        catalog activity correction is now available; the value handoff still
        migrates only in owner-gated VR-13/RG-1.
        Request keys derive only from the compiler-emitted rules and the
        current atom-ledger inventory; callers cannot narrow the set.
        """

        if self.vapour_rail_catalog is None:
            self._last_vapour_batch_resolve_error = {
                "status": "unavailable",
                "reason": "vapour_rail_catalog_missing",
                "detail": (
                    "schema-v2 vapour rail catalog not compiled; "
                    "VapourBatch is required for evaporation flux"
                ),
            }
            return None
        if flux_activation_context is None:
            raise ValueError("build_vapour_batch requires flux activation epoch state")
        ledger_snapshot = self.atom_ledger.mol_by_account()
        state = {
            "temperature_K": temperature_K,
            "process_phase": process_phase,
            "stage": stage,
            "total_pressure_Pa": total_pressure_Pa,
            "fO2_bar": fO2_bar,
            "source_reaction_activities": dict(
                source_reaction_activities or {}
            ),
            "source_reaction_activity_provider": (
                source_reaction_activity_provider
            ),
            "source_reaction_activity_evidence_refs": dict(
                source_reaction_activity_evidence_refs or {}
            ),
            "source_reaction_activity_standard_states": dict(
                source_reaction_activity_standard_states or {}
            ),
            "source_reaction_activity_provenance": {
                str(species_id): dict(provenance)
                for species_id, provenance in dict(
                    source_reaction_activity_provenance or {}
                ).items()
            },
            "source_reaction_fO2_bar": source_reaction_fO2_bar,
            "source_reaction_fO2_log10": source_reaction_fO2_log10,
            "source_reaction_activity_pressure_bar": (
                source_reaction_activity_pressure_bar
            ),
            "source_reaction_redox_model_id": source_reaction_redox_model_id,
            "source_reaction_composition_wt_pct": dict(
                source_reaction_composition_wt_pct or {}
            ),
            "melt_activity_shadow_enabled": melt_activity_shadow_enabled,
            "imcc_activity_shadow_enabled": getattr(
                self, "_imcc_activity_shadow_enabled", False
            ),
            "melt_activity_engine_inputs": dict(
                melt_activity_engine_inputs or {}
            ),
            "liquid_feo_domain": liquid_feo_domain,
        }
        return self.vapour_rail_catalog.resolve_batch(
            ledger_snapshot,
            state,
            provider_candidates_by_species=provider_candidates_by_species,
            flux_activation_context=flux_activation_context,
        )

    def _register_alphamelts_provider_if_available(self) -> None:
        """Register AlphaMELTSProvider when the active backend supports it.

        \\goal ALPHAMELTS-DIAGNOSTIC-GATE (#8): AlphaMELTS is registered
        as the authoritative (diagnostic-only) provider for
        SILICATE_LIQUIDUS, SILICATE_EQUILIBRIUM, and
        EQUILIBRIUM_CRYSTALLIZATION. The provider wraps the live
        :class:`AlphaMELTSBackend` instance so the subprocess and
        PetThermoTools paths stay owned by the today-hook adapter (goal #1
        hardened it; this goal only adds the kernel envelope around it).
        The registration is conditional because:

        * Only one authoritative provider may exist per intent
          (:class:`ProviderRegistry` enforces this).
        * Users may select a different backend (internal-analytical /
          FactSAGE / etc.);
          registering AlphaMELTS unconditionally would crash when the
          backend is not an AlphaMELTSBackend (the provider would have
          nowhere to delegate).

        The stable backend-name check accepts both peer MELTS engines without
        importing either optional transport at registration time.
        """
        backend = self._provider_registration_backend(self.backend)
        if backend is None:
            return
        if not self._is_alphamelts_backend(backend):
            return
        from engines.alphamelts import AlphaMELTSProvider

        provider = AlphaMELTSProvider(backend=backend)
        self._chem_registry.register_idempotent(
            provider,
            [
                ChemistryIntent.SILICATE_LIQUIDUS,
                ChemistryIntent.SILICATE_EQUILIBRIUM,
                ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
            ],
        )

    @staticmethod
    def _provider_registration_backend(backend: Any) -> Any | None:
        if type(backend).__name__ == 'CachedRealBackend':
            return getattr(backend, '_live_backend', None)
        return backend

    @staticmethod
    def _is_alphamelts_backend(backend: Any) -> bool:
        """Duck-type check for an AlphaMELTS-family diagnostic backend.

        Avoids hard imports on optional MELTS transports at registration time.
        """
        backend = PyrolysisSimulator._provider_registration_backend(backend)
        if backend is None:
            return False
        declared_name = (
            getattr(backend, 'backend_name', None)
            or getattr(backend, 'name', None)
        )
        if str(declared_name or '').strip().lower() in {
            'alphamelts',
            'thermoengine',
        }:
            return True
        return any(
            cls.__name__ in {'AlphaMELTSBackend', 'ThermoEngineBackend'}
            for cls in type(backend).__mro__
        )

    def _register_freeze_gate_liquid_fraction_providers(self) -> None:
        """Register the declared gate engine independently of the main backend."""
        if self._liquid_fraction_provider == 'analytical':
            return
        if self._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        ):
            return
        from engines.magemin import MAGEMinShadowProvider
        from engines.alphamelts import AlphaMELTSProvider
        from simulator.chemistry.kernel.config import LIQUID_FRACTION_PROVIDER_ORDER

        providers = {
            'magemin': MAGEMinShadowProvider(),
            'alphamelts': AlphaMELTSProvider(),
        }
        self._chem_registry.register_gate_provider_order(
            providers[name] for name in LIQUID_FRACTION_PROVIDER_ORDER[self._liquid_fraction_provider]
        )

    def _resolve_liquid_fraction_provider(self) -> None:
        """Refuse missing declared input before the first campaign hour."""
        if self._liquid_fraction_provider == 'analytical':
            return
        store = self._pt0_store()
        if store is not None and getattr(store, 'replay_enabled', False):
            return
        self._register_freeze_gate_liquid_fraction_providers()
        provider = self._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        backend = provider._ensure_backend()
        if backend is None or not backend.is_available():
            import multiprocessing

            daemon_context = multiprocessing.current_process().daemon
            initialization_error = getattr(
                provider, '_backend_initialization_error', None
            )
            child_start_refusal = (
                daemon_context
                and isinstance(initialization_error, AssertionError)
                and str(initialization_error)
                == 'daemonic processes are not allowed to have children'
            )
            if child_start_refusal:
                reason = (
                    "liquid_fraction_provider_unavailable_daemonic_process_"
                    "cannot_start_child_workers"
                )
                diagnostic = {
                    'reason': reason,
                    'input': 'liquid_fraction_provider',
                    'provider': self._liquid_fraction_provider,
                    'status': 'unavailable',
                    'detail': (
                        'a daemonic process cannot start child worker processes'
                    ),
                }
            else:
                diagnostic = {
                    'reason': 'missing_input',
                    'input': 'liquid_fraction_provider',
                    'provider': self._liquid_fraction_provider,
                    'status': 'unavailable',
                }
                if daemon_context:
                    diagnostic['daemon_context'] = True
                reason = 'liquid_fraction_provider_missing_input'
            raise EvaporationFluxRefusal(
                reason,
                diagnostic,
            )

    def _register_magemin_shadow_if_available(self) -> None:
        """Register MAGEMinShadowProvider as a kernel shadow when possible.

        \\goal MAGEMIN-SHADOW-PARITY (#9): MAGEMin runs as a shadow
        alongside the authoritative SILICATE_LIQUIDUS /
        SILICATE_EQUILIBRIUM provider (AlphaMELTS today). The shadow
        provider is constructed lazily -- it does not require a live
        MAGEMin binary at registration time, and returns
        ``status='unavailable'`` cleanly when the binary is absent.

        We only register the shadow when there is already an
        authoritative provider for those intents. A shadow without an
        authoritative counterpart is dead weight: the planner raises
        :class:`ProviderUnavailableError` before any shadow can run.
        Skipping the registration keeps the trace consumer's view of
        "is MAGEMin live in this batch?" honest.

        Goal-spec checklist 1 binds this -- ``engines/magemin/provider.py``
        registers as shadow provider for the two intents.
        """
        intents = (
            ChemistryIntent.SILICATE_LIQUIDUS,
            ChemistryIntent.SILICATE_EQUILIBRIUM,
        )
        # Only register when an authoritative provider already exists
        # (AlphaMELTS or any future SILICATE_LIQUIDUS owner).  Skip
        # otherwise: the shadow has no one to parity-check against.
        if not any(
            self._chem_registry.authoritative_for(intent) is not None
            for intent in intents
        ):
            return
        from engines.magemin import MAGEMinShadowProvider

        provider = MAGEMinShadowProvider()
        self._chem_registry.register_idempotent(
            provider,
            list(intents),
            shadow=True,
        )

    # ------------------------------------------------------------------
    # F-B1: Dispatch helpers
    #
    # The pre-cleanup code repeated the
    #   kernel_result = self._chem_kernel.dispatch(intent, T=..., P=...,
    #       control_inputs={...})
    #   proposal = kernel_result.transition
    #   if proposal is not None:
    #       self._chem_kernel.commit_batch(intent, proposal)
    # idiom at 9 ledger-mutating call sites across simulator/{core,
    # evaporation,extraction}.py, and the temperature/pressure pull
    # from ``self.melt`` was identical at every site.  Two helpers
    # collapse the boilerplate while preserving the pre/post bookkeeping
    # interleave that the MRE + thermite back-reduction need.
    #
    # ``_dispatch_and_commit`` covers the 9 simple sites; it dispatches
    # the intent, commits the proposal if one was returned, increments
    # the F-A4 no-op counter when the kernel skipped, and returns the
    # ``IntentResult`` so callers can read diagnostics.
    #
    # ``_dispatch_only`` + ``_commit_proposal`` are the split form: the
    # MRE site needs to capture per-account balances BEFORE the commit
    # (so the post-commit delta isolates THIS tick's transfer), and the
    # thermite back-reduction needs to gate the commit on a separate
    # condition.  Both call sites use the split helpers so the
    # bookkeeping can sit between them.
    #
    # Read-only intents (VAPOR_PRESSURE, EVAPORATION_FLUX) skip the
    # commit entirely; ``_dispatch_only`` handles them too -- the
    # helper is the single gateway into ``self._chem_kernel.dispatch``
    # from every simulator call site.
    # ------------------------------------------------------------------
    def _require_chem_kernel(self) -> ChemistryKernel:
        """Return the active kernel; raise if no batch has been loaded.

        F-B6 (Cluster B): ``__init__`` no longer pre-builds a kernel
        against an empty ledger; ``load_batch -> _seed_atom_ledger``
        is the single construction point.  Catching the pre-load
        dispatch path here turns the failure into a clear
        ``RuntimeError`` instead of an ``AttributeError`` on ``None``.
        """
        kernel = self._chem_kernel
        if kernel is None:
            raise RuntimeError(
                'ChemistryKernel has not been built yet; '
                'PyrolysisSimulator.load_batch must run before any '
                'kernel dispatch (the kernel is constructed lazily by '
                '_seed_atom_ledger, which load_batch invokes).'
            )
        return kernel

    def _dispatch_only(
        self,
        intent: ChemistryIntent,
        *,
        control_inputs: Mapping[str, Any],
        fO2_log: Optional[float] = None,
        redox_state: RedoxState | None = None,
        fe_redox_policy: str = 'intrinsic',
        temperature_C_override: float | None = None,
        include_diagnostic_shadows: bool = True,
    ) -> IntentResult:
        """Dispatch one intent through the kernel with melt-derived controls.

        Pulls ``temperature_C`` and ``pressure_bar`` from ``self.melt`` so
        every committing site quotes the same source-of-truth state. The
        temperature override is reserved for non-committing operating-point
        sweeps; callers must never commit a proposal evaluated under it.
        Returns the ``IntentResult``
        unchanged -- including ``transition``, ``diagnostic``,
        ``warnings``.

        F-B1: this is the dispatch half of the pre/post-interleave
        split.  Use :meth:`_dispatch_and_commit` instead when the site
        does NOT need bookkeeping between dispatch and commit.
        """
        fO2_log, redox_state = normalize_redox_state(
            fO2_log,
            redox_state,
        )
        kernel = self._require_chem_kernel()
        control_inputs = dict(control_inputs)
        temperature_C = (
            float(self.melt.temperature_C)
            if temperature_C_override is None
            else float(temperature_C_override)
        )
        pressure_bar = float(self.melt.p_total_mbar) / 1000.0
        store = _pt0_determinism_store_for(self)
        account_mol_overrides = None
        if store is not None and getattr(store, 'quantize_live_controls', False):
            controls = store.quantized_controls(self, fO2_log=fO2_log)
            if temperature_C_override is None:
                temperature_C = float(controls['temperature_C'])
            pressure_bar = float(controls['pressure_bar'])
            fO2_log = controls['fO2_log']
            redox_state = _reanchor_redox_state(redox_state, fO2_log)
            fO2_log, redox_state = normalize_redox_state(
                fO2_log,
                redox_state,
            )
            if fO2_log is not None and 'melt_fO2_log' in control_inputs:
                control_inputs['melt_fO2_log'] = float(fO2_log)
            canonicalizer = getattr(
                store,
                'canonical_composition_mol_by_account',
                None,
            )
            if not callable(canonicalizer):
                raise RuntimeError(
                    'PT-0 live-control quantization requires composition '
                    'canonicalization support'
                )
            account_mol_overrides = canonicalizer(self)
        provider_melt_inputs = self._silicate_provider_melt_inputs(
            intent,
        )
        if provider_melt_inputs is not None:
            if account_mol_overrides is None:
                account_mol_overrides = {}
            else:
                account_mol_overrides = {
                    account: dict(species_mol)
                    for account, species_mol in account_mol_overrides.items()
                }
            # MC-1 keeps cited refractory traces in the mol-native melt ledger,
            # but they are outside silicate-engine chemistry. Preserve their
            # inventory while excluding only that explicit inert partition from
            # AlphaMELTS/MAGEMin diagnostic account views.
            account_mol_overrides['process.cleaned_melt'] = (
                provider_melt_inputs.composition_mol
            )
        if (
            intent is ChemistryIntent.METALLOTHERMIC_STEP
            and temperature_C_override is None
        ):
            control_inputs['liquid_fraction'] = (
                self._record_phase_context_diagnostic(
                    'metallothermic',
                    scalar_liquid_fraction=control_inputs.get(
                        'liquid_fraction'),
                )
            )
        dispatch = (
            kernel.dispatch
            if include_diagnostic_shadows
            else kernel._dispatch_authoritative_without_shadows
        )
        return dispatch(
            intent,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            redox_state=redox_state,
            fe_redox_policy=fe_redox_policy,
            control_inputs=control_inputs,
            account_mol_overrides=account_mol_overrides,
        )

    def _record_phase_context_diagnostic(
        self,
        site: str,
        *,
        scalar_liquid_fraction: float | None = None,
    ) -> float | None:
        """Record PhaseContext and return only its caller-resolved scalar tier."""
        resolved_scalar_liquid_fraction = (
            None
            if scalar_liquid_fraction is None
            else float(scalar_liquid_fraction)
        )
        try:
            verified_scalar_source = None
            pinned_hour = getattr(
                self, '_melt_redox_gate_authority_tick_hour', None)
            gate_authority = getattr(
                self,
                '_melt_redox_gate_authority_this_tick',
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
            )
            if (
                scalar_liquid_fraction is None
                and pinned_hour == int(self.melt.hour)
                and gate_authority is not _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            ):
                scalar_liquid_fraction = (
                    self._melt_redox_liquid_fraction_factor(
                        float(self.melt.temperature_C) + 273.15,
                        gate_authority=gate_authority,
                    )
                )
                verified_scalar_source = 'hour_pinned_melt_redox_gate'

            from simulator.chemistry.phase_context import PhaseContext

            liquidus_temperature_C = None
            if isinstance(gate_authority, Mapping):
                liquidus_temperature_C = gate_authority.get('liquidus_T_C')

            per_species = PhaseContext(
                float(self.melt.temperature_C),
                float(self.melt.p_total_mbar) / 1000.0,
                self._backend_composition_mol(),
                self._current_melt_redox_fO2_log(),
                molar_masses=MOLAR_MASS,
                scalar_liquid_fraction=scalar_liquid_fraction,
                verified_scalar_source=verified_scalar_source,
                liquidus_temperature_C=liquidus_temperature_C,
            )
            record = {
                'schema': 'phase_context_diagnostic_v1',
                'diagnostic_only': True,
                'behavioral_authority': False,
                'site': str(site),
                'hour': int(self.melt.hour),
                'campaign_hour': int(self.melt.campaign_hour),
                'per_species': per_species,
            }
        except (EvaporationFluxRefusal, TypeError):
            raise
        except Exception as exc:  # noqa: BLE001
            # Ordinary diagnostic errors are non-gating.
            record = {
                'schema': 'phase_context_diagnostic_v1',
                'diagnostic_only': True,
                'behavioral_authority': False,
                'site': str(site),
                'status': f'diagnostic_failed:{type(exc).__name__}',
            }
        diagnostics = getattr(self, '_last_phase_context_diagnostic', None)
        if not isinstance(diagnostics, dict):
            diagnostics = {}
            self._last_phase_context_diagnostic = diagnostics
        diagnostics[str(site)] = record
        return resolved_scalar_liquid_fraction

    def _commit_proposal(
        self,
        intent: ChemistryIntent,
        proposal: LedgerTransitionProposal,
        *,
        diagnostic: Mapping[str, Any] | None = None,
        control_inputs: Mapping[str, Any] | None = None,
        transition_source: str = '',
        transition_meta: Mapping[str, Any] | None = None,
    ) -> LedgerTransition:
        """Commit a proposal returned by :meth:`_dispatch_only`.

        F-B1: the commit half of the pre/post-interleave split.  The
        kernel re-runs the full pre-commit validator stack inside
        ``commit_batch`` (defence in depth) so this helper stays a
        thin pass-through.
        """
        kernel = self._require_chem_kernel()
        balances_before = self.atom_ledger.kg_by_account()
        transition = kernel.commit_batch(
            intent,
            proposal,
            transition_source=transition_source,
            transition_meta=transition_meta,
        )
        self._observe_o2_bubbler_external_o2_transition(
            intent,
            transition,
            balances_before,
        )
        self._observe_reagent_provenance_transition(
            transition,
            balances_before,
        )
        self._observe_cost_transition_best_effort(
            intent=intent,
            transition=transition,
            diagnostic=diagnostic,
            control_inputs=control_inputs,
            temperature_C=float(self.melt.temperature_C),
            strict=False,
        )
        return transition

    def _observe_reagent_provenance_transition(
        self,
        _transition: LedgerTransition,
        _balances_before: Mapping[str, Mapping[str, float]],
    ) -> None:
        feedstock_recovered_kg: Dict[str, float] = {}
        non_feedstock_kg: Dict[str, Dict[str, float]] = {}
        for account, element_origins in (
            self.atom_ledger.origin_atom_moles_by_account().items()
        ):
            for element, origins in element_origins.items():
                molar_mass_kg = resolve_species_formula(
                    str(element),
                    self.species_formula_registry,
                ).molar_mass_kg_per_mol()
                feedstock_kg = (
                    float(origins.get('feedstock', 0.0)) * molar_mass_kg
                )
                reagent_kg = float(origins.get('reagent', 0.0)) * molar_mass_kg
                if (
                    account == 'process.reagent_inventory'
                    and feedstock_kg > 1.0e-12
                ):
                    feedstock_recovered_kg[str(element)] = feedstock_kg
                if reagent_kg > 1.0e-12:
                    non_feedstock_kg.setdefault(str(account), {})[
                        str(element)
                    ] = reagent_kg
        self._feedstock_recovered_reagent_kg_by_species = feedstock_recovered_kg
        self._non_feedstock_reagent_element_kg_by_account = non_feedstock_kg

    def _consume_non_feedstock_reagent_element(
        self,
        account: str,
        element: str,
        debited_element_kg: float,
        total_element_kg: float,
    ) -> float:
        balances = getattr(
            self,
            '_non_feedstock_reagent_element_kg_by_account',
            None,
        )
        if not isinstance(balances, dict):
            balances = {}
            self._non_feedstock_reagent_element_kg_by_account = balances
        account_balances = balances.get(account, {})
        if not isinstance(account_balances, dict):
            return 0.0
        live_kg = max(0.0, float(account_balances.get(element, 0.0) or 0.0))
        if live_kg <= 1.0e-12 or debited_element_kg <= 1.0e-12 or total_element_kg <= 1.0e-12:
            return 0.0
        live_kg = min(live_kg, total_element_kg)
        consumed_kg = min(live_kg, debited_element_kg * live_kg / total_element_kg)
        remaining_kg = max(
            0.0,
            float(account_balances.get(element, 0.0) or 0.0) - consumed_kg,
        )
        if remaining_kg <= 1.0e-12:
            account_balances.pop(element, None)
        else:
            account_balances[element] = remaining_kg
        if not account_balances:
            balances.pop(account, None)
        return consumed_kg

    def _credit_non_feedstock_reagent_element(
        self,
        transition: LedgerTransition,
        element: str,
        source_kg: float,
    ) -> None:
        credit_element_kg: list[tuple[str, float]] = []
        for lot in transition.credits:
            kg = self._transition_lot_element_kg(lot, element)
            if kg > 1.0e-12:
                credit_element_kg.append((str(lot.account), kg))
        total_credit_kg = sum(kg for _account, kg in credit_element_kg)
        if source_kg <= 1.0e-12 or total_credit_kg <= 1.0e-12:
            return
        for account, kg in credit_element_kg:
            self._add_non_feedstock_reagent_element(
                account,
                element,
                source_kg * kg / total_credit_kg,
            )

    def _add_non_feedstock_reagent_element(
        self,
        account: str,
        element: str,
        kg: float,
    ) -> None:
        if kg <= 1.0e-12:
            return
        balances = getattr(
            self,
            '_non_feedstock_reagent_element_kg_by_account',
            None,
        )
        if not isinstance(balances, dict):
            balances = {}
            self._non_feedstock_reagent_element_kg_by_account = balances
        account_balances = balances.setdefault(str(account), {})
        account_balances[str(element)] = (
            float(account_balances.get(str(element), 0.0) or 0.0)
            + float(kg)
        )

    def _transition_lot_element_kg(self, lot: Any, element: str) -> float:
        return self._species_mapping_element_kg(lot.species_kg, element)

    def _species_mapping_element_kg(
        self,
        species_kg: Mapping[str, float],
        element: str,
    ) -> float:
        total_kg = 0.0
        for species, kg in species_kg.items():
            amount_kg = max(0.0, float(kg or 0.0))
            if amount_kg <= 1.0e-12:
                continue
            total_kg += self._species_element_kg(str(species), element, amount_kg)
        return total_kg

    def _species_element_kg(
        self,
        species: str,
        element: str,
        species_kg: float,
    ) -> float:
        formula = resolve_species_formula(species, self.species_formula_registry)
        count = float(formula.elements.get(element, 0.0) or 0.0)
        if count <= 0.0:
            return 0.0
        element_formula = resolve_species_formula(element, self.species_formula_registry)
        return (
            float(species_kg)
            * count
            * element_formula.molar_mass_kg_per_mol()
            / formula.molar_mass_kg_per_mol()
        )

    def _cleaned_melt_reduction_source_terms_from_transition(
        self,
        transition: LedgerTransition,
        *,
        label: str,
        target_oxides: Tuple[str, ...],
    ) -> Dict[str, float]:
        target_set = {str(species) for species in target_oxides}
        debit_o2_equiv_mol = self._transition_account_o2_equiv_mol(
            transition,
            side='debits',
            account='process.cleaned_melt',
            species_filter=target_set,
        )
        credit_o2_equiv_mol = self._transition_account_o2_equiv_mol(
            transition,
            side='credits',
            account='process.cleaned_melt',
            species_filter=target_set,
        )
        # kg / (kg/mol) gives native ledger mol, then half the oxygen atoms
        # gives mol O2-equivalent. For 2 Na + Fe2O3 -> Na2O + 2 FeO,
        # the Fe2O3 debit is 1.5 mol O2-equivalent and the FeO credit is
        # 1.0, so one O atom leaves the iron-oxide inventory for Na2O and
        # the source is -(1.5 - 1.0) = -0.5 mol O2 per mol Fe2O3.
        # For full reduction, 6 Na + Fe2O3 -> 3 Na2O + 2 Fe, the FeO
        # intermediate nets out and the Fe2O3 debit gives -1.5 mol O2.
        # Na2O is deliberately outside this Fe-oxide inventory. With Fe2O3
        # absent, the FeO-only calculation is exactly the prior -0.5 mol
        # O2 per mol FeO result.
        o2_equiv_mol = -(debit_o2_equiv_mol - credit_o2_equiv_mol)
        if abs(o2_equiv_mol) <= OXYGEN_RESERVOIR_NOOP_MOL:
            return {}
        return {str(label): o2_equiv_mol}

    def _transition_account_o2_equiv_mol(
        self,
        transition: LedgerTransition,
        *,
        side: str,
        account: str,
        species_filter: set[str] | None = None,
    ) -> float:
        if side not in {'debits', 'credits'}:
            raise ValueError(f"transition side must be 'debits' or 'credits', got {side!r}")
        lots = transition.debits if side == 'debits' else transition.credits
        o2_equiv_mol = 0.0
        for lot in lots:
            if lot.account != account:
                continue
            for species, kg in lot.species_kg.items():
                species_name = str(species)
                if species_filter is not None and species_name not in species_filter:
                    continue
                formula = resolve_species_formula(
                    species_name,
                    self.species_formula_registry,
                )
                oxygen_atoms = float(formula.elements.get('O', 0.0) or 0.0)
                if oxygen_atoms <= 0.0:
                    continue
                species_mol = float(kg) / formula.molar_mass_kg_per_mol()
                o2_equiv_mol += 0.5 * oxygen_atoms * species_mol
        return o2_equiv_mol

    def _transition_species_mol(
        self,
        transition: LedgerTransition,
        *,
        side: str,
        account: str | None,
        species: str,
    ) -> float:
        if side not in {'debits', 'credits'}:
            raise ValueError(f"transition side must be 'debits' or 'credits', got {side!r}")
        lots = transition.debits if side == 'debits' else transition.credits
        formula = resolve_species_formula(species, self.species_formula_registry)
        mol = 0.0
        for lot in lots:
            if account is not None and lot.account != account:
                continue
            kg = float(lot.species_kg.get(species, 0.0) or 0.0)
            if kg <= 0.0:
                continue
            mol += kg / formula.molar_mass_kg_per_mol()
        return mol

    def _mre_anode_o2_redox_source_terms_from_transition(
        self,
        transition: LedgerTransition,
        *,
        label: str,
    ) -> Dict[str, float]:
        o2_mol = self._transition_species_mol(
            transition,
            side='credits',
            account=OXYGEN_MRE_ANODE_ACCOUNT,
            species=OXYGEN_SPECIES,
        )
        if abs(o2_mol) <= OXYGEN_RESERVOIR_NOOP_MOL:
            return {}
        return {str(label): -o2_mol}

    def _apply_mre_anode_o2_redox_source_terms(
        self,
        transition: LedgerTransition,
        *,
        label: str,
        exchange_direction: str,
    ) -> OxygenReservoirState | None:
        terms = self._mre_anode_o2_redox_source_terms_from_transition(
            transition,
            label=label,
        )
        if not terms:
            return None
        return self._apply_oxygen_reservoir_redox_source_terms(
            terms,
            exchange_direction=exchange_direction,
        )

    def _evaporative_redox_source_terms_from_transition(
        self,
        transition: LedgerTransition,
    ) -> Dict[str, float]:
        prefix = 'evaporate_'
        if not transition.name.startswith(prefix):
            return {}
        vapor_species = transition.name[len(prefix):]
        vapor_formula = resolve_species_formula(
            vapor_species,
            self.species_formula_registry,
        )
        vapor_oxygen_atoms = float(vapor_formula.elements.get('O', 0.0) or 0.0)
        overhead_o2_credit_mol = self._transition_species_mol(
            transition,
            side='credits',
            account='process.overhead_gas',
            species=OXYGEN_SPECIES,
        )
        overhead_o2_debit_mol = self._transition_species_mol(
            transition,
            side='debits',
            account='process.overhead_gas',
            species=OXYGEN_SPECIES,
        )
        net_overhead_o2_mol = overhead_o2_credit_mol - overhead_o2_debit_mol
        # Actual ledger destination outranks carrier class. Premise: when a
        # channel credits/debits O2 in process.overhead_gas, that physical O2
        # transfer is the redox source even if the vapor itself is elemental
        # (Ti is explicitly co-routed with TiO/TiO2). Algebra uses
        # source=-net_overhead_O2 so release is reducing (negative) and uptake
        # is oxidising (positive). Units remain mol O2 equivalent. Sanity:
        # legacy Na/K buffer-routed channels have net=0 and retain the metal-loss
        # branch; TiO2(g) has net=0 and no spurious source.
        if abs(net_overhead_o2_mol) > OXYGEN_RESERVOIR_NOOP_MOL:
            return {'redox_source:evaporative_oxygen_loss': -net_overhead_o2_mol}
        if vapor_oxygen_atoms > 0.0:
            return {}

        # Elemental vapor classes (Na/K/Fe/Mg/Ca in current data) are
        # ledger-balanced as parent oxide -> metal vapor + O2.  The metal
        # loss leaves the debited oxide oxygen behind in the melt redox
        # couple, so the fO2 source is positive and derives from the actual
        # cleaned-melt debit.  If a future provider debits a reduced metal
        # species directly, this term naturally falls to zero.
        cleaned_melt_debit_o2_equiv_mol = self._transition_account_o2_equiv_mol(
            transition,
            side='debits',
            account='process.cleaned_melt',
        )
        cleaned_melt_credit_o2_equiv_mol = self._transition_account_o2_equiv_mol(
            transition,
            side='credits',
            account='process.cleaned_melt',
        )
        metal_loss_o2_equiv_mol = (
            cleaned_melt_debit_o2_equiv_mol
            - cleaned_melt_credit_o2_equiv_mol
        )
        if abs(metal_loss_o2_equiv_mol) <= OXYGEN_RESERVOIR_NOOP_MOL:
            return {}
        return {'redox_source:evaporative_metal_loss': metal_loss_o2_equiv_mol}

    def _apply_evaporative_redox_source_terms(
        self,
        transition: LedgerTransition,
        *,
        exchange_direction: str,
    ) -> OxygenReservoirState | None:
        terms = self._evaporative_redox_source_terms_from_transition(transition)
        if not terms:
            return None
        internal_o2_mol = max(
            0.0,
            float(terms.get('redox_source:evaporative_metal_loss', 0.0) or 0.0),
        )
        if internal_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            self._fe_redox_internal_o2_capacity_mol_this_hr = (
                float(
                    getattr(
                        self,
                        '_fe_redox_internal_o2_capacity_mol_this_hr',
                        0.0,
                    )
                )
                + internal_o2_mol
            )
        reservoir = self._apply_oxygen_reservoir_redox_source_terms(
            terms,
            exchange_direction=exchange_direction,
        )
        return reservoir

    def _settle_evaporative_redox_after_batch(self) -> None:
        # Parent/shared-O2 caps reserve inventory for the whole carrier batch.
        # Only after every carrier commits may Fe re-speciation consume FeO.
        reservoir = self.melt.oxygen_reservoir
        saturated = (
            self._fe_redox_internal_o2_capacity_mol_this_hr > OXYGEN_RESERVOIR_NOOP_MOL
        ) and (
            reservoir.melt_intrinsic_fO2_log >= self._melt_redox_fO2_upper_bound_log()
            or reservoir.melt_redox_capacity_mol_per_ln_fO2 <= OXYGEN_RESERVOIR_NOOP_MOL
        )
        if saturated:
            # The evaporation transition already credited its O2 to the buffer.
            # At saturation, the finite Fe split and the existing buffer drain
            # are settled through ledger transitions after the full batch.
            temperature_K = (
                float(self.melt.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
            )
            log_fO2_before = self._current_melt_redox_fO2_log()
            log10_total_pressure_bar = self._melt_redox_fO2_upper_bound_log()
            diagnostic = self._apply_fe_redox_respeciation(
                oxygen_source=FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
                fO2_log_override=log10_total_pressure_bar,
            )
            excess_o2_mol = max(0.0, float(
                self.atom_ledger.mol_by_account(FO2_BUFFER_ACCOUNT).get(OXYGEN_SPECIES, 0.0)
            ))
            fe_split_withheld_by_d496 = diagnostic.get(
                'respeciation_status'
            ) in {
                'withheld_no_admissible_liquidus_authority',
                # A missing curve can take the null-action branch before it
                # has an authority notice to distinguish it from a solid.
                # Both statuses mean d-496 supplied no liquidus authority.
                'skipped_solid',
            }
            if (
                log_fO2_before > log10_total_pressure_bar
                and fe_split_withheld_by_d496
            ):
                # d-499 first routes the evaporation-owned buffer. Its full
                # ledger amount moves through commit_batch; the shared
                # integrator decides how much of that source has a resolvable
                # reservoir response. Any remaining impossible fO2 is then
                # predicted by d-500's reducing-only Kress91 extension.
                buffer_o2_routed_mol = (
                    excess_o2_mol
                    if excess_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL
                    else 0.0
                )
                if buffer_o2_routed_mol > 0.0:
                    self._dispatch_and_commit(
                        ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
                        control_inputs={
                            'dn_to_headspace_mol': buffer_o2_routed_mol,
                        },
                    )
                    self._apply_oxygen_reservoir_redox_source_terms(
                        {
                            'redox_source:total_pressure_ceiling_buffer': (
                                -buffer_o2_routed_mol
                            ),
                        },
                        exchange_direction='total_pressure_ceiling_to_gas',
                        temperature_K=temperature_K,
                    )

                # Decide against the stored state from before buffer routing.
                # The shared source-term integrator applies the total-pressure
                # ceiling while integrating the routed sink, so reading the
                # reservoir again here could hide the excess that d-500 must
                # send through the reducing-only Kress proposal.
                log_before_forced_reduction = log_fO2_before
                if (
                    log_before_forced_reduction
                    > log10_total_pressure_bar + 1.0e-12
                ):
                    forced_notice: _TotalPressureCeilingForcedFeReductionNotice = {
                        'type': (
                            'total_pressure_ceiling_forced_fe_reduction_without_liquidus_authority'
                        ),
                        'status': 'flagged_extrapolation',
                        'authority': 'extrapolated',
                        'reason': 'no admissible liquidus authority',
                        'temperature_C': float(self.melt.temperature_C),
                        'log10_total_pressure_bar': log10_total_pressure_bar,
                        'stored_log10_fO2_before': log_fO2_before,
                        'stored_log10_fO2_before_forced_reduction': (
                            log_before_forced_reduction
                        ),
                        'fe2o3_reduced_mol': 0.0,
                        'o2_routed_to_overhead_mol': buffer_o2_routed_mol,
                        'model': 'Kress91',
                        'why': 'no_admissible_liquidus_authority',
                        'phase_scope': (
                            'Kress91 is extended in magnitude outside its '
                            'liquid silicate phase; for a solid this is a '
                            'conservative lower bound on reduction '
                            '(hematite to magnetite).'
                        ),
                    }
                    forced_diagnostic = self._apply_fe_redox_respeciation(
                        oxygen_source=FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER,
                        fO2_log_override=log10_total_pressure_bar,
                        internal_o2_capacity_mol=0.0,
                        forced_extrapolation_notice=forced_notice,
                    )
                    forced_delta_fe2o3_mol = 0.0
                    if forced_diagnostic.get('transition_name'):
                        forced_delta_fe2o3_mol = forced_diagnostic.get(
                            'applied_delta_fe2o3_mol'
                        )
                        if forced_delta_fe2o3_mol is None:
                            forced_delta_fe2o3_mol = forced_diagnostic.get(
                                'delta_fe2o3_mol', 0.0
                            )
                    try:
                        forced_delta_fe2o3_mol = float(
                            forced_delta_fe2o3_mol or 0.0
                        )
                    except (TypeError, ValueError, OverflowError):
                        forced_delta_fe2o3_mol = 0.0
                    reduced_fe2o3_mol = max(
                        0.0, -forced_delta_fe2o3_mol
                    )
                    no_atom_ceiling_correction = (
                        reduced_fe2o3_mol <= OXYGEN_RESERVOIR_NOOP_MOL
                        and (
                            forced_diagnostic.get('respeciation_status')
                            == 'no_oxidized_iron'
                            or forced_diagnostic.get('reason')
                            == 'reducing_only_no_reduction_required'
                        )
                    )
                    if no_atom_ceiling_correction:
                        # With no ferric inventory there is no split to
                        # commit, or the computed Kress91 target already
                        # permits the current ferric fraction. Either case
                        # permits this no-atom fO2 bookkeeping correction.
                        self.melt.oxygen_reservoir.melt_intrinsic_fO2_log = (
                            log10_total_pressure_bar
                        )
                        self._sync_oxygen_reservoir_mirror()
                    # Fe2O3 -> 2FeO + 1/2 O2. The buffer may also contain
                    # unrelated oxygen, so route only the amount released by
                    # this committed reduction.
                    fe_split_o2_routed_mol = 0.5 * reduced_fe2o3_mol
                    if fe_split_o2_routed_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                        self._dispatch_and_commit(
                            ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
                            control_inputs={
                                'dn_to_headspace_mol': fe_split_o2_routed_mol,
                            },
                        )
                    if reduced_fe2o3_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                        # The computed Kress91 target was committed as a
                        # ferric reduction, so the ceiling is now consistent
                        # with the remaining iron inventory (d-501).
                        self.melt.oxygen_reservoir.melt_intrinsic_fO2_log = (
                            log10_total_pressure_bar
                        )
                        self._sync_oxygen_reservoir_mirror()
                    total_routed_o2_mol = (
                        buffer_o2_routed_mol + fe_split_o2_routed_mol
                    )
                    forced_notice.update({
                        'fe2o3_reduced_mol': reduced_fe2o3_mol,
                        'o2_routed_to_overhead_mol': total_routed_o2_mol,
                        'stored_log10_fO2_before_forced_reduction': (
                            log_before_forced_reduction
                        ),
                    })
                    ceiling_diagnostic: _TotalPressureFo2CeilingAppliedDiagnostic = {
                        'type': 'total_pressure_fo2_ceiling_applied',
                        'status': (
                            'applied'
                            if self._current_melt_redox_fO2_log()
                            <= log10_total_pressure_bar + 1.0e-12
                            else 'unmet'
                        ),
                        'stored_log10_fO2_before': log_fO2_before,
                        'stored_log10_fO2_after': (
                            self._current_melt_redox_fO2_log()
                        ),
                        'log10_total_pressure_bar': log10_total_pressure_bar,
                        'o2_routed_to_overhead_mol': total_routed_o2_mol,
                        'buffer_o2_routed_to_overhead_mol': (
                            buffer_o2_routed_mol
                        ),
                        'fe_split_o2_routed_to_overhead_mol': (
                            fe_split_o2_routed_mol
                        ),
                        'fe2o3_reduced_mol': reduced_fe2o3_mol,
                        'fe_split_withheld_by_d496': (
                            reduced_fe2o3_mol
                            <= OXYGEN_RESERVOIR_NOOP_MOL
                        ),
                        'fe_split_initially_withheld_by_d496': True,
                        'temperature_C': float(self.melt.temperature_C),
                        'model': 'Kress91',
                        'reason': forced_notice['reason'],
                        'excess_o2_to_headspace_mol': total_routed_o2_mol,
                        'liquidus_authority_notice': dict(forced_notice),
                        'flags': (
                            ['EXCESS_OXYGEN_TO_GAS']
                            if total_routed_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL
                            else []
                        ),
                    }
                    forced_diagnostic.update(ceiling_diagnostic)
                    if self._fe_redox_respeciation_diagnostics_this_hr:
                        self._fe_redox_respeciation_diagnostics_this_hr[-1].update(
                            forced_diagnostic
                        )
                    self._last_fe_redox_respeciation_diagnostic = (
                        forced_diagnostic
                    )
                    return

                ceiling_diagnostic: _TotalPressureFo2CeilingAppliedDiagnostic = {
                    'type': 'total_pressure_fo2_ceiling_applied',
                    'status': 'applied',
                    'stored_log10_fO2_before': log_fO2_before,
                    'stored_log10_fO2_after': log_before_forced_reduction,
                    'log10_total_pressure_bar': log10_total_pressure_bar,
                    'o2_routed_to_overhead_mol': buffer_o2_routed_mol,
                    'fe2o3_reduced_mol': 0.0,
                    'fe_split_withheld_by_d496': True,
                    'flags': (
                        ['EXCESS_OXYGEN_TO_GAS']
                        if buffer_o2_routed_mol > OXYGEN_RESERVOIR_NOOP_MOL
                        else []
                    ),
                }
                self._fe_redox_respeciation_diagnostics_this_hr.append(
                    ceiling_diagnostic
                )
                self._last_fe_redox_respeciation_diagnostic = ceiling_diagnostic
                return
            if excess_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                # Drain only this evaporation-owned carrier, including a
                # solid/no-capacity or hot-band refusal. Bubbler passthrough
                # has its own booking and must not be drained a second time.
                # Move the SAME mol: ΔO_atoms = -2n + 2n = 0 exactly.
                self._dispatch_and_commit(
                    ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
                    control_inputs={'dn_to_headspace_mol': excess_o2_mol},
                )
                diagnostic['excess_o2_to_headspace_mol'] = excess_o2_mol
                diagnostic.setdefault('flags', []).append('EXCESS_OXYGEN_TO_GAS')
                self._fe_redox_respeciation_diagnostics_this_hr[-1].update(diagnostic)
        elif self._has_remaining_fe_redox_internal_o2_capacity():
            self._apply_fe_redox_respeciation(
                oxygen_source=FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
            )
        else:
            self._apply_fe_redox_respeciation()

    @staticmethod
    def _o2_equivalent_residual_is_roundoff(
        o2_equiv_mol: float,
        gross_o2_traffic_mol: float,
    ) -> bool:
        # The kg<->mol round trip on two balanced traffic legs accumulates
        # error proportional to gross traffic. A 1e-12 relative band is about
        # 4.5e3 binary64 epsilons, covering the conversions and subtraction
        # while remaining 1e-10% of gross; retain the absolute floor for tiny
        # traffic where a relative comparison alone has no useful scale.
        return abs(o2_equiv_mol) <= max(
            OXYGEN_RESERVOIR_NOOP_MOL,
            1e-12 * gross_o2_traffic_mol,
        )

    def _c6_back_reduction_redox_source_terms_from_transition(
        self,
        transition: LedgerTransition,
        *,
        label: str,
    ) -> Dict[str, float]:
        si_mol = self._transition_species_mol(
            transition,
            side='credits',
            account='process.metal_phase',
            species='Si',
        )
        al_mol = self._transition_species_mol(
            transition,
            side='debits',
            account='process.metal_phase',
            species='Al',
        )
        sio2 = resolve_species_formula('SiO2', self.species_formula_registry)
        al2o3 = resolve_species_formula('Al2O3', self.species_formula_registry)
        si_reduction_o2 = 0.5 * float(sio2.elements.get('O', 0.0) or 0.0) * si_mol
        al_oxidation_o2 = (
            0.5
            * float(al2o3.elements.get('O', 0.0) or 0.0)
            / float(al2o3.elements.get('Al', 1.0) or 1.0)
            * al_mol
        )
        o2_equiv_mol = al_oxidation_o2 - si_reduction_o2
        # The 4 Al : 3 Si back-reduction is stoichiometrically net-zero in
        # O2-equivalent; its kg<->mol residual grows with dose (about
        # 1.4e-14 mol at 50-100 kg Mg), so an absolute cutoff is insufficient.
        gross_o2_mol = abs(al_oxidation_o2) + abs(si_reduction_o2)
        if self._o2_equivalent_residual_is_roundoff(
            o2_equiv_mol,
            gross_o2_mol,
        ):
            return {}
        return {str(label): o2_equiv_mol}

    def _apply_c6_back_reduction_redox_source_terms(
        self,
        transition: LedgerTransition,
        *,
        label: str,
        exchange_direction: str,
    ) -> OxygenReservoirState | None:
        terms = self._c6_back_reduction_redox_source_terms_from_transition(
            transition,
            label=label,
        )
        if not terms:
            return None
        return self._apply_oxygen_reservoir_redox_source_terms(
            terms,
            exchange_direction=exchange_direction,
        )

    def _c7_aluminothermic_redox_source_terms_from_transition(
        self,
        transition: LedgerTransition,
        *,
        label: str,
    ) -> Dict[str, float]:
        ca_mol = self._transition_species_mol(
            transition,
            side='credits',
            account='process.overhead_gas',
            species='Ca',
        )
        if ca_mol <= OXYGEN_RESERVOIR_NOOP_MOL:
            return {}
        al_mol = self._transition_species_mol(
            transition,
            side='debits',
            account=None,
            species='Al',
        )
        al2o3 = resolve_species_formula('Al2O3', self.species_formula_registry)
        al_oxidation_o2 = (
            0.5
            * float(al2o3.elements.get('O', 0.0) or 0.0)
            / float(al2o3.elements.get('Al', 1.0) or 1.0)
            * al_mol
        )
        # 2 Al + 3 CaO -> Al2O3 + 3 Ca: oxidizing 2 mol Al consumes
        # 3 O atoms (1.5 mol O2-equivalent), while releasing 3 mol Ca
        # frees those same 3 O atoms (1.5 mol O2-equivalent). The O-atom
        # balance is 3 = 3, so the net melt-reservoir term is zero regardless
        # of which ledger account supplied the Al.
        ca_release_o2_mol = 0.5 * ca_mol
        o2_equiv_mol = al_oxidation_o2 - ca_release_o2_mol
        gross_o2_traffic_mol = abs(al_oxidation_o2) + abs(ca_release_o2_mol)
        if self._o2_equivalent_residual_is_roundoff(
            o2_equiv_mol,
            gross_o2_traffic_mol,
        ):
            return {}
        return {str(label): o2_equiv_mol}

    def _apply_c7_aluminothermic_redox_source_terms(
        self,
        transition: LedgerTransition,
        *,
        label: str,
        exchange_direction: str,
    ) -> OxygenReservoirState | None:
        terms = self._c7_aluminothermic_redox_source_terms_from_transition(
            transition,
            label=label,
        )
        if not terms:
            return None
        return self._apply_oxygen_reservoir_redox_source_terms(
            terms,
            exchange_direction=exchange_direction,
        )

    def _apply_transition_redox_source_terms(
        self,
        transition: LedgerTransition,
        *,
        label: str,
        target_oxides: Tuple[str, ...],
        exchange_direction: str,
    ) -> OxygenReservoirState | None:
        terms = self._cleaned_melt_reduction_source_terms_from_transition(
            transition,
            label=label,
            target_oxides=target_oxides,
        )
        if not terms:
            return None
        return self._apply_oxygen_reservoir_redox_source_terms(
            terms,
            exchange_direction=exchange_direction,
        )

    @staticmethod
    def _composed_oxygen_reservoir_direction(
        existing_direction: str,
        redox_direction: str,
        *,
        skip_reason: str = '',
    ) -> str:
        # Pipe-delimited components preserve the same-hour headspace exchange
        # label while appending the redox source-term outcome.
        redox_component = str(redox_direction or 'redox_source_terms')
        if skip_reason:
            redox_component = f'{redox_component}:skipped:{skip_reason}'
        components = [
            part for part in str(existing_direction or '').split('|') if part
        ]
        if redox_component not in components:
            components.append(redox_component)
        return '|'.join(components)

    def _accumulate_redox_source_terms_for_hour(
        self,
        attr_name: str,
        terms: Mapping[str, float],
    ) -> None:
        if terms and not getattr(self, '_redox_source_context_this_hr', {}):
            self._redox_source_context_this_hr = (
                self._redox_source_context_for_current_state()
            )
        aggregate = getattr(self, attr_name, None)
        if aggregate is None:
            aggregate = {}
            setattr(self, attr_name, aggregate)
        for label, mol in terms.items():
            key = str(label)
            aggregate[key] = float(aggregate.get(key, 0.0)) + float(mol)

    def _redox_source_context_for_current_state(self) -> Dict[str, Any]:
        campaign = getattr(self.melt, 'campaign', CampaignPhase.IDLE)
        return {
            'campaign': getattr(campaign, 'name', str(campaign)),
            'hour': int(getattr(self.melt, 'hour', 0)),
            'campaign_hour': int(getattr(self.melt, 'campaign_hour', 0)),
        }

    def _stamp_redox_source_context_for_current_state(
        self,
        *,
        force: bool = False,
    ) -> None:
        terms = dict(getattr(self, '_redox_source_terms_this_hr', {}) or {})
        if terms and (
            force or not getattr(self, '_redox_source_context_this_hr', {})
        ):
            self._redox_source_context_this_hr = (
                self._redox_source_context_for_current_state()
            )

    def _record_redox_source_skip_reasons_for_hour(
        self,
        terms: Mapping[str, float],
        reason: str,
    ) -> None:
        reasons = getattr(self, '_redox_source_skip_reasons_this_hr', None)
        if reasons is None:
            reasons = {}
            self._redox_source_skip_reasons_this_hr = reasons
        for label in terms:
            key = str(label)
            existing = str(reasons.get(key, ''))
            parts = [part for part in existing.split('|') if part]
            if reason not in parts:
                parts.append(reason)
            reasons[key] = '|'.join(parts)

    def _record_cost_diagnostic_error(
        self,
        context: str,
        exc: Exception,
    ) -> None:
        message = (
            f"cost_observation_error: {context}: "
            f"{type(exc).__name__}: {exc}"
        )
        try:
            warnings = getattr(self.cost_ledger, "_warnings", None)
            if isinstance(warnings, list):
                warnings.append(message)
        except Exception:
            pass
        _LOGGER.warning("%s", message, exc_info=True)

    def _observe_cost_transition_best_effort(self, **kwargs: Any) -> None:
        try:
            self.cost_ledger.observe_transition(**kwargs)
        except Exception as exc:  # noqa: BLE001 -- cost is diagnostic-only
            self._record_cost_diagnostic_error("observe_transition", exc)

    def _move_cost_inventory_lots_best_effort(self, **kwargs: Any) -> None:
        try:
            self.cost_ledger.move_inventory_lots(**kwargs)
        except Exception as exc:  # noqa: BLE001 -- cost is diagnostic-only
            self._record_cost_diagnostic_error("move_inventory_lots", exc)

    def _move_cost_product_lots_best_effort(self, **kwargs: Any) -> None:
        try:
            self.cost_ledger.move_product_lots(**kwargs)
        except Exception as exc:  # noqa: BLE001 -- cost is diagnostic-only
            self._record_cost_diagnostic_error("move_product_lots", exc)

    def _dispatch_and_commit(
        self,
        intent: ChemistryIntent,
        *,
        control_inputs: Mapping[str, Any],
        transition_source: str = '',
        transition_meta: Mapping[str, Any] | None = None,
    ) -> IntentResult:
        """Dispatch + (if a proposal is returned) commit, in one call.

        F-B1: the simple-site helper covering the 9 dispatch+commit
        callers.  If the provider returns ``transition is None`` the
        per-batch ``_chem_no_op_dispatch_count`` is bumped (F-A4) so a
        replay tool can distinguish "kernel skipped" from "called and
        no-op".  The caller still owns post-commit projection /
        snapshot bookkeeping; the helper only handles the kernel-facing
        plumbing.
        """
        result = self._dispatch_only(intent, control_inputs=control_inputs)
        proposal = result.transition
        if proposal is None:
            # F-A4: counter ticks once per "called and no-op" dispatch.
            # Cheap (single int increment); the planner's shadow trace
            # stays untouched so existing trace replay tools keep their
            # current invariants.
            self._chem_no_op_dispatch_count += 1
            return result
        self._commit_proposal(
            intent,
            proposal,
            diagnostic=result.diagnostic,
            control_inputs=control_inputs,
            transition_source=transition_source,
            transition_meta=transition_meta,
        )
        return result

    def _o2_bubbler_external_o2_overhead_mol(self) -> float:
        return max(
            0.0,
            float(getattr(
                self,
                '_o2_bubbler_external_o2_in_overhead_mol',
                0.0,
            ) or 0.0),
        )

    def _observe_o2_bubbler_external_o2_transition(
        self,
        intent: ChemistryIntent,
        transition: LedgerTransition,
        balances_before: Mapping[str, Mapping[str, float]],
    ) -> None:
        external_o2_mol = self._o2_bubbler_external_o2_overhead_mol()
        o2_molar_mass = OXYGEN_MOLAR_MASS_KG_PER_MOL
        overhead_before_kg = float(
            (balances_before.get('process.overhead_gas', {}) or {}).get(
                OXYGEN_SPECIES,
                0.0,
            )
            or 0.0
        )
        overhead_before_mol = (
            max(0.0, overhead_before_kg / o2_molar_mass)
            if o2_molar_mass > 0.0
            else 0.0
        )
        overhead_debit_mol = self._transition_species_mol(
            transition,
            side='debits',
            account='process.overhead_gas',
            species=OXYGEN_SPECIES,
        )
        if overhead_debit_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            external_before_mol = min(external_o2_mol, overhead_before_mol)
            if (
                external_before_mol > OXYGEN_RESERVOIR_NOOP_MOL
                and overhead_before_mol > OXYGEN_RESERVOIR_NOOP_MOL
            ):
                consumed_external_mol = min(
                    external_before_mol,
                    overhead_debit_mol * external_before_mol / overhead_before_mol,
                )
                external_o2_mol = max(0.0, external_o2_mol - consumed_external_mol)

        if intent == ChemistryIntent.OXYGEN_BUBBLER:
            external_o2_mol += self._transition_species_mol(
                transition,
                side='credits',
                account='process.overhead_gas',
                species=OXYGEN_SPECIES,
            )

        live_overhead_o2_mol = max(
            0.0,
            float(
                self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                    OXYGEN_SPECIES,
                    0.0,
                )
                or 0.0
            ),
        )
        self._o2_bubbler_external_o2_in_overhead_mol = min(
            max(0.0, external_o2_mol),
            live_overhead_o2_mol,
        )

    def _resolve_overhead_headspace_config(
        self, campaign: Optional[CampaignPhase] = None
    ) -> Dict[str, Any]:
        config = dict(DEFAULT_OVERHEAD_HEADSPACE_CONFIG)
        config.update(dict(self.setpoints.get('overhead_headspace', {}) or {}))
        if campaign is not None:
            campaign_cfg = self.campaign_mgr._campaign_config(campaign)
            config.update(dict(campaign_cfg.get('overhead_headspace', {}) or {}))
            runtime_override = self.campaign_mgr._campaign_overrides(campaign)
            config.update(
                dict(runtime_override.get('overhead_headspace', {}) or {})
            )
        return config

    def _resolve_condenser_geometry_config(
        self, campaign: Optional[CampaignPhase] = None
    ) -> Dict[str, Any]:
        from simulator.overhead import validate_condenser_geometry_config

        config = _canonicalize_condenser_geometry_stage_keys(
            copy.deepcopy(self.setpoints.get('condenser_geometry', {}) or {})
        )
        if campaign is not None:
            campaign_cfg = self.campaign_mgr._campaign_config(campaign)
            config = _deep_merge_condenser_geometry(
                config,
                _canonicalize_condenser_geometry_stage_keys(
                    campaign_cfg.get('condenser_geometry', {}) or {}
                ),
            )
            runtime_override = self.campaign_mgr._campaign_overrides(campaign)
            config = _deep_merge_condenser_geometry(
                config,
                _canonicalize_condenser_geometry_stage_keys(
                    runtime_override.get('condenser_geometry', {}) or {}
                ),
            )
        return validate_condenser_geometry_config(
            _canonicalize_condenser_geometry_stage_keys(config)
        )

    def _configure_overhead_headspace(
        self,
        campaign: Optional[CampaignPhase] = None,
        *,
        headspace_config: Optional[Mapping[str, Any]] = None,
        condenser_geometry_config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._overhead_headspace_config = dict(
            headspace_config
            if headspace_config is not None
            else self._resolve_overhead_headspace_config(campaign)
        )
        self._overhead_condenser_geometry_config = copy.deepcopy(
            condenser_geometry_config
            if condenser_geometry_config is not None
            else self._resolve_condenser_geometry_config(campaign)
        )
        if self._overhead_model is not None:
            self._overhead_model.configure_condenser_geometry(
                self._overhead_condenser_geometry_config)
            self._overhead_model.configure_headspace(
                self._overhead_headspace_config)

    def _overhead_headspace_enabled(self) -> bool:
        return bool(self._overhead_headspace_config.get('enabled', False))

    def _resolve_freeze_gate_config(
        self, campaign: Optional[CampaignPhase] = None
    ) -> Dict[str, Any]:
        config = dict(DEFAULT_FREEZE_GATE_CONFIG)
        config.update(dict(self.setpoints.get('freeze_gate', {}) or {}))
        if campaign is not None:
            campaign_cfg = self.campaign_mgr._campaign_config(campaign)
            config.update(dict(campaign_cfg.get('freeze_gate', {}) or {}))
            runtime_override = self.campaign_mgr._campaign_overrides(campaign)
            config.update(dict(runtime_override.get('freeze_gate', {}) or {}))
        return config

    def _configure_freeze_gate(
        self,
        campaign: Optional[CampaignPhase] = None,
        *,
        freeze_gate_config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        previous_config = getattr(self, '_freeze_gate_config', None)
        self._freeze_gate_config = dict(
            freeze_gate_config
            if freeze_gate_config is not None
            else self._resolve_freeze_gate_config(campaign)
        )
        self._freeze_gate_liquid_fraction_cache = None
        if previous_config != self._freeze_gate_config:
            self._freeze_gate_liquid_fraction_curve_memo = {}
        self._freeze_gate_curve_in_progress = False
        self._last_freeze_gate_diagnostic = {}

    def _freeze_gate_enabled(self) -> bool:
        return bool(self._freeze_gate_config.get('enabled', False))

    def _headspace_volume_m3(self) -> float:
        from simulator.overhead import (
            OverheadConfigurationError,
            _required_positive_finite_float,
        )

        if not self._overhead_headspace_enabled():
            return 0.0
        configured = self._overhead_headspace_config.get('volume_m3')
        if configured is not None:
            return _required_positive_finite_float(
                configured,
                'headspace.volume_m3',
            )
        if self._equipment is None:
            self._get_turbine_spec()
        equipment = self._equipment
        if equipment is not None:
            equipment_volume = getattr(equipment, 'headspace_volume_m3', None)
            if equipment_volume is not None:
                return _required_positive_finite_float(
                    equipment_volume,
                    'equipment.headspace_volume_m3',
                )
        raise OverheadConfigurationError(
            'finite headspace requires a positive configured volume_m3'
        )

    def _headspace_temperature_K(self) -> float:
        melt_T_K = float(self.melt.temperature_C) + 273.15
        offset = self._overhead_headspace_config.get('temperature_offset_K')
        if offset is not None:
            if not is_declared_real_scalar(offset, allow_numeric_str=True):
                raise TypeError(
                    'headspace.temperature_offset_K is missing: '
                    'expected a declared real scalar'
                )
            return max(1.0, melt_T_K + float(offset))
        model = str(
            self._overhead_headspace_config.get('temperature_model') or 'melt'
        )
        if model == 'lumped':
            return max(1.0, melt_T_K - 100.0)
        return max(1.0, melt_T_K)

    def _melt_headspace_total_pressure_bar(self) -> float:
        upstream_partials_mbar = getattr(
            self,
            '_melt_headspace_composition_mbar',
            None,
        )
        if upstream_partials_mbar is None:
            raise MeltHeadspaceProjectionError(
                'authoritative melt-headspace pressure requires '
                '_melt_headspace_composition_mbar projection'
            )
        partial_sum_mbar = sum(
            max(0.0, float(value))
            for value in upstream_partials_mbar.values()
        )
        commanded_mbar = max(
            0.0,
            float(getattr(self.melt, 'p_total_mbar', 0.0) or 0.0),
        )
        return max(partial_sum_mbar, commanded_mbar) / 1000.0

    @staticmethod
    def _normalize_condensation_carrier_gas(
        value: Any,
        *,
        allow_unset: bool = True,
    ) -> str:
        from simulator.condensation import _canonical_carrier_gas_key

        return _canonical_carrier_gas_key(value, allow_unset=allow_unset)

    def _resolve_condensation_carrier_gas(self) -> str:
        background = self._normalize_condensation_carrier_gas(
            getattr(self.melt, 'background_gas_species', ''))
        if background:
            return background

        campaign_name = str(getattr(self.melt.campaign, 'name', '') or '')
        campaign_keys = {
            'C2A': ('C2A_continuous', 'C2A'),
            'C2A_STAGED': ('C2A_staged', 'C2A_STAGED'),
        }.get(campaign_name, (campaign_name,))
        campaigns = self.setpoints.get('campaigns', {}) or {}
        if isinstance(campaigns, Mapping):
            for key in campaign_keys:
                cfg = campaigns.get(key, {}) or {}
                if not isinstance(cfg, Mapping):
                    continue
                if 'carrier_gas' not in cfg or cfg.get('carrier_gas') is None:
                    continue
                carrier = self._normalize_condensation_carrier_gas(
                    cfg.get('carrier_gas'),
                    allow_unset=False,
                )
                if carrier:
                    return carrier

        atmosphere_name = str(getattr(self.melt.atmosphere, 'name', '') or '')
        ambient_atmosphere = str(
            getattr(self.melt, 'ambient_atmosphere', '') or '')
        if (
            atmosphere_name == 'CO2_BACKPRESSURE'
            or self._normalize_condensation_carrier_gas(ambient_atmosphere) == 'CO2'
        ):
            return 'CO2'
        if atmosphere_name == 'ARGON_FLOW':
            return 'Ar'
        if atmosphere_name in {
            'CONTROLLED_O2',
            'O2_BACKPRESSURE',
            'CONTROLLED_O2_FLOW',
        }:
            return 'O2'

        return 'N2'

    def _configure_condensation_operating_conditions(
        self,
        evap_flux: EvaporationFlux,
    ) -> None:
        effective_transport_capacity = getattr(
            self,
            '_effective_transport_capacity_this_tick',
            None,
        )
        transport_kwargs = {}
        if effective_transport_capacity is not None:
            transport_kwargs['effective_transport_capacity'] = (
                effective_transport_capacity
            )
        transport = self.overhead_model.estimate_transport_state(
            evap_flux,
            self.melt,
            **transport_kwargs,
        )
        species_formula_registry = getattr(
            self, "species_formula_registry", {}
        )
        partial_pressure_args = (
            (evap_flux, transport['vapor_pressure_mbar'], species_formula_registry)
            if species_formula_registry
            else (evap_flux, transport['vapor_pressure_mbar'])
        )
        self.condensation_model.configure_operating_conditions(
            wall_temperature_C=transport['pipe_temperature_C'],
            overhead_pressure_mbar=transport['pressure_mbar'],
            species_partial_pressures_mbar=(
                self.overhead_model.species_partial_pressures(*partial_pressure_args)
            ),
            pipe_diameter_m=self.overhead_model.pipe_diameter_m,
            # The upstream vapor is evaluated at the melt-side temperature used
            # by the conductance model; the independently scheduled pipe and
            # segment temperatures are liner-wall states, not gas states.
            gas_temperature_C=transport['conductance_temperature_C'],
            stage_area_m2_by_stage=transport['stage_area_m2_by_stage'],
            stage_hydraulic_diameter_m_by_stage=transport[
                'stage_hydraulic_diameter_m_by_stage'
            ],
            stage_area_geometry_provenance_notice=transport.get(
                'stage_area_geometry_provenance_notice', {}),
            pipe_segment_temperatures_C=(
                self.overhead_model.resolve_pipe_segment_temperatures_C(
                    [
                        segment.name
                        for segment in self.condensation_model.pipe_segments
                    ],
                    self.melt,
                )
            ),
            # 0.5.2 Phase B (series-resistance + stir-Sherwood): the
            # stirring state lives on the melt and defaults to axial 6,
            # radial 1. Both axes are passed explicitly below. Radial
            # sets the gas-side Sherwood proxy; stock radial 1 keeps
            # Sh = 3.66, and values above 1 increase Sh. Axial does not
            # enter Sherwood on this route; it remains the legacy
            # diagnostic and metal-stratification input. These operator
            # values are clamped, and a ``None`` field maps to the
            # fail-closed default rather than raising ``TypeError``.
            #
            # 0.5.3 Phase B (2-axis stirring): split the single scalar
            # ``stir_factor`` into ``stir_state.axial`` (evaporation
            # diagnostic and metal-stratification input) +
            # ``stir_state.radial`` (gas-side Sh enhancement).
            # The legacy ``stir_factor=`` kwarg on condensation carries
            # the axial value for audit-history continuity (the legacy
            # field is preserved on ``CondensationModel`` so a
            # downstream auditor can compare requested vs applied per
            # axis); ``radial_stir_factor=`` carries the canonical Sh
            # driver. Both run through ``clamp_stir_factor`` per-axis
            # — see ``simulator/state.py::clamp_stir_state`` for the
            # 2-axis defensive contract.
            stir_factor=clamp_stir_factor(
                getattr(
                    getattr(self.melt, 'stir_state', None),
                    'axial',
                    None,
                )
            ),
            radial_stir_factor=clamp_stir_factor(
                getattr(
                    getattr(self.melt, 'stir_state', None),
                    'radial',
                    None,
                )
            ),
            carrier_gas=self._resolve_condensation_carrier_gas(),
            campaign_name=getattr(self.melt.campaign, 'name', ''),
            campaign_hour=float(self.melt.campaign_hour),
        )

    def _apply_c2a_knudsen_pressure_adjustment(self) -> None:
        if self.melt.campaign not in (
            CampaignPhase.C2A,
            CampaignPhase.C2A_STAGED,
        ):
            return

        from simulator.campaigns import (
            C2A_STAGED_PN2_KNUDSEN_FLOOR_ACTION,
            C2A_STAGED_PN2_SWEEP_MAX_MBAR,
            C2A_STAGED_PN2_SWEEP_MIN_MBAR,
        )

        carrier_gas = self._resolve_condensation_carrier_gas()
        adjustment = self.condensation_model.adjust_c2a_pressure_setpoint(
            requested_p_total_mbar=float(self.melt.p_total_mbar),
            pO2_mbar=float(self.melt.pO2_mbar),
            # Knudsen conductance evaluates the vapor at the melt-side gas
            # temperature; the scheduled pipe temperature is a wall state.
            gas_temperature_C=float(self.melt.temperature_C),
            pipe_diameter_m=self.overhead_model.pipe_diameter_m,
            pN2_min_mbar=C2A_STAGED_PN2_SWEEP_MIN_MBAR,
            pN2_max_mbar=C2A_STAGED_PN2_SWEEP_MAX_MBAR,
            carrier_gas=carrier_gas,
        )
        if adjustment.get('status') != 'applied':
            return

        applied_pN2_mbar = float(adjustment['applied_pN2_mbar'])
        applied_total_mbar = float(adjustment['applied_p_total_mbar'])
        self.melt.p_total_mbar = applied_total_mbar
        self.melt.background_gas_species = carrier_gas
        self.melt.background_gas_mole_fraction = 1.0
        self.overhead.composition[carrier_gas] = applied_pN2_mbar
        self.overhead.pressure_mbar = max(
            float(self.overhead.pressure_mbar),
            applied_total_mbar,
        )
        staged_control = self.campaign_mgr.last_c2a_staged_gas_control
        if isinstance(staged_control, dict):
            staged_control['pN2_mbar'] = applied_pN2_mbar
            staged_control['p_total_mbar'] = applied_total_mbar
            staged_control['pn2_band_action'] = C2A_STAGED_PN2_KNUDSEN_FLOOR_ACTION
            staged_control['knudsen_pressure_adjustment'] = dict(adjustment)
        self.melt.validate_melt_pressures()

    def _apply_teststand_chamber_pressure(self) -> None:
        # Today's process step is one hour. dt_s is that existing hour in
        # seconds, passed through so a later sub-hour step can supply its
        # own length. This method does not add a timestep.
        from simulator.teststand import apply_process_chamber_pressure

        apply_process_chamber_pressure(self, dt_s=3600.0)

    def _active_lab_schedule(self) -> Mapping[str, Any] | None:
        getter = getattr(self.campaign_mgr, "_lab_schedule", None)
        if not callable(getter):
            return None
        # Surface schedules belong to the run, across campaign transitions.
        campaign = (
            self.record.snapshots[0].campaign
            if self.record.snapshots else self.melt.campaign
        )
        return getter(campaign)

    def _active_surface_temperature_schedule(
        self,
    ) -> Mapping[str, Any]:
        schedule = self._active_lab_schedule()
        if schedule is None:
            return {}
        raw = schedule.get("surface_temperature_C", {})
        return raw if isinstance(raw, Mapping) else {}

    def validate_lab_surface_temperature_resolver(self) -> None:
        surface_schedule = self._active_surface_temperature_schedule()
        if self.lab_geometry is None:
            if surface_schedule:
                raise LabGeometryError(
                    "lab_surface_temperature_schedule_without_geometry",
                    "lab_schedule.surface_temperature_C requires lab_geometry",
                )
            return
        self._resolve_lab_surface_temperatures(
            surface_schedule,
            sample_time_h=0.0,
        )

    def _resolve_lab_surface_temperatures(
        self,
        surface_schedule: Mapping[str, Any],
        *,
        sample_time_h: float,
        unavailable: dict[str, str] | None = None,
    ) -> dict[str, float]:
        if self.lab_geometry is None:
            if surface_schedule:
                raise LabGeometryError(
                    "lab_surface_temperature_schedule_without_geometry",
                    "lab_schedule.surface_temperature_C requires lab_geometry",
                )
            return {}
        temperatures_C: dict[str, float] = {}
        for surface in self.lab_geometry.surfaces:
            profile_key = str(getattr(surface, "temperature_profile", "") or "")
            if profile_key:
                if profile_key not in surface_schedule:
                    refusal = LabScheduleValidationError(
                        "lab_schedule_missing_surface_temperature: "
                        f"{profile_key}"
                    )
                    if unavailable is None:
                        raise refusal
                    unavailable[surface.surface_id] = str(refusal)
                    continue
                points = surface_schedule[profile_key]
                try:
                    temperatures_C[surface.surface_id] = interpolate_schedule_points(
                        points,
                        sample_time_h,
                    )
                except LabScheduleValidationError as exc:
                    if unavailable is None:
                        raise
                    from simulator.condensation import DepositionInputRefusal

                    raise DepositionInputRefusal(
                        "T_wall_K", None, f"{profile_key}: {exc}",
                    ) from exc
                continue
            if surface.surface_id in surface_schedule:
                temperatures_C[surface.surface_id] = interpolate_schedule_points(
                    surface_schedule[surface.surface_id],
                    sample_time_h,
                )
                continue
            if surface.temperature_C is None:
                raise LabGeometryError(
                    "missing_lab_surface_temperature_schedule",
                    (
                        f"{surface.surface_id}: temperature_C/wall_temperature_C "
                        "or lab_schedule.surface_temperature_C profile is required"
                    ),
                )
            temperatures_C[surface.surface_id] = float(surface.temperature_C)
        return temperatures_C

    def _apply_lab_surface_temperatures(self, *, sample_time_h: float) -> None:
        surface_schedule = self._active_surface_temperature_schedule()
        if self.lab_geometry is None:
            if surface_schedule:
                raise LabGeometryError(
                    "lab_surface_temperature_schedule_without_geometry",
                    "lab_schedule.surface_temperature_C requires lab_geometry",
                )
            return
        unavailable: dict[str, str] = {}
        temperatures_C = self._resolve_lab_surface_temperatures(
            surface_schedule,
            sample_time_h=sample_time_h,
            unavailable=unavailable,
        )
        self.condensation_model.wall_temperature_input_refusals = unavailable
        self.condensation_model.update_pipe_segment_temperatures(temperatures_C)

    def _headspace_downstream_pressure_bar(
        self,
        effective_transport_capacity=None,
    ) -> float:
        if effective_transport_capacity is not None:
            return effective_transport_capacity.downstream_pressure_bar
        configured = self._overhead_headspace_config.get(
            'downstream_pressure_bar')
        if configured is not None:
            if not is_declared_real_scalar(
                configured,
                allow_numeric_str=True,
            ):
                raise TypeError(
                    'headspace.downstream_pressure_bar is missing: '
                    'expected a declared real scalar'
                )
            configured_pressure_bar = float(configured)
            if not math.isfinite(configured_pressure_bar):
                return math.nan
            return max(0.0, configured_pressure_bar)
        atmosphere_name = getattr(self.melt.atmosphere, 'name', '')
        if atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            return self.overhead_model._resolve_downstream_pressure(
                self.melt,
                None,
            )
        return 0.0

    def _sync_c2a_staged_overhead_gas_control(self) -> None:
        control = getattr(
            self.campaign_mgr, 'last_c2a_staged_gas_control', None)
        if self.melt.campaign != CampaignPhase.C2A_STAGED:
            return
        if not isinstance(control, Mapping):
            return

        pO2_mbar = max(0.0, float(control.get('pO2_mbar', 0.0) or 0.0))
        p_total_mbar = max(
            0.0, float(control.get('p_total_mbar', 0.0) or 0.0))
        pN2_mbar = max(
            0.0,
            float(control.get('pN2_mbar', p_total_mbar - pO2_mbar) or 0.0),
        )

        composition: Dict[str, float] = {}
        if pN2_mbar > 0.0:
            # Kr audit follow-through (NOT-FIXED lens, 2026-07-25): this
            # write is a dead transient today (_reset_gas wipes it before
            # the honest overhead write, no intra-step reader), but a
            # literal 'N2' here is a re-divergence trap — key it off the
            # stamped carrier like every other sweep write.
            _sweep_key = (
                getattr(self.melt, 'background_gas_species', '') or 'N2'
            )
            composition[_sweep_key] = pN2_mbar
        if pO2_mbar > 0.0:
            composition['O2'] = pO2_mbar
        self.overhead.composition = composition
        self.overhead.pressure_mbar = p_total_mbar

    def _headspace_bleed_conductance_kg_s(
        self,
        *,
        species_kg_for_M_avg: Optional[Mapping[str, float]] = None,
    ) -> Any:
        configured = self._overhead_headspace_config.get('conductance_kg_s')
        if configured is None:
            configured = self._overhead_headspace_config.get(
                'conductance_kg_s_per_bar')
        if configured is not None:
            if isinstance(configured, bool):
                return configured
            try:
                value = float(configured)
            except (TypeError, ValueError):
                return configured
            if not math.isfinite(value) or value < 0.0:
                return configured
            return value
        if species_kg_for_M_avg is None:
            species_kg_for_M_avg = self._overhead_holdup_species_kg()
        p_mean_Pa = max(float(self.melt.p_total_mbar) * 100.0, 1.0)
        # This is the upstream-to-vacuum carrying limit C0. Controlled-pO2
        # runtime passes it through the provider-owned flow-capacity result;
        # pressure-bound modes retain the provider's finite-P2 derate.
        return max(
            0.0,
            float(self.overhead_model._pipe_conductance(
                p_mean_Pa,
                self.melt.temperature_C,
                p_downstream_Pa=0.0,
                species_kg_for_M_avg=species_kg_for_M_avg,
            )),
        )

    def _headspace_bleed_conductance_kg_s_per_bar(self) -> float:
        return self._headspace_bleed_conductance_kg_s()

    def _overhead_holdup_mol(self) -> Dict[str, float]:
        return {
            species: float(mol)
            for species, mol in self.atom_ledger.mol_by_account(
                'process.overhead_gas').items()
            if float(mol) > 0.0
        }

    def _overhead_holdup_species_kg(
        self,
        holdup_mol: Optional[Mapping[str, float]] = None,
    ) -> Dict[str, float]:
        basis = self._overhead_holdup_mol() if holdup_mol is None else holdup_mol
        species_kg: Dict[str, float] = {}
        for species, mol in dict(basis or {}).items():
            amount_mol = max(0.0, float(mol))
            if amount_mol <= 0.0:
                continue
            formula = resolve_species_formula(
                species,
                self.atom_ledger.registry,
            )
            species_kg[species] = amount_mol * formula.molar_mass_kg_per_mol()
        return species_kg

    def _overhead_gas_equilibrium_diagnostic(self) -> Dict[str, Any]:
        if self._chem_kernel is None:
            return {}
        result = self._dispatch_only(
            ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM,
            control_inputs={
                'headspace_volume_m3': self._headspace_volume_m3(),
                'headspace_temperature_K': self._headspace_temperature_K(),
            },
        )
        diagnostic = dict(result.diagnostic or {})
        self._last_overhead_gas_equilibrium = diagnostic
        return diagnostic

    def _oxygen_exchange_config(self) -> Dict[str, Any]:
        sso_r = self.setpoints.get('sso_r', {}) or {}
        oxygen_exchange = {}
        if isinstance(sso_r, Mapping):
            oxygen_exchange = dict(sso_r.get('oxygen_exchange', {}) or {})
        return oxygen_exchange

    def _oxygen_exchange_k_m_s(self, T_K: float) -> tuple[float, str]:
        config = self._oxygen_exchange_config()
        declared_values = {
            'T_K': T_K,
            'k_O_ref_m_s': config.get('k_O_ref_m_s', 2.0e-5),
            'k_O_min_m_s': config.get('k_O_min_m_s', 5.0e-6),
            'k_O_max_m_s': config.get('k_O_max_m_s', 5.0e-5),
            'T_ref_K': config.get('T_ref_K', 1773.15),
            'Ea_J_mol': config.get('Ea_J_mol', 150000.0),
        }
        if not all(
            is_declared_real_scalar(value, allow_numeric_str=True)
            for value in declared_values.values()
        ):
            raise ValueError(
                'invalid sso_r.oxygen_exchange numeric config: '
                'missing declared real scalar'
            )
        T_K = float(declared_values['T_K'])
        k_ref = float(declared_values['k_O_ref_m_s'])
        k_min = float(declared_values['k_O_min_m_s'])
        k_max = float(declared_values['k_O_max_m_s'])
        T_ref = float(declared_values['T_ref_K'])
        Ea = float(declared_values['Ea_J_mol'])
        if (
            not all(math.isfinite(value) for value in (
                T_K, k_ref, k_min, k_max, T_ref, Ea
            ))
            or T_K <= 0.0
            or min(k_ref, k_min, k_max, T_ref) <= 0.0
            or Ea < 0.0
            or k_min > k_max
        ):
            raise ValueError(
                'invalid sso_r.oxygen_exchange k_O config: '
                f'k_ref={k_ref:g} k_min={k_min:g} '
                f'k_max={k_max:g} T_ref={T_ref:g}'
            )
        if bool_feature_flag(config, 'temperature_dependence_enabled', True):
            raw = k_ref * math.exp((-Ea / GAS_CONSTANT) * (1.0 / T_K - 1.0 / T_ref))
            source = (
                'findings:baseline_2e-5_arrhenius_Ea_150kJ_'
                'clamped_5e-6_5e-5'
            )
        else:
            raw = k_ref
            source = 'findings:baseline_2e-5_clamped_temperature_dependence_disabled'
        return min(k_max, max(k_min, raw)), source

    def _oxygen_exchange_effective_melt_depth_m(self) -> float:
        config = self._oxygen_exchange_config()
        raw_depth = config.get('effective_melt_depth_m', 0.2)
        if not is_declared_real_scalar(
            raw_depth,
            allow_numeric_str=True,
        ):
            raise ValueError(
                'sso_r.oxygen_exchange.effective_melt_depth_m is missing: '
                'expected a declared real scalar'
            )
        depth = float(raw_depth)
        if not math.isfinite(depth) or depth <= 0.0:
            raise ValueError(
                'sso_r.oxygen_exchange.effective_melt_depth_m must be > 0; '
                f'got {depth!r}'
            )
        return depth

    def _headspace_control_floor_pO2_bar(self) -> float:
        atmosphere_name = str(getattr(self.melt.atmosphere, 'name', '') or '')
        if atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            return max(0.0, float(self.melt.pO2_mbar) / 1000.0)
        return 0.0

    def _headspace_ledger_pO2_bar_from_o2_mol(self, o2_mol: float) -> float:
        o2 = max(0.0, float(o2_mol))
        if o2 <= 0.0:
            # pO2 = n R T / (V 1e5) is identically 0 at n = 0 for any V, so do
            # not query the headspace volume: the typed-refusal resolver may
            # lazily auto-design equipment, and triggering that mid-load
            # (before melt geometry exists) caches a degenerate crucible.
            return 0.0
        volume_m3 = self._headspace_volume_m3()
        T_head_K = self._headspace_temperature_K()
        if volume_m3 <= 0.0 or T_head_K <= 0.0:
            return 0.0
        return o2 * GAS_CONSTANT * T_head_K / (
            volume_m3 * PA_PER_BAR
        )

    def _headspace_o2_mol_for_pO2_bar(self, pO2_bar: float) -> float:
        volume_m3 = self._headspace_volume_m3()
        T_head_K = self._headspace_temperature_K()
        if volume_m3 <= 0.0 or T_head_K <= 0.0:
            return 0.0
        return (
            max(0.0, float(pO2_bar))
            * PA_PER_BAR
            * volume_m3
            / (GAS_CONSTANT * T_head_K)
        )

    def _headspace_floor_o2_mol(self) -> float:
        return self._headspace_o2_mol_for_pO2_bar(self._oxygen_numerical_floor_bar())

    def _effective_headspace_floor_o2_mol(self) -> float:
        return self._headspace_o2_mol_for_pO2_bar(
            max(
                self._headspace_control_floor_pO2_bar(),
                self._oxygen_numerical_floor_bar(),
            )
        )

    def _inert_sweep_transport_pO2_bar(self, head_o2_mol: float) -> float:
        """Inert-sweep transport pO2 for vapor dispatch.

        Formula follows docs-private/research/2026-07-03-live-po2-probe/
        findings.md "Design answer": inert-sweep requested pO2 is incoming
        sweep-gas composition, while O2 made this tick is a ledger product
        drained by the sweep. Transport therefore uses
        max(vacuum_floor, incoming_sweep_pO2, post_sweep_residual_pO2),
        not the pre-sweep closed-headspace ledger pO2.
        """
        incoming_sweep_pO2 = max(0.0, float(self.melt.pO2_mbar) / 1000.0)
        residual_o2_mol = max(0.0, float(head_o2_mol))
        if self._overhead_headspace_enabled() and residual_o2_mol > 0.0:
            holdup_mol = self._overhead_holdup_mol()
            total_mol = sum(holdup_mol.values())
            total_kg = 0.0
            holdup_kg: Dict[str, float] = {}
            for species, mol in holdup_mol.items():
                formula = resolve_species_formula(
                    species,
                    self.atom_ledger.registry,
                )
                species_kg = mol * formula.molar_mass_kg_per_mol()
                holdup_kg[species] = species_kg
                total_kg += species_kg
            if total_mol > 0.0 and total_kg > 0.0:
                volume_m3 = self._headspace_volume_m3()
                T_head_K = self._headspace_temperature_K()
                p_total_bar = 0.0
                if volume_m3 > 0.0 and T_head_K > 0.0:
                    p_total_bar = (
                        total_mol * GAS_CONSTANT * T_head_K
                        / (volume_m3 * PA_PER_BAR)
                    )
                from engines.builtin.overhead_bleed import (
                    compressible_pressure_capacity_fraction,
                )
                pressure_capacity_fraction = (
                    compressible_pressure_capacity_fraction(
                        p_total_bar,
                        self._headspace_downstream_pressure_bar(),
                    )
                )
                bleed_kg = (
                    self._headspace_bleed_conductance_kg_s(
                        species_kg_for_M_avg=holdup_kg,
                    )
                    * pressure_capacity_fraction
                    * 3600.0
                )
                if bleed_kg > 0.0:
                    avg_molar_mass = total_kg / total_mol
                    bleed_total_mol = min(total_mol, bleed_kg / avg_molar_mass)
                    bled_o2_mol = min(
                        residual_o2_mol,
                        residual_o2_mol * bleed_total_mol / total_mol,
                    )
                    residual_o2_mol = max(0.0, residual_o2_mol - bled_o2_mol)
        residual_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(
            residual_o2_mol
        )
        return max(
            self._headspace_equilibrated_pO2_bar(max(incoming_sweep_pO2, residual_pO2)),
            self._oxygen_numerical_floor_bar(),
        )

    def _pn2_sweep_transport_pO2_bar(self, head_o2_mol: float) -> float:
        return self._inert_sweep_transport_pO2_bar(head_o2_mol)

    def _headspace_transport_pO2_bar_from_ledger(
        self,
        ledger_pO2_bar: float,
        *,
        head_o2_mol: Optional[float] = None,
    ) -> float:
        if str(getattr(self.melt.atmosphere, 'name', '') or '') in {
            'PN2_SWEEP',
            'ARGON_FLOW',
        }:
            if head_o2_mol is None:
                head_o2_mol = self._headspace_o2_mol_for_pO2_bar(
                    ledger_pO2_bar
                )
            return self._inert_sweep_transport_pO2_bar(head_o2_mol)
        return max(
            self._headspace_equilibrated_pO2_bar(max(
                float(ledger_pO2_bar), self._headspace_control_floor_pO2_bar(),
            )),
            self._oxygen_numerical_floor_bar(),
        )

    def _refresh_oxygen_reservoir_transport_pO2_for_vapor(
        self,
    ) -> OxygenReservoirState:
        head_o2_mol = max(0.0, float(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
        ))
        ledger_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(head_o2_mol)
        reservoir = self.melt.oxygen_reservoir
        reservoir.headspace_ledger_pO2_bar = ledger_pO2
        reservoir.headspace_transport_pO2_bar = (
            self._headspace_transport_pO2_bar_from_ledger(
                ledger_pO2,
                head_o2_mol=head_o2_mol,
            )
        )
        reservoir.headspace_control_floor_pO2_bar = (
            self._headspace_control_floor_pO2_bar()
        )
        self._sync_oxygen_reservoir_mirror()
        return reservoir

    def _vapor_pressure_transport_pO2_bar(self) -> float:
        transport_pO2 = getattr(self, '_headspace_transport_pO2_bar', None)
        if callable(transport_pO2):
            return float(transport_pO2())
        return float(self._commanded_pO2_bar())

    def _vapor_pressure_dispatch_pO2_bar(self) -> float:
        pO2_bar = self._vapor_pressure_transport_pO2_bar()
        store = _pt0_determinism_store_for(self)
        if store is not None and getattr(store, 'quantize_live_controls', False):
            return float(store.quantized_pO2_bar(self, pO2_bar=pO2_bar))
        return pO2_bar

    def _cleaned_melt_fe_atom_mol(self) -> float:
        total_fe_mol = 0.0
        for species, mol in self.atom_ledger.mol_by_account(
            'process.cleaned_melt'
        ).items():
            if float(mol) <= 0.0:
                continue
            formula = resolve_species_formula(species, self.species_formula_registry)
            total_fe_mol += float(mol) * float(formula.elements.get('Fe', 0.0))
        return max(0.0, total_fe_mol)

    def _fe3_over_sigma_fe_at_fO2(
        self,
        comp: Mapping[str, float],
        *,
        fO2_log: float,
        T_K: float,
        pressure_bar: float,
    ) -> float:
        mol_fractions = melt_mol_fractions_for_kress91(comp)
        if not mol_fractions:
            return 0.0
        return float(kress91_split(
            fO2_log=fO2_log,
            mol_fractions=mol_fractions,
            T_K=T_K,
            pressure_bar=pressure_bar,
        )['fe3'])

    def _melt_redox_capacity_mol_per_ln_fO2(
        self,
        *,
        fO2_log: float,
        T_K: float,
    ) -> float:
        total_fe_mol = self._cleaned_melt_fe_atom_mol()
        if total_fe_mol <= 0.0:
            return 0.0
        comp = self._melt_oxide_wt_pct()
        pressure_bar = floor_vacuum_pressure_bar(
            float(self.melt.p_total_mbar) / 1000.0,
            floor_bar=self._vacuum_floor_bar(),
        )
        eps_log10 = 0.001
        eps_ln = math.log(10.0) * eps_log10
        x_plus = self._fe3_over_sigma_fe_at_fO2(
            comp,
            fO2_log=fO2_log + eps_log10,
            T_K=T_K,
            pressure_bar=pressure_bar,
        )
        x_minus = self._fe3_over_sigma_fe_at_fO2(
            comp,
            fO2_log=fO2_log - eps_log10,
            T_K=T_K,
            pressure_bar=pressure_bar,
        )
        derivative = max(0.0, (x_plus - x_minus) / (2.0 * eps_ln))
        return (total_fe_mol / 4.0) * derivative

    def _sync_oxygen_reservoir_mirror(self) -> None:
        fO2_log = self._finite_oxygen_reservoir_fO2_log(
            self.melt.oxygen_reservoir.melt_intrinsic_fO2_log,
            context='sync_oxygen_reservoir_mirror',
            source_terms_mol_o2_equiv=getattr(
                self,
                '_redox_source_terms_this_hr',
                {},
            ),
        )
        self.melt.fO2_log = fO2_log
        self.melt.melt_fO2_log = fO2_log

    def _current_melt_redox_fO2_log(self) -> float:
        reservoir = getattr(self.melt, 'oxygen_reservoir', None)
        raw = getattr(reservoir, 'melt_intrinsic_fO2_log', None)
        if raw is None:
            raw = getattr(self.melt, 'melt_fO2_log', None)
        if raw is None:
            raw = -9.0
        try:
            fO2_log = float(raw)
        except (TypeError, ValueError):
            self._raise_nonfinite_oxygen_reservoir_fO2(
                raw,
                context='current_melt_redox_fO2_log',
            )
        if not math.isfinite(fO2_log):
            self._raise_nonfinite_oxygen_reservoir_fO2(
                raw,
                context='current_melt_redox_fO2_log',
            )
        return fO2_log

    def _current_melt_redox_reference_T_K(self) -> Optional[float]:
        reservoir = getattr(self.melt, 'oxygen_reservoir', None)
        raw = getattr(reservoir, 'reference_T_K', None)
        if raw is None:
            return None
        try:
            reference_T_K = float(raw)
        except (TypeError, ValueError) as exc:
            raise AccountingError(
                'melt fO2 reference_T_K must be finite positive or None; '
                f'got {raw!r}'
            ) from exc
        if not math.isfinite(reference_T_K) or reference_T_K <= 0.0:
            raise AccountingError(
                'melt fO2 reference_T_K must be finite positive or None; '
                f'got {raw!r}'
            )
        return reference_T_K

    def _oxygen_reservoir_guard_context(
        self,
        *,
        context: str,
        source_terms_mol_o2_equiv: Mapping[str, float] | None = None,
        net_o2_equiv_mol: float | None = None,
        melt_redox_capacity_mol_per_ln_fO2: float | None = None,
        delta_ln_fO2: float | None = None,
        candidate_fO2_log: float | None = None,
    ) -> Dict[str, Any]:
        def _json_safe_number(value: object) -> object:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return repr(value)
            if math.isfinite(number):
                return number
            return repr(value)

        reservoir = getattr(self.melt, 'oxygen_reservoir', None)
        head_o2_mol = float(
            self.atom_ledger.project_account_mol('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
            or 0.0
        )
        payload: Dict[str, Any] = {
            'context': str(context),
            'temperature_C': float(getattr(self.melt, 'temperature_C', 0.0) or 0.0),
            'temperature_K': float(getattr(self.melt, 'temperature_C', 0.0) or 0.0)
            + 273.15,
            'headspace_o2_mol': head_o2_mol,
            'reservoir_fO2_log': _json_safe_number(
                getattr(reservoir, 'melt_intrinsic_fO2_log', None)
            ),
            'reference_T_K': _json_safe_number(
                getattr(reservoir, 'reference_T_K', None)
            ),
            'headspace_ledger_pO2_bar': _json_safe_number(
                getattr(reservoir, 'headspace_ledger_pO2_bar', None)
            ),
            'headspace_transport_pO2_bar': _json_safe_number(
                getattr(reservoir, 'headspace_transport_pO2_bar', None)
            ),
            'headspace_control_floor_pO2_bar': _json_safe_number(
                getattr(reservoir, 'headspace_control_floor_pO2_bar', None)
            ),
            'exchange_direction': getattr(reservoir, 'exchange_direction', ''),
        }
        if source_terms_mol_o2_equiv is not None:
            payload['source_terms_mol_o2_equiv'] = {
                str(label): _json_safe_number(mol)
                for label, mol in source_terms_mol_o2_equiv.items()
            }
        if net_o2_equiv_mol is not None:
            payload['net_o2_equiv_mol'] = _json_safe_number(net_o2_equiv_mol)
        if melt_redox_capacity_mol_per_ln_fO2 is not None:
            payload['melt_redox_capacity_mol_per_ln_fO2'] = _json_safe_number(
                melt_redox_capacity_mol_per_ln_fO2
            )
        if delta_ln_fO2 is not None:
            payload['delta_ln_fO2'] = _json_safe_number(delta_ln_fO2)
        if candidate_fO2_log is not None:
            payload['candidate_fO2_log'] = _json_safe_number(candidate_fO2_log)
        return payload

    def _raise_nonfinite_oxygen_reservoir_fO2(
        self,
        raw: object,
        *,
        context: str,
        source_terms_mol_o2_equiv: Mapping[str, float] | None = None,
        net_o2_equiv_mol: float | None = None,
        melt_redox_capacity_mol_per_ln_fO2: float | None = None,
        delta_ln_fO2: float | None = None,
        candidate_fO2_log: float | None = None,
    ) -> None:
        attribution = self._oxygen_reservoir_guard_context(
            context=context,
            source_terms_mol_o2_equiv=source_terms_mol_o2_equiv,
            net_o2_equiv_mol=net_o2_equiv_mol,
            melt_redox_capacity_mol_per_ln_fO2=melt_redox_capacity_mol_per_ln_fO2,
            delta_ln_fO2=delta_ln_fO2,
            candidate_fO2_log=candidate_fO2_log,
        )
        raise AccountingError(
            'authoritative melt_intrinsic_fO2_log must be finite; '
            f'got {raw!r}; attribution={attribution!r}'
        )

    def _finite_oxygen_reservoir_fO2_log(
        self,
        raw: object,
        *,
        context: str,
        source_terms_mol_o2_equiv: Mapping[str, float] | None = None,
        net_o2_equiv_mol: float | None = None,
        melt_redox_capacity_mol_per_ln_fO2: float | None = None,
        delta_ln_fO2: float | None = None,
        candidate_fO2_log: float | None = None,
    ) -> float:
        try:
            fO2_log = float(raw)
        except (TypeError, ValueError):
            self._raise_nonfinite_oxygen_reservoir_fO2(
                raw,
                context=context,
                source_terms_mol_o2_equiv=source_terms_mol_o2_equiv,
                net_o2_equiv_mol=net_o2_equiv_mol,
                melt_redox_capacity_mol_per_ln_fO2=(
                    melt_redox_capacity_mol_per_ln_fO2
                ),
                delta_ln_fO2=delta_ln_fO2,
                candidate_fO2_log=candidate_fO2_log,
            )
        if not math.isfinite(fO2_log):
            self._raise_nonfinite_oxygen_reservoir_fO2(
                raw,
                context=context,
                source_terms_mol_o2_equiv=source_terms_mol_o2_equiv,
                net_o2_equiv_mol=net_o2_equiv_mol,
                melt_redox_capacity_mol_per_ln_fO2=(
                    melt_redox_capacity_mol_per_ln_fO2
                ),
                delta_ln_fO2=delta_ln_fO2,
                candidate_fO2_log=candidate_fO2_log,
            )
        return fO2_log

    def _refuse_malformed_melt_redox_liquidus_curve(
        self,
        *,
        source: str,
        detail: str,
        malformed_fields: Sequence[str],
    ) -> None:
        reason = 'liquid_fraction_provider_invalid_curve'
        diagnostic = {
            'status': 'invalid',
            'reason': reason,
            'provider': self._liquid_fraction_provider,
            'malformed_fields': list(malformed_fields),
            'detail': detail,
            'source': source,
            'hour': int(self.melt.hour),
            'campaign_hour': int(self.melt.campaign_hour),
            'campaign': self.melt.campaign.name,
        }
        self._last_melt_redox_liquidus_gate_diagnostic = dict(diagnostic)
        self._last_melt_redox_liquid_fraction_diagnostic = dict(diagnostic)
        raise EvaporationFluxRefusal(reason, diagnostic)

    def _validated_melt_redox_liquidus_curve(
        self,
        curve: Mapping[str, Any],
    ) -> dict[str, Any]:
        field = 'solidus_T_C'
        try:
            solidus_T_C = float(curve[field])
            field = 'liquidus_T_C'
            liquidus_T_C = float(curve[field])
        except (KeyError, ValueError) as exc:
            self._refuse_malformed_melt_redox_liquidus_curve(
                source='none:invalid_liquidus_curve',
                detail=str(exc),
                malformed_fields=(field,),
            )

        malformed_bounds = []
        if not math.isfinite(solidus_T_C):
            malformed_bounds.append('solidus_T_C')
        if not math.isfinite(liquidus_T_C):
            malformed_bounds.append('liquidus_T_C')
        if not malformed_bounds and not solidus_T_C < liquidus_T_C:
            malformed_bounds.extend(('solidus_T_C', 'liquidus_T_C'))
        if malformed_bounds:
            self._refuse_malformed_melt_redox_liquidus_curve(
                source='none:invalid_liquidus_bounds',
                detail=(
                    'invalid liquidus bounds: '
                    f'solidus_T_C={solidus_T_C!r}, '
                    f'liquidus_T_C={liquidus_T_C!r}'
                ),
                malformed_fields=malformed_bounds,
            )

        try:
            path = tuple(curve.get('path') or ())
            normalized_path = []
            for point in path:
                temperature_C, liquid_fraction = point
                temperature_C = float(temperature_C)
                liquid_fraction = float(liquid_fraction)
                if not (
                    math.isfinite(temperature_C)
                    and math.isfinite(liquid_fraction)
                ):
                    raise ValueError('non-finite liquidus path knot')
                normalized_path.append((temperature_C, liquid_fraction))
            if not normalized_path:
                raise IndexError('empty liquidus path')
        except (IndexError, KeyError, ValueError) as exc:
            self._refuse_malformed_melt_redox_liquidus_curve(
                source='none:invalid_liquid_fraction_curve',
                detail=str(exc),
                malformed_fields=('path',),
            )

        normalized_curve = dict(curve)
        normalized_curve['solidus_T_C'] = solidus_T_C
        normalized_curve['liquidus_T_C'] = liquidus_T_C
        normalized_curve['path'] = tuple(normalized_path)
        return normalized_curve

    def _melt_redox_liquid_fraction_at_temperature(
        self,
        curve: Mapping[str, Any],
        temperature_C: float,
    ) -> float:
        try:
            liquid_fraction = float(
                self._interpolate_freeze_gate_curve(curve, temperature_C)
            )
        except (IndexError, KeyError, ValueError) as exc:
            field = (
                str(exc.args[0])
                if isinstance(exc, KeyError) and exc.args
                else 'path'
            )
            self._refuse_malformed_melt_redox_liquidus_curve(
                source='none:invalid_liquid_fraction_curve',
                detail=str(exc),
                malformed_fields=(field,),
            )
        if not math.isfinite(liquid_fraction):
            self._refuse_malformed_melt_redox_liquidus_curve(
                source='none:nonfinite_liquid_fraction',
                detail=f'non-finite liquid_fraction={liquid_fraction!r}',
                malformed_fields=('liquid_fraction',),
            )
        return max(0.0, min(1.0, liquid_fraction))

    def _melt_redox_liquidus_floor_fallback(
        self,
        *,
        source: str,
        reason: str,
        liquidus_status: _MeltRedoxLiquidusStatus,
        redox_state: RedoxState | None = None,
    ) -> _MeltRedoxLiquidusFloorFallback:
        fallback = _MeltRedoxLiquidusFloorFallback(
            source=source,
            reason=reason,
            liquidus_status=liquidus_status,
            redox_state_identity=redox_state,
            verdict_identity=(
                getattr(
                    self,
                    '_freeze_gate_current_magemin_domain_identity',
                    None,
                )
                if getattr(self, '_liquid_fraction_provider', None) == 'magemin'
                else None
            ),
        )
        diagnostic = {
            'status': 'liquidus_unavailable_floor_fallback',
            'source': source,
            'reason': reason,
            'liquidus_status': liquidus_status,
            'floor_T_C': KRESS91_LIQUID_CALIBRATION_MIN_T_C,
            'hour': int(self.melt.hour),
            'campaign_hour': int(self.melt.campaign_hour),
            'campaign': self.melt.campaign.name,
        }
        self._last_melt_redox_liquidus_gate_diagnostic = dict(diagnostic)
        fallback_diagnostics = getattr(
            self,
            '_melt_redox_liquidus_gate_fallback_diagnostics',
            None,
        )
        if not isinstance(fallback_diagnostics, deque):
            fallback_diagnostics = deque(
                fallback_diagnostics or (),
                maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN,
            )
        fallback_diagnostics.append(dict(diagnostic))
        self._melt_redox_liquidus_gate_fallback_diagnostics = fallback_diagnostics
        self._melt_redox_liquidus_gate_fallback_count = int(
            getattr(self, '_melt_redox_liquidus_gate_fallback_count', 0) or 0
        ) + 1
        fallback_hourly = getattr(
            self,
            '_melt_redox_liquidus_gate_fallback_hourly',
            None,
        )
        if not isinstance(fallback_hourly, deque):
            fallback_hourly = deque(
                fallback_hourly or (),
                maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN,
            )
        hour_key = (
            diagnostic['campaign'],
            diagnostic['hour'],
            diagnostic['campaign_hour'],
        )
        if fallback_hourly:
            last_hour = fallback_hourly[-1]
            last_hour_key = (
                last_hour.get('campaign'),
                last_hour.get('hour'),
                last_hour.get('campaign_hour'),
            )
        else:
            last_hour_key = None
        if last_hour_key == hour_key:
            updated_hour = dict(fallback_hourly[-1])
            updated_hour['count'] = int(updated_hour.get('count', 0)) + 1
            fallback_hourly[-1] = updated_hour
        else:
            fallback_hourly.append({
                'campaign': diagnostic['campaign'],
                'hour': diagnostic['hour'],
                'campaign_hour': diagnostic['campaign_hour'],
                'count': 1,
            })
        self._melt_redox_liquidus_gate_fallback_hourly = fallback_hourly
        return fallback

    def _melt_redox_liquidus_gate_fallback_summary(self) -> Dict[str, Any]:
        total_count = int(
            getattr(self, '_melt_redox_liquidus_gate_fallback_count', 0) or 0
        )
        if total_count <= 0:
            return {}
        recent = getattr(
            self,
            '_melt_redox_liquidus_gate_fallback_diagnostics',
            (),
        )
        hourly = getattr(
            self,
            '_melt_redox_liquidus_gate_fallback_hourly',
            (),
        )
        return {
            'engaged': True,
            'total_count': total_count,
            'history_maxlen': _MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN,
            'recent': [dict(item) for item in recent],
            'recent_hourly': [dict(item) for item in hourly],
        }

    def _record_degraded_path_engagement(
        self,
        path: str,
        *,
        count: int,
    ) -> None:
        if path not in DEGRADED_PATH_ENGAGEMENT_KEYS:
            raise ValueError(f'unknown degraded path engagement key: {path!r}')
        count = int(count)
        if count <= 0:
            return

        summary = self._degraded_path_engagement.setdefault(
            path,
            {'total_count': 0, 'by_hour': []},
        )
        # Diagnostic count is the number of records/species/calls that exercised
        # this path, never a mass or mole quantity used by simulation arithmetic.
        summary['total_count'] = int(summary['total_count']) + count
        campaign = str(getattr(self.melt.campaign, 'name', self.melt.campaign))
        hour_row = {
            'campaign': campaign,
            'hour': int(self.melt.hour),
            'campaign_hour': int(self.melt.campaign_hour),
            'count': count,
        }
        by_hour = summary['by_hour']
        hour_key = (campaign, hour_row['hour'], hour_row['campaign_hour'])
        if by_hour:
            previous = by_hour[-1]
            previous_key = (
                previous.get('campaign'),
                previous.get('hour'),
                previous.get('campaign_hour'),
            )
        else:
            previous_key = None
        if previous_key == hour_key:
            by_hour[-1] = {
                **previous,
                'count': int(previous.get('count', 0)) + count,
            }
        else:
            by_hour.append(hour_row)

    def _degraded_path_engagement_summary(self) -> Dict[str, Dict[str, Any]]:
        return {
            path: {
                'total_count': int(summary.get('total_count', 0) or 0),
                'by_hour': [
                    dict(row) for row in list(summary.get('by_hour', ()) or ())
                ],
            }
            for path, summary in self._degraded_path_engagement.items()
        }

    def _silent_zero_diagnostic_payload(self) -> Dict[str, Any]:
        """b-149: typed silent-zero notes for this hour (diagnostic only)."""

        from simulator.silent_zero import silent_zero_diagnostic

        return silent_zero_diagnostic(self)

    @staticmethod
    def _melt_redox_gate_authority_provenance(
        gate_authority: _MeltRedoxGateAuthority,
    ) -> Dict[str, Any]:
        if isinstance(gate_authority, _MeltRedoxLiquidusFloorFallback):
            return {
                'kind': 'fallback',
                'fallback_status': 'liquidus_unavailable_floor_fallback',
                'source': gate_authority.source,
                'reason': gate_authority.reason,
                'liquidus_status': gate_authority.liquidus_status,
                'floor_T_C': KRESS91_LIQUID_CALIBRATION_MIN_T_C,
            }
        if isinstance(gate_authority, Mapping):
            is_floor = (
                gate_authority.get('source')
                == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
            )
            return {
                'kind': 'real',
                'fallback_status': 'not_engaged',
                'source': gate_authority.get('source', 'liquidus_solidus'),
                'solidus_T_C': gate_authority.get('solidus_T_C'),
                'liquidus_T_C': (
                    float(KRESS91_LIQUID_CALIBRATION_MIN_T_C)
                    if is_floor
                    else gate_authority.get('liquidus_T_C')
                ),
            }
        return {
            'kind': 'real',
            'fallback_status': 'not_engaged',
            'source': 'none:liquidus_gate_in_progress',
        }

    def _melt_redox_transition_provenance(
        self,
        gate_authority: _MeltRedoxGateAuthority,
    ) -> tuple[str, Dict[str, Any]]:
        provenance = self._melt_redox_gate_authority_provenance(
            gate_authority
        )
        return (
            f"melt_redox_gate_authority:{provenance['kind']}",
            {'melt_redox_gate_authority': provenance},
        )

    def _resolved_melt_redox_gate_authority(
        self,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
        *,
        redox_state: RedoxState | None = None,
    ) -> _MeltRedoxGateAuthority:
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        if gate_authority is _RESOLVE_MELT_REDOX_GATE_AUTHORITY:
            has_pin, pinned_authority, reestablish_pin = (
                self._melt_redox_gate_current_hour_pin(
                    **redox_state_kwargs,
                )
            )
            if has_pin:
                if isinstance(pinned_authority, Mapping):
                    return pinned_authority['curve']
                return pinned_authority
            if reestablish_pin:
                return self._establish_melt_redox_gate_authority_for_current_hour(
                    **redox_state_kwargs,
                )
            return self._melt_redox_liquidus_gate_curve(
                **redox_state_kwargs,
            )
        if gate_authority is None:
            return gate_authority
        if isinstance(gate_authority, _MeltRedoxLiquidusFloorFallback):
            if gate_authority is getattr(
                self,
                '_melt_redox_gate_authority_this_tick',
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
            ):
                has_pin, pinned_authority, _ = (
                    self._melt_redox_gate_current_hour_pin(
                        **redox_state_kwargs,
                    )
                )
                if has_pin:
                    return pinned_authority
                return self._establish_melt_redox_gate_authority_for_current_hour(
                    **redox_state_kwargs,
                )
            if self._liquid_fraction_provider == 'magemin':
                verdict, _ = self._melt_redox_gate_current_pin_verdict()
                if not self._melt_redox_gate_pin_verdicts_match(
                    verdict,
                    gate_authority.verdict_identity,
                ):
                    return self._establish_melt_redox_gate_authority_for_current_hour(
                        **redox_state_kwargs,
                    )
            if not redox_state_cache_identity_matches(
                redox_state,
                gate_authority.redox_state_identity,
            ):
                return self._establish_melt_redox_gate_authority_for_current_hour(
                    **redox_state_kwargs,
                )
            return gate_authority
        if isinstance(gate_authority, Mapping):
            pinned_authority = getattr(
                self,
                '_melt_redox_gate_authority_this_tick',
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
            )
            if gate_authority is pinned_authority:
                has_pin, _, _ = self._melt_redox_gate_current_hour_pin(
                    **redox_state_kwargs,
                )
                if has_pin:
                    return gate_authority['curve']
                return self._establish_melt_redox_gate_authority_for_current_hour(
                    **redox_state_kwargs,
                )
            if gate_authority.get('disposition') == 'replay':
                return None
            if (
                gate_authority.get('disposition')
                in _MELT_REDOX_GATE_PIN_DISPOSITIONS
            ):
                if self._melt_redox_gate_record_is_admitted(
                    gate_authority,
                    **redox_state_kwargs,
                ):
                    return gate_authority['curve']
                return None
            return gate_authority
        raise TypeError(f'invalid melt redox gate authority: {gate_authority!r}')

    def _melt_redox_gate_record_is_admitted(
        self,
        value: Any,
        *,
        redox_state: RedoxState | None = None,
    ) -> bool:
        if not _melt_redox_gate_authority_is_pin_candidate(value):
            return False
        from simulator.engine_binding_admission import (
            gate_curve_memo_reuse_eligible,
        )

        return gate_curve_memo_reuse_eligible(
            self,
            value['curve'],
            value.get('origin'),
            fresh_evidence=False,
            redox_state=redox_state,
        )

    def _melt_redox_gate_current_pin_verdict(
        self,
    ) -> tuple[MAGEMinDomainIdentity | None, bool]:
        if getattr(self, '_liquid_fraction_provider', None) != 'magemin':
            return None, True
        from simulator.melt_backend.magemin import MAGEMinDomainIdentity

        try:
            provider_inputs = self._silicate_provider_melt_inputs(
                ChemistryIntent.GATE_LIQUID_FRACTION,
            )
            if provider_inputs is None:
                identity = None
                domain_reason = 'liquidus_domain_identity_unavailable:no_provider_inputs'
            else:
                identity, domain_reason = (
                    self._freeze_gate_magemin_domain_identity_and_reason(
                        provider_inputs,
                    )
                )
        except Exception as exc:
            # The store's canonicalizer and backend projection can both fail.
            # As in the liquid FeO domain, retain the failure on an unknown
            # identity, which cannot match or advance a same-hour pin.
            domain_reason = f'liquidus_domain_identity_unavailable:{type(exc).__name__}'
            identity = None
        if not isinstance(identity, MAGEMinDomainIdentity):
            identity = MAGEMinDomainIdentity(
                'unknown', 'unknown', None,
                domain_reason or 'liquidus_domain_identity_unavailable',
            )
        return (
            identity,
            domain_reason is None
            and identity.reusable
            and identity.projection_threshold_verdict == 'clear',
        )

    def _melt_redox_gate_current_hour_pin(
        self,
        *,
        redox_state: RedoxState | None = None,
    ) -> tuple[bool, _MeltRedoxGateAuthority, bool]:
        """Return a matching pin and whether a same-hour pin was invalidated."""
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        pinned_hour = getattr(
            self,
            '_melt_redox_gate_authority_tick_hour',
            None,
        )
        pinned_authority = getattr(
            self,
            '_melt_redox_gate_authority_this_tick',
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
        )
        if pinned_authority is _RESOLVE_MELT_REDOX_GATE_AUTHORITY:
            return False, None, False
        if not (
            _melt_redox_gate_authority_is_pin_candidate(pinned_authority)
            or isinstance(pinned_authority, _MeltRedoxLiquidusFloorFallback)
        ):
            return False, None, False
        if pinned_hour != int(self.melt.hour):
            self._melt_redox_gate_authority_this_tick = (
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            )
            self._melt_redox_gate_authority_tick_hour = None
            self._melt_redox_gate_authority_tick_verdict_identity = None
            return False, None, False
        # The validation-map runner marks its sampled row explicitly, allowing
        # the identity owner to retain the first clear liquidus across that
        # row's redox substeps. Standalone reads still require an exact verdict.
        row_pin_active = (
            getattr(
                self,
                '_melt_redox_gate_authority_row_pin_hour',
                None,
            )
            == int(self.melt.hour)
        )
        current_verdict, _ = self._melt_redox_gate_current_pin_verdict()
        pinned_verdict = getattr(
            self,
            '_melt_redox_gate_authority_tick_verdict_identity',
            None,
        )
        row_pin_can_advance_verdict = (
            row_pin_active
            and current_verdict is not None
            and current_verdict.permits_clear_row_pin_advance_from(
                pinned_verdict
            )
        )

        if isinstance(pinned_authority, _MeltRedoxLiquidusFloorFallback):
            verdict_matches = self._melt_redox_gate_pin_verdicts_match(
                current_verdict,
                pinned_verdict,
            )
            redox_state_matches = redox_state_cache_identity_matches(
                redox_state,
                pinned_authority.redox_state_identity,
            )
            if (
                verdict_matches or row_pin_can_advance_verdict
            ) and redox_state_matches:
                if row_pin_can_advance_verdict and not verdict_matches:
                    self._melt_redox_gate_authority_tick_verdict_identity = (
                        current_verdict
                    )
                return True, pinned_authority, False
            # Preserve the floor fallback until its changed identity's
            # replacement resolves; typed refusal must leave retries possible.
            return False, None, True

        verdict_matches = self._melt_redox_gate_pin_verdicts_match(
            current_verdict,
            pinned_verdict,
        )
        if isinstance(pinned_authority, Mapping):
            from simulator.engine_binding_admission import (
                gate_curve_memo_origin_matches,
            )

            authority_is_reusable = (
                _melt_redox_gate_authority_is_pin_candidate(pinned_authority)
                and gate_curve_memo_origin_matches(
                    self,
                    pinned_authority['curve'],
                    pinned_authority.get('origin'),
                    fresh_evidence=False,
                    **redox_state_kwargs,
                )
            )
        else:
            authority_is_reusable = redox_state_cache_identity_matches(
                redox_state,
                pinned_authority.redox_state_identity,
            )
        if (
            verdict_matches or row_pin_can_advance_verdict
        ) and authority_is_reusable:
            if row_pin_can_advance_verdict and not verdict_matches:
                self._melt_redox_gate_authority_tick_verdict_identity = (
                    current_verdict
                )
            return True, pinned_authority, False

        # Do not discard a same-hour pin before its replacement succeeds. A
        # typed refusal leaves it available to trigger another refresh.
        return False, None, True

    def _melt_redox_gate_verdict_matches_current(
        self,
        *,
        redox_state: RedoxState | None = None,
    ) -> bool:
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        return self._melt_redox_gate_current_hour_pin(
            **redox_state_kwargs,
        )[0]

    def _establish_melt_redox_gate_authority_for_current_hour(
        self,
        *,
        redox_state: RedoxState | None = None,
    ) -> _MeltRedoxGateAuthority:
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        current_hour = int(self.melt.hour)
        has_pin, pinned_authority, pin_invalidated = (
            self._melt_redox_gate_current_hour_pin(
                **redox_state_kwargs,
            )
        )
        if has_pin:
            if isinstance(pinned_authority, Mapping):
                return pinned_authority['curve']
            return pinned_authority
        authority = self._melt_redox_liquidus_gate_record(
            **redox_state_kwargs,
        )
        if pin_invalidated and authority is not None:
            # Resolution succeeded, so the stale authority no longer needs to
            # survive as a retry trigger. A refusal exits above before this.
            self._melt_redox_gate_authority_this_tick = (
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            )
            self._melt_redox_gate_authority_tick_hour = None
            self._melt_redox_gate_authority_tick_verdict_identity = None
        if _melt_redox_gate_authority_is_pin_candidate(authority):
            verdict_identity, _ = (
                self._melt_redox_gate_current_pin_verdict()
            )
            self._melt_redox_gate_authority_this_tick = authority
            self._melt_redox_gate_authority_tick_hour = current_hour
            self._melt_redox_gate_authority_tick_verdict_identity = (
                verdict_identity
            )
        if (
            not isinstance(authority, Mapping)
            and authority is not None
            and (
                isinstance(authority, _MeltRedoxLiquidusFloorFallback)
                or not isinstance(
                    getattr(self, '_last_reduced_real_replay_notices', None),
                    list,
                )
            )
        ):
            self._melt_redox_gate_authority_this_tick = authority
            self._melt_redox_gate_authority_tick_hour = current_hour
            verdict_identity, _ = (
                self._melt_redox_gate_current_pin_verdict()
            )
            self._melt_redox_gate_authority_tick_verdict_identity = (
                verdict_identity
            )
        if isinstance(authority, _MeltRedoxLiquidusFloorFallback):
            # Keep a typed Kress fallback as the current retained gate curve
            # too, so a caller refreshing a changed PT-0 pin can update its
            # key against this fallback's full same-hour identity.
            self._liquid_feo_resolved_curve_hour = current_hour
            self._liquid_feo_resolved_curve = authority
            self._liquid_feo_resolved_curve_domain_identity = getattr(
                self,
                '_freeze_gate_current_magemin_domain_identity',
                None,
            )
            self._liquid_feo_resolved_curve_redox_state = (
                redox_state or authority.redox_state_identity
            )
            # The caller that detected a replay-key change refreshes the key
            # after this replacement returns. Do not leave the old replay
            # identity attached to the new fallback while it is being resolved.
            self._liquid_feo_resolved_curve_replay_key = None
        if (
            isinstance(authority, Mapping)
            and isinstance(authority.get('curve'), Mapping)
        ):
            # Live authority is retained in the tick pin. Only replay and
            # memo-hit records also populate the retained-hour fast path.
            curve = authority['curve']
            is_floor_curve = (
                curve.get('source')
                == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
            )
            self._liquid_feo_resolved_curve_hour = (
                current_hour
                if is_floor_curve or authority.get('disposition') != 'live'
                else None
            )
            self._liquid_feo_resolved_curve = curve
            self._liquid_feo_resolved_curve_domain_identity = getattr(
                self,
                '_freeze_gate_current_magemin_domain_identity',
                None,
            )
            self._liquid_feo_resolved_curve_redox_state = redox_state
            if authority.get('disposition') != 'replay':
                self._liquid_feo_resolved_curve_replay_key = None
            return curve
        return authority

    def _clear_melt_redox_gate_authority_for_completed_hour(
        self,
        completed_hour: int,
    ) -> None:
        if getattr(
            self,
            '_melt_redox_gate_authority_tick_hour',
            None,
        ) != int(completed_hour):
            return
        self._melt_redox_gate_authority_this_tick = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        )
        self._melt_redox_gate_authority_tick_hour = None
        self._melt_redox_gate_authority_tick_verdict_identity = None

    def _melt_redox_gate_pin_verdicts_match(
        self,
        current_verdict: MAGEMinDomainIdentity | None,
        pinned_verdict: MAGEMinDomainIdentity | None,
    ) -> bool:
        """Use the owner identity's match rule for every hourly MAGEMin pin.

        Other providers do not use MAGEMin domain identities.

        For MAGEMin, this is the cache key's exact comparison rule.
        MAGEMinDomainIdentity.matches owns reusability and compares the
        evaluated silica verdict, projection-threshold verdict, certified
        band, and typed refusal reason.

        A projection refusal can still be reusable when its identity is
        reusable. The submitted-bulk pass flag is not a second pin key.
        Matching refusals reuse the hourly authority; a changed reason
        forces a fresh resolution.

        Missing or unknown identities still fail through matches and cannot
        reuse an authority. This keeps cache and pin decisions aligned and
        avoids repeated dispatches for an unchanged refused domain.
        """
        if getattr(self, '_liquid_fraction_provider', None) != 'magemin':
            return True
        return (
            current_verdict is not None
            and current_verdict.matches(pinned_verdict)
        )

    def _melt_redox_liquidus_gate_curve(
        self,
        *,
        redox_state: RedoxState | None = None,
    ) -> Mapping[str, Any] | _MeltRedoxLiquidusFloorFallback | None:
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        authority = self._melt_redox_liquidus_gate_record(
            **redox_state_kwargs,
        )
        if (
            isinstance(authority, Mapping)
            and isinstance(authority.get('curve'), Mapping)
        ):
            return authority['curve']
        return authority

    def _melt_redox_liquidus_gate_record(
        self,
        *,
        redox_state: RedoxState | None = None,
    ) -> Mapping[str, Any] | _MeltRedoxLiquidusFloorFallback | None:
        from simulator.engine_binding_admission import (
            gate_curve_memo_reuse_eligible,
        )
        from simulator.reduced_real_determinism import (
            GATE_CURVE_DOMAIN_KEYS,
            GATE_CURVE_NOTICE_KEYS,
            _identity_gate_curve,
            _gate_curve_live_publication,
            gate_curve_memo_record,
            gate_curve_memo_is_cacheable,
            record_repair_notice,
        )
        from simulator.vapour_rail.run_disclosure import (
            _accept_stored_gate_memo,
            _gate_memo_disclosures_unrecorded_marker,
        )

        self._melt_redox_gate_runtime_curve = None
        self._melt_redox_gate_runtime_redox_state = None

        def _carried_disclosures(
            source: Mapping[str, Any] | None,
        ) -> dict[str, Any]:
            # Normalization rebuilds the record. A measured disclosure field,
            # including [], must survive that rebuild. Absence stays absent.
            if isinstance(source, Mapping) and "law_disclosures" in source:
                return {"law_disclosures": source.get("law_disclosures")}
            return {}

        def _carried_provider_diagnostic(
            source: Mapping[str, Any] | None,
        ) -> dict[str, Any]:
            diagnostic = (
                source.get("provider_diagnostic")
                if isinstance(source, Mapping)
                else None
            )
            return (
                {"provider_diagnostic": diagnostic}
                if isinstance(diagnostic, Mapping)
                else {}
            )

        self._last_reduced_real_replay_notices = None
        pressure_bar = float(self.melt.p_total_mbar) / 1000.0
        fO2_log = float(self._current_melt_redox_fO2_log())
        fO2_log, redox_state = normalize_redox_state(
            fO2_log,
            redox_state,
        )
        redox_state_kwargs = _non_absolute_redox_state_kwargs(redox_state)
        redox_key_fO2_log = self._freeze_gate_redox_key_fO2_log(
            fO2_log=fO2_log,
        )
        key, magemin_domain_reason = self._freeze_gate_cache_key_and_domain(
            pressure_bar=pressure_bar,
            fO2_log=redox_key_fO2_log,
            **redox_state_kwargs,
        )
        magemin_domain_identity = getattr(
            self,
            '_freeze_gate_current_magemin_domain_identity',
            None,
        )
        magemin_identity_reusable = (
            self._liquid_fraction_provider != 'magemin'
            or (
                magemin_domain_identity is not None
                and magemin_domain_identity.reusable
            )
        )
        cache = getattr(self, '_freeze_gate_liquid_fraction_cache', None)
        curve = cache.get('curve') if isinstance(cache, dict) else None
        cache_notices = cache.get('repair_notices') if isinstance(cache, dict) else None
        record = None
        unrecorded_law_disclosures = False
        cache_hit = bool(
            magemin_domain_reason is None
            and magemin_identity_reusable
            and isinstance(cache, dict)
            and cache.get('key') == key
            and cache.get('disposition') in {'live', 'memo-hit'}
            and isinstance(curve, Mapping)
            and gate_curve_memo_is_cacheable(
                self,
                curve,
                cache.get('provider_outcome'),
                disposition=cache.get('disposition', 'live'),
            )
            and isinstance(cache_notices, list)
            and gate_curve_memo_reuse_eligible(
                self,
                curve,
                cache.get('origin'),
                fresh_evidence=False,
                redox_state=redox_state,
            )
        )
        published_cache = None
        if cache_hit:
            accepted, published_cache = _accept_stored_gate_memo(
                cache,
                owner=self,
            )
            if not accepted:
                cache_hit = False
            else:
                unrecorded_law_disclosures = published_cache is None
        if not cache_hit:
            curve = None
        else:
            record = gate_curve_memo_record(
                curve,
                cache.get('origin'),
                cache_notices,
                'memo-hit',
                provider_outcome=cache.get('provider_outcome'),
                **_carried_provider_diagnostic(cache),
                **(
                    {'law_disclosures': published_cache}
                    if published_cache is not None
                    else {}
                ),
            )

        memo = getattr(
            self,
            '_freeze_gate_liquid_fraction_curve_memo',
            None,
        )
        core_memo_hit = False
        if (
            curve is None
            and magemin_domain_reason is None
            and magemin_identity_reusable
            and isinstance(memo, dict)
        ):
            memoized_record = memo.get(key)
            if (
                isinstance(memoized_record, Mapping)
                and isinstance(memoized_record.get('curve'), Mapping)
                and memoized_record.get('disposition') in {'live', 'memo-hit'}
                and gate_curve_memo_is_cacheable(
                    self,
                    memoized_record['curve'],
                    memoized_record.get('provider_outcome'),
                    disposition=memoized_record.get('disposition', 'live'),
                )
                and gate_curve_memo_reuse_eligible(
                    self,
                    memoized_record['curve'],
                    memoized_record.get('origin'),
                    fresh_evidence=False,
                    redox_state=redox_state,
                )
            ):
                accepted, published_memo = _accept_stored_gate_memo(
                    memoized_record,
                    owner=self,
                )
                if not accepted:
                    memo.pop(key, None)
                else:
                    unrecorded_law_disclosures = published_memo is None
                    record = gate_curve_memo_record(
                        memoized_record['curve'],
                        memoized_record.get('origin'),
                        memoized_record.get('repair_notices'),
                        'memo-hit',
                        provider_outcome=memoized_record.get(
                            'provider_outcome'
                        ),
                        **_carried_provider_diagnostic(memoized_record),
                        **(
                            {'law_disclosures': published_memo}
                            if published_memo is not None
                            else {}
                        ),
                    )
                    curve = record['curve']
                    cache_notices = record['repair_notices']
                    core_memo_hit = True
            elif memoized_record is not None:
                memo.pop(key, None)

        gate_curve_in_progress = (
            bool(getattr(self, '_freeze_gate_curve_in_progress', False))
            or (
                isinstance(cache, dict)
                and cache.get('status') == 'computing'
            )
        )
        if curve is None and gate_curve_in_progress:
            # During curve construction this redox capacity read is bootstrap
            # context, not ledger authority; the outer stored curve serves later
            # redox reads after the in-progress provider call finishes.
            self._last_melt_redox_liquidus_gate_diagnostic = {
                'status': 'unavailable',
                'source': 'none:liquidus_gate_in_progress',
            }
            return None
        if curve is None:
            from simulator.melt_backend.liquidus import LiquidusSampleError

            liquidus_provider_failures = (
                ProviderUnavailableError,
                LiquidusSampleError,
            ) + _liquidus_engine_exceptions()
            if (
                isinstance(cache, dict)
                and cache.get('status') != 'computing'
                and cache.get('key') == key
                and not cache_hit
            ):
                self._freeze_gate_liquid_fraction_cache = None
                cache = None
            try:
                record = self._freeze_gate_curve_record(
                    **redox_state_kwargs,
                )
                curve = record['curve']
                replay_notices = getattr(
                    self,
                    '_last_reduced_real_replay_notices',
                    None,
                )
                if isinstance(replay_notices, list):
                    cache_notices = replay_notices
            except EvaporationFluxRefusal:
                raise
            except liquidus_provider_failures as exc:
                # Composition-projected refusals and programming errors
                # propagate; only typed provider or engine failures use the
                # floor fallback.
                reason = str(exc)
                liquidus_status = _liquidus_status_from_freeze_gate_exception(
                    exc
                )
                return self._melt_redox_liquidus_floor_fallback(
                    source=f'none:liquidus_{liquidus_status}',
                    reason=reason,
                    liquidus_status=liquidus_status,
                    redox_state=redox_state,
                )

        if (
            isinstance(record, Mapping)
            and record.get('disposition') in {'memo-hit', 'replay'}
            and 'law_disclosures' not in record
        ):
            unrecorded_law_disclosures = True

        try:
            normalized_curve = (
                self._validated_melt_redox_liquidus_curve(curve)
            )
        except EvaporationFluxRefusal:
            if (
                isinstance(self._freeze_gate_liquid_fraction_cache, dict)
                and self._freeze_gate_liquid_fraction_cache.get('key') == key
            ):
                self._freeze_gate_liquid_fraction_cache = None
            if isinstance(memo, dict):
                memo.pop(key, None)
            raise
        environment_retries = normalized_curve.get('environment_retries')
        transient_retry = getattr(
            self, '_melt_redox_gate_environment_retry_this_hour', None
        )
        if (
            not isinstance(environment_retries, Mapping)
            and isinstance(transient_retry, Mapping)
            and transient_retry.get('hour') == int(self.melt.hour)
            and transient_retry.get('key') == key
            and isinstance(transient_retry.get('notice'), Mapping)
        ):
            # Keep the retry notice on repeat reads of this hour's same curve;
            # gate_curve_memo_record strips it before any cache or store write.
            environment_retries = dict(transient_retry['notice'])
            normalized_curve['environment_retries'] = environment_retries
        if isinstance(environment_retries, Mapping):
            self._melt_redox_gate_environment_retry_this_hour = {
                'hour': int(self.melt.hour),
                'key': key,
                'notice': dict(environment_retries),
            }
        elif isinstance(transient_retry, Mapping) and (
            transient_retry.get('hour') != int(self.melt.hour)
            or transient_retry.get('key') != key
        ):
            self._melt_redox_gate_environment_retry_this_hour = None
        solidus_T_C = normalized_curve['solidus_T_C']
        liquidus_T_C = normalized_curve['liquidus_T_C']
        normalized_record = gate_curve_memo_record(
            normalized_curve,
            record.get('origin'),
            record.get('repair_notices'),
            record.get('disposition', 'live'),
            provider_outcome=record.get('provider_outcome'),
            **_carried_provider_diagnostic(record),
            **_carried_disclosures(record),
        )
        validated_cache = self._freeze_gate_liquid_fraction_cache
        if cache_hit:
            for notice in cache_notices or ():
                record_repair_notice(self, notice)
        cache_eligible = (
            magemin_identity_reusable
            and not core_memo_hit
            and gate_curve_memo_is_cacheable(
                self,
                normalized_curve,
                normalized_record.get('provider_outcome'),
                disposition=normalized_record.get('disposition', 'live'),
            )
        )
        if cache_eligible:
            cache_eligible = gate_curve_memo_reuse_eligible(
                self,
                normalized_curve,
                normalized_record.get('origin'),
                fresh_evidence=False,
                redox_state=redox_state,
            )
        validated_curve = (
            validated_cache.get('curve')
            if isinstance(validated_cache, dict)
            else None
        )
        if cache_eligible and not (
            isinstance(validated_cache, dict)
            and validated_cache.get('key') == key
            and isinstance(validated_curve, Mapping)
            and _identity_gate_curve(validated_curve) == _identity_gate_curve(
                normalized_curve
            )
            and gate_curve_memo_reuse_eligible(
                self,
                normalized_curve,
                validated_cache.get('origin'),
                fresh_evidence=False,
                redox_state=redox_state,
            )
            and isinstance(validated_cache.get('repair_notices'), list)
        ):
            self._freeze_gate_liquid_fraction_cache = {
                **gate_curve_memo_record(
                    normalized_curve,
                    normalized_record.get('origin'),
                    cache_notices,
                    normalized_record.get('disposition', 'live'),
                    provider_outcome=normalized_record.get(
                        'provider_outcome'
                    ),
                    **_carried_provider_diagnostic(normalized_record),
                    **_carried_disclosures(normalized_record),
                ),
                'key': key,
            }
        if isinstance(memo, dict) and cache_eligible:
            memo[key] = gate_curve_memo_record(
                normalized_curve,
                normalized_record.get('origin'),
                cache_notices,
                normalized_record.get('disposition', 'live'),
                provider_outcome=normalized_record.get('provider_outcome'),
                **_carried_provider_diagnostic(normalized_record),
                **_carried_disclosures(normalized_record),
            )
        self._record_composition_projected_liquidus_notice_from_curve(
            normalized_curve
        )
        gate_diagnostic = {
            'status': 'ok',
            'source': normalized_curve.get('source', 'liquidus_solidus'),
            'solidus_T_C': solidus_T_C,
            'liquidus_T_C': liquidus_T_C,
        }
        for notice_key in GATE_CURVE_NOTICE_KEYS:
            notice = normalized_curve.get(notice_key)
            if isinstance(notice, Mapping):
                gate_diagnostic[notice_key] = dict(notice)
        for domain_key in GATE_CURVE_DOMAIN_KEYS:
            value = normalized_curve.get(domain_key)
            if value is not None:
                gate_diagnostic[domain_key] = (
                    dict(value) if isinstance(value, Mapping) else value
                )
        if unrecorded_law_disclosures:
            gate_diagnostic['law_disclosure_provenance'] = (
                _gate_memo_disclosures_unrecorded_marker()
            )
        self._stamp_kress_floor_diagnostic(gate_diagnostic)
        self._last_melt_redox_liquidus_gate_diagnostic = gate_diagnostic
        runtime_curve = dict(normalized_curve)
        # Keep the public gate curve byte-for-byte equal to the validated
        # provider curve. The transient identity belongs to this exact object,
        # not in its public mapping or memo identity.
        live_publication = _gate_curve_live_publication(
            normalized_record, runtime_curve
        )
        self._melt_redox_gate_runtime_curve = runtime_curve
        self._melt_redox_gate_runtime_redox_state = redox_state
        return live_publication

    def _melt_redox_liquid_fraction_factor(
        self,
        T_K: float,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> float:
        curve = self._resolved_melt_redox_gate_authority(gate_authority)
        if curve is None:
            self._last_melt_redox_liquid_fraction_diagnostic = {
                'status': 'unavailable',
                'source': 'none:liquidus_gate_in_progress',
                'liquid_fraction': 0.0,
            }
            return 0.0
        if isinstance(curve, _MeltRedoxLiquidusFloorFallback):
            temperature_C = float(T_K) - 273.15
            # An unavailable liquidus is a measurement failure, not evidence
            # of solidification. The calibrated Kress91 floor is the remaining
            # lower authority; zeroing capacity would assert solid without data.
            liquid_fraction = (
                1.0
                if temperature_C > KRESS91_LIQUID_CALIBRATION_MIN_T_C
                else 0.0
            )
            self._last_melt_redox_liquid_fraction_diagnostic = {
                'status': 'liquidus_unavailable_floor_fallback',
                'source': curve.source,
                'reason': curve.reason,
                'liquidus_status': curve.liquidus_status,
                'liquid_fraction': liquid_fraction,
                'floor_T_C': KRESS91_LIQUID_CALIBRATION_MIN_T_C,
            }
            return liquid_fraction
        temperature_C = float(T_K) - 273.15
        liquid_fraction = (
            self._melt_redox_liquid_fraction_at_temperature(
                curve,
                temperature_C,
            )
        )
        fraction_diagnostic = {
            'status': 'ok',
            'source': curve.get('source', 'liquidus_solidus'),
            'liquid_fraction': liquid_fraction,
            'solidus_T_C': curve.get('solidus_T_C'),
            'liquidus_T_C': curve.get('liquidus_T_C'),
        }
        projected_notice = curve.get('composition_projected_notice')
        if isinstance(projected_notice, Mapping):
            fraction_diagnostic['composition_projected_notice'] = dict(
                projected_notice
            )
        self._stamp_kress_floor_diagnostic(fraction_diagnostic)
        self._last_melt_redox_liquid_fraction_diagnostic = fraction_diagnostic
        return liquid_fraction

    def _melt_redox_source_capacity_mol_per_ln_fO2(
        self,
        *,
        fO2_log: float,
        T_K: float,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> float:
        C_m_full = self._melt_redox_capacity_mol_per_ln_fO2(
            fO2_log=fO2_log,
            T_K=T_K,
        )
        liquid_fraction = self._melt_redox_liquid_fraction_factor(
            T_K,
            gate_authority=gate_authority,
        )
        # Derivation: Kress91 capacity is proportional to melt Fe inventory;
        # freeze-gate liquid_fraction is the active residual-liquid fraction,
        # so C_m_effective = C_m_full * liquid_fraction and tends to 0 at solidus.
        return C_m_full * liquid_fraction

    def _no_admissible_liquidus_authority_notice(
        self,
        gate_authority: _MeltRedoxGateAuthority,
        T_K: float,
    ) -> _NoAdmissibleLiquidusAuthorityNotice:
        previous = getattr(self, '_freeze_gate_last_good_curve', None)
        current_domain_identity = (
            gate_authority.get('verdict_identity')
            if isinstance(gate_authority, Mapping)
            else getattr(gate_authority, 'verdict_identity', None)
        )
        if current_domain_identity is None:
            current_domain_identity = getattr(
                self,
                '_freeze_gate_current_magemin_domain_identity',
                None,
            )
        redox_identity_reader = getattr(
            self, '_melt_redox_state_identity_for_gate', None
        )
        current_redox_state = (
            redox_identity_reader(gate_authority)
            if callable(redox_identity_reader)
            else None
        )
        if current_redox_state is None and not callable(redox_identity_reader):
            # Minimal hosts may expose only the absolute scalar reader. The
            # simulator's own identity method remains authoritative so a
            # buffer-relative state is never reconstructed as absolute.
            scalar_reader = getattr(self, '_current_melt_redox_fO2_log', None)
            if callable(scalar_reader):
                raw_fO2_log = None
                try:
                    raw_fO2_log = scalar_reader()
                    fO2_log = float(raw_fO2_log)
                except (TypeError, ValueError, OverflowError):
                    fO2_log = math.nan
                if (
                    not isinstance(raw_fO2_log, bool)
                    and math.isfinite(fO2_log)
                ):
                    current_redox_state = RedoxState.absolute(fO2_log)
        held_domain_identity = (
            previous.get('magemin_domain_identity')
            if isinstance(previous, Mapping)
            else None
        )
        held_redox_state = (
            previous.get('redox_state_identity')
            if isinstance(previous, Mapping)
            else None
        )
        composition_reader = getattr(
            getattr(self, 'melt', None), 'composition_wt_pct', None,
        )
        composition = composition_reader() if callable(composition_reader) else {}

        def _identity_payload(value: Any) -> Dict[str, Any] | None:
            if value is None:
                return None
            if isinstance(value, Mapping):
                return dict(value)
            return asdict(value) if is_dataclass(value) else None

        held_curve_rejected_for_identity = False
        if isinstance(previous, Mapping):
            identity_decision = d497_held_curve_identity_decision(
                current_domain_identity,
                held_domain_identity,
                current_redox_state,
                held_redox_state,
                composition,
                previous.get('composition_wt_pct'),
            )
            held_curve_rejected_for_identity = identity_decision is None or (
                identity_decision.get('kind') == 'silica_edge'
            )
        return {
            'type': 'no_admissible_liquidus_authority',
            'status': 'action_withheld',
            'reason': 'no_admissible_liquidus_authority',
            'message': (
                'Fe respeciation action withheld for lack of liquidus '
                'authority; this does not assert that the melt is physically '
                'solid.'
            ),
            'held_curve_rejection': (
                'identity_mismatch'
                if held_curve_rejected_for_identity
                else 'no_matching_held_curve'
            ),
            'kress_floor_rejection': 'out_of_domain',
            'current_magemin_identity': _identity_payload(
                current_domain_identity
            ),
            'held_magemin_identity': _identity_payload(
                held_domain_identity
            ),
            'current_redox_state_identity': _identity_payload(
                current_redox_state
            ),
            'held_redox_state_identity': _identity_payload(held_redox_state),
            'composition_wt_pct': {
                str(oxide): float(value)
                for oxide, value in composition.items()
            },
            'temperature_C': (
                float(T_K) - CELSIUS_TO_KELVIN_OFFSET
            ),
        }

    def _melt_redox_state_identity_for_gate(
        self,
        gate_authority: _MeltRedoxGateAuthority,
    ) -> RedoxState | None:
        current_redox_state = (
            gate_authority.get('redox_state_identity')
            if isinstance(gate_authority, Mapping)
            else getattr(gate_authority, 'redox_state_identity', None)
        )
        if isinstance(current_redox_state, RedoxState):
            return current_redox_state
        if gate_authority is getattr(
            self, '_melt_redox_gate_runtime_curve', None
        ):
            current_redox_state = getattr(
                self, '_melt_redox_gate_runtime_redox_state', None
            )
            if isinstance(current_redox_state, RedoxState):
                return current_redox_state
        # A scalar reservoir value cannot recover whether the active input
        # was absolute or buffer-relative. Without the runtime curve identity,
        # leave the current kind unknown so d-497 cannot invent a mismatch.
        return None

    def _resolve_fe_redox_respeciation_authority(
        self,
        T_K: float,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> tuple[_MeltRedoxGateAuthority, bool]:
        """Select Fe respeciation authority and record its decision once."""
        self._last_melt_regime_diagnostic = {}
        curve = self._resolved_melt_redox_gate_authority(gate_authority)

        def no_authority_action(
            rejected_notice: Mapping[str, Any],
            rejected_candidates: list[Dict[str, Any]],
        ) -> tuple[_MeltRedoxGateAuthority, bool]:
            temperature_C = float(T_K) - CELSIUS_TO_KELVIN_OFFSET
            if temperature_C >= D498_PRESUMED_MELT_MINIMUM_T_C:
                composition_reader = getattr(
                    getattr(self, 'melt', None), 'composition_wt_pct', None,
                )
                raw_composition = (
                    composition_reader()
                    if callable(composition_reader)
                    else {}
                )
                composition = {
                    str(oxide): float(value)
                    for oxide, value in dict(raw_composition or {}).items()
                    if isinstance(value, Real)
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                }
                notice: _PresumedMeltAboveFerricOxideMeltingNotice = {
                    'type': 'presumed_melt_above_ferric_oxide_melting',
                    'status': 'flagged_extrapolation',
                    'authority': 'extrapolated',
                    'reason': (
                        'd498_uncertified_ferric_oxide_melting_threshold'
                    ),
                    'composition_wt_pct': composition,
                    'temperature_C': temperature_C,
                    'uncertified_threshold_temperature_C': (
                        D498_PRESUMED_MELT_MINIMUM_T_C
                    ),
                    'threshold_is_certified': False,
                    'rejected_candidates': [
                        dict(candidate)
                        for candidate in rejected_candidates
                    ],
                }
                self._last_melt_regime_diagnostic = {
                    'status': 'presumed_melt_above_ferric_oxide_melting',
                    'source': rejected_notice.get(
                        'source', 'liquidus_solidus'
                    ),
                    'reason': notice['reason'],
                    'liquidus_status': 'extrapolated',
                    'liquidus_authority': 'extrapolated',
                    'is_liquid': True,
                    'temperature_C': temperature_C,
                    'liquidus_authority_notice': notice,
                }
                return curve, True
            self._last_melt_regime_diagnostic = {
                'status': 'liquidus_unavailable_domain_refusal',
                'source': getattr(curve, 'source', 'liquidus_solidus'),
                'reason': (
                    getattr(curve, 'reason', None)
                    or (
                        curve.get('gate_provider_refusal', {}).get('reason')
                        if isinstance(curve, Mapping)
                        and isinstance(
                            curve.get('gate_provider_refusal'), Mapping
                        )
                        else None
                    )
                    or rejected_notice.get(
                        'reason', 'no_admissible_liquidus_authority'
                    )
                ),
                'liquidus_status': 'out_of_domain',
                'temperature_C': temperature_C,
                'is_liquid': False,
                'liquidus_authority_notice': dict(rejected_notice),
            }
            return curve, False

        def admit_kress91_floor_presumption(
            candidate: _MeltRedoxGateAuthority,
            *,
            source: str,
            reason: str,
            liquidus_status: _MeltRedoxLiquidusStatus,
        ) -> tuple[_MeltRedoxGateAuthority, bool] | None:
            temperature_C = float(T_K) - CELSIUS_TO_KELVIN_OFFSET
            # d-503 item 3 ranks an admissible in-band Kress91 floor above
            # d-498 at every temperature; the calibration threshold remains
            # the only temperature bound on this presumption.
            if temperature_C <= KRESS91_LIQUID_CALIBRATION_MIN_T_C:
                return None
            composition_reader = getattr(
                getattr(self, 'melt', None), 'composition_wt_pct', None,
            )
            raw_composition = (
                composition_reader()
                if callable(composition_reader)
                else {}
            )
            composition = (
                raw_composition if isinstance(raw_composition, Mapping) else {}
            )
            raw_sio2 = composition.get('SiO2')
            from engines.magemin.domain import (
                MAGEMinDomainGate,
                silica_in_calibration_band,
            )
            silicate_domain_valid, _domain_warnings = (
                MAGEMinDomainGate.validate(composition)
            )

            if (
                not silicate_domain_valid
                or not isinstance(raw_sio2, Real)
                or isinstance(raw_sio2, bool)
                or not math.isfinite(float(raw_sio2))
                or not silica_in_calibration_band(float(raw_sio2))
            ):
                return None
            fallback = candidate
            if not isinstance(fallback, _MeltRedoxLiquidusFloorFallback):
                fallback = _MeltRedoxLiquidusFloorFallback(
                    source=source,
                    reason=reason,
                    liquidus_status=liquidus_status,
                    verdict_identity=getattr(
                        self,
                        '_freeze_gate_current_magemin_domain_identity',
                        None,
                    ),
                    redox_state_identity=getattr(
                        self, '_melt_redox_gate_runtime_redox_state', None,
                    ),
                )
            # Recheck a tick pin through the shared predicate. A locally
            # admitted floor has no pin to refresh.
            is_liquid = self._melt_redox_temperature_shift_is_liquid(
                T_K,
                gate_authority=fallback,
                gate_authority_is_resolved=fallback is not getattr(
                    self, '_melt_redox_gate_authority_this_tick', None,
                ),
            )
            notice = {
                'type': 'kress91_floor_liquidus_presumption',
                'status': 'flagged_extrapolation',
                'authority': 'fallback',
                'reason': 'in_band_silicate_kress91_floor_presumption',
                'floor_T_C': KRESS91_LIQUID_CALIBRATION_MIN_T_C,
                'sio2_wt_pct': float(raw_sio2),
                'presumption': (
                    'calibration floor used as a liquidus presumption, not '
                    'a liquidus; between 1200 and about 1400 C the melt may '
                    'be only partly molten (t-2084 certification scope).'
                ),
            }
            regime_diagnostic = dict(
                getattr(self, '_last_melt_regime_diagnostic', {}) or {}
            )
            regime_diagnostic.update({
                'status': 'liquidus_floor_presumption',
                'source': fallback.source,
                'reason': fallback.reason,
                'liquidus_status': fallback.liquidus_status,
                'liquidus_authority': 'fallback',
                'redox_temperature_shift_threshold_T_C': (
                    KRESS91_LIQUID_CALIBRATION_MIN_T_C
                ),
                'temperature_C': temperature_C,
                'is_liquid': is_liquid,
                'liquidus_authority_notice': notice,
            })
            self._last_melt_regime_diagnostic = regime_diagnostic
            return fallback, is_liquid

        if curve is None:
            notice = PyrolysisSimulator._no_admissible_liquidus_authority_notice(
                self,
                curve,
                T_K,
            )
            return no_authority_action(
                notice,
                [{'candidate': 'magemin_gate', 'reason': 'no_admissible_curve'}],
            )

        if isinstance(curve, Mapping):
            gate_refusal = curve.get('gate_provider_refusal')
            gate_qualification = (
                gate_refusal.get('qualification')
                if isinstance(gate_refusal, Mapping)
                else None
            )
            floor_is_out_of_domain = (
                gate_qualification
                == 'out_of_domain_kress91_floor_prediction'
            )
            first_call_floor = (
                gate_qualification == 'first_call_kress91_floor_prediction'
            )
            d497_held_edge = (
                gate_qualification == 'd497_held_curve_silica_edge'
            )
            is_floor = (
                curve.get('source')
                == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
            )
            notice = (
                PyrolysisSimulator._no_admissible_liquidus_authority_notice(
                    self,
                    curve,
                    T_K,
                )
                if (
                    floor_is_out_of_domain
                    or first_call_floor
                    or is_floor
                    or d497_held_edge
                )
                else None
            )
            held_curve_rejected_for_identity = (
                isinstance(notice, Mapping)
                and notice.get('held_curve_rejection')
                == 'identity_mismatch'
            )
            if d497_held_edge:
                owner_notice = curve.get('liquidus_authority_notice')
                if (
                    isinstance(owner_notice, Mapping)
                    and owner_notice.get('type')
                    == 'held_curve_silica_edge_extrapolation'
                ):
                    # The gate hold owner attaches this notice only after
                    # validating provider failure, composition and identity.
                    # A refusal label alone cannot relax d-496's null action.
                    held_curve = dict(curve)
                    held_curve.pop('gate_provider_refusal', None)
                    is_liquid = self._melt_redox_temperature_shift_is_liquid(
                        T_K,
                        gate_authority=held_curve,
                    )
                    diagnostic = dict(
                        getattr(self, '_last_melt_regime_diagnostic', {}) or {}
                    )
                    diagnostic.update({
                        'status': diagnostic.get(
                            'status',
                            'held_curve_silica_edge_extrapolation',
                        ),
                        'liquidus_status': 'extrapolated',
                        'liquidus_authority': 'extrapolated',
                        'liquidus_authority_notice': dict(
                            owner_notice
                        ),
                    })
                    self._last_melt_regime_diagnostic = diagnostic
                    return held_curve, is_liquid
            if (
                floor_is_out_of_domain
                or first_call_floor
                or is_floor
                or d497_held_edge
                or held_curve_rejected_for_identity
            ):
                assert isinstance(notice, Mapping)
                if not d497_held_edge and (
                    floor_is_out_of_domain or first_call_floor or is_floor
                ):
                    admitted = admit_kress91_floor_presumption(
                        curve,
                        source=str(
                            curve.get('source')
                            or _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
                        ),
                        reason=str(
                            gate_refusal.get('reason')
                            if isinstance(gate_refusal, Mapping)
                            else notice.get('message')
                            or notice.get('reason')
                        ),
                        liquidus_status=(
                            str(gate_refusal.get('status') or 'unavailable').lower()
                            if isinstance(gate_refusal, Mapping)
                            and str(gate_refusal.get('status') or '').lower()
                            in BACKEND_STATUS_PRECEDENCE
                            else 'unavailable'
                        ),
                    )
                    if admitted is not None:
                        return admitted
                return no_authority_action(
                    notice,
                    [{
                        'candidate': 'magemin_gate',
                        'source': curve.get('source'),
                        'qualification': gate_qualification,
                        'reason': (
                            gate_refusal.get('reason')
                            if isinstance(gate_refusal, Mapping)
                            else notice.get('reason')
                        ),
                    }],
                )
        if isinstance(curve, _MeltRedoxLiquidusFloorFallback):
            admitted = admit_kress91_floor_presumption(
                curve,
                source=curve.source,
                reason=curve.reason,
                liquidus_status=curve.liquidus_status,
            )
            if admitted is not None:
                return admitted
            notice = (
                PyrolysisSimulator._no_admissible_liquidus_authority_notice(
                    self,
                    curve,
                    T_K,
                )
            )
            return no_authority_action(
                notice,
                [{
                    'candidate': 'magemin_gate',
                    'source': curve.source,
                    'status': curve.liquidus_status,
                    'reason': curve.reason,
                }],
            )
        is_liquid = self._melt_redox_temperature_shift_is_liquid(
            T_K,
            gate_authority=curve,
        )
        return curve, is_liquid

    def _fe_redox_respeciation_has_liquid_authority(
        self,
        T_K: float,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> bool:
        """Apply d-496's no-authority action only to Fe respeciation."""
        _curve, is_liquid = (
            PyrolysisSimulator._resolve_fe_redox_respeciation_authority(
                self,
                T_K,
                gate_authority=gate_authority,
            )
        )
        return is_liquid

    def _melt_redox_temperature_shift_is_liquid(
        self,
        T_K: float,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
        gate_authority_is_resolved: bool = False,
    ) -> bool:
        self._last_melt_regime_diagnostic = {}
        curve = (
            gate_authority
            if gate_authority_is_resolved
            else self._resolved_melt_redox_gate_authority(gate_authority)
        )
        if curve is None:
            return False
        if isinstance(curve, _MeltRedoxLiquidusFloorFallback):
            temperature_C = (
                float(T_K) - CELSIUS_TO_KELVIN_OFFSET
            )
            is_liquid = temperature_C > KRESS91_LIQUID_CALIBRATION_MIN_T_C
            self._last_melt_regime_diagnostic = {
                'status': 'liquidus_unavailable_floor_fallback',
                'source': curve.source,
                'reason': curve.reason,
                'liquidus_status': curve.liquidus_status,
                'redox_temperature_shift_threshold_T_C': (
                    KRESS91_LIQUID_CALIBRATION_MIN_T_C
                ),
                'temperature_C': temperature_C,
                'is_liquid': is_liquid,
            }
            return is_liquid
        liquidus_T_C = float(curve['liquidus_T_C'])
        threshold_T_C = max(
            liquidus_T_C,
            KRESS91_LIQUID_CALIBRATION_MIN_T_C,
        )
        regime_diagnostic = {}
        regime = melt_regime(
            temperature_K=float(T_K),
            solidus_K=threshold_T_C + 273.15,
            epsilon=0.0,
            solidus_boundary='liquid',
            diagnostic=regime_diagnostic,
            diagnostic_site='core.redox_temperature_shift.liquidus_threshold',
            legacy_predicate=(
                'temperature_C >= max(SILICATE_LIQUIDUS, '
                'KRESS91_LIQUID_CALIBRATION_MIN_T_C)'
            ),
        )
        regime_diagnostic.update({
            'liquidus_T_C': liquidus_T_C,
            'redox_temperature_shift_threshold_T_C': threshold_T_C,
            'liquidus_source': curve.get('source', 'liquidus_solidus'),
        })
        # Intentional telemetry for the t-125 uncertainty stack; its consumer
        # lands after the predicate-unification work.
        self._last_melt_regime_diagnostic = regime_diagnostic
        return regime != MeltRegime.FROZEN

    def _liquid_feo_current_gate_redox_inputs(
        self,
    ) -> tuple[float, dict[str, RedoxState]]:
        """Return the scalar control and retained buffer identity for this hour."""

        fO2_log = self._freeze_gate_liquidus_fO2_log(
            float(self._current_melt_redox_fO2_log())
        )
        try:
            hour = int(self.melt.hour)
        except (TypeError, ValueError, AttributeError):
            hour = None
        redox_state = (
            getattr(self, '_liquid_feo_resolved_curve_redox_state', None)
            if hour is not None
            and getattr(self, '_liquid_feo_resolved_curve_hour', None) == hour
            else None
        )
        return fO2_log, _non_absolute_redox_state_kwargs(redox_state)

    def liquid_feo_domain_at(self, temperature_K: float) -> LiquidFeODomain:
        """Liquid-state fact and MAGEMin identity for the FeO activity owner.

        The silicate liquidus on the melt-redox gate curve is the bound. When
        no usable curve exists, the Kress91 calibration floor is the stated
        extrapolated default if the cleaned melt can use it. An enabled PT-0
        live-fill replay may resolve the gate when no same-hour authority is
        available; a strict replay reads only the captured curve.
        """

        if isinstance(temperature_K, bool):
            raise TypeError("temperature_K must be a finite float")
        try:
            T_K = float(temperature_K)
        except (TypeError, ValueError) as exc:
            raise TypeError("temperature_K must be a finite float") from exc
        if not math.isfinite(T_K) or T_K <= 0.0:
            raise ValueError("temperature_K must be finite and positive")
        T_C = T_K - CELSIUS_TO_KELVIN_OFFSET
        from simulator.melt_backend.magemin import (
            MAGEMinDomainIdentity,
        )

        magemin_provider = (
            getattr(self, '_liquid_fraction_provider', None) == 'magemin'
        )
        not_applicable_identity = MAGEMinDomainIdentity(
            'in_band', 'not_applicable', None, None,
        )
        unknown_identity = MAGEMinDomainIdentity(
            'unknown', 'unknown', None, 'liquidus_domain_identity_unavailable',
        )
        domain_identity = not_applicable_identity
        if magemin_provider:
            try:
                provider_inputs = self._silicate_provider_melt_inputs(
                    ChemistryIntent.GATE_LIQUID_FRACTION,
                )
                if provider_inputs is None:
                    raise RuntimeError(
                        'current MAGEMin liquid bulk is unavailable'
                    )
                domain_identity, _domain_reason = (
                    self._freeze_gate_magemin_domain_identity_and_reason(
                        provider_inputs,
                    )
                )
            except Exception as exc:
                domain_identity = MAGEMinDomainIdentity(
                    'unknown',
                    'unknown',
                    None,
                    f'liquidus_domain_identity_unavailable:{type(exc).__name__}',
                )
            if not isinstance(domain_identity, MAGEMinDomainIdentity):
                domain_identity = unknown_identity

        def domain(
            *,
            below_liquidus: bool | None,
            liquidus_T_C: float | None,
            solidus_T_C: float | None,
            source: str,
            liquidus_unknown: bool = False,
            reason: str | None = None,
        ) -> LiquidFeODomain:
            return LiquidFeODomain(
                below_liquidus=below_liquidus,
                temperature_K=T_K,
                liquidus_T_C=liquidus_T_C,
                solidus_T_C=solidus_T_C,
                source=source,
                domain_identity=domain_identity,
                liquidus_unknown=liquidus_unknown,
                reason=reason,
            )

        def floor_or_unknown(
            source: str,
            *,
            reason: str | None = None,
        ) -> LiquidFeODomain:
            return domain(
                below_liquidus=True,
                liquidus_T_C=None,
                solidus_T_C=None,
                source=source,
                reason=reason,
            )

        # The step establishes the gate before these callers. Read the curve
        # that call already resolved, or the redox pin. Do not dispatch a
        # liquidus solve from inside the activity diagnostic.
        pinned_hour = getattr(
            self,
            "_melt_redox_gate_authority_tick_hour",
            None,
        )
        pinned = getattr(
            self,
            "_melt_redox_gate_authority_this_tick",
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
        )
        retained_hour = getattr(self, "_liquid_feo_resolved_curve_hour", None)
        retained = getattr(
            self,
            "_liquid_feo_resolved_curve",
            _LIQUID_FEO_GATE_NOT_ESTABLISHED,
        )
        try:
            hour = int(self.melt.hour)
        except (TypeError, ValueError, AttributeError):
            hour = None
        redox_inputs_reader = getattr(
            self,
            '_liquid_feo_current_gate_redox_inputs',
            None,
        )
        if callable(redox_inputs_reader):
            current_fO2_log, current_redox_state_kwargs = redox_inputs_reader()
        else:
            current_fO2_log = None
            current_redox_state_kwargs = {}

        retained_identity_matches = True
        retained_identity_changed = False
        replay_key_changed = False
        retained_replay_key = None
        retained_identity = None
        store = None
        if (
            hour is not None
            and retained_hour == hour
            and retained is not _LIQUID_FEO_GATE_NOT_ESTABLISHED
            and magemin_provider
        ):
            retained_identity = getattr(
                self,
                '_liquid_feo_resolved_curve_domain_identity',
                None,
            )
            if (
                isinstance(domain_identity, MAGEMinDomainIdentity)
                and isinstance(retained_identity, MAGEMinDomainIdentity)
            ):
                retained_identity_matches = domain_identity.matches(
                    retained_identity
                )
            retained_replay_key = getattr(
                self,
                '_liquid_feo_resolved_curve_replay_key',
                None,
            )
            if retained_replay_key is not None and domain_identity is not None:
                store_getter = getattr(self, '_pt0_store', None)
                store = store_getter() if callable(store_getter) else None
                key_changed = getattr(
                    store,
                    '_gate_curve_replay_key_changed',
                    None,
                )
                if callable(key_changed):
                    replay_key_changed = key_changed(
                        self,
                        fO2_log=current_fO2_log,
                        **current_redox_state_kwargs,
                    )
                else:
                    replay_key_changed = True
            retained_identity_changed = (
                not retained_identity_matches or replay_key_changed
            )

        mismatch_identity = None
        if retained_identity_changed:
            mismatch_identity = domain_identity
            if not isinstance(mismatch_identity, MAGEMinDomainIdentity):
                mismatch_identity = unknown_identity
            domain_identity = mismatch_identity
            # A retained replay belongs to the old evaluated bulk. Resolve
            # authority through the same current-hour path as a fresh redox
            # read so the changed identity gets its own flagged curve or
            # typed floor fallback, including outside the certified domain.
            if replay_key_changed and retained_identity_matches:
                previous_authority = getattr(
                    self,
                    '_melt_redox_gate_authority_this_tick',
                    _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
                )
                previous_authority_hour = getattr(
                    self, '_melt_redox_gate_authority_tick_hour', None
                )
                previous_verdict_identity = getattr(
                    self,
                    '_melt_redox_gate_authority_tick_verdict_identity',
                    None,
                )
                self._melt_redox_gate_authority_this_tick = (
                    _RESOLVE_MELT_REDOX_GATE_AUTHORITY
                )
                self._melt_redox_gate_authority_tick_hour = None
                self._melt_redox_gate_authority_tick_verdict_identity = None
                try:
                    curve = (
                        self._establish_melt_redox_gate_authority_for_current_hour(
                            **current_redox_state_kwargs,
                        )
                    )
                except EvaporationFluxRefusal:
                    self._melt_redox_gate_authority_this_tick = (
                        previous_authority
                    )
                    self._melt_redox_gate_authority_tick_hour = (
                        previous_authority_hour
                    )
                    self._melt_redox_gate_authority_tick_verdict_identity = (
                        previous_verdict_identity
                    )
                    raise
                except ProviderUnavailableError:
                    curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
                except Exception:
                    self._melt_redox_gate_authority_this_tick = (
                        previous_authority
                    )
                    self._melt_redox_gate_authority_tick_hour = (
                        previous_authority_hour
                    )
                    self._melt_redox_gate_authority_tick_verdict_identity = (
                        previous_verdict_identity
                    )
                    raise
                if (
                    curve is None
                    or curve is _LIQUID_FEO_GATE_NOT_ESTABLISHED
                ):
                    self._melt_redox_gate_authority_this_tick = (
                        previous_authority
                    )
                    self._melt_redox_gate_authority_tick_hour = (
                        previous_authority_hour
                    )
                    self._melt_redox_gate_authority_tick_verdict_identity = (
                        previous_verdict_identity
                    )
            else:
                try:
                    curve = self._resolved_melt_redox_gate_authority(
                        **current_redox_state_kwargs,
                    )
                except EvaporationFluxRefusal:
                    raise
                except ProviderUnavailableError:
                    curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
        elif (
            hour is not None
            and retained_hour == hour
            and retained is not _LIQUID_FEO_GATE_NOT_ESTABLISHED
            and retained_identity_matches
        ):
            curve = retained
        elif (
            hour is None
            or pinned_hour != hour
            or pinned is _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ):
            store_getter = getattr(self, '_pt0_store', None)
            store = store_getter() if callable(store_getter) else None
            replay_enabled = (
                store is not None
                and getattr(store, 'replay_enabled', False)
            )
            if hour is not None and replay_enabled:
                # Establishing through the gate owner lets strict replay read
                # a cold PT-0 hit and lets live-fill evaluate after a miss.
                # A successful strict hit is retained for the next same-hour
                # FeO read instead of repeating the lookup.
                try:
                    curve = (
                        self._establish_melt_redox_gate_authority_for_current_hour(
                            **current_redox_state_kwargs,
                        )
                    )
                except EvaporationFluxRefusal:
                    raise
                except ProviderUnavailableError:
                    curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
            else:
                curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
        else:
            from simulator.reduced_real_determinism import PT0CacheMiss

            try:
                curve = self._resolved_melt_redox_gate_authority(
                    pinned,
                    **current_redox_state_kwargs,
                )
            except PT0CacheMiss:
                raise
            except EvaporationFluxRefusal:
                raise
            except ProviderUnavailableError:
                curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED

        if (
            curve is None
            or curve is _LIQUID_FEO_GATE_NOT_ESTABLISHED
        ):
            if store is None:
                store_getter = getattr(self, '_pt0_store', None)
                store = store_getter() if callable(store_getter) else None
            if (
                store is not None
                and getattr(store, 'replay_enabled', False)
                and getattr(store, 'cached_real_miss_policy', None)
                != 'live-fill'
            ):
                replay_record = self._freeze_gate_curve_record(
                    **current_redox_state_kwargs,
                )
                curve = (
                    replay_record.get('curve')
                    if isinstance(replay_record, Mapping)
                    else replay_record
                )
        if (
            retained_identity_changed
            and curve is not None
            and curve is not _LIQUID_FEO_GATE_NOT_ESTABLISHED
        ):
            # Retain only an established replacement. A strict replay miss
            # above exits before the old identity can be overwritten.
            self._liquid_feo_resolved_curve_hour = hour
            self._liquid_feo_resolved_curve = curve
            self._liquid_feo_resolved_curve_domain_identity = getattr(
                self,
                '_freeze_gate_current_magemin_domain_identity',
                None,
            )
            self._liquid_feo_resolved_curve_redox_state = (
                current_redox_state_kwargs.get('redox_state')
                or getattr(curve, 'redox_state_identity', None)
            )
            if store is None:
                store_getter = getattr(self, '_pt0_store', None)
                store = store_getter() if callable(store_getter) else None
            key_refresher = getattr(
                store,
                '_refresh_gate_curve_replay_key',
                None,
            )
            if callable(key_refresher):
                key_refresher(
                    self,
                    fO2_log=current_fO2_log,
                    **current_redox_state_kwargs,
                )

        reusable_extrapolated_magemin_identity = (
            magemin_provider
            and isinstance(domain_identity, MAGEMinDomainIdentity)
            and domain_identity.extrapolated_with_clear_projection
        )
        if (
            curve is _LIQUID_FEO_GATE_NOT_ESTABLISHED
            and reusable_extrapolated_magemin_identity
        ):
            curve = None
        if curve is _LIQUID_FEO_GATE_NOT_ESTABLISHED:
            return None
        if isinstance(curve, _MeltRedoxLiquidusFloorFallback):
            floor_T_C = float(KRESS91_LIQUID_CALIBRATION_MIN_T_C)
            return domain(
                below_liquidus=T_C <= floor_T_C,
                liquidus_T_C=floor_T_C,
                solidus_T_C=floor_T_C,
                source=_KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
                reason=curve.reason,
            )
        if curve is None:
            if reusable_extrapolated_magemin_identity:
                return domain(
                    below_liquidus=None,
                    liquidus_T_C=None,
                    solidus_T_C=None,
                    source='none:liquidus_gate_not_established',
                )
            return floor_or_unknown(
                'none:liquidus_unknown_after_domain_identity_change'
                if mismatch_identity is not None
                else 'none:liquidus_gate_in_progress'
            )
        if isinstance(curve, Mapping) and "liquidus_T_C" not in curve:
            nested = curve.get("curve")
            if isinstance(nested, Mapping):
                curve = nested
        if not isinstance(curve, Mapping) or curve.get("liquidus_T_C") is None:
            return floor_or_unknown(
                'none:liquidus_unknown_after_domain_identity_change'
                if mismatch_identity is not None
                else 'none:liquidus_unresolved'
            )

        is_floor = (
            curve.get('source') == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        )
        try:
            liquidus_T_C = (
                float(KRESS91_LIQUID_CALIBRATION_MIN_T_C)
                if is_floor
                else float(curve["liquidus_T_C"])
            )
            raw_solidus = curve.get("solidus_T_C")
            solidus_T_C = None if raw_solidus is None else float(raw_solidus)
        except (TypeError, ValueError, OverflowError):
            return floor_or_unknown('none:liquidus_unresolved')
        source = str(curve.get("source") or "liquidus_solidus")
        refusal = curve.get('gate_provider_refusal') if is_floor else None
        refusal_reason = (
            refusal.get('reason')
            if isinstance(refusal, Mapping)
            else None
        )
        floor_reason = curve.get('reason') if is_floor else None
        if not self._freeze_gate_curve_uses_magemin_domain_identity(curve):
            domain_identity = not_applicable_identity
        # Use a resolved silicate liquidus directly. A curve marked as the
        # Kress91 calibration floor is the extrapolated fallback bound.
        return domain(
            below_liquidus=T_C < liquidus_T_C,
            liquidus_T_C=liquidus_T_C,
            solidus_T_C=solidus_T_C,
            source=(
                _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
                if is_floor
                else source
            ),
            reason=(
                floor_reason
                if isinstance(floor_reason, str)
                else refusal_reason
                if isinstance(refusal_reason, str)
                else None
            ),
        )

    def _re_reference_melt_fO2_to_temperature(
        self,
        temperature_K: Optional[float] = None,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> None:
        fO2_log, reference_T_K = self._melt_fO2_reference_state_at_temperature(
            temperature_K,
            gate_authority=gate_authority,
        )
        reservoir = self.melt.oxygen_reservoir
        reservoir.melt_intrinsic_fO2_log = fO2_log
        reservoir.reference_T_K = reference_T_K
        self._sync_oxygen_reservoir_mirror()

    def _melt_redox_fO2_upper_bound_log(self) -> float:
        # INTERIM rapid-release/local-equilibrium sanity bound at the liquid
        # interface, not a rewrite of the bulk or quenched reference. Premise:
        # the gas is ideal (f_O2 = p_O2). Mole fraction y_O2 <= 1 gives
        # f_O2/bar = y_O2 * P_total/bar <= P_total/bar. P[bar] = P[mbar]/1000;
        # hence log10(f_O2/bar) <= log10(max(P_total[mbar]/1000, vacuum_floor)).
        # This is dimensionless and independent of T in the ideal-gas limit.
        # At 1400 C, 0.2 mbar gives 2e-4 bar and -3.6989700043 dex (pure O2);
        # N2-sweep passive exchange uses actual headspace pO2 below this bound;
        # the ceiling does not mean equilibrium with pure O2. As P -> 0 the
        # vacuum floor is numerical pressure resolution, not physics.
        return math.log10(floor_vacuum_pressure_bar(
            float(self.melt.p_total_mbar) / 1000.0,
            floor_bar=self._vacuum_floor_bar(),
        ))

    def _melt_fO2_reference_state_at_temperature(
        self,
        temperature_K: Optional[float] = None,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> tuple[float, float | None]:
        T_now = (
            float(temperature_K)
            if temperature_K is not None
            else float(self.melt.temperature_C) + 273.15
        )
        if not math.isfinite(T_now) or T_now <= 0.0:
            raise AccountingError(
                'melt fO2 temperature re-reference requires finite positive T_K; '
                f'got {temperature_K!r}'
            )
        reference_T_K = self._current_melt_redox_reference_T_K()
        if (
            reference_T_K is not None
            and math.isclose(T_now, reference_T_K, rel_tol=0.0, abs_tol=1.0e-9)
        ):
            return self._current_melt_redox_fO2_log(), reference_T_K
        if not self._melt_redox_temperature_shift_is_liquid(
            T_now,
            gate_authority=gate_authority,
        ):
            # Sub-solidus redox is quenched: Kress91 is a liquid relation, so
            # glass has no equilibrium fO2 to re-reference. Diagnostics below
            # solidus intentionally read the last liquid couple.
            return self._current_melt_redox_fO2_log(), reference_T_K
        if reference_T_K is None:
            # load_batch seeds at 25 C; Kress91 is a liquid relation, so the
            # seed is treated as defined at the first liquid tick instead.
            return self._current_melt_redox_fO2_log(), T_now

        base_ln_fO2 = self._current_melt_redox_fO2_log() * math.log(10.0)
        pressure_bar = floor_vacuum_pressure_bar(
            float(self.melt.p_total_mbar) / 1000.0,
            floor_bar=self._vacuum_floor_bar(),
        )
        delta_ln_fO2 = kress91_ln_fO2_temperature_delta(
            reference_T_K,
            T_now,
            reference_pressure_bar=pressure_bar,
            target_pressure_bar=pressure_bar,
        )
        # Premise: Kress91 returns the fixed-redox endpoint shift in natural-log
        # fO2, including the -3.36*dG(T) family whose omission reaches 0.049 dex
        # per +100 C in-band and 0.083 dex per +100 C across reachable excursions.
        # Algebra: ln(fO2_new) = ln(fO2_old) + delta_ln(fO2), then / ln(10).
        # Units: every logarithm and the resulting log10(fO2/bar) are dimensionless.
        # Sanity: zero temperature shift returns the original log10 fO2 exactly.
        candidate_fO2_log = (
            base_ln_fO2 + delta_ln_fO2
        ) / math.log(10.0)
        fO2_log = self._finite_oxygen_reservoir_fO2_log(
            candidate_fO2_log,
            context='temperature_re_reference',
            delta_ln_fO2=delta_ln_fO2,
            candidate_fO2_log=candidate_fO2_log,
        )
        return fO2_log, T_now

    def _refresh_oxygen_reservoir_without_exchange(
        self,
        *,
        melt_intrinsic_fO2_log: Optional[float] = None,
        reference_T_K: object = _PRESERVE_REFERENCE_T_K,
        exchange_direction: str = 'none:initialized',
    ) -> OxygenReservoirState:
        fO2_raw = (
            melt_intrinsic_fO2_log
            if melt_intrinsic_fO2_log is not None
            else self.melt.oxygen_reservoir.melt_intrinsic_fO2_log
        )
        fO2_log = self._finite_oxygen_reservoir_fO2_log(
            fO2_raw,
            context='refresh_oxygen_reservoir_without_exchange',
        )
        if reference_T_K is _PRESERVE_REFERENCE_T_K:
            reference_T = self._current_melt_redox_reference_T_K()
        elif reference_T_K is None:
            reference_T = None
        else:
            try:
                reference_T = float(reference_T_K)
            except (TypeError, ValueError) as exc:
                raise AccountingError(
                    'melt fO2 reference_T_K must be finite positive or None; '
                    f'got {reference_T_K!r}'
                ) from exc
            if not math.isfinite(reference_T) or reference_T <= 0.0:
                raise AccountingError(
                    'melt fO2 reference_T_K must be finite positive or None; '
                    f'got {reference_T_K!r}'
                )
        head_o2_mol = max(0.0, float(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
        ))
        ledger_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(head_o2_mol)
        reservoir = OxygenReservoirState(
            melt_intrinsic_fO2_log=fO2_log,
            reference_T_K=reference_T,
            headspace_ledger_pO2_bar=ledger_pO2,
            headspace_transport_pO2_bar=(
                self._headspace_transport_pO2_bar_from_ledger(
                    ledger_pO2,
                    head_o2_mol=head_o2_mol,
                )
            ),
            headspace_control_floor_pO2_bar=self._headspace_control_floor_pO2_bar(),
            exchange_direction=exchange_direction,
        )
        self.melt.oxygen_reservoir = reservoir
        self._sync_oxygen_reservoir_mirror()
        return reservoir

    def _apply_oxygen_reservoir_redox_source_terms(
        self,
        source_terms_mol_o2_equiv: Mapping[str, float],
        *,
        exchange_direction: str = 'redox_source_terms',
        temperature_K: Optional[float] = None,
        melt_redox_capacity_override_mol_per_ln_fO2: float | None = None,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> OxygenReservoirState:
        terms: Dict[str, float] = {}
        for label, raw_mol in source_terms_mol_o2_equiv.items():
            mol = float(raw_mol)
            if not math.isfinite(mol):
                raise ValueError(
                    f'redox source term {label!r} must be finite, got {raw_mol!r}'
                )
            terms[str(label)] = mol
        if terms:
            self._accumulate_redox_source_terms_for_hour(
                '_redox_source_terms_this_hr',
                terms,
            )
        net_o2_equiv_mol = sum(terms.values())
        T_K = (
            float(temperature_K)
            if temperature_K is not None
            else float(self.melt.temperature_C) + 273.15
        )
        if not math.isfinite(T_K) or T_K <= 0.0:
            raise AccountingError(
                'oxygen reservoir redox source terms require finite positive T_K; '
                f'got {temperature_K!r}'
            )
        # An exhausted melt has zero redox capacity and no liquidus to query.
        has_cleaned_melt = self.atom_ledger.total_mol_by_account(
            'process.cleaned_melt'
        ) > 0.0
        gate_authority = (
            self._resolved_melt_redox_gate_authority(gate_authority)
            if has_cleaned_melt else None
        )
        self._re_reference_melt_fO2_to_temperature(
            T_K,
            gate_authority=gate_authority,
        )
        base_fO2_log = self._current_melt_redox_fO2_log()
        reference_T_K = self._current_melt_redox_reference_T_K()
        head_o2_mol = max(0.0, float(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
        ))
        ledger_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(head_o2_mol)
        if melt_redox_capacity_override_mol_per_ln_fO2 is None:
            C_m = self._melt_redox_source_capacity_mol_per_ln_fO2(
                fO2_log=base_fO2_log,
                T_K=T_K,
                gate_authority=gate_authority,
            ) if has_cleaned_melt else 0.0
        else:
            C_m = float(melt_redox_capacity_override_mol_per_ln_fO2)
            if not math.isfinite(C_m) or C_m < 0.0:
                raise AccountingError(
                    'melt redox capacity override must be finite and non-negative; '
                    f'got {melt_redox_capacity_override_mol_per_ln_fO2!r}'
                )
        reservoir = self.melt.oxygen_reservoir
        existing_direction = str(getattr(reservoir, 'exchange_direction', '') or '')
        reservoir.melt_intrinsic_fO2_log = base_fO2_log
        reservoir.reference_T_K = reference_T_K
        reservoir.headspace_ledger_pO2_bar = ledger_pO2
        reservoir.headspace_transport_pO2_bar = (
            self._headspace_transport_pO2_bar_from_ledger(
                ledger_pO2,
                head_o2_mol=head_o2_mol,
            )
        )
        reservoir.headspace_control_floor_pO2_bar = (
            self._headspace_control_floor_pO2_bar()
        )
        reservoir.melt_redox_capacity_mol_per_ln_fO2 = C_m
        reservoir.headspace_capacity_mol_per_ln_pO2 = max(
            head_o2_mol,
            self._effective_headspace_floor_o2_mol(),
        )
        applied_delta_ln = 0.0
        skip_reason = ''
        refusal_context: Dict[str, Any] = {}
        if C_m <= OXYGEN_RESERVOIR_NOOP_MOL:
            # No resolvable differential uptake: Δln(fO2) = n_O2eq/C_m
            # (mol / (mol per ln) is dimensionless) cannot be integrated at
            # C_m -> 0. This does NOT discard the oxygen: evaporation's caller
            # attempts the finite Fe split, then routes the unabsorbed ledger
            # buffer to gas even when this numerical integration is refused.
            # Limit: at zero Fe uptake, all source O2 goes to the overhead.
            skip_reason = 'no_melt_redox_capacity'
        elif abs(net_o2_equiv_mol) < OXYGEN_RESERVOIR_NOOP_MOL:
            skip_reason = 'below_threshold'
        else:
            x_m = base_fO2_log * math.log(10.0)
            upper_bound = self._melt_redox_fO2_upper_bound_log()
            delta_to_bound = (upper_bound - base_fO2_log) * math.log(10.0)
            # Compare in mol BEFORE division: even a finite oxygen source
            # divided by a collapsing C_m can overflow. The finite Kress
            # ledger split below owns the actual uptake, not this tangent.
            if (
                net_o2_equiv_mol > 0.0
                and delta_to_bound >= 0.0
                and net_o2_equiv_mol >= C_m * delta_to_bound
            ):
                applied_delta_ln = delta_to_bound
                candidate_fO2_log = upper_bound
            else:
                applied_delta_ln = net_o2_equiv_mol / C_m
                candidate_fO2_log = (
                    x_m + applied_delta_ln
                ) / math.log(10.0)
            if (
                not math.isfinite(applied_delta_ln)
                or not math.isfinite(candidate_fO2_log)
            ):
                skip_reason = 'redox_capacity_saturation_refusal'
                refusal_context = self._oxygen_reservoir_guard_context(
                    context='redox_source_terms_saturation_refusal',
                    source_terms_mol_o2_equiv=terms,
                    net_o2_equiv_mol=net_o2_equiv_mol,
                    melt_redox_capacity_mol_per_ln_fO2=C_m,
                    delta_ln_fO2=applied_delta_ln,
                    candidate_fO2_log=candidate_fO2_log,
                )
                applied_delta_ln = 0.0
            else:
                # The total-pressure ceiling bounds the stored gas fugacity
                # regardless of whether this source term is positive or a sink.
                candidate_fO2_log = min(
                    candidate_fO2_log,
                    self._melt_redox_fO2_upper_bound_log(),
                )
                applied_delta_ln = (
                    candidate_fO2_log - base_fO2_log
                ) * math.log(10.0)
                reservoir.melt_intrinsic_fO2_log = (
                    self._finite_oxygen_reservoir_fO2_log(
                        candidate_fO2_log,
                        context='redox_source_terms',
                        source_terms_mol_o2_equiv=terms,
                        net_o2_equiv_mol=net_o2_equiv_mol,
                        melt_redox_capacity_mol_per_ln_fO2=C_m,
                        delta_ln_fO2=applied_delta_ln,
                        candidate_fO2_log=candidate_fO2_log,
                    )
                )
        if terms:
            if skip_reason:
                self._accumulate_redox_source_terms_for_hour(
                    '_redox_source_skipped_terms_this_hr',
                    terms,
                )
                self._record_redox_source_skip_reasons_for_hour(
                    terms,
                    skip_reason,
                )
                if refusal_context:
                    self._redox_source_refusal_context_this_hr = refusal_context
            else:
                self._accumulate_redox_source_terms_for_hour(
                    '_redox_source_applied_terms_this_hr',
                    terms,
                )
            reservoir.exchange_direction = (
                self._composed_oxygen_reservoir_direction(
                    existing_direction,
                    exchange_direction,
                    skip_reason=skip_reason,
                )
            )
        self._redox_source_delta_ln_this_hr = (
            float(getattr(self, '_redox_source_delta_ln_this_hr', 0.0))
            + applied_delta_ln
        )
        self.melt.oxygen_reservoir = reservoir
        self._sync_oxygen_reservoir_mirror()
        breakdown = self._redox_source_breakdown_diagnostic()
        reservoir.redox_source_terms_mol_o2_equiv = dict(
            breakdown.get('terms_mol_o2_equiv_by_label', {})
        )
        reservoir.redox_source_net_mol_o2_equiv = float(
            breakdown.get('net_mol_o2_equiv', 0.0)
        )
        reservoir.redox_source_delta_ln_fO2 = float(
            breakdown.get('delta_ln_fO2', 0.0)
        )
        reservoir.redox_source_delta_log10_fO2 = float(
            breakdown.get('delta_log10_fO2', 0.0)
        )
        reservoir.redox_source_applied_terms_mol_o2_equiv = dict(
            breakdown.get('applied_terms_mol_o2_equiv_by_label', {})
        )
        reservoir.redox_source_skipped_terms_mol_o2_equiv = dict(
            breakdown.get('skipped_terms_mol_o2_equiv_by_label', {})
        )
        reservoir.redox_source_skipped_reasons_by_label = dict(
            breakdown.get('skipped_reasons_by_label', {})
        )
        reservoir.redox_source_terms_applied = bool(
            breakdown.get('redox_source_terms_applied', False)
        )
        reservoir.redox_source_skip_reason = str(
            breakdown.get('redox_source_skip_reason', '')
        )
        reservoir.redox_source_refusal_context = dict(
            breakdown.get('redox_source_refusal_context', {}) or {}
        )
        reservoir.ferric_divergence = dict(
            breakdown.get('ferric_divergence', {})
        )
        self.melt.oxygen_reservoir = reservoir
        self._sync_oxygen_reservoir_mirror()
        return reservoir

    @staticmethod
    def _finite_float_or_none(value: object) -> float | None:
        if value is None:
            return None
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) else None

    def _o2_bubbler_target_fO2_log(
        self,
        raw_target_fO2_log: object,
    ) -> tuple[float | None, str]:
        explicit = self._finite_float_or_none(raw_target_fO2_log)
        if explicit is not None:
            return explicit, 'explicit_fO2_log'
        if raw_target_fO2_log is not None:
            return None, 'invalid_target_fO2_log'
        atmosphere_name = str(getattr(self.melt.atmosphere, 'name', '') or '')
        if atmosphere_name not in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            return None, 'no_target_for_uncontrolled_atmosphere'
        pO2_mbar = self._finite_float_or_none(getattr(self.melt, 'pO2_mbar', None))
        if pO2_mbar is None or pO2_mbar <= 0.0:
            return None, 'no_positive_controlled_pO2'
        return math.log10(pO2_mbar / 1000.0), 'controlled_o2_pO2_mbar'

    def _reset_o2_bubbler_telemetry_for_hour(self) -> None:
        retained_external_o2_mol = self._o2_bubbler_external_o2_overhead_mol()
        retained_external_o2_kg = (
            retained_external_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        )
        self._o2_bubbler_injected_kg = 0.0
        self._o2_bubbler_absorbed_kg = 0.0
        self._o2_bubbler_passthrough_kg = 0.0
        self._o2_bubbler_vented_kg = 0.0
        self._o2_bubbler_overhead_passthrough_pending_kg = retained_external_o2_kg
        if retained_external_o2_kg > 0.0:
            self._last_o2_bubbler_diagnostic = {
                'status': 'ok',
                'reason': 'retained_overhead_passthrough_pending',
                'retained_external_o2_mol': retained_external_o2_mol,
                'pending_passthrough_kg': retained_external_o2_kg,
            }
            return
        self._last_o2_bubbler_diagnostic = {
            'status': 'ok',
            'reason': 'not_run',
        }

    def _o2_bubbler_control_refusal(self) -> Dict[str, Any] | None:
        controls = self.campaign_mgr.o2_bubbler_controls(self.melt.campaign)
        raw_rate = controls.get('o2_bubbler_kg_per_hr')
        if raw_rate is None:
            return None
        rate_kg_hr = self._finite_float_or_none(raw_rate)
        if rate_kg_hr is None:
            return {
                'status': 'refused',
                'reason': 'invalid_rate_kg_per_hr',
                'injected_mol': 0.0,
            }
        if rate_kg_hr < 0.0:
            return {
                'status': 'refused',
                'reason': 'negative_rate_kg_per_hr',
                'rate_kg_per_hr': rate_kg_hr,
                'injected_mol': 0.0,
            }

        raw_eta = controls.get('o2_bubbler_eta_absorb_default')
        eta_absorb = (
            0.75 if raw_eta is None else self._finite_float_or_none(raw_eta)
        )
        if eta_absorb is None or not 0.0 <= eta_absorb <= 1.0:
            diagnostic: Dict[str, Any] = {
                'status': 'refused',
                'reason': 'invalid_eta_absorb',
                'rate_kg_per_hr': rate_kg_hr,
                'injected_mol': 0.0,
            }
            if raw_eta is not None:
                diagnostic['raw_eta_absorb'] = raw_eta
            return diagnostic

        raw_target = controls.get('o2_bubbler_target_fO2_log')
        target_fO2_log, target_source = self._o2_bubbler_target_fO2_log(raw_target)
        if target_fO2_log is None:
            return {
                'status': 'refused',
                'reason': target_source,
                'rate_kg_per_hr': rate_kg_hr,
                'eta_absorb': eta_absorb,
                'injected_mol': 0.0,
            }
        return None

    def _apply_o2_bubbler(
        self,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> Dict[str, Any]:
        refusal = self._o2_bubbler_control_refusal()
        if refusal is not None:
            self._last_o2_bubbler_diagnostic = refusal
            return refusal
        controls = self.campaign_mgr.o2_bubbler_controls(self.melt.campaign)
        raw_rate = controls.get('o2_bubbler_kg_per_hr')
        raw_eta = controls.get('o2_bubbler_eta_absorb_default')
        raw_target = controls.get('o2_bubbler_target_fO2_log')
        rate_kg_hr = self._finite_float_or_none(raw_rate)
        if rate_kg_hr is None:
            if raw_rate is None:
                reason = 'rate_absent'
            else:
                reason = 'invalid_rate_kg_per_hr'
            diagnostic = {
                'status': 'ok' if raw_rate is None else 'refused',
                'reason': reason,
                'injected_mol': 0.0,
            }
            self._last_o2_bubbler_diagnostic = diagnostic
            return diagnostic
        if rate_kg_hr < 0.0:
            diagnostic = {
                'status': 'refused',
                'reason': 'negative_rate_kg_per_hr',
                'rate_kg_per_hr': rate_kg_hr,
                'injected_mol': 0.0,
            }
            self._last_o2_bubbler_diagnostic = diagnostic
            return diagnostic

        if raw_eta is None:
            eta_absorb = 0.75
        else:
            eta_absorb = self._finite_float_or_none(raw_eta)
            if eta_absorb is None:
                diagnostic = {
                    'status': 'refused',
                    'reason': 'invalid_eta_absorb',
                    'rate_kg_per_hr': rate_kg_hr,
                    'raw_eta_absorb': raw_eta,
                    'injected_mol': 0.0,
                }
                self._last_o2_bubbler_diagnostic = diagnostic
                return diagnostic
        if eta_absorb < 0.0 or eta_absorb > 1.0:
            diagnostic = {
                'status': 'refused',
                'reason': 'invalid_eta_absorb',
                'rate_kg_per_hr': rate_kg_hr,
                'eta_absorb': eta_absorb,
                'injected_mol': 0.0,
            }
            self._last_o2_bubbler_diagnostic = diagnostic
            return diagnostic

        target_fO2_log, target_source = self._o2_bubbler_target_fO2_log(raw_target)
        if target_fO2_log is None:
            diagnostic = {
                'status': 'refused',
                'reason': target_source,
                'rate_kg_per_hr': rate_kg_hr,
                'eta_absorb': eta_absorb,
                'injected_mol': 0.0,
            }
            self._last_o2_bubbler_diagnostic = diagnostic
            return diagnostic

        T_K = float(self.melt.temperature_C) + 273.15
        commanded_mol = rate_kg_hr / OXYGEN_MOLAR_MASS_KG_PER_MOL
        gate_authority = self._resolved_melt_redox_gate_authority(
            gate_authority
        )
        self._re_reference_melt_fO2_to_temperature(
            T_K,
            gate_authority=gate_authority,
        )
        current_fO2_log = self._current_melt_redox_fO2_log()
        target_fO2_log = min(target_fO2_log, self._melt_redox_fO2_upper_bound_log())
        C_m = self._melt_redox_source_capacity_mol_per_ln_fO2(
            fO2_log=current_fO2_log,
            T_K=T_K,
            gate_authority=gate_authority,
        )
        target_delta_log10 = target_fO2_log - current_fO2_log
        _char_basis, char_o2_per_c, _char_product = self._char_lance_basis()
        char_o2_need_mol = self._solid_char_carbon_mol() * char_o2_per_c
        target_need_mol = 0.0
        reason = 'applied'
        actual_injected_mol = 0.0
        absorbed_mol = 0.0
        passthrough_mol = 0.0
        absorption_respeciation: Dict[str, Any] = {}
        if rate_kg_hr <= 0.0:
            reason = 'rate_zero'
        elif commanded_mol <= 0.0:
            reason = 'commanded_zero'
        elif target_delta_log10 <= 0.0:
            actual_injected_mol = min(commanded_mol, char_o2_need_mol)
            reason = (
                'char_lance_only'
                if actual_injected_mol > OXYGEN_RESERVOIR_NOOP_MOL
                else 'at_or_above_target'
            )
        elif C_m <= OXYGEN_RESERVOIR_NOOP_MOL:
            requested_absorbed_mol = max(0.0, commanded_mol * eta_absorb)
            reason = 'no_melt_redox_capacity'
            if requested_absorbed_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                reservoir = self._apply_oxygen_reservoir_redox_source_terms(
                    {'redox_source:o2_bubbler': requested_absorbed_mol},
                    exchange_direction='redox_source:o2_bubbler',
                    temperature_K=T_K,
                    gate_authority=gate_authority,
                )
                reason = str(
                    getattr(reservoir, 'redox_source_skip_reason', '')
                    or reason
                )
            absorption_respeciation = {
                'status': 'refused',
                'reason': reason,
                'oxygen_source': FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER,
                'applied_o2_mol': 0.0,
                'internal_o2_capacity_mol': requested_absorbed_mol,
            }
            actual_injected_mol = min(commanded_mol, char_o2_need_mol)
            if actual_injected_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                reason = 'char_lance_only_no_melt_redox_capacity'
        else:
            target_need_mol = max(
                0.0,
                C_m * math.log(10.0) * target_delta_log10,
            )
            if target_need_mol <= OXYGEN_RESERVOIR_NOOP_MOL:
                reason = 'below_threshold'
            else:
                eta_for_cap = max(eta_absorb, 1.0e-12)
                actual_injected_mol = min(
                    commanded_mol,
                    char_o2_need_mol + target_need_mol / eta_for_cap,
                )
                redox_injection_mol = max(
                    0.0, actual_injected_mol - char_o2_need_mol
                )
                absorbed_mol = min(
                    redox_injection_mol * eta_absorb, target_need_mol
                )
                passthrough_mol = max(0.0, actual_injected_mol - absorbed_mol)
                if actual_injected_mol <= OXYGEN_RESERVOIR_NOOP_MOL:
                    reason = 'below_threshold'

        if absorbed_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            if not self._melt_redox_temperature_shift_is_liquid(
                T_K,
                gate_authority=gate_authority,
            ):
                passthrough_mol = actual_injected_mol
                absorbed_mol = 0.0
                reason = 'deferred_not_liquid'
        char_o2_mol = 0.0
        char_lance: Dict[str, Any] = {}
        if actual_injected_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            self.atom_ledger.load_external_mol(
                FO2_BUFFER_ACCOUNT,
                {OXYGEN_SPECIES: actual_injected_mol},
                source='external O2 bubbler injection',
                material_origin='reagent',
            )
            # t-325: O2-lance solid char FIRST (before Fe-redox absorption).
            # Dose O2 available this hour is the injected buffer load; char
            # claims it ahead of melt FeO/Fe2O3 respeciation.
            char_lance = self._apply_char_lance_oxidation(
                o2_available_mol=actual_injected_mol,
            )
            char_o2_mol = max(
                0.0, float(char_lance.get('o2_consumed_mol', 0.0) or 0.0)
            )
            if char_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL and reason == 'applied':
                reason = 'char_lance_then_fe_redox'
        if absorbed_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            requested_absorbed_mol = absorbed_mol
            target_absorption_fO2_log = (
                current_fO2_log
                + requested_absorbed_mol / (C_m * math.log(10.0))
            )
            absorption_respeciation = self._apply_fe_redox_respeciation(
                oxygen_source=FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER,
                fO2_log_override=target_absorption_fO2_log,
                internal_o2_capacity_mol=requested_absorbed_mol,
                update_reservoir_state=False,
                gate_authority=gate_authority,
            )
            applied_absorbed_mol = max(0.0, float(
                absorption_respeciation.get('applied_o2_mol', 0.0) or 0.0
            ))
            if applied_absorbed_mol > OXYGEN_RESERVOIR_NOOP_MOL:
                absorbed_mol = min(applied_absorbed_mol, requested_absorbed_mol)
                applied_delta_ln = absorbed_mol / C_m
                terms = {'redox_source:o2_bubbler': absorbed_mol}
                self._accumulate_redox_source_terms_for_hour(
                    '_redox_source_terms_this_hr',
                    terms,
                )
                self._accumulate_redox_source_terms_for_hour(
                    '_redox_source_applied_terms_this_hr',
                    terms,
                )
                self._redox_source_delta_ln_this_hr = (
                    float(getattr(self, '_redox_source_delta_ln_this_hr', 0.0))
                    + applied_delta_ln
                )
                reservoir = self.melt.oxygen_reservoir
                candidate_fO2_log = (
                    current_fO2_log * math.log(10.0) + applied_delta_ln
                ) / math.log(10.0)
                candidate_fO2_log = min(
                    candidate_fO2_log, self._melt_redox_fO2_upper_bound_log(),
                )
                reservoir.melt_intrinsic_fO2_log = (
                    self._finite_oxygen_reservoir_fO2_log(
                        candidate_fO2_log,
                        context='redox_source_terms:o2_bubbler',
                        source_terms_mol_o2_equiv=terms,
                        net_o2_equiv_mol=absorbed_mol,
                        melt_redox_capacity_mol_per_ln_fO2=C_m,
                        delta_ln_fO2=applied_delta_ln,
                        candidate_fO2_log=candidate_fO2_log,
                    )
                )
                reservoir.reference_T_K = T_K
                reservoir.melt_redox_capacity_mol_per_ln_fO2 = C_m
                reservoir.exchange_direction = (
                    self._composed_oxygen_reservoir_direction(
                        str(getattr(reservoir, 'exchange_direction', '') or ''),
                        'redox_source:o2_bubbler',
                    )
                )
                self.melt.oxygen_reservoir = reservoir
                self._sync_oxygen_reservoir_mirror()
                breakdown = self._redox_source_breakdown_diagnostic()
                reservoir.redox_source_terms_mol_o2_equiv = dict(
                    breakdown.get('terms_mol_o2_equiv_by_label', {})
                )
                reservoir.redox_source_net_mol_o2_equiv = float(
                    breakdown.get('net_mol_o2_equiv', 0.0)
                )
                reservoir.redox_source_delta_ln_fO2 = float(
                    breakdown.get('delta_ln_fO2', 0.0)
                )
                reservoir.redox_source_delta_log10_fO2 = float(
                    breakdown.get('delta_log10_fO2', 0.0)
                )
                reservoir.redox_source_applied_terms_mol_o2_equiv = dict(
                    breakdown.get('applied_terms_mol_o2_equiv_by_label', {})
                )
                reservoir.redox_source_terms_applied = True
                reservoir.redox_source_skip_reason = ''
                reservoir.ferric_divergence = dict(
                    breakdown.get('ferric_divergence', {})
                )
                self.melt.oxygen_reservoir = reservoir
                self._sync_oxygen_reservoir_mirror()
                if (
                    requested_absorbed_mol - absorbed_mol
                    > OXYGEN_RESERVOIR_NOOP_MOL
                ):
                    reason = 'partial_absorption'
            else:
                absorbed_mol = 0.0
                reason = str(
                    absorption_respeciation.get('reason')
                    or 'fe_redox_respeciation_refused'
                )
        # Char-lanced O2 left via CO2/CO offgas, not as melt Fe-redox
        # absorption or overhead passthrough.
        total_sink_mol = absorbed_mol + char_o2_mol
        passthrough_mol = max(0.0, actual_injected_mol - total_sink_mol)
        if passthrough_mol > OXYGEN_RESERVOIR_NOOP_MOL:
            transition_source, transition_meta = (
                self._melt_redox_transition_provenance(gate_authority)
            )
            result = self._dispatch_and_commit(
                ChemistryIntent.OXYGEN_BUBBLER,
                control_inputs={
                    'injected_mol': actual_injected_mol,
                    'absorbed_mol': total_sink_mol,
                    'passthrough_mol': passthrough_mol,
                    'source': 'redox_source:o2_bubbler',
                },
                transition_source=transition_source,
                transition_meta=transition_meta,
            )
            if result.transition is None:
                self._chem_no_op_dispatch_count += 1
            self._refresh_oxygen_reservoir_without_exchange(
                exchange_direction='redox_source:o2_bubbler:passthrough',
            )

        injected_kg = actual_injected_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        # Absorbed telemetry = Fe-redox + char-lance sinks (not passthrough).
        absorbed_kg = total_sink_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        passthrough_kg = passthrough_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        self._o2_bubbler_injected_kg = injected_kg
        self._o2_bubbler_absorbed_kg = absorbed_kg
        self._o2_bubbler_passthrough_kg = passthrough_kg
        self._o2_bubbler_overhead_passthrough_pending_kg = passthrough_kg
        self._o2_bubbler_injected_cumulative_kg = (
            float(getattr(self, '_o2_bubbler_injected_cumulative_kg', 0.0) or 0.0)
            + injected_kg
        )
        self._o2_bubbler_absorbed_cumulative_kg = (
            float(getattr(self, '_o2_bubbler_absorbed_cumulative_kg', 0.0) or 0.0)
            + absorbed_kg
        )
        self._o2_bubbler_passthrough_cumulative_kg = (
            float(
                getattr(
                    self,
                    '_o2_bubbler_passthrough_cumulative_kg',
                    0.0,
                )
                or 0.0
            )
            + passthrough_kg
        )
        diagnostic = {
            'status': 'ok',
            'reason': reason,
            'rate_kg_per_hr': rate_kg_hr,
            'eta_absorb': eta_absorb,
            'target_fO2_log': target_fO2_log,
            'target_source': target_source,
            'current_fO2_log_before': current_fO2_log,
            'melt_redox_capacity_mol_per_ln_fO2': C_m,
            'commanded_mol': commanded_mol,
            'target_need_mol': target_need_mol,
            'char_o2_need_mol': char_o2_need_mol,
            'injected_mol': actual_injected_mol,
            'absorbed_mol': total_sink_mol,
            'fe_redox_absorbed_mol': absorbed_mol,
            'char_lance_o2_mol': char_o2_mol,
            'passthrough_mol': passthrough_mol,
            'injected_kg': injected_kg,
            'absorbed_kg': absorbed_kg,
            'passthrough_kg': passthrough_kg,
            'absorption_respeciation': dict(absorption_respeciation),
            'char_lance': dict(char_lance),
        }
        self._last_o2_bubbler_diagnostic = diagnostic
        return diagnostic

    def _attribute_o2_bubbler_vented_from_bleed(
        self,
        bleed_result: IntentResult | None,
    ) -> None:
        pending_kg = max(
            0.0,
            float(
                getattr(
                    self,
                    '_o2_bubbler_overhead_passthrough_pending_kg',
                    0.0,
                )
                or 0.0
            ),
        )
        if pending_kg <= 0.0 or bleed_result is None:
            return
        diagnostic = dict(bleed_result.diagnostic or {})
        vented_kg = max(0.0, float(diagnostic.get('o2_vented_kg', 0.0) or 0.0))
        external_vented_kg = max(
            0.0,
            float(diagnostic.get('external_o2_vented_kg', 0.0) or 0.0),
        )
        if external_vented_kg > 0.0:
            vented_kg = external_vented_kg
        attributed = min(pending_kg, vented_kg)
        self._o2_bubbler_vented_kg = attributed
        self._o2_bubbler_vented_cumulative_kg = (
            float(getattr(self, '_o2_bubbler_vented_cumulative_kg', 0.0) or 0.0)
            + attributed
        )
        self._o2_bubbler_overhead_passthrough_pending_kg = max(
            0.0,
            pending_kg - float(diagnostic.get('bled_o2_kg', 0.0) or 0.0),
        )

    def _reset_redox_source_diagnostics_for_hour(self) -> None:
        self._redox_source_terms_this_hr = {}
        self._redox_source_notices_this_hr = []
        self._redox_source_applied_terms_this_hr = {}
        self._redox_source_skipped_terms_this_hr = {}
        self._redox_source_skip_reasons_this_hr = {}
        self._redox_source_context_this_hr = {}
        self._redox_source_refusal_context_this_hr = {}
        self._redox_source_delta_ln_this_hr = 0.0
        self._last_fe_redox_respeciation_diagnostic = {}
        self._fe_redox_respeciation_diagnostics_this_hr = []
        self._fe_redox_internal_o2_capacity_mol_this_hr = 0.0
        self._fe_redox_internal_o2_consumed_mol_this_hr = 0.0

    def _ledger_ferric_fraction_diagnostic(self) -> Dict[str, Any]:
        melt_mol = self.atom_ledger.project_account_mol('process.cleaned_melt')
        feo_mol, fe2o3_mol = iron_oxide_values(melt_mol)
        oxidized_fe_mol = feot_equivalent_moles(melt_mol)
        threshold = float(FERRIC_DIVERGENCE_WARNING_THRESHOLD)
        if oxidized_fe_mol <= 0.0:
            return {
                'status': 'no_oxidized_iron',
                'implied_ferric_fraction': 0.0,
                'ledger_ferric_fraction': 0.0,
                'delta_abs': 0.0,
                'warning_threshold_abs': threshold,
                'warning_threshold_ferric_fraction_abs': threshold,
                'sampling_context': 'current_ledger_vs_current_reservoir',
                'warning': False,
            }
        split = self._compute_fe_redox_split_diagnostic()
        implied = max(0.0, min(1.0, float(split.get('ferric_frac', 0.0) or 0.0)))
        ledger = (2.0 * fe2o3_mol) / oxidized_fe_mol
        delta = implied - ledger
        warning = abs(delta) > threshold
        diagnostic = {
            'status': 'warning' if warning else 'ok',
            'implied_ferric_fraction': implied,
            'ledger_ferric_fraction': ledger,
            'delta_abs': abs(delta),
            'delta_signed': delta,
            'warning_threshold_abs': threshold,
            'warning_threshold_ferric_fraction_abs': threshold,
            'sampling_context': 'current_ledger_vs_current_reservoir',
            'warning': warning,
        }
        if warning:
            last_respeciation = dict(
                getattr(self, '_last_fe_redox_respeciation_diagnostic', {}) or {}
            )
            attribution = str(
                last_respeciation.get('residual_attribution')
                or 'respeciation_pending'
            )
            diagnostic['attribution'] = attribution
            diagnostic['reason'] = attribution
        return diagnostic

    def _fe_redox_respeciation_divergence_attribution(
        self,
        diagnostic: Mapping[str, Any],
    ) -> str:
        exchange_direction = str(
            getattr(self.melt.oxygen_reservoir, 'exchange_direction', '') or ''
        )
        reason = str(diagnostic.get('reason', '') or '')
        oxygen_source = str(diagnostic.get('oxygen_source', '') or '')
        unfunded_o2_mol = max(
            0.0,
            float(diagnostic.get('unfunded_o2_mol', 0.0) or 0.0),
        )
        if 'managed_headspace_to_melt' in exchange_direction and reason in {
            'fe_redox_respeciation_o2_unavailable',
            'fe_redox_respeciation_internal_o_unavailable',
            '',
        }:
            return 'managed_floor_unbacked'
        if (
            oxygen_source == FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS
            and unfunded_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL
        ):
            return 'evaporative_internal_o_unbacked'
        if (
            oxygen_source == FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER
            and unfunded_o2_mol > OXYGEN_RESERVOIR_NOOP_MOL
        ):
            return 'fo2_buffer_o_unbacked'
        if reason == 'fe_redox_respeciation_internal_o_unavailable':
            return 'evaporative_internal_o_unbacked'
        if reason == 'fe_redox_respeciation_buffer_o_unavailable':
            return 'fo2_buffer_o_unbacked'
        if reason == 'fe_redox_respeciation_o2_unavailable':
            return 'headspace_o2_unavailable'
        if reason == 'fe_redox_respeciation_feo_unavailable':
            return 'feo_unavailable'
        if reason == 'fe_redox_respeciation_fe2o3_unavailable':
            return 'fe2o3_unavailable'
        return 'respeciation_pending'

    def _remaining_fe_redox_internal_o2_capacity_mol(self) -> float:
        capacity_mol = max(
            0.0,
            float(
                getattr(
                    self,
                    '_fe_redox_internal_o2_capacity_mol_this_hr',
                    0.0,
                )
                or 0.0
            )
            - float(
                getattr(
                    self,
                    '_fe_redox_internal_o2_consumed_mol_this_hr',
                    0.0,
                )
                or 0.0
            ),
        )
        return min(capacity_mol, max(0.0, float(
            self.atom_ledger.mol_by_account(FO2_BUFFER_ACCOUNT).get(OXYGEN_SPECIES, 0.0)
        )))

    def _has_remaining_fe_redox_internal_o2_capacity(self) -> bool:
        return (
            self._remaining_fe_redox_internal_o2_capacity_mol()
            > OXYGEN_RESERVOIR_NOOP_MOL
        )

    def _raise_fe_redox_respeciation_refusal(
        self,
        diagnostic: Mapping[str, Any],
        *,
        status: Any,
        forced_extrapolation: bool = False,
    ) -> None:
        reason = str(diagnostic.get('reason') or '')
        if str(status) != 'refused' or not (
            forced_extrapolation
            or reason
            == 'fe_redox_kress91_basis_inconsistent_with_ferric_inventory'
        ):
            return
        diagnostic = dict(diagnostic)
        reason = reason or 'fe_redox_forced_reduction_refused'
        self._last_fe_redox_respeciation_diagnostic = diagnostic
        self._fe_redox_respeciation_diagnostics_this_hr = list(
            getattr(self, '_fe_redox_respeciation_diagnostics_this_hr', [])
            or []
        )
        self._fe_redox_respeciation_diagnostics_this_hr.append(
            dict(diagnostic)
        )
        raise EvaporationFluxRefusal(reason, diagnostic)

    def _apply_fe_redox_respeciation(
        self,
        *,
        oxygen_source: str = FE_REDOX_OXYGEN_SOURCE_OVERHEAD,
        fO2_log_override: Optional[float] = None,
        internal_o2_capacity_mol: Optional[float] = None,
        update_reservoir_state: bool = True,
        forced_extrapolation_notice: Mapping[str, Any] | None = None,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> Dict[str, Any]:
        T_K = max(1.0, float(self.melt.temperature_C) + 273.15)
        oxygen_source = str(oxygen_source or FE_REDOX_OXYGEN_SOURCE_OVERHEAD)
        if (
            oxygen_source == FE_REDOX_OXYGEN_SOURCE_OVERHEAD
            and abs(self.melt.oxygen_reservoir.exchange_o2_mol)
            > OXYGEN_RESERVOIR_NOOP_MOL
        ):
            # Passive exchange already moved the physical O2 between overhead
            # and this buffer. The finite Fe split must settle that same move,
            # not draw/release gas again. Select by the signed exchange, not a
            # positive balance: release may have depleted the buffer to zero.
            # The existing provider caps uptake by real buffer mol and flags
            # any finite Kress demand beyond the differential exchange step.
            oxygen_source = FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER
        buffer_capacity_mol = 0.0
        if internal_o2_capacity_mol is not None:
            buffer_capacity_mol = max(0.0, float(internal_o2_capacity_mol))
        elif oxygen_source == FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS:
            buffer_capacity_mol = (
                self._remaining_fe_redox_internal_o2_capacity_mol()
            )
        elif oxygen_source == FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER:
            buffer_capacity_mol = max(0.0, float(
                self.atom_ledger.mol_by_account(FO2_BUFFER_ACCOUNT).get(
                    OXYGEN_SPECIES,
                    0.0,
                )
                or 0.0
            ))
        if not math.isfinite(buffer_capacity_mol):
            raise AccountingError(
                'Fe redox respeciation buffer oxygen capacity must be finite; '
                f'got {internal_o2_capacity_mol!r}'
            )
        gate_authority, has_liquid_authority = (
            self._resolve_fe_redox_respeciation_authority(
                T_K,
                gate_authority=gate_authority,
            )
        )
        forced_extrapolation = (
            not has_liquid_authority
            and isinstance(forced_extrapolation_notice, Mapping)
        )
        if not has_liquid_authority and not forced_extrapolation:
            ledger = getattr(self, 'atom_ledger', None)
            if ledger is None and callable(
                getattr(self, '_dispatch_and_commit', None)
            ):
                raise AccountingError(
                    'debit-capable Fe redox host is missing atom_ledger'
                )
            if ledger is not None:
                # d-501 makes ferric iron with no Kress91 composition basis a
                # terminal inconsistency even when d-496 withholds the split.
                # Let the provider distinguish ferric inventory from no
                # oxidized iron, and discard any otherwise-valid reducing
                # proposal because this path has no authority to move iron.
                basis_result = self._dispatch_only(
                    ChemistryIntent.FE_REDOX_RESPECIATION,
                    control_inputs={
                        'source': 'd-501 ferric-basis validation',
                        'o2_account': (
                            FO2_BUFFER_ACCOUNT
                            if oxygen_source in {
                                FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
                                FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER,
                            }
                            else 'process.overhead_gas'
                        ),
                        'oxygen_source': oxygen_source,
                        'internal_o2_capacity_mol': buffer_capacity_mol,
                        'reducing_only': True,
                    },
                    fO2_log=self._current_melt_redox_fO2_log(),
                )
                basis_diagnostic = dict(basis_result.diagnostic or {})
                self._raise_fe_redox_respeciation_refusal(
                    basis_diagnostic,
                    status=basis_result.status,
                )
        regime_diagnostic = getattr(
            self,
            '_last_melt_regime_diagnostic',
            None,
        )
        d497_notice = (
            regime_diagnostic.get('liquidus_authority_notice')
            if isinstance(regime_diagnostic, Mapping)
            and isinstance(
                regime_diagnostic.get('liquidus_authority_notice'),
                Mapping,
            )
            and regime_diagnostic['liquidus_authority_notice'].get('type')
            == 'held_curve_silica_edge_extrapolation'
            else None
        )
        d498_notice = (
            regime_diagnostic.get('liquidus_authority_notice')
            if isinstance(regime_diagnostic, Mapping)
            and isinstance(
                regime_diagnostic.get('liquidus_authority_notice'),
                Mapping,
            )
            and regime_diagnostic['liquidus_authority_notice'].get('type')
            == 'presumed_melt_above_ferric_oxide_melting'
            else None
        )
        d503_notice = (
            regime_diagnostic.get('liquidus_authority_notice')
            if isinstance(regime_diagnostic, Mapping)
            and isinstance(
                regime_diagnostic.get('liquidus_authority_notice'),
                Mapping,
            )
            and regime_diagnostic['liquidus_authority_notice'].get('type')
            == 'kress91_floor_liquidus_presumption'
            else None
        )
        if not has_liquid_authority and not forced_extrapolation:
            authority_notice = (
                getattr(self, '_last_melt_regime_diagnostic', {}) or {}
            ).get('liquidus_authority_notice')
            if d497_notice is not None:
                diagnostic = {
                    'respeciation_status': 'skipped_solid',
                    'status': 'ok',
                    'direction': 'none',
                    'reason': 'fe_redox_respeciation_not_liquid',
                    'liquidus_authority_notice': dict(d497_notice),
                    'oxygen_source': oxygen_source,
                    'internal_o2_capacity_mol': buffer_capacity_mol,
                }
            elif isinstance(authority_notice, Mapping):
                diagnostic = {
                    'respeciation_status': (
                        'withheld_no_admissible_liquidus_authority'
                    ),
                    'status': 'ok',
                    'direction': 'none',
                    'reason': 'no_admissible_liquidus_authority',
                    'liquidus_authority_notice': dict(authority_notice),
                    'oxygen_source': oxygen_source,
                    'internal_o2_capacity_mol': buffer_capacity_mol,
                }
            else:
                diagnostic = {
                    'respeciation_status': 'skipped_solid',
                    'status': 'ok',
                    'direction': 'none',
                    'reason': 'fe_redox_respeciation_not_liquid',
                    'oxygen_source': oxygen_source,
                    'internal_o2_capacity_mol': buffer_capacity_mol,
                }
            self._sync_oxygen_reservoir_mirror()
            divergence = self._ledger_ferric_fraction_diagnostic()
            if divergence.get('warning'):
                divergence['attribution'] = 'sub_liquid_respeciation_deferred'
                divergence['reason'] = 'sub_liquid_respeciation_deferred'
                diagnostic['residual_attribution'] = (
                    'sub_liquid_respeciation_deferred'
                )
            diagnostic['ferric_divergence_after'] = divergence
            self._last_fe_redox_respeciation_diagnostic = diagnostic
            self._fe_redox_respeciation_diagnostics_this_hr = list(
                getattr(self, '_fe_redox_respeciation_diagnostics_this_hr', []) or []
            )
            self._fe_redox_respeciation_diagnostics_this_hr.append(dict(diagnostic))
            self.melt.oxygen_reservoir.ferric_divergence = dict(divergence)
            return diagnostic
        if forced_extrapolation:
            if fO2_log_override is None:
                raise AccountingError(
                    'forced extrapolated Fe reduction requires a ceiling fO2'
                )
            fO2_log = self._finite_oxygen_reservoir_fO2_log(
                float(fO2_log_override),
                context='forced_fe_redox_respeciation_override',
                candidate_fO2_log=float(fO2_log_override),
            )
            reference_T_K = T_K
        else:
            fO2_log, reference_T_K = (
                self._melt_fO2_reference_state_at_temperature(
                    T_K,
                    gate_authority=gate_authority,
                )
            )
            if fO2_log_override is not None:
                fO2_log = self._finite_oxygen_reservoir_fO2_log(
                    float(fO2_log_override),
                    context='fe_redox_respeciation_override',
                    candidate_fO2_log=float(fO2_log_override),
                )
        fO2_log = min(fO2_log, self._melt_redox_fO2_upper_bound_log())
        control_inputs = {
            'source': 'scalar Kress91 fO2 ledger re-speciation',
            'o2_account': (
                FO2_BUFFER_ACCOUNT
                if oxygen_source in {
                    FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
                    FE_REDOX_OXYGEN_SOURCE_FO2_BUFFER,
                }
                else 'process.overhead_gas'
            ),
            'oxygen_source': oxygen_source,
            'internal_o2_capacity_mol': buffer_capacity_mol,
            **({'reducing_only': True} if forced_extrapolation else {}),
        }
        result = self._dispatch_only(
            ChemistryIntent.FE_REDOX_RESPECIATION,
            control_inputs=control_inputs,
            fO2_log=fO2_log,
        )
        diagnostic = dict(result.diagnostic or {})
        if forced_extrapolation:
            diagnostic.update({
                'liquidus_authority': 'extrapolated',
                'liquidus_authority_notice': dict(
                    forced_extrapolation_notice or {}
                ),
                'forced_reduction_result_direction': diagnostic.get(
                    'direction', 'none'
                ),
                'gate_authority': {
                    'kind': 'extrapolated',
                    'source': (
                        'd-500 total-pressure ceiling Kress91 reduction'
                    ),
                },
            })
        if d497_notice is not None:
            diagnostic['liquidus_authority_notice'] = dict(d497_notice)
            diagnostic['liquidus_authority'] = 'extrapolated'
        elif d498_notice is not None:
            diagnostic['liquidus_authority_notice'] = dict(d498_notice)
            diagnostic['liquidus_authority'] = 'extrapolated'
        elif d503_notice is not None:
            diagnostic['liquidus_authority_notice'] = dict(d503_notice)
        diagnostic['status'] = str(result.status)
        if not forced_extrapolation:
            diagnostic['gate_authority'] = (
                self._melt_redox_gate_authority_provenance(gate_authority)
            )
        self._raise_fe_redox_respeciation_refusal(
            diagnostic,
            status=result.status,
            forced_extrapolation=forced_extrapolation,
        )
        proposal = getattr(result, 'transition', None)
        if proposal is None:
            self._chem_no_op_dispatch_count += 1
        else:
            if forced_extrapolation:
                transition_source = 'melt_redox_gate_authority:extrapolated'
                transition_meta = {
                    'melt_redox_gate_authority': {
                        'kind': 'extrapolated',
                        'source': (
                            'd-500 total-pressure ceiling Kress91 reduction'
                        ),
                    },
                }
            else:
                transition_source, transition_meta = (
                    self._melt_redox_transition_provenance(gate_authority)
                )
            transition = self._commit_proposal(
                ChemistryIntent.FE_REDOX_RESPECIATION,
                proposal,
                diagnostic=diagnostic,
                control_inputs=control_inputs,
                transition_source=transition_source,
                transition_meta=transition_meta,
            )
            diagnostic['transition_name'] = transition.name
            self._project_cleaned_melt_from_atom_ledger()
            if oxygen_source == FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS:
                self._fe_redox_internal_o2_consumed_mol_this_hr = (
                    float(
                        getattr(
                            self,
                            '_fe_redox_internal_o2_consumed_mol_this_hr',
                            0.0,
                        )
                        or 0.0
                    )
                    + max(
                        0.0,
                        float(diagnostic.get('o2_debit_mol', 0.0) or 0.0),
                    )
                )
        if update_reservoir_state and (
            not forced_extrapolation or str(result.status) == 'ok'
        ):
            reservoir = self.melt.oxygen_reservoir
            reservoir.melt_intrinsic_fO2_log = fO2_log
            reservoir.reference_T_K = reference_T_K
            self._sync_oxygen_reservoir_mirror()
        divergence = self._ledger_ferric_fraction_diagnostic()
        if (
            divergence.get('warning')
            or str(diagnostic.get('status', '') or '') == 'refused'
            or max(0.0, float(diagnostic.get('unfunded_o2_mol', 0.0) or 0.0))
            > OXYGEN_RESERVOIR_NOOP_MOL
        ):
            attribution = self._fe_redox_respeciation_divergence_attribution(
                diagnostic
            )
            divergence['attribution'] = attribution
            divergence['reason'] = attribution
            diagnostic['residual_attribution'] = attribution
        diagnostic['ferric_divergence_after'] = divergence
        self._last_fe_redox_respeciation_diagnostic = diagnostic
        self._fe_redox_respeciation_diagnostics_this_hr = list(
            getattr(self, '_fe_redox_respeciation_diagnostics_this_hr', []) or []
        )
        self._fe_redox_respeciation_diagnostics_this_hr.append(dict(diagnostic))
        self.melt.oxygen_reservoir.ferric_divergence = dict(
            diagnostic['ferric_divergence_after']
        )
        return diagnostic

    def _redox_source_breakdown_diagnostic(self) -> Dict[str, Any]:
        def _filtered_terms(attr_name: str) -> Dict[str, float]:
            return {
                str(label): float(mol)
                for label, mol in sorted(
                    dict(getattr(self, attr_name, {}) or {}).items()
                )
                if abs(float(mol)) > OXYGEN_RESERVOIR_NOOP_MOL
            }

        terms = _filtered_terms('_redox_source_terms_this_hr')
        notices = [
            dict(notice)
            for notice in (
                getattr(self, '_redox_source_notices_this_hr', []) or []
            )
            if isinstance(notice, Mapping)
        ]
        respeciation_attempts = [
            dict(attempt)
            for attempt in (
                getattr(self, '_fe_redox_respeciation_diagnostics_this_hr', []) or []
            )
        ]
        if not terms and not respeciation_attempts and not notices:
            return {}
        applied_terms = _filtered_terms('_redox_source_applied_terms_this_hr')
        skipped_terms = _filtered_terms('_redox_source_skipped_terms_this_hr')
        all_skip_reasons = dict(
            getattr(self, '_redox_source_skip_reasons_this_hr', {}) or {}
        )
        skipped_reasons = {
            label: str(all_skip_reasons.get(label, ''))
            for label in skipped_terms
            if all_skip_reasons.get(label)
        }
        skip_reason = '|'.join(
            sorted({
                reason
                for value in skipped_reasons.values()
                for reason in str(value).split('|')
                if reason
            })
        )
        delta_ln = float(getattr(self, '_redox_source_delta_ln_this_hr', 0.0))
        source_context = dict(
            getattr(self, '_redox_source_context_this_hr', {}) or {}
        )
        if not source_context:
            source_context = self._redox_source_context_for_current_state()
        refusal_context = dict(
            getattr(self, '_redox_source_refusal_context_this_hr', {}) or {}
        )
        breakdown = {
            'terms_mol_o2_equiv_by_label': terms,
            'applied_terms_mol_o2_equiv_by_label': applied_terms,
            'skipped_terms_mol_o2_equiv_by_label': skipped_terms,
            'skipped_reasons_by_label': skipped_reasons,
            'redox_source_terms_applied': bool(applied_terms),
            'redox_source_skip_reason': skip_reason,
            'net_mol_o2_equiv': sum(terms.values()),
            'delta_ln_fO2': delta_ln,
            'delta_log10_fO2': delta_ln / math.log(10.0),
            'ferric_divergence': self._ledger_ferric_fraction_diagnostic(),
            'fe_redox_respeciation': dict(
                getattr(self, '_last_fe_redox_respeciation_diagnostic', {}) or {}
            ),
            'fe_redox_respeciation_attempts': respeciation_attempts,
            'source_context': source_context,
            'redox_source_refusal_context': refusal_context,
            'source_campaign': str(source_context.get('campaign', '')),
            'source_hour': int(source_context.get('hour', 0)),
            'source_campaign_hour': int(source_context.get('campaign_hour', 0)),
        }
        if notices:
            breakdown['notices'] = notices
        return breakdown

    def _apply_oxygen_reservoir_exchange(
        self,
        *,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> OxygenReservoirState:
        gate_authority = self._resolved_melt_redox_gate_authority(
            gate_authority
        )
        T_K = float(self.melt.temperature_C) + 273.15
        if not math.isfinite(T_K) or T_K <= 0.0:
            raise AccountingError(
                'oxygen reservoir exchange requires finite positive T_K; '
                f'temperature_C={self.melt.temperature_C!r}'
            )
        self._re_reference_melt_fO2_to_temperature(
            T_K,
            gate_authority=gate_authority,
        )
        base_fO2_log = self._current_melt_redox_fO2_log()
        reference_T_K = self._current_melt_redox_reference_T_K()
        head_o2_mol = max(0.0, float(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
        ))
        ledger_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(head_o2_mol)
        transport_pO2 = self._headspace_transport_pO2_bar_from_ledger(
            ledger_pO2,
            head_o2_mol=head_o2_mol,
        )
        control_floor = self._headspace_control_floor_pO2_bar()
        k_O, k_source = self._oxygen_exchange_k_m_s(T_K)
        h_eff_m = self._oxygen_exchange_effective_melt_depth_m()
        tau_s = h_eff_m / k_O
        alpha = 1.0 - math.exp(-3600.0 / tau_s)
        C_m = self._melt_redox_source_capacity_mol_per_ln_fO2(
            fO2_log=base_fO2_log,
            T_K=T_K,
            gate_authority=gate_authority,
        )
        n_floor_mol = self._headspace_floor_o2_mol()
        effective_floor_mol = self._effective_headspace_floor_o2_mol()
        C_h = max(head_o2_mol, effective_floor_mol)

        reservoir = OxygenReservoirState(
            melt_intrinsic_fO2_log=base_fO2_log,
            reference_T_K=reference_T_K,
            headspace_ledger_pO2_bar=ledger_pO2,
            headspace_transport_pO2_bar=transport_pO2,
            headspace_control_floor_pO2_bar=control_floor,
            k_O_m_s=k_O,
            k_O_source=k_source,
            effective_melt_depth_m=h_eff_m,
            tau_hr=tau_s / 3600.0,
            melt_redox_capacity_mol_per_ln_fO2=C_m,
            headspace_capacity_mol_per_ln_pO2=C_h,
        )

        if C_m <= OXYGEN_RESERVOIR_NOOP_MOL:
            reservoir.exchange_direction = 'none:no_melt_redox_capacity'
            self.melt.oxygen_reservoir = reservoir
            self._sync_oxygen_reservoir_mirror()
            return reservoir
        if C_h <= 0.0:
            reservoir.exchange_direction = 'none:no_headspace_capacity'
            self.melt.oxygen_reservoir = reservoir
            self._sync_oxygen_reservoir_mirror()
            return reservoir

        x_m = base_fO2_log * math.log(10.0)
        # Holdup nRT/V can exceed the controlled pressure before the bleed.
        # The exchange target uses the same physical boundary as the source
        # step; solve dn against that target so the ledger move and potential
        # increment remain paired, rather than clipping fO2 after booking dn.
        effective_transport_pO2 = min(
            max(transport_pO2, self._oxygen_numerical_floor_bar()),
            10.0 ** self._melt_redox_fO2_upper_bound_log(),
        )
        if not math.isfinite(effective_transport_pO2) or effective_transport_pO2 <= 0.0:
            raise AccountingError(
                'oxygen reservoir exchange requires finite positive transport pO2; '
                f"attribution={self._oxygen_reservoir_guard_context(context='exchange_transport_pO2')!r}"
            )
        x_h = math.log(effective_transport_pO2)
        denominator = (1.0 / C_m + 1.0 / C_h)
        dn_to_headspace = alpha * ((x_m - x_h) / denominator)
        if not math.isfinite(dn_to_headspace):
            self._raise_nonfinite_oxygen_reservoir_fO2(
                dn_to_headspace,
                context='oxygen_reservoir_exchange_delta',
                melt_redox_capacity_mol_per_ln_fO2=C_m,
            )
        # Two-reservoir oxygen exchange (Ferry V / V1-S13 R1).
        #
        # Premise: melt redox potential and headspace O₂ share one atom ledger.
        # A CONTROLLED_O2 floor may enlarge *effective* headspace capacity C_h
        # above the real overhead O₂ inventory so the RC network still has a
        # finite target, but atoms cannot be invented.
        #
        # Algebra: dn_desired = α (x_m - x_h) / (1/C_m + 1/C_h) mol O₂ toward
        # headspace. Absorbable claim is clamped to (C_h - n_floor); the ledger
        # commit is further clamped to real (head_o2_mol - n_floor).
        # Unit check: C_m has units mol / ln(fO₂), so Δln fO₂ = -dn_ledger / C_m
        # is dimensionless in ln-space; log10(fO₂) = ln(fO₂)/ln(10).
        # Sanity: advancing melt_intrinsic_fO2_log with dn_desired while the
        # ledger only books dn_ledger would mint oxidizing potential without O
        # atoms (managed_headspace_to_melt / exchange_clamped remainder). Drive
        # fO₂ only with dn_ledger; surface the unbacked remainder explicitly.
        dn_ledger_to_headspace = dn_to_headspace
        exchange_clamped = False
        if dn_to_headspace < 0.0:
            max_effective_absorbable = max(0.0, C_h - n_floor_mol)
            if abs(dn_to_headspace) > max_effective_absorbable:
                dn_to_headspace = -max_effective_absorbable
                exchange_clamped = True
            max_real_absorbable = max(0.0, head_o2_mol - n_floor_mol)
            dn_ledger_to_headspace = max(dn_to_headspace, -max_real_absorbable)
        elif dn_to_headspace > 0.0:
            # Premise: positive exchange moves O2 molecules, while the ledger
            # validates their oxygen atoms (n_O = 2 * n_O2). Compare in mol O2
            # against the buffer's mol O2 inventory; the excess stays in the
            # existing typed unbacked amount. At zero inventory the booked
            # transfer is zero; with enough inventory the requested flow stays
            # unchanged. Melt potential alone is not an O2 ledger parcel.
            buffer_o2_mol = max(0.0, float(
                self.atom_ledger.mol_by_account(FO2_BUFFER_ACCOUNT).get(
                    OXYGEN_SPECIES,
                    0.0,
                )
            ))
            dn_ledger_to_headspace = min(dn_to_headspace, buffer_o2_mol)
            if dn_ledger_to_headspace < dn_to_headspace:
                exchange_clamped = True
            if dn_ledger_to_headspace < OXYGEN_RESERVOIR_NOOP_MOL:
                dn_ledger_to_headspace = 0.0

        if abs(dn_to_headspace) < OXYGEN_RESERVOIR_NOOP_MOL:
            dn_to_headspace = 0.0
            dn_ledger_to_headspace = 0.0
            reservoir.exchange_direction = (
                'none:headspace_o2_clamped'
                if exchange_clamped
                else 'none:below_threshold'
            )
        else:
            if abs(dn_ledger_to_headspace) >= OXYGEN_RESERVOIR_NOOP_MOL:
                result = self._dispatch_and_commit(
                    ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
                    control_inputs={
                        'dn_to_headspace_mol': dn_ledger_to_headspace,
                    },
                )
                reservoir.exchange_transition_name = (
                    result.transition.reason
                    if result.transition is not None
                    else ''
                )
            reservoir.exchange_direction = (
                'melt_to_headspace'
                if dn_to_headspace > 0.0
                else (
                    'headspace_to_melt'
                    if dn_ledger_to_headspace < 0.0
                    else 'managed_headspace_to_melt'
                )
            )

        # fO₂ advances only with ledger-committed O₂ (dn_ledger), never with the
        # managed-floor / clamp remainder that has no atom backing.
        x_m_after = x_m - dn_ledger_to_headspace / C_m
        candidate_fO2_log = x_m_after / math.log(10.0)
        reservoir.melt_intrinsic_fO2_log = self._finite_oxygen_reservoir_fO2_log(
            candidate_fO2_log,
            context='oxygen_reservoir_exchange',
            melt_redox_capacity_mol_per_ln_fO2=C_m,
            delta_ln_fO2=(-dn_ledger_to_headspace / C_m),
            candidate_fO2_log=candidate_fO2_log,
        )
        post_head_o2_mol = max(0.0, float(
            self.atom_ledger.physical_mol_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES,
                0.0,
            )
        ))
        post_ledger_pO2 = self._headspace_ledger_pO2_bar_from_o2_mol(
            post_head_o2_mol
        )
        reservoir.headspace_ledger_pO2_bar = post_ledger_pO2
        reservoir.headspace_transport_pO2_bar = (
            self._headspace_transport_pO2_bar_from_ledger(
                post_ledger_pO2,
                head_o2_mol=post_head_o2_mol,
            )
        )
        reservoir.exchange_o2_mol = dn_ledger_to_headspace
        reservoir.exchange_o2_kg = (
            dn_ledger_to_headspace * OXYGEN_MOLAR_MASS_KG_PER_MOL
        )
        reservoir.exchange_unbacked_o2_mol = (
            dn_to_headspace - dn_ledger_to_headspace
        )
        reservoir.exchange_clamped = exchange_clamped
        self.melt.oxygen_reservoir = reservoir
        self._sync_oxygen_reservoir_mirror()
        return reservoir

    def _cold_train_capacity_policy(self):
        from simulator.thermal_train import (
            NoColdTrain,
            capacity_from_hardware,
            thermal_train_parameters_from_mapping,
        )

        params = thermal_train_parameters_from_mapping()
        if not params.cold_train.runtime_enforcement:
            return NoColdTrain("runtime_enforcement_disabled"), params.cold_train
        return capacity_from_hardware(params.cold_train), params.cold_train

    def _controlled_o2_transport_capacity(self, evap_flux, *, dt_hr=1.0):
        """Build the live controlled-flow boundary through canonical policy."""

        capacity, _cold_train = self._cold_train_capacity_policy()
        retained_holdup_kg = sum(
            max(0.0, float(mass_kg))
            for mass_kg in self._overhead_holdup_species_kg().values()
        )
        return self.overhead_model.controlled_o2_transport_capacity(
            evap_flux,
            self.melt,
            cold_train_capacity=capacity,
            retained_holdup_kg=retained_holdup_kg,
            dt_hr=dt_hr,
        )

    def _dispatch_overhead_bleed(
        self,
        *,
        force_drain_all: bool = False,
        capacity_result=None,
        effective_transport_capacity=None,
    ) -> IntentResult:
        diagnostic = self._overhead_gas_equilibrium_diagnostic()
        species_kg_for_M_avg = self._overhead_holdup_species_kg()
        configured_downstream_pressure_bar = self._overhead_headspace_config.get(
            'downstream_pressure_bar'
        )
        controls: Dict[str, Any] = {
            'headspace_volume_m3': self._headspace_volume_m3(),
            'headspace_temperature_K': self._headspace_temperature_K(),
            'bleed_conductance_kg_s': (
                effective_transport_capacity.pipe_capacity_kg_hr / 3600.0
                if effective_transport_capacity is not None
                else self._headspace_bleed_conductance_kg_s(
                    species_kg_for_M_avg=species_kg_for_M_avg,
                )
            ),
            'p_total_bar': diagnostic.get('p_total_bar'),
            'p_downstream_bar': (
                configured_downstream_pressure_bar
                if configured_downstream_pressure_bar is not None
                else self._headspace_downstream_pressure_bar(
                    effective_transport_capacity
                )
            ),
            'dt_hr': 1.0,
            'force_drain_all': bool(force_drain_all),
            'external_o2_in_overhead_mol': getattr(
                self,
                '_o2_bubbler_external_o2_in_overhead_mol',
                0.0,
            ),
        }
        if effective_transport_capacity is not None:
            controls['effective_transport_capacity'] = (
                effective_transport_capacity
            )
        from simulator.thermal_train import FiniteCapacity

        capacity, cold_train = self._cold_train_capacity_policy()
        # Snapshot for _project_overhead_bleed_partition: the policy re-reads
        # config on every call, so the projection must reuse the exact
        # capacity this dispatch partitioned with, never a fresh read.
        self._last_bleed_cold_train_capacity = capacity
        if isinstance(capacity, FiniteCapacity):
            assert cold_train is not None
            accumulator_enabled = bool(
                getattr(cold_train, 'accumulator_enabled', False)
            )
            p_ref_Pa = (
                capacity_result.partial_pressures_Pa.get(OXYGEN_SPECIES, 0.0)
                if capacity_result is not None
                else self._headspace_ledger_pO2_bar_from_o2_mol(
                    self._overhead_holdup_mol().get(OXYGEN_SPECIES, 0.0)
                ) * PA_PER_BAR
            )
            controls.update({
                'cold_train_capacity': capacity,
                'p_ref_Pa': p_ref_Pa,
                'k_relief_kg_hr_Pa': cold_train.relief[
                    'k_relief_kg_hr_Pa'
                ],
                'p_open_Pa': cold_train.relief['p_open_Pa'],
                'vessel_rating_Pa': cold_train.relief['vessel_rating_Pa'],
            })
            if accumulator_enabled:
                from simulator.thermal_train import (
                    thermal_train_parameters_from_mapping,
                )

                controls.update({
                    'accumulator_enabled': True,
                    'cavern_capacity_kg': (
                        thermal_train_parameters_from_mapping()
                        .cavern_capacity_kg
                    ),
                })
            if capacity_result is not None:
                controls['p_total_bar'] = sum(
                    capacity_result.partial_pressures_Pa.values()
                ) / PA_PER_BAR
        result = self._dispatch_and_commit(
            ChemistryIntent.OVERHEAD_BLEED,
            control_inputs=controls,
        )
        if (result.diagnostic or {}).get('bled_o2_mol', 0.0) > 0.0:
            for stage in self.train.stages:
                stage.collected_kg.pop(OXYGEN_SPECIES, None)
        self._sync_oxygen_kg_counters()
        return result

    def _project_overhead_bleed_partition(self, result: IntentResult) -> None:
        diagnostic = dict(result.diagnostic or {})
        admitted_mol = max(0.0, float(diagnostic.get('o2_stored_mol', 0.0) or 0.0))
        vented_mol = max(
            0.0,
            float(diagnostic.get('melt_o2_vented_mol', 0.0) or 0.0),
        )
        self.overhead.turbine_flow_mol_hr = admitted_mol
        self.overhead.turbine_flow_kg_hr = (
            admitted_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        )
        self.overhead.O2_vented_mol_hr = vented_mol
        self.overhead.O2_vented_kg_hr = (
            vented_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
        )
        self.overhead.melt_offgas_O2_mol_hr = max(
            0.0,
            float(diagnostic.get('melt_o2_bled_mol', 0.0) or 0.0),
        )
        self.overhead.turbine_limited = any(
            float(diagnostic.get(name, 0.0) or 0.0) > 0.0
            for name in ('o2_relieved_mol', 'o2_held_mol')
        )
        # Utilization keeps the legacy consumer contract (state.OverheadGas
        # .turbine_utilization_pct: "load as % of max O2 throughput (0-100+)",
        # read by the Loop-3b >120% overload ramp throttle): it exceeds 100%
        # exactly when melt-side O2 demand exceeds the cold train's per-tick
        # capacity. DERIVATION: demand_mol = admitted + accumulated +
        # relieved + held (the four melt-side partition legs; external O2
        # never transits the cold train), capacity_mol = C[kg/hr] x dt[hr]
        # / M_O2[kg/mol]. Units: kg/hr x hr / (kg/mol) = mol.
        # turbine_limited deliberately keys on relieved/held ONLY:
        # accumulation is DESIGNED absorption (the cistern cold-battery
        # sizes the compressor on campaign mean, and its purpose is letting
        # the bake-off run at peak while the cavern buffers), so utilization
        # may read >100% with limited=False while the accumulator absorbs;
        # at cavern fill the overflow lands in relieved/held and Loop-3b
        # engages. Conversely the relief law is pressure-driven
        # (k_relief x max(0, p-p_open)), so limited=True with utilization
        # <= 100% is also possible. NoColdTrain mirrors the legacy
        # no-turbine-spec branch: 0.0. Capacity is the snapshot the bleed
        # dispatch partitioned with (the policy re-reads config per call, so
        # a fresh read here could report utilization against a different
        # capacity than the one that produced this partition).
        capacity = getattr(self, '_last_bleed_cold_train_capacity', None)
        from simulator.thermal_train import FiniteCapacity
        if isinstance(capacity, FiniteCapacity) and capacity.value_kg_hr > 0.0:
            demand_mol = admitted_mol + sum(
                max(0.0, float(diagnostic.get(name, 0.0) or 0.0))
                for name in (
                    'o2_accumulated_mol', 'o2_relieved_mol', 'o2_held_mol'
                )
            )
            # dt_hr is pinned to 1.0 in _dispatch_overhead_bleed's controls.
            capacity_mol = (
                capacity.value_kg_hr * 1.0 / OXYGEN_MOLAR_MASS_KG_PER_MOL
            )
            self.overhead.turbine_utilization_pct = (
                demand_mol / capacity_mol * 100.0
            )
        else:
            self.overhead.turbine_utilization_pct = 0.0
        self.overhead.turbine_shaft_power_kW = (
            self.overhead.turbine_flow_kg_hr * 0.02
        )

    def _compute_capacity_coupling_shadow(self, equilibrium):
        degraded_before = copy.deepcopy(self._degraded_path_engagement)
        from simulator.capacity_coupling import CapacityShadowRefusal
        from simulator.evaporation import EvaporationFluxRefusal

        try:
            try:
                return self._compute_capacity_coupling_shadow_impl(equilibrium)
            except EvaporationFluxRefusal as exc:
                if (
                    exc.reason
                    != _VAPOUR_BATCH_NO_DEBITING_PRESSURE_OUTCOME
                ):
                    raise
                return CapacityShadowRefusal(exc.reason, 0)
        finally:
            self._degraded_path_engagement = degraded_before

    def _compute_capacity_coupling_shadow_impl(
        self, equilibrium, *, capacity_restart_used=False
    ):
        # Drop the previous hour's publication. A skipped resolve must
        # not re-close this hour on that map.
        self._langmuir_flux_closure_context = None
        self._last_vapour_batch_flux_overlay = {}
        self._last_vapour_carrier_snapshots = {}
        self._last_capacity_solve_exclusion_notice = None
        from engines.builtin.evaporation_flux import (
            BuiltinEvaporationFluxProvider,
        )
        from simulator.accounting.formulas import resolve_species_formula
        from simulator.capacity_coupling import (
            CapacitySolveRestart as _RestartCapacitySolve,
            CapacityShadowResult,
            _headspace_partial_pressures_Pa,
            solve_capacity_shadow,
        )
        from simulator.chemistry.kernel.account_filters import (
            build_provider_account_view,
        )
        from simulator.chemistry.kernel.dto import IntentRequest
        from simulator.evaporation import (
            EvaporationMixin,
            _append_capacity_solve_exclusion_notice,
            _capacity_unavailable_species_from_notices,
            _capacity_provider_trial_decision,
            _take_vapour_batch_selector_overlay,
            _take_vapour_batch_terminal_outcome,
            _publish_transport_parameter_notices,
            _publish_current_transport_parameter_notices,
            _is_interpolated_vapour_equilibrium,
            _zero_liquid_precedes_interpolation,
            _solve_live_equilibrium_after_interpolated_hit,
            _current_vapour_batch_hour_availability,
        )
        from simulator.thermal_train import (
            FiniteCapacity,
            thermal_train_parameters_from_mapping,
        )
        from simulator.vapour_rail.instrumentation import serialize_vapour_batch
        from simulator.vapour_rail.instrumentation import CONTROL_FLUX_PRESSURES_KEY
        from engines.builtin.vapor_pressure import (
            BUILTIN_VAPOR_BELOW_400K_LIMIT_K,
        )

        capacity, cold_train = self._cold_train_capacity_policy()
        if not isinstance(capacity, FiniteCapacity) or cold_train is None:
            return None
        accumulator_enabled = bool(
            getattr(cold_train, 'accumulator_enabled', False)
        )

        temperature_K = (
            float(self.melt.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        )
        pressure_diagnostic = getattr(
            self, '_last_vapor_pressure_diagnostic', {}
        )
        (
            equilibrium,
            pressure_diagnostic,
            did_live_solve,
        ) = _solve_live_equilibrium_after_interpolated_hit(
            self, equilibrium
        )
        # A forced live solve supersedes the cache hit; do not let a stale
        # served-from diagnostic reclassify its result as interpolated.
        interpolated_provenance = (
            not did_live_solve
            and _is_interpolated_vapour_equilibrium(
                equilibrium,
                pressure_diagnostic
                if isinstance(pressure_diagnostic, Mapping)
                else {},
            )
        )
        zero_liquid = (
            not interpolated_provenance
            and _zero_liquid_precedes_interpolation(equilibrium)
        )
        liquid_fraction_factor = (
            self._freeze_gate_liquid_fraction_factor()
            if self._freeze_gate_enabled()
            else 1.0
        )
        frozen_capacity = bool(
            self._freeze_gate_enabled()
            and melt_regime(
                liquid_fraction=liquid_fraction_factor
            ) is MeltRegime.FROZEN
        )
        if (
            interpolated_provenance
            and not frozen_capacity
            and not zero_liquid
        ):
            self._last_vapour_batch_selector_overlay = None
            (
                _pressures,
                unresolved_overlay,
                _batch,
                unresolved_error,
                _diagnostic,
                _source,
            ) = self._resolve_evaporation_batch_flux_state(
                equilibrium,
                temperature_K=temperature_K,
                interpolated_provenance=True,
                capacity_solve=True,
            )
            selector_overlay = _take_vapour_batch_selector_overlay(
                self, unresolved_overlay
            )
            outcome = _take_vapour_batch_terminal_outcome(self)
            if outcome is None:
                outcome = EvaporationMixin._vapour_batch_resolution_outcome(
                    self,
                    unresolved_error,
                    unresolved_overlay,
                    selector_overlay=selector_overlay,
                    include_unresolved_notices=True,
                    requested_species_ids=None,
                    capacity_solve=True,
                    vapor_pressure_diagnostic=_diagnostic,
                )
            assert outcome.refusal is not None
            raise outcome.refusal

        pre_holdup = self._overhead_holdup_mol()
        headspace_temperature_K = self._headspace_temperature_K()
        headspace_volume_m3 = self._headspace_volume_m3()
        initial_partials = _headspace_partial_pressures_Pa(
            pre_holdup,
            species=pre_holdup,
            temperature_K=headspace_temperature_K,
            volume_m3=headspace_volume_m3,
        )
        for species, pressure in EvaporationMixin._langmuir_headspace_partials_Pa(self, {}).items():
            if pressure == 0.0:
                initial_partials.setdefault(species, pressure)

        def trial_film(partials):
            # The solver pads its numerical vector to the molar-mass table.
            # Only observed carriers and positive trial pressures enter the film.
            return {
                species: pressure for species, pressure in partials.items()
                if pressure != 0.0 or species in initial_partials
            }

        if zero_liquid or frozen_capacity:
            self._last_vapour_batch = None
            self._last_vapour_batch_report = None
            self._last_vapour_batch_flux_overlay = {}
            self._last_vapour_batch_resolve_error = {}
            self._langmuir_flux_closure_context = None
        ledger_before = self.atom_ledger.mol_by_account()
        transition_count_before = len(self.atom_ledger.transitions)
        # Same species the live path will price. The 400 K floor keeps its
        # empty flux map after interpolation admission; proven zero liquid
        # returns before that guard. Above these gates the batch map includes
        # extrapolated species and the capacity solve carries its flag.
        batch_flux_pressures = None
        batch_flux_overlay: dict[str, Any] = {}
        selection_flux_overlay: dict[str, Any] = {}
        resolve_error: dict[str, Any] = {}
        vapor_pressure_diagnostic: dict[str, Any] = {}
        vapour_batch = None
        outcome = None
        if (
            not zero_liquid
            and not frozen_capacity
            and temperature_K >= BUILTIN_VAPOR_BELOW_400K_LIMIT_K
        ):
            self._last_vapour_batch_selector_overlay = None
            (
                batch_flux_pressures,
                batch_flux_overlay,
                vapour_batch,
                resolve_error,
                vapor_pressure_diagnostic,
                _effective_pressure_source,
            ) = (
                self._resolve_evaporation_batch_flux_state(
                    equilibrium,
                    temperature_K=temperature_K,
                    overhead_partials_Pa=initial_partials,
                    interpolated_provenance=interpolated_provenance,
                    capacity_solve=True,
                )
            )
            selection_flux_overlay = _take_vapour_batch_selector_overlay(
                self, batch_flux_overlay
            )
            outcome = _take_vapour_batch_terminal_outcome(self)
            if outcome is None:
                outcome = EvaporationMixin._vapour_batch_resolution_outcome(
                    self,
                    resolve_error,
                    batch_flux_overlay,
                    selector_overlay=selection_flux_overlay,
                    flux_pressures=batch_flux_pressures,
                    include_unresolved_notices=True,
                    requested_species_ids=(
                        getattr(vapour_batch, 'requested_species_ids', None)
                        if vapour_batch is not None
                        else None
                    ),
                    liquid_fraction=getattr(
                        equilibrium, 'liquid_fraction', None
                    ),
                    temperature_K=temperature_K,
                    equilibrium_status=getattr(equilibrium, 'status', None),
                    equilibrium_zero_reason=(
                        vapor_pressure_diagnostic.get(
                            'vapor_pressure_zero_reason'
                        )
                        or (getattr(equilibrium, 'diagnostics', {}) or {}).get(
                            'vapor_pressure_zero_reason'
                        )
                    ),
                    capacity_solve=True,
                    vapor_pressure_diagnostic=vapor_pressure_diagnostic,
                    carrier_snapshots=getattr(
                        self, '_last_vapour_carrier_snapshots', None
                    ),
                )
            initial_channel_states = batch_flux_overlay.get(
                'batch_channel_states', {}
            )
            capacity_may_revalidate_physical_zeros = bool(
                isinstance(initial_channel_states, Mapping)
                and initial_channel_states
                and all(
                    state == 'zero_by_physics'
                    for state in initial_channel_states.values()
                )
                and not batch_flux_pressures
            )
            if (
                outcome.refusal is not None
                and not capacity_may_revalidate_physical_zeros
            ):
                _publish_current_transport_parameter_notices(
                    self, batch_flux_overlay
                )
                refusal_overlay = outcome.refusal.diagnostic.get(
                    'vapour_batch_flux_overlay'
                )
                if isinstance(refusal_overlay, dict):
                    _publish_current_transport_parameter_notices(
                        self, refusal_overlay
                    )
                raise outcome.refusal
            capacity_flux_overlay = copy.deepcopy(batch_flux_overlay)
        else:
            capacity_flux_overlay = {}
        if zero_liquid or frozen_capacity:
            from types import SimpleNamespace

            control_equilibrium = SimpleNamespace(
                vapor_pressures_Pa={},
                vapor_pressures_source={},
                activity_coefficients={},
                diagnostics={},
            )
            control_vapor_pressure_diagnostic = {}
        else:
            control_equilibrium = equilibrium
            control_vapor_pressure_diagnostic = None
        initial_closure_context = getattr(
            self, '_langmuir_flux_closure_context', None
        )
        initial_closure_partials = (
            initial_closure_context.get('film_partials_Pa')
            if isinstance(initial_closure_context, Mapping)
            else None
        )
        control_partials = (
            dict(initial_closure_partials)
            if isinstance(initial_closure_partials, Mapping)
            else dict(initial_partials)
        )
        control_partials, _ = self._langmuir_film(control_partials)
        pre_aux_batch_flux_pressures = dict(batch_flux_pressures or {})
        control_result = self._evaporation_flux_control_inputs(
            control_equilibrium,
            overhead_partials_Pa=control_partials,
            vapour_batch_flux_pressures_Pa=batch_flux_pressures,
            vapour_batch_report=(
                serialize_vapour_batch(vapour_batch)
                if batch_flux_pressures is not None
                else None
            ),
            vapour_batch_flux_overlay=(
                batch_flux_overlay
                if batch_flux_pressures is not None
                else None
            ),
            vapor_pressure_diagnostic_override=(
                control_vapor_pressure_diagnostic
            ),
        )
        controls, provider_molar_masses = control_result
        _publish_current_transport_parameter_notices(
            self, capacity_flux_overlay
        )
        if batch_flux_pressures is not None:
            batch_flux_pressures = dict(pre_aux_batch_flux_pressures)
        late_parent_unavailable = dict(
            getattr(control_result, 'unavailable_by_species', {}) or {}
        )
        if late_parent_unavailable:
            fresh = EvaporationMixin._restart_or_refuse_capacity_members(
                self,
                equilibrium,
                pre_aux_batch_flux_pressures,
                capacity_flux_overlay,
                late_parent_unavailable,
                capacity_restart_used=capacity_restart_used,
                detail_key='auxiliary_map_unavailable',
            )
            if fresh:
                return self._compute_capacity_coupling_shadow_impl(
                    equilibrium,
                    capacity_restart_used=True,
                )
        solver_molar_masses = dict(provider_molar_masses)
        availability = _current_vapour_batch_hour_availability(self)
        admitted_members = (
            availability.get('admitted_member_species', ())
            if isinstance(availability, Mapping)
            else ()
        )
        flux_species = {str(species) for species in admitted_members}
        for species in pre_holdup:
            solver_molar_masses.setdefault(
                species,
                resolve_species_formula(
                    species,
                    self.species_formula_registry,
                ).molar_mass_kg_per_mol(),
            )
        solver_molar_masses.setdefault(
            OXYGEN_SPECIES,
            resolve_species_formula(
                OXYGEN_SPECIES,
                self.species_formula_registry,
            ).molar_mass_kg_per_mol(),
        )

        provider = BuiltinEvaporationFluxProvider()
        profile = provider.capability_profile()
        account_view = build_provider_account_view(
            self.atom_ledger,
            profile.declared_accounts,
            self.species_formula_registry,
        )
        frozen_cleaned_melt_kg = self.atom_ledger.kg_by_account(
            'process.cleaned_melt'
        )
        frozen_overhead_o2_kg = float(
            self.atom_ledger.kg_by_account('process.overhead_gas').get(
                OXYGEN_SPECIES, 0.0
            )
        )

        def restart_or_refuse_capacity_members(
            failures: Mapping[str, str],
            flux_pressures: Mapping[str, Any],
            overlay: dict[str, Any],
            *,
            detail_key: str,
            restart_message: str,
            member_failures_by_species: Mapping[str, str] | None = None,
        ) -> None:
            fresh = EvaporationMixin._restart_or_refuse_capacity_members(
                self,
                equilibrium,
                flux_pressures,
                overlay,
                failures,
                capacity_restart_used=capacity_restart_used,
                detail_key=detail_key,
                member_failures_by_species=member_failures_by_species,
            )
            if fresh:
                raise _RestartCapacitySolve(restart_message)

        rates_cache = {}
        accepted_bound_notice = None

        def flux_at_partials(partials_Pa):
            nonlocal accepted_bound_notice, capacity_flux_overlay
            partials_Pa = trial_film(partials_Pa)
            cache_key = tuple(sorted(
                (str(species), float(pressure))
                for species, pressure in partials_Pa.items()
            ))
            frozen_trial = frozen_capacity
            if (
                zero_liquid
                or temperature_K < BUILTIN_VAPOR_BELOW_400K_LIMIT_K
                or frozen_trial
            ):
                capacity_flux_overlay = copy.deepcopy(batch_flux_overlay)
                accepted_bound_notice = None
                rates_cache[cache_key] = (
                    {},
                    copy.deepcopy(batch_flux_overlay),
                    None,
                )
                return {}
            if cache_key in rates_cache:
                rates, cached_overlay, cached_bound = rates_cache[cache_key]
                capacity_flux_overlay = copy.deepcopy(cached_overlay)
                accepted_bound_notice = copy.deepcopy(cached_bound)
                return dict(rates)
            (
                iteration_flux_pressures,
                iteration_overlay,
                trial_batch,
                trial_resolve_error,
                trial_vapor_pressure_diagnostic,
                trial_effective_pressure_source,
            ) = self._resolve_evaporation_batch_flux_state(
                equilibrium,
                temperature_K=temperature_K,
                overhead_partials_Pa=partials_Pa,
                capacity_solve=True,
            )
            iteration_overlay = dict(iteration_overlay)
            trial_surface = getattr(
                self, '_last_langmuir_surface_oxygen', None
            )
            closure_context = getattr(
                self, '_langmuir_flux_closure_context', None
            )
            closure_partials = (
                closure_context.get('film_partials_Pa')
                if isinstance(closure_context, Mapping)
                else None
            )
            trial_partials = (
                dict(closure_partials)
                if isinstance(closure_partials, Mapping)
                else dict(partials_Pa)
            )
            trial_partials, _ = self._langmuir_film(trial_partials)
            owns_oxygen_drive = bool(
                isinstance(closure_context, Mapping)
                and closure_context.get('root_closed')
            )
            iteration_controls = EvaporationMixin._evaporation_provider_controls_for_state(
                self,
                controls,
                overhead_partials_Pa=trial_partials,
                overhead_pressure_pa=None,
                flux_pressures=iteration_flux_pressures,
                flux_overlay=iteration_overlay,
                surface_oxygen_bound=owns_oxygen_drive,
                vapor_pressure_diagnostic=trial_vapor_pressure_diagnostic,
                surface=trial_surface,
                carrier_snapshots=getattr(
                    self, '_last_vapour_carrier_snapshots', None
                ),
            )
            _publish_transport_parameter_notices(
                iteration_overlay,
                getattr(iteration_controls, 'transport_sidecar', {}),
            )
            iteration_flux_pressures = dict(
                iteration_controls.get(CONTROL_FLUX_PRESSURES_KEY) or {}
            )
            trial_outcome = _take_vapour_batch_terminal_outcome(self)
            if trial_outcome is None:
                trial_outcome = EvaporationMixin._vapour_batch_resolution_outcome(
                    self,
                    trial_resolve_error,
                    iteration_overlay,
                    selector_overlay=selection_flux_overlay,
                    flux_pressures=iteration_flux_pressures,
                    include_unresolved_notices=True,
                    requested_species_ids=(
                        getattr(trial_batch, 'requested_species_ids', None)
                        if trial_batch is not None
                        else None
                    ),
                    liquid_fraction=getattr(
                        equilibrium, 'liquid_fraction', None
                    ),
                    temperature_K=temperature_K,
                    equilibrium_status=getattr(equilibrium, 'status', None),
                    equilibrium_zero_reason=(
                        trial_vapor_pressure_diagnostic.get(
                            'vapor_pressure_zero_reason'
                        )
                        or (getattr(equilibrium, 'diagnostics', {}) or {}).get(
                            'vapor_pressure_zero_reason'
                        )
                    ),
                    effective_pressure_zero_reason=(
                        getattr(
                            trial_effective_pressure_source,
                            'physical_zero_reason',
                            None,
                        )
                    ),
                    capacity_solve=True,
                    headspace_partials_Pa=trial_partials,
                    vapor_pressure_diagnostic=trial_vapor_pressure_diagnostic,
                    carrier_snapshots=getattr(
                        self, '_last_vapour_carrier_snapshots', None
                    ),
                )
            if not iteration_flux_pressures:
                resolved_zero_species = set(
                    trial_outcome.resolved_zero_species
                )
                capacity_unavailable = (
                    _capacity_unavailable_species_from_notices(
                        self, iteration_overlay
                    )
                )
                accepted_bound_notice = (
                    _append_capacity_solve_exclusion_notice(
                        self,
                        iteration_overlay,
                        resolved_species=resolved_zero_species,
                        unavailable_by_species=capacity_unavailable,
                    )
                )
                if trial_outcome.refusal is not None:
                    if (
                        trial_outcome.refusal.reason
                        == _VAPOUR_BATCH_NO_DEBITING_PRESSURE_OUTCOME
                    ):
                        self._last_vapour_batch_flux_overlay = copy.deepcopy(
                            iteration_overlay
                        )
                        self._last_capacity_solve_exclusion_notice = copy.deepcopy(
                            accepted_bound_notice
                        )
                    raise trial_outcome.refusal
                capacity_flux_overlay = copy.deepcopy(iteration_overlay)
                rates_cache[cache_key] = (
                    {},
                    copy.deepcopy(iteration_overlay),
                    copy.deepcopy(accepted_bound_notice),
                )
                return {}
            if trial_outcome.refusal is not None:
                raise trial_outcome.refusal
            request = IntentRequest(
                intent=ChemistryIntent.EVAPORATION_FLUX,
                account_view=account_view,
                temperature_C=float(self.melt.temperature_C),
                pressure_bar=float(self.melt.p_total_mbar) / 1000.0,
                control_inputs=iteration_controls,
            )
            result = provider.dispatch(request)
            diagnostic = dict(result.diagnostic or {})
            residual_fe_mol = getattr(
                self,
                '_native_fe_vapor_residual_capacity_mol_this_hr',
                None,
            )
            fe_residual_kg_hr = (
                max(0.0, float(residual_fe_mol))
                * solver_molar_masses.get('Fe', 0.0)
                if residual_fe_mol is not None
                else None
            )
            provider_decision = _capacity_provider_trial_decision(
                self,
                result.status,
                diagnostic,
                iteration_overlay,
                expected_species=iteration_flux_pressures or {},
                selector_overlay=selection_flux_overlay,
                liquid_fraction_factor=liquid_fraction_factor,
                fe_residual_kg_hr=fe_residual_kg_hr,
                cleaned_melt_kg=frozen_cleaned_melt_kg,
                available_o2_kg=frozen_overhead_o2_kg,
                headspace_partials_Pa=trial_partials,
                vapor_pressure_diagnostic=trial_vapor_pressure_diagnostic,
                carrier_snapshots=getattr(
                    self, '_last_vapour_carrier_snapshots', None
                ),
                provider_warnings=getattr(result, 'warnings', ()) or (),
            )
            rates = dict(provider_decision.rates_for_capacity_solve)
            if provider_decision.late_member_unavailable_by_species:
                restart_or_refuse_capacity_members(
                    provider_decision.unavailable_by_species,
                    iteration_flux_pressures or {},
                    iteration_overlay,
                    detail_key='provider_unavailable',
                    restart_message=(
                        'Picard provider member became unavailable'
                    ),
                    member_failures_by_species=(
                        provider_decision.late_member_unavailable_by_species
                    ),
                )
            provider_refusal = provider_decision.refusal
            if provider_refusal is not None:
                raise provider_refusal
            accepted_bound_notice = provider_decision.exclusion_notice
            capacity_flux_overlay = copy.deepcopy(iteration_overlay)
            rates_cache[cache_key] = (
                dict(rates),
                copy.deepcopy(iteration_overlay),
                copy.deepcopy(accepted_bound_notice),
            )
            return rates

        def overhead_source_at_partials(partials_Pa):
            rates = flux_at_partials(partials_Pa)
            return self._project_evaporation_overhead_source_mol_hr(
                rates,
                controls['stoich_by_species'],
            )

        try:
            result = solve_capacity_shadow(
                pre_holdup_mol=pre_holdup,
                molar_mass_kg_mol=solver_molar_masses,
                flux_kg_hr_at_partials=flux_at_partials,
                capacity=capacity,
                head_bled_species_mol={},
                external_o2_holdup_mol=float(
                    getattr(
                        self,
                        '_o2_bubbler_external_o2_in_overhead_mol',
                        0.0,
                    ) or 0.0
                ),
                temperature_K=headspace_temperature_K,
                volume_m3=headspace_volume_m3,
                dt_hr=1.0,
                bleed_conductance_kg_s=self._headspace_bleed_conductance_kg_s(
                    species_kg_for_M_avg=self._overhead_holdup_species_kg(
                        pre_holdup
                    ),
                ),
                downstream_pressure_Pa=(
                    self._headspace_downstream_pressure_bar() * PA_PER_BAR
                ),
                k_relief_kg_hr_Pa=cold_train.relief['k_relief_kg_hr_Pa'],
                p_open_Pa=cold_train.relief['p_open_Pa'],
                overhead_source_mol_hr_at_partials=overhead_source_at_partials,
                total_pressure_Pa_at_partials=(
                    self._evaporation_overhead_total_pressure_Pa
                ),
                vessel_rating_Pa=cold_train.relief['vessel_rating_Pa'],
                accumulator_enabled=accumulator_enabled,
                cistern_fill_kg=(
                    self.atom_ledger.kg_by_account(
                        OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT
                    ).get(OXYGEN_SPECIES, 0.0)
                    if accumulator_enabled
                    else 0.0
                ),
                cavern_capacity_kg=(
                    thermal_train_parameters_from_mapping().cavern_capacity_kg
                    if accumulator_enabled
                    else 0.0
                ),
                controlled_flow=(
                    self._overhead_headspace_config.get(
                        'downstream_pressure_bar'
                    ) is None
                    and getattr(self.melt.atmosphere, 'name', '') in {
                        'CONTROLLED_O2',
                        'CONTROLLED_O2_FLOW',
                        'O2_BACKPRESSURE',
                    }
                ),
            )
        except _RestartCapacitySolve:
            if capacity_restart_used:
                EvaporationMixin._restart_or_refuse_capacity_members(
                    self,
                    equilibrium,
                    batch_flux_pressures or {},
                    capacity_flux_overlay,
                    {'capacity_restart_used': 'capacity restart was already used'},
                    capacity_restart_used=True,
                    detail_key='capacity_restart_used',
                )
            return self._compute_capacity_coupling_shadow_impl(
                equilibrium,
                capacity_restart_used=True,
            )
        finally:
            assert self.atom_ledger.mol_by_account() == ledger_before
            assert len(self.atom_ledger.transitions) == transition_count_before
        if isinstance(result, CapacityShadowResult):
            result = replace(
                result, partial_pressures_Pa=trial_film(result.partial_pressures_Pa)
            )
            self._last_vapour_batch_flux_overlay = copy.deepcopy(
                capacity_flux_overlay
            )
            self._last_capacity_solve_exclusion_notice = copy.deepcopy(
                accepted_bound_notice
            )
        return result

    def _compute_intrinsic_melt_fO2(
        self, temperature_K: Optional[float] = None
    ) -> float:
        T_K = (
            float(temperature_K)
            if temperature_K is not None
            else float(self.melt.temperature_C) + 273.15
        )
        if not math.isfinite(T_K) or T_K <= 0.0:
            raise ValueError('temperature_K must be finite and greater than zero')
        comp = self._melt_oxide_wt_pct()
        # IW buffer fit: anchored at log10(fO2/bar) ~= -7.98 at 1873 K,
        # matching the Phase 1 contract's Kress91 basalt reference.
        # ★ THE FERRIC BRANCH BELOW IS INERT WHERE THIS IS ACTUALLY CALLED.
        # Measured 2026-08-18 (t-655); an earlier version of this comment said
        # the branch was live and that "intrinsic fO2 sets melt.fO2_log every
        # tick (core.py:5398)". Both claims were FALSE, and the false one cost
        # a full investigation, so the evidence is written out here.
        #
        #   * The only caller is load_batch, immediately after it sets
        #     self.melt.temperature_C = 25.0. So T = 298.15 K, not process T.
        #     (core.py:5398 is an OXYGEN_BUBBLER dispatch and never touched
        #     this.) After load_batch, fO2 is a STATE VARIABLE and Kress91 is
        #     used FORWARD by FE_REDOX_RESPECIATION -- nothing re-derives fO2
        #     from this heuristic per tick.
        #   * Magnitude check at the seed temperature:
        #         log_iw = -27215/298.15 + 6.57 = -84.710
        #     and the return floors at log10(vacuum_floor) ~ -9, so the offset
        #     must exceed -9 - (-84.710) = +75.71 dex to change anything. Its
        #     ceiling is 0.25*log10(100) = +0.50 dex at an absurd Fe2O3/FeO of
        #     100. It cannot move the seed. The floor wins for every feedstock.
        #   * Exposure is zero independently: 0 of 25 loadable feedstocks put
        #     non-zero Fe2O3 into cleaned_melt, mars_basalt and
        #     mars_sulfate_rich included once their required carbon is
        #     supplied. Shipped Mars sulfate is bulk SO3 with FeSO4 deferred,
        #     so the Stage-0 FeSO4->Fe2O3 route (foulant_thermo.yaml:199-215;
        #     test_stage0_cation_routing.py:433-434) never fires today.
        #
        # The coefficient IS wrong on its own terms, and that is worth knowing
        # before anyone revives the branch: Kress91's a = 0.196 (fe_redox.py)
        # inverts to d(log10 fO2)/d(log10 ratio) = 1/0.196 = 5.102, so 0.25 is
        # ~20x too weak, and it is handed a WEIGHT ratio where Kress91 takes a
        # MOLAR one (factor 71.844/159.688 = 0.4499). Do NOT "fix" it by
        # swapping the constant: on a ledger Fe2O3 that never equilibrated,
        # inverting Kress91 is a category error, not a correction.
        #
        # Numerical proximity to Frost 1991 does not validate this IW fit over
        # the claimed 1273-2273 K interval. Subtracting Frost's Table 1 form
        # from this expression gives
        #
        #   (-27215/T + 6.57) - (-27489/T + 6.702)
        #       = 274 K/T - 0.132 dex.
        #
        # T is in kelvin, so K/T is dimensionless and the difference is in
        # log10-fugacity units. It is +0.083 dex at 1273 K and -0.011 dex at
        # 2273 K, which explains the numerical closeness but not physical
        # validity. Frost Table 1 limits IW to 565-1200 degC
        # (838.15-1473.15 K), while NIST-JANAF FeO(cr,l) records the
        # crystal-liquid transition at 1650 K. Thus the old comparison extended
        # 800 degC beyond Frost's upper limit and crossed a phase boundary.
        # The correct replacement outside the published window is unestablished;
        # do not alter the coefficient without the gated SSO-R replacement.
        # Sources: Frost 1991, doi:10.2138/rmg.1991.25.1, Table 1;
        # NIST-JANAF FeO(cr,l), https://janaf.nist.gov/tables/Fe-020.html.
        # Evidence: docs-private/research/2026-08-18-t655-fo2-gap/.
        #
        # SSO-R task #41 is the intended grounded replacement (explicit
        # Fe3+/Fe2+ policy, Kress & Carmichael 1991, fO2 as state variable ->
        # split) in docs-private/research/2026-06-18-staged-selectivity-
        # optimizer/sso-r-fe-redox-design.md. That replacement is
        # golden-affecting for sulfate feedstocks, so it is gated and
        # re-baselined there rather than swapped in here.
        return intrinsic_melt_fO2(
            comp,
            T_K,
            vacuum_floor_bar=self._oxygen_numerical_floor_bar(),
        )

    def _compute_fe_redox_split_diagnostic(
        self,
        temperature_K: Optional[float] = None,
    ) -> Dict[str, Any]:
        T_K = (
            float(temperature_K)
            if temperature_K is not None
            else float(self.melt.temperature_C) + 273.15
        )
        comp = self._melt_oxide_wt_pct()
        fO2_log = float(
            getattr(
                self.melt.oxygen_reservoir,
                'melt_intrinsic_fO2_log',
                getattr(self.melt, 'melt_fO2_log', -9.0),
            )
        )
        # Diagnostic-only construction via ``__new__`` predates the runtime
        # projection. Preserve the exact pre-PHYS pressure source here only;
        # authoritative callers of the shared accessor fail loud if absent.
        diagnostic_pressure_bar = (
            float(self.overhead.pressure_mbar) / 1000.0
            if getattr(self, '_melt_headspace_composition_mbar', None) is None
            else self._melt_headspace_total_pressure_bar()
        )
        pressure_bar = floor_vacuum_pressure_bar(
            diagnostic_pressure_bar,
            floor_bar=self._vacuum_floor_bar(),
        )
        log_iw = legacy_iw_log10_fO2_bar(
            T_K,
            vacuum_floor_bar=self._oxygen_numerical_floor_bar(),
        )
        base = {
            'fO2_log': float(fO2_log),
            'temperature_K': float(T_K),
            'pressure_bar': float(pressure_bar),
            'iw_log': float(log_iw),
            'native_fe_saturation': bool(fO2_log <= log_iw),
            'native_fe_threshold': 'IW',
            'reference': KRESS_CARMICHAEL_1991_REFERENCE,
            'diagnostic_only': True,
        }
        feot_wt = self._feot_equivalent_wt_pct(comp)
        if T_K <= 0.0 or feot_wt <= 0.0:
            return {
                **base,
                'status': 'no_iron',
                'fe3_over_sigma_fe': 0.0,
                'ferric_frac': 0.0,
                'ferrous_frac': 0.0,
                'native_fe_frac': 0.0,
                'fe2o3_over_feo_molar': 0.0,
                'fe2o3_equiv_wt_pct': 0.0,
                'feo_equiv_wt_pct': 0.0,
                'source': 'none:no_iron',
            }

        split = self._fe_redox_split_inline_kress91(
            comp,
            T_K=T_K,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
        )
        return self._fe_redox_split_payload(
            base,
            split,
            comp=comp,
            T_K=T_K,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
        )

    @staticmethod
    def _feot_equivalent_wt_pct(comp: Mapping[str, float]) -> float:
        return feot_equivalent_wt_pct(comp)

    def _fe_redox_split_inline_kress91(
        self,
        comp: Mapping[str, float],
        *,
        T_K: float,
        pressure_bar: float,
        fO2_log: float,
    ) -> Dict[str, Any]:
        from simulator.accounting.formulas import project_oxide_composition

        x = melt_mol_fractions_for_kress91(comp)
        if not x:
            return {
                'status': 'no_iron',
                'fe3_over_sigma_fe': 0.0,
                'fe2o3_over_feo_molar': 0.0,
                'fe2o3_equiv_wt_pct': 0.0,
                'feo_equiv_wt_pct': 0.0,
                'source': 'simulator.fe_redox:kress91_split:no_iron',
                'authoritative': False,
                'extrapolation': False,
                'high_uncertainty': False,
            }
        kress_split = kress91_split(
            fO2_log=fO2_log,
            mol_fractions=x,
            T_K=T_K,
            pressure_bar=pressure_bar,
        )
        ratio = kress_split['ratio']
        fe3 = kress_split['fe3']
        x_fe2o3 = kress_split['x_fe2o3']
        x_feo = kress_split['x_feo']
        redox_oxide_moles = {
            oxide: amount
            for oxide, amount in x.items()
            if oxide not in {'FeOt', 'FeO', 'Fe2O3'}
        }
        redox_oxide_moles.update({'Fe2O3': x_fe2o3, 'FeO': x_feo})
        mass_fractions = project_oxide_composition(
            redox_oxide_moles,
            source_basis='moles',
        )
        fe2o3_wt = 100.0 * mass_fractions.get('Fe2O3', 0.0)
        feo_wt = 100.0 * mass_fractions.get('FeO', 0.0)
        return {
            'status': 'ok',
            'fe3_over_sigma_fe': fe3,
            'fe2o3_over_feo_molar': ratio,
            'fe2o3_equiv_wt_pct': fe2o3_wt,
            'feo_equiv_wt_pct': feo_wt,
            'source': 'simulator.fe_redox:kress91_split',
            'temperature_band_case': kress_split.get('temperature_band_case'),
            'temperature_band_status': kress_split.get('temperature_band_status'),
            'temperature_band_source': kress_split.get('temperature_band_source'),
            'authoritative': bool(kress_split.get('authoritative', False)),
            'extrapolation': bool(kress_split.get('extrapolation', False)),
            'high_uncertainty': bool(kress_split.get('high_uncertainty', False)),
        }

    def _fe_redox_split_payload(
        self,
        base: Mapping[str, Any],
        split: Mapping[str, Any],
        *,
        comp: Mapping[str, float],
        T_K: float,
        pressure_bar: float,
        fO2_log: float,
    ) -> Dict[str, Any]:
        fe3 = min(1.0, max(0.0, float(split.get('fe3_over_sigma_fe', 0.0))))
        native_extent = self._compute_native_fe_saturation_extent(
            comp,
            fe3_over_sigma_fe=fe3,
            T_K=T_K,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
        )
        native_state = dict(native_extent['native_fe_state'])
        native = min(1.0, max(0.0, float(
            native_extent.get('native_fe_frac', 0.0) or 0.0,
        )))
        ferrous = max(0.0, 1.0 - fe3 - native)
        return {
            **base,
            **native_state,
            'status': str(split.get('status', 'ok')),
            'fe3_over_sigma_fe': fe3,
            'ferric_frac': fe3,
            'ferrous_frac': ferrous,
            'native_fe_frac': native,
            'fe2o3_over_feo_molar': float(
                split.get('fe2o3_over_feo_molar', 0.0),
            ),
            'fe2o3_equiv_wt_pct': float(
                split.get('fe2o3_equiv_wt_pct', 0.0),
            ),
            'feo_equiv_wt_pct': float(split.get('feo_equiv_wt_pct', 0.0)),
            'source': str(split.get('source', 'unknown')),
            'temperature_band_case': split.get('temperature_band_case'),
            'temperature_band_status': split.get('temperature_band_status'),
            'temperature_band_source': split.get('temperature_band_source'),
            'authoritative': bool(split.get('authoritative', False)),
            'extrapolation': bool(split.get('extrapolation', False)),
            'high_uncertainty': bool(split.get('high_uncertainty', False)),
            **(
                {'native_fe_partition': dict(
                    getattr(self, '_last_native_fe_partition_diagnostic', {})
                    or {}
                )}
                if getattr(self, '_last_native_fe_partition_diagnostic', {})
                else {}
            ),
            # Surface the native-Fe saturation event (deferred /
            # below-threshold / partitioned) so the live HourSnapshot and
            # runner output show WHY there is (or is not) a partition this
            # tick — otherwise the deferred-not-liquid label is write-only.
            **(
                {'native_fe_saturation_event': dict(
                    getattr(self, '_last_native_fe_saturation_event', {})
                    or {}
                )}
                if getattr(self, '_last_native_fe_saturation_event', {})
                else {}
            ),
        }

    def _native_fe_saturation_state(
        self,
        comp: Mapping[str, float],
        *,
        fe3_over_sigma_fe: float,
        T_K: float,
        pressure_bar: float,
        fO2_log: float,
    ) -> Dict[str, Any]:
        fe3 = float(fe3_over_sigma_fe)
        if not math.isfinite(fe3) or not 0.0 <= fe3 <= 1.0:
            raise ValueError(
                'fe3_over_sigma_fe must be finite and within [0, 1]'
            )
        ferrous_available = max(0.0, 1.0 - fe3)
        if ferrous_available <= 0.0 or self._feot_equivalent_wt_pct(comp) <= 0.0:
            return {
                'native_fe_saturation': False,
                'native_fe_threshold': 'FeO_activity_saturation',
                'native_fe_frac': 0.0,
            }
        domain_at = getattr(self, "liquid_feo_domain_at", None)
        liquid_domain = domain_at(T_K) if callable(domain_at) else None
        try:
            activity = calphad_ferrous_feo_activity_diagnostic(
                comp_wt=comp,
                fO2_log=fO2_log,
                T_K=T_K,
                pressure_bar=pressure_bar,
                liquid_domain=liquid_domain,
            )
            a_feo = float(activity.get('a_FeO_authoritative', 0.0) or 0.0)
            pure_feo_iw = feo_iw_log10_fO2_bar(T_K, a_feo=1.0)
        except Exception as exc:
            raise AccountingError(
                'native Fe saturation split requires grounded FeO activity; '
                'CALPHAD/Holzheid FeO activity diagnostic failed'
            ) from exc
        notices = activity.get("notices")

        def _carry_liquidus_notice(payload: Dict[str, Any]) -> Dict[str, Any]:
            if notices:
                payload["notices"] = list(notices)
            return payload

        if a_feo <= 0.0 or not math.isfinite(a_feo):
            return _carry_liquidus_notice({
                'native_fe_saturation': False,
                'native_fe_threshold': 'FeO_activity_saturation',
                'native_fe_frac': 0.0,
                'native_fe_activity_source': 'unavailable:no_positive_a_FeO',
            })
        # FeO(l) = Fe(metal) + 1/2 O2; Holzheid et al. 1997
        # doi:10.1016/S0009-2541(97)00030-2 grounds FeO(l) DeltaG in
        # feo_iw_log10_fO2_bar(), so a_FeO,sat = 10^((log fO2 - IW)/2).
        saturation_log10 = delta_iw_log10(float(fO2_log), pure_feo_iw) / 2.0
        if saturation_log10 > 300.0:
            a_feo_saturation = float('inf')
        elif saturation_log10 < -300.0:
            a_feo_saturation = 0.0
        else:
            a_feo_saturation = 10.0 ** saturation_log10
        if a_feo_saturation >= a_feo:
            native = 0.0
        else:
            native = ferrous_available * (1.0 - a_feo_saturation / a_feo)
        native = min(ferrous_available, max(0.0, native))
        return _carry_liquidus_notice({
            'native_fe_saturation': native > 0.0,
            'native_fe_threshold': 'FeO_activity_saturation',
            'native_fe_frac': native,
            'native_fe_activity': a_feo,
            'native_fe_saturation_activity': a_feo_saturation,
            'native_fe_pure_feo_iw_log': pure_feo_iw,
            'native_fe_activity_source': (
                'Holzheid1997 DOI 10.1016/S0009-2541(97)00030-2 '
                'FeO(l)=Fe+0.5O2 saturation'
            ),
        })

    def _compute_native_fe_saturation_extent(
        self,
        comp: Optional[Mapping[str, float]] = None,
        *,
        fe3_over_sigma_fe: Optional[float] = None,
        T_K: Optional[float] = None,
        pressure_bar: Optional[float] = None,
        fO2_log: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Authoritative native-Fe saturation extent for provider controls.

        The redox diagnostic may copy these fields into its snapshot, but the
        ledger move must be sized here, not from a diagnostic-only payload.
        """
        temperature_K = (
            float(T_K)
            if T_K is not None
            else float(self.melt.temperature_C) + 273.15
        )
        comp_wt = dict(comp) if comp is not None else self._melt_oxide_wt_pct()
        melt_fO2_log = (
            float(fO2_log)
            if fO2_log is not None
            else float(
                getattr(
                    self.melt.oxygen_reservoir,
                    'melt_intrinsic_fO2_log',
                    getattr(self.melt, 'melt_fO2_log', -9.0),
                )
            )
        )
        pressure = (
            float(pressure_bar)
            if pressure_bar is not None
            else floor_vacuum_pressure_bar(
                self._melt_headspace_total_pressure_bar(),
                floor_bar=self._vacuum_floor_bar(),
            )
        )
        feot_wt = self._feot_equivalent_wt_pct(comp_wt)
        if temperature_K <= 0.0 or feot_wt <= 0.0:
            native_state = {
                'native_fe_saturation': False,
                'native_fe_threshold': 'FeO_activity_saturation',
                'native_fe_frac': 0.0,
            }
        else:
            if fe3_over_sigma_fe is None:
                split = self._fe_redox_split_inline_kress91(
                    comp_wt,
                    T_K=temperature_K,
                    pressure_bar=pressure,
                    fO2_log=melt_fO2_log,
                )
                fe3 = float(split.get('fe3_over_sigma_fe', 0.0) or 0.0)
            else:
                fe3 = float(fe3_over_sigma_fe)
            native_state = self._native_fe_saturation_state(
                comp_wt,
                fe3_over_sigma_fe=fe3,
                T_K=temperature_K,
                pressure_bar=pressure,
                fO2_log=melt_fO2_log,
            )
        native_frac = min(1.0, max(0.0, float(
            native_state.get('native_fe_frac', 0.0) or 0.0,
        )))
        cleaned_melt_mol = self.atom_ledger.mol_by_account(
            'process.cleaned_melt')
        feo_mol = max(0.0, float(cleaned_melt_mol.get('FeO', 0.0) or 0.0))
        total_fe_mol = self._cleaned_melt_fe_atom_mol()
        native_fe_mol = min(feo_mol, total_fe_mol * native_frac)
        return {
            'native_fe_state': {**native_state, 'native_fe_frac': native_frac},
            'native_fe_frac': native_frac,
            'native_fe_mol': native_fe_mol,
            'feo_available_mol': feo_mol,
            'total_fe_mol': total_fe_mol,
        }

    def _native_fe_frac_for_trial_fO2(self, fO2_log: float) -> float:
        previous = self._current_melt_redox_fO2_log()
        previous_reference_T_K = self._current_melt_redox_reference_T_K()
        try:
            self.melt.oxygen_reservoir.melt_intrinsic_fO2_log = float(fO2_log)
            self._sync_oxygen_reservoir_mirror()
            extent = self._compute_native_fe_saturation_extent()
            return max(0.0, float(extent.get('native_fe_frac', 0.0) or 0.0))
        finally:
            self.melt.oxygen_reservoir.melt_intrinsic_fO2_log = previous
            self.melt.oxygen_reservoir.reference_T_K = previous_reference_T_K
            self._sync_oxygen_reservoir_mirror()

    def _native_fe_saturation_target_fO2_log(
        self,
        base_fO2_log: float,
        *,
        tolerance: float = 1.0e-12,
    ) -> float:
        if self._native_fe_frac_for_trial_fO2(base_fO2_log) <= tolerance:
            return float(base_fO2_log)
        low = float(base_fO2_log)
        high = low
        for _ in range(64):
            high += 0.25
            if self._native_fe_frac_for_trial_fO2(high) <= tolerance:
                break
        else:
            return high
        for _ in range(48):
            mid = 0.5 * (low + high)
            if self._native_fe_frac_for_trial_fO2(mid) > tolerance:
                low = mid
            else:
                high = mid
        return high

    def _stage3_fe_wt_pct_diagnostic(self) -> Dict[str, float]:
        if len(self.train.stages) <= 3:
            return {
                'stage_3_fe_kg': 0.0,
                'stage_3_total_kg': 0.0,
                'stage_3_fe_wt_pct': 0.0,
            }
        collected = dict(getattr(self.train.stages[3], 'collected_kg', {}) or {})
        fe_kg = max(0.0, float(collected.get('Fe', 0.0) or 0.0))
        total_kg = sum(
            max(0.0, float(kg or 0.0))
            for kg in collected.values()
        )
        return {
            'stage_3_fe_kg': fe_kg,
            'stage_3_total_kg': total_kg,
            'stage_3_fe_wt_pct': (
                100.0 * fe_kg / total_kg
                if total_kg > 0.0
                else 0.0
            ),
        }

    def _native_fe_partition_diagnostic(
        self,
        native_fe_available_mol: float,
    ) -> Dict[str, Any]:
        native_fe_available_mol = max(0.0, float(native_fe_available_mol))
        T_K = max(1.0, float(self.melt.temperature_C) + 273.15)
        fe_row = dict((self.vapor_pressures.get('metals', {}) or {}).get('Fe') or {})
        if not fe_row:
            raise AccountingError(
                'native Fe vapor partition requires data/vapor_pressures.yaml '
                'metals.Fe'
            )

        from engines.builtin.evaporation_flux import (
            DEFAULT_MELT_SURFACE_RENEWAL_BASE_KG_S_M2_PA,
            DEFAULT_MELT_SURFACE_RENEWAL_SOURCE,
            EvaporationFluxConfigurationError,
            _evaluate_alpha_control,
            _series_resistance_evaporation_flux_kg_m2_s,
        )
        from simulator.evaporation import (
            evaporation_flux_refusal_from_configuration_error,
            viscous_p_bulk_out_of_domain_diagnostic,
        )
        from engines.builtin.vapor_pressure import (
            COEFF_BLOCK_PURE_COMPONENT,
            VaporPressureComputationError,
            _pow10_pressure_or_raise,
            vapor_pressure_antoine_coefficients,
            vapor_pressure_source_label,
        )

        try:
            antoine, coefficient_block = vapor_pressure_antoine_coefficients(
                fe_row,
                temperature_K=T_K,
            )
        except VaporPressureComputationError as exc:
            raise AccountingError(str(exc)) from exc
        if coefficient_block != COEFF_BLOCK_PURE_COMPONENT:
            raise AccountingError(
                'native Fe vapor partition requires metals.Fe.'
                'pure_component_antoine; refusing legacy Fe vapor fit'
            )
        try:
            A, B, C = _read_antoine_coefficients(antoine)
        except _AntoineCoefficientRefusal as exc:
            raise AccountingError(str(exc)) from exc
        if T_K + C <= 0.0:
            raise AccountingError(
                'native Fe vapor partition received invalid Fe '
                'pure_component_antoine coefficients'
            )
        P_reference_Pa = _pow10_pressure_or_raise(
            _antoine_log10_pressure(A, B, C, T_K),
            species='Fe',
            field='P_reference_Pa',
        )

        molar_mass_g_mol = float(fe_row.get('molar_mass_g_mol', 0.0) or 0.0)
        if molar_mass_g_mol <= 0.0:
            raise AccountingError(
                'native Fe vapor partition requires metals.Fe.molar_mass_g_mol'
            )
        molar_mass_kg_mol = molar_mass_g_mol / 1000.0

        alpha_data = fe_row.get('evaporation_alpha') or {}
        if not isinstance(alpha_data, Mapping) or 'value' not in alpha_data:
            raise AccountingError(
                'native Fe vapor partition requires grounded Fe '
                'evaporation_alpha'
            )
        alpha_spec = alpha_data['value']
        alpha, alpha_evaluation = _evaluate_alpha_control('Fe', T_K, alpha_spec)

        kernel_config = dict(
            getattr(self, 'setpoints', {}).get('chemistry_kernel', {}) or {}
        )
        series_config = dict(
            kernel_config.get('evaporation_series_resistance', {}) or {}
        )
        carrier_resolver = getattr(self, '_resolve_condensation_carrier_gas', None)
        carrier_gas = (
            carrier_resolver()
            if callable(carrier_resolver)
            else 'N2'
        )
        overhead_pressure_mbar = float(
            getattr(self.melt, 'p_total_mbar', 0.0) or 0.0
        )
        pressure_source = 'melt.p_total_mbar'
        if overhead_pressure_mbar <= 0.0:
            overhead_pressure_mbar = sum(
                max(0.0, float(value))
                for value in self._melt_headspace_composition_mbar.values()
            )
            pressure_source = '_melt_headspace_composition_mbar'
        overhead_pressure_pa = max(0.0, overhead_pressure_mbar) * 100.0
        P_bulk_Pa = max(0.0, self._evaporation_bulk_partial_pressure_pa('Fe'))
        gas_temperature_K = float(
            getattr(self.overhead, 'headspace_temperature_K', 0.0) or T_K
        )
        melt_resistance_enabled = bool(
            series_config.get('melt_resistance_enabled', False)
        )
        gas_resistance_enabled = bool_feature_flag(
            series_config, 'gas_resistance_enabled', True
        )
        melt_surface_renewal_base = float(
            series_config.get(
                'melt_surface_renewal_base_kg_s_m2_pa',
                DEFAULT_MELT_SURFACE_RENEWAL_BASE_KG_S_M2_PA,
            )
            or DEFAULT_MELT_SURFACE_RENEWAL_BASE_KG_S_M2_PA
        )
        melt_surface_renewal_source = str(
            series_config.get(
                'melt_surface_renewal_source',
                DEFAULT_MELT_SURFACE_RENEWAL_SOURCE,
            )
        )
        pipe_diameter_m = float(
            getattr(self.overhead_model, 'pipe_diameter_m', 0.12)
        )
        try:
            series_flux = _series_resistance_evaporation_flux_kg_m2_s(
                species='Fe',
                P_eq_pa=P_reference_Pa,
                P_bulk_pa=P_bulk_Pa,
                T_surface_K=T_K,
                molar_mass_kg_mol=molar_mass_kg_mol,
                alpha_i=alpha,
                pipe_diameter_m=pipe_diameter_m,
                overhead_pressure_pa=overhead_pressure_pa,
                axial_stir_factor=clamp_stir_factor(self.melt.stir_state.axial),
                radial_stir_factor=clamp_stir_factor(self.melt.stir_state.radial),
                carrier_gas=carrier_gas,
                T_gas_K=gas_temperature_K,
                melt_resistance_enabled=melt_resistance_enabled,
                gas_resistance_enabled=gas_resistance_enabled,
                melt_surface_renewal_base_kg_s_m2_pa=melt_surface_renewal_base,
                melt_surface_renewal_source=melt_surface_renewal_source,
            )
        except EvaporationFluxConfigurationError as exc:
            raise evaporation_flux_refusal_from_configuration_error(exc) from exc
        # Transitional Kn domain: this bounded native-Fe projection suppresses
        # capacity under its diagnostic-limited policy when continuum transport
        # is load-bearing (pyrolysis). Stage 0 bakeout marks and keeps the
        # computed HKL capacity. The authoritative EVAPORATION_FLUX provider
        # refuses the pyrolysis case; t-379 lifts this suppression.
        from simulator.transport_regime import continuum_validity_refuses

        domain_diag = viscous_p_bulk_out_of_domain_diagnostic(
            knudsen_number=float(series_flux.knudsen_number),
            overhead_pressure_pa=overhead_pressure_pa,
            pipe_diameter_m=pipe_diameter_m,
            gas_temperature_K=gas_temperature_K,
            carrier_gas=str(carrier_gas),
            campaign_name=str(
                getattr(getattr(self.melt, 'campaign', None), 'name', '') or ''
            ) or None,
            asking_site='core.native_fe_vapor_partition',
        )
        _flux_kg_s_m2 = float(series_flux.flux_kg_s_m2)
        if continuum_validity_refuses(domain_diag):
            _flux_kg_s_m2 = 0.0
        capacity_kg_hr = max(
            0.0,
            _flux_kg_s_m2
            * max(0.0, float(self.melt.melt_surface_area_m2))
            * 3600.0,
        )
        capacity_mol_hr = capacity_kg_hr / molar_mass_kg_mol
        vapor_mol = min(native_fe_available_mol, capacity_mol_hr)
        tap_mol = native_fe_available_mol - vapor_mol
        pool = native_fe_available_mol
        series_diag = series_flux.as_diagnostic()
        if domain_diag is not None:
            # Relabel series diagnostic with the typed continuum-validity
            # vocabulary. Pyrolysis refusals still suppress flux; bakeout
            # marks keep the computed HKL number.
            series_diag = dict(series_diag)
            series_update = {
                'authority_class': domain_diag['authority_class'],
                'authority_reason': domain_diag['authority_reason'],
                'reason': domain_diag['reason'],
                'p_bulk_transport_domain': domain_diag[
                    'p_bulk_transport_domain'
                ],
                'ledger_yields_authorized': domain_diag[
                    'ledger_yields_authorized'
                ],
                'detail': domain_diag['detail'],
                'model_domain': domain_diag['model_domain'],
                'VISCOUS_KNUDSEN_MAX': domain_diag['VISCOUS_KNUDSEN_MAX'],
                'FREE_MOLECULAR_KNUDSEN_MIN': domain_diag[
                    'FREE_MOLECULAR_KNUDSEN_MIN'
                ],
                'overhead_pressure_pa': domain_diag['overhead_pressure_pa'],
                'pipe_diameter_m': domain_diag['pipe_diameter_m'],
                'gas_temperature_K': domain_diag['gas_temperature_K'],
                'carrier_gas': domain_diag['carrier_gas'],
                'framing': domain_diag['framing'],
            }
            if continuum_validity_refuses(domain_diag):
                series_update['flux_kg_s_m2'] = 0.0
            series_diag.update(series_update)
        diagnostic = {
            'native_fe_pool_mol': pool,
            'native_fe_vapor_mol': vapor_mol,
            'native_fe_tap_mol': tap_mol,
            'native_fe_vapor_capacity_mol_hr': capacity_mol_hr,
            'native_fe_vapor_capacity_kg_hr': capacity_kg_hr,
            'ordinary_melt_fe_residual_capacity_mol_hr': max(
                0.0,
                capacity_mol_hr - vapor_mol,
            ),
            'capacity_allocation_rule': 'pool_first_residual',
            'native_pool_activity_argument': (
                'a_Fe(pool) ~= 1 outcompetes dilute melt FeO activity'
            ),
            'native_fe_vapor_escape_fraction_of_pool': (
                vapor_mol / pool if pool > 0.0 else 0.0
            ),
            'P_reference_Antoine_Pa': P_reference_Pa,
            'P_eq_Pa': P_reference_Pa,
            'P_bulk_Pa': P_bulk_Pa,
            'activity_factor': 1.0,
            'temperature_K': T_K,
            'overhead_pressure_pa': overhead_pressure_pa,
            'overhead_pressure_source': pressure_source,
            'carrier_gas': str(carrier_gas),
            'alpha_Fe': float(alpha),
            'alpha_source': str(alpha_data.get('source', '')),
            'alpha_s_evaluation': dict(alpha_evaluation),
            'source_label': vapor_pressure_source_label(
                'native_fe_partition',
                fe_row,
                coefficient_block=coefficient_block,
                temperature_K=T_K,
            ),
            'series_resistance': series_diag,
        }
        if domain_diag is not None:
            diagnostic.update(
                {
                    'authority_class': domain_diag['authority_class'],
                    'authority_reason': domain_diag['authority_reason'],
                    'reason': domain_diag['reason'],
                    'p_bulk_transport_domain': domain_diag[
                        'p_bulk_transport_domain'
                    ],
                    'ledger_yields_authorized': domain_diag[
                        'ledger_yields_authorized'
                    ],
                    'framing': domain_diag['framing'],
                    'knudsen_number': domain_diag['knudsen_number'],
                    'model_domain': domain_diag['model_domain'],
                    'process_regime': domain_diag.get('process_regime'),
                    'campaign_name': domain_diag.get('campaign_name'),
                    'asking_site': domain_diag.get('asking_site'),
                }
            )
        return diagnostic

    def _apply_native_fe_saturation_split(
        self,
        *,
        sample_time_h: float | None = None,
        gate_authority: _MeltRedoxGateAuthority | object = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        ),
    ) -> Dict[str, Any]:
        gate_authority = self._resolved_melt_redox_gate_authority(
            gate_authority
        )
        T_K = max(1.0, float(self.melt.temperature_C) + 273.15)
        if not self._melt_redox_temperature_shift_is_liquid(
            T_K,
            gate_authority=gate_authority,
        ):
            split = self._compute_fe_redox_split_diagnostic()
            event = {
                'native_fe_event': 'deferred_not_liquid_for_redox',
                'native_fe_event_reason': 'deferred_not_liquid_for_redox',
                'native_fe_event_status': 'deferred',
                'temperature_C': float(self.melt.temperature_C),
            }
            self._last_native_fe_partition_diagnostic = {}
            self._last_native_fe_saturation_event = dict(event)
            return {**split, **event}

        self._re_reference_melt_fO2_to_temperature(
            T_K,
            gate_authority=gate_authority,
        )
        native_extent = self._compute_native_fe_saturation_extent()
        split = self._compute_fe_redox_split_diagnostic()
        native_frac = max(
            0.0,
            float(native_extent.get('native_fe_frac', 0.0) or 0.0),
        )
        native_fe_source_account = 'process.cleaned_melt'
        native_fe_intent = ChemistryIntent.NATIVE_FE_SATURATION
        native_fe_mol = max(
            0.0,
            float(native_extent.get('native_fe_mol', 0.0) or 0.0),
        )
        if (
            native_fe_mol <= 1.0e-12
            and self.melt.campaign == CampaignPhase.C2A_STAGED
        ):
            native_fe_mol = max(0.0, float(
                self.atom_ledger.mol_by_account('process.metal_phase').get(
                    'Fe', 0.0,
                )
                or 0.0
            ))
            if native_fe_mol > 1.0e-12:
                native_fe_source_account = 'process.metal_phase'
                native_fe_intent = ChemistryIntent.NATIVE_FE_METALLIC_TAP
        if native_fe_mol <= 1.0e-12:
            event = {
                'native_fe_event': 'no_native_fe_below_threshold',
                'native_fe_event_reason': 'native_fe_inventory_below_threshold',
                'native_fe_event_status': 'ok',
            }
            self._last_native_fe_saturation_event = dict(event)
            return {**split, **event}
        partition = self._native_fe_partition_diagnostic(native_fe_mol)
        partition['native_fe_source_account'] = native_fe_source_account

        control_inputs = {
            'native_fe_mol': native_fe_mol,
            'native_fe_vapor_mol': float(
                partition.get('native_fe_vapor_mol', 0.0)
            ),
            'native_fe_frac': native_frac,
            'native_fe_source_account': native_fe_source_account,
            'source': (
                'native Fe saturation FeO split'
                if native_fe_source_account == 'process.cleaned_melt'
                else 'pre-existing native Fe metal partition'
            ),
        }
        kernel_result = self._dispatch_only(
            native_fe_intent,
            control_inputs=control_inputs,
        )
        proposal = kernel_result.transition
        diagnostic = dict(kernel_result.diagnostic or {})
        split_commit_status = str(
            getattr(kernel_result, 'status', '')
            or diagnostic.get('status', '')
            or 'ok'
        )
        transition = None
        if proposal is None:
            self._chem_no_op_dispatch_count += 1
            split_commit_status = (
                split_commit_status
                if split_commit_status and split_commit_status != 'ok'
                else 'no_commit'
            )
        else:
            transition_source, transition_meta = (
                self._melt_redox_transition_provenance(gate_authority)
            )
            transition = self._commit_proposal(
                native_fe_intent,
                proposal,
                diagnostic=diagnostic,
                control_inputs=control_inputs,
                transition_source=transition_source,
                transition_meta=transition_meta,
            )
        self._project_cleaned_melt_from_atom_ledger()
        self._project_drain_tap_from_atom_ledger()
        committed_tap_mol = (
            self._transition_species_mol(
                transition,
                side='credits',
                account='terminal.drain_tap_material',
                species='Fe',
            )
            if transition is not None
            else 0.0
        )
        requested_vapor_mol = float(partition.get('native_fe_vapor_mol', 0.0) or 0.0)
        routed_vapor_mol = diagnostic.get('routed_fe_vapor_mol')
        explicit_mol_native_vapor_route = False
        if routed_vapor_mol is not None:
            try:
                routed_vapor_mol = float(routed_vapor_mol)
                explicit_mol_native_vapor_route = (
                    native_fe_intent == ChemistryIntent.NATIVE_FE_SATURATION
                    and math.isfinite(routed_vapor_mol)
                    and routed_vapor_mol > 1.0e-12
                    and math.isclose(
                        routed_vapor_mol,
                        requested_vapor_mol,
                        rel_tol=1.0e-9,
                        abs_tol=1.0e-12,
                    )
                )
            except (TypeError, ValueError):
                explicit_mol_native_vapor_route = False
        if (
            transition is None
            and (
                split_commit_status != 'no_commit'
                or requested_vapor_mol <= 1.0e-12
                or not explicit_mol_native_vapor_route
            )
        ):
            vapor_route = {
                'native_fe_vapor_route_status': 'suppressed_no_committed_split',
                'native_fe_vapor_route_suppressed_mol': requested_vapor_mol,
            }
        else:
            vapor_route_mol = (
                float(routed_vapor_mol)
                if transition is None
                else requested_vapor_mol
            )
            vapor_route = self._route_native_fe_vapor_to_condensation(
                vapor_route_mol,
                sample_time_h=sample_time_h,
                source_account=native_fe_source_account,
            )
        self._project_cleaned_melt_from_atom_ledger()
        committed_vapor_mol = float(
            vapor_route.get('native_fe_vapor_mol', 0.0) or 0.0
        )
        committed_pool_mol = committed_vapor_mol + committed_tap_mol
        residual_capacity_mol = max(
            0.0,
            float(partition.get('native_fe_vapor_capacity_mol_hr', 0.0) or 0.0)
            - committed_vapor_mol,
        )
        self._native_fe_vapor_residual_capacity_mol_this_hr = residual_capacity_mol
        partition.update({
            'native_fe_split_commit_status': split_commit_status,
            'native_fe_vapor_route_status': str(
                vapor_route.get('native_fe_vapor_route_status', '')
                or 'unknown'
            ),
            'native_fe_vapor_route_suppressed_mol': float(
                vapor_route.get('native_fe_vapor_route_suppressed_mol', 0.0)
                or 0.0
            ),
            'native_fe_pool_mol': committed_pool_mol,
            'native_fe_vapor_mol': committed_vapor_mol,
            'native_fe_tap_mol': committed_tap_mol,
            'ordinary_melt_fe_residual_capacity_mol_hr': residual_capacity_mol,
            'native_fe_uncondensed_mol': float(
                vapor_route.get('native_fe_uncondensed_mol', 0.0) or 0.0
            ),
            'native_fe_uncondensed_fraction_of_pool': (
                float(vapor_route.get('native_fe_uncondensed_mol', 0.0) or 0.0)
                / committed_pool_mol
                if committed_pool_mol > 0.0
                else 0.0
            ),
            'native_fe_condensed_kg': float(
                vapor_route.get('native_fe_condensed_kg', 0.0) or 0.0
            ),
            'native_fe_vapor_escape_fraction_of_pool': (
                committed_vapor_mol / committed_pool_mol
                if committed_pool_mol > 0.0
                else 0.0
            ),
        })
        self._last_native_fe_partition_diagnostic = dict(partition)
        base_fO2_log = self._current_melt_redox_fO2_log()
        target_fO2_log = self._native_fe_saturation_target_fO2_log(base_fO2_log)
        C_m = self._melt_redox_source_capacity_mol_per_ln_fO2(
            fO2_log=base_fO2_log,
            T_K=max(1.0, float(self.melt.temperature_C) + 273.15),
            gate_authority=gate_authority,
        )
        needed_o2_equiv_mol = max(
            0.0,
            C_m * (target_fO2_log - base_fO2_log) * math.log(10.0),
        )
        emitted_o2_mol = (
            self._transition_species_mol(
                transition,
                side='credits',
                account='process.overhead_gas',
                species=OXYGEN_SPECIES,
            )
            if transition is not None
            else 0.0
        ) + float(
            vapor_route.get('native_fe_overhead_o2_mol', 0.0) or 0.0
        )
        self._apply_oxygen_reservoir_redox_source_terms(
            {'redox_source:native_fe_saturation_split': min(
                emitted_o2_mol,
                needed_o2_equiv_mol,
            )},
            exchange_direction='redox_source:native_fe_saturation_split',
            gate_authority=gate_authority,
        )
        if transition is None and committed_vapor_mol > 1.0e-12:
            event = {
                'native_fe_event': 'native_fe_partitioned_saturation',
                'native_fe_event_reason': (
                    'native_fe_vapor_route_applied_without_tap_split'
                ),
                'native_fe_event_status': 'ok',
            }
        elif transition is None:
            event_reason = str(
                diagnostic.get('reason_refused')
                or diagnostic.get('reason')
                or 'native_fe_saturation_split_no_commit'
            )
            event = {
                'native_fe_event': 'native_fe_saturation_no_commit',
                'native_fe_event_reason': event_reason,
                'native_fe_event_status': (
                    'refused' if split_commit_status == 'refused' else 'no_commit'
                ),
            }
        else:
            event = {
                'native_fe_event': 'native_fe_partitioned_saturation',
                'native_fe_event_reason': 'native_fe_saturation_split_applied',
                'native_fe_event_status': 'ok',
            }
        self._last_native_fe_saturation_event = dict(event)
        return {**split, 'native_fe_partition': dict(partition), **event}

    def _stage0_foulant_transition_plan(
        self,
        source_inventory_kg: Mapping[str, float],
    ) -> tuple[list[dict[str, Any]], Dict[str, float], Dict[str, float]]:
        """Allocate competing salt-vapor channels against each source once."""

        retained = {
            str(species): float(kg)
            for species, kg in source_inventory_kg.items()
            if float(kg) > 1.0e-12
        }
        allowed_carriers = {
            carrier
            for carriers in STAGE0_FOULANT_CARRIERS_BY_SOURCE.values()
            for carrier in carriers
        }
        grouped: dict[str, list[dict[str, Any]]] = {}
        for diagnostic in self._stage0_foulant_diagnostics:
            if diagnostic.get('reaction_family') != 'volatilization':
                continue
            carrier = str(diagnostic.get('carrier') or '')
            source_species = str(diagnostic.get('source_species') or '')
            if carrier not in allowed_carriers or source_species not in retained:
                continue
            requested_kg = max(
                0.0,
                float(diagnostic.get('escaped_source_kg') or 0.0),
            )
            if requested_kg <= 1.0e-12:
                continue
            grouped.setdefault(source_species, []).append({
                'diagnostic': diagnostic,
                'carrier': carrier,
                'source_species': source_species,
                'source_stoichiometry': float(
                    diagnostic.get('source_stoichiometry') or 1.0
                ),
                'carrier_stoichiometry': float(
                    diagnostic.get('carrier_stoichiometry') or 1.0
                ),
                'feed_kg': float(diagnostic.get('feed_kg') or 0.0),
                'requested_source_kg': requested_kg,
            })

        specs: list[dict[str, Any]] = []
        offgas_kg: Dict[str, float] = {}
        for source_species, rows in grouped.items():
            available_kg = float(retained.get(source_species, 0.0))
            requested_total_kg = sum(
                float(row['requested_source_kg']) for row in rows
            )
            if available_kg <= 1.0e-12 or requested_total_kg <= 1.0e-12:
                continue
            allocation_scale = min(1.0, available_kg / requested_total_kg)
            transferred_total_kg = 0.0
            source_formula = resolve_species_formula(
                source_species, self.species_formula_registry
            )
            for row in rows:
                transferred_source_kg = (
                    float(row['requested_source_kg']) * allocation_scale
                )
                if transferred_source_kg <= 1.0e-12:
                    continue
                source_nu = float(row['source_stoichiometry'])
                carrier_nu = float(row['carrier_stoichiometry'])
                extent_mol = (
                    transferred_source_kg
                    / source_formula.molar_mass_kg_per_mol()
                    / source_nu
                )
                carrier = str(row['carrier'])
                carrier_formula = resolve_species_formula(
                    carrier, self.species_formula_registry
                )
                product_kg = (
                    extent_mol
                    * carrier_nu
                    * carrier_formula.molar_mass_kg_per_mol()
                )
                transferred_total_kg += transferred_source_kg
                offgas_kg[carrier] = offgas_kg.get(carrier, 0.0) + product_kg
                specs.append({
                    **row,
                    'source_account': 'process.stage0_foulant',
                    'transferred_source_kg': transferred_source_kg,
                    'product_kg': product_kg,
                    'allocation_scale': allocation_scale,
                })
            remaining_kg = available_kg - transferred_total_kg
            if remaining_kg > 1.0e-12:
                retained[source_species] = remaining_kg
            else:
                retained.pop(source_species, None)
        return specs, retained, offgas_kg

    @staticmethod
    def _stage0_direct_volatile_transition_plan(
        terminal_offgas_external: Mapping[str, float],
    ) -> tuple[list[dict[str, Any]], Dict[str, float]]:
        """Route direct N/S volatile feeds through the kernel, not seeding."""

        remaining = {
            str(species): float(kg)
            for species, kg in terminal_offgas_external.items()
            if float(kg) > 1.0e-12
        }
        specs: list[dict[str, Any]] = []
        for species in ('N2', 'NH3', 'SO2'):
            kg = float(remaining.pop(species, 0.0))
            if kg <= 1.0e-12:
                continue
            specs.append({
                'carrier': species,
                'source_species': species,
                'source_stoichiometry': 1.0,
                'carrier_stoichiometry': 1.0,
                'feed_kg': kg,
                'requested_source_kg': kg,
                'transferred_source_kg': kg,
                'product_kg': kg,
                'allocation_scale': 1.0,
                'source_account': 'process.stage0_volatile_feed',
                'diagnostic': None,
            })
        return specs, remaining

    def _record_stage0_volatilization_transitions(
        self,
        label: str,
        specs: list[dict[str, Any]],
    ) -> None:
        """Commit normalized Stage-0 phase transfers through ``commit_batch``.

        The ``load_external`` call is kept here for legacy seeding
        semantics (process.stage0_foulant / process.stage0_volatile_feed)
        -- bringing source mass IN from the feedstock inventory is distinct
        from the chemistry-transition payload the kernel commits.  Same
        seed-time pattern as the ``_record_stage0_*`` siblings; whitelisted
        in tests/chemistry/test_writer_purity.py.
        """

        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_VOLATILIZATION,
        )

        source_payloads: dict[str, Dict[str, float]] = {}
        for spec in specs:
            account = str(spec['source_account'])
            species = str(spec['source_species'])
            payload = source_payloads.setdefault(account, {})
            payload[species] = payload.get(species, 0.0) + float(
                spec['transferred_source_kg']
            )
        for account, payload in source_payloads.items():
            self.atom_ledger.load_external(
                account,
                payload,
                source=f'{label} Stage 0 normalized volatile source',
                material_origin='feedstock',
            )

        phase_specs = self._foulant_volatilization_phase_specs()
        for spec in specs:
            result = self._dispatch_and_commit(
                ChemistryIntent.STAGE0_PRETREATMENT,
                control_inputs={
                    'reaction_family': REACTION_FAMILY_VOLATILIZATION,
                    'carrier': str(spec['carrier']),
                    'source_species': str(spec['source_species']),
                    'source_stoichiometry': float(
                        spec['source_stoichiometry']
                    ),
                    'carrier_stoichiometry': float(
                        spec['carrier_stoichiometry']
                    ),
                    'source_account': str(spec['source_account']),
                    'feed_kg': float(spec['feed_kg']),
                    'escaped_source_kg_override': float(
                        spec['transferred_source_kg']
                    ),
                    'phase_specs': phase_specs,
                    'foulant_registry': self._load_foulant_registry_cached(),
                    'foulant_thermo_path': str(self._foulant_thermo_path()),
                },
            )
            diagnostic = spec.get('diagnostic')
            if isinstance(diagnostic, dict):
                diagnostic.update({
                    'allocation_scale': float(spec['allocation_scale']),
                    'committed_source_kg': float(
                        spec['transferred_source_kg']
                    ),
                    'committed_product_kg': float(spec['product_kg']),
                    'transition_committed': result.transition is not None,
                })

    def _seed_atom_ledger(
        self,
        feedstock_key: str,
        feedstock: Mapping[str, Any],
        additives_kg: Mapping[str, float],
    ) -> None:
        """Seed atom ledger from current kg inventory projections.

        The STAGE0_PRETREATMENT intent flip routes the Stage 0 cleanup
        transitions through ``self._chem_kernel`` -- so the kernel
        facade MUST be rebuilt to point at the freshly created ledger
        BEFORE ``_record_stage0_*_transitions`` runs.  Build the kernel
        immediately after the ledger reset; ``load_batch`` no longer
        rebuilds it after :meth:`_seed_atom_ledger` returns.
        """
        self.atom_ledger = self._new_atom_ledger()
        self._chem_kernel = self._build_chemistry_kernel()
        self.cost_ledger = CostLedger(
            import_context=CostImportContext.from_config(
                self.setpoints.get('cost_model')
            )
        )
        # Per-batch diagnostic state must start clean -- the planner's
        # shadow trace would otherwise accumulate without bound across
        # campaigns / loop sessions.
        self._chem_kernel.clear_shadow_trace()
        # F-A4: the per-batch no-op dispatch counter mirrors the shadow
        # trace lifetime -- a fresh batch starts from zero.
        self._chem_no_op_dispatch_count = 0
        self._melt_redox_liquidus_gate_fallback_diagnostics = deque(
            maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN
        )
        self._melt_redox_liquidus_gate_fallback_hourly = deque(
            maxlen=_MELT_REDOX_GATE_FALLBACK_HISTORY_MAXLEN
        )
        self._melt_redox_liquidus_gate_fallback_count = 0
        self._degraded_path_engagement = {}
        self._last_metal_phase_stratification_diagnostic = {}
        self._metal_phase_stratification_prior_pools_mol = {}
        # load_batch sets melt.hour back to 0. A retained curve from the
        # previous batch is keyed by that same hour, and the domain reads
        # it ahead of the pin. Drop it with the pin. None is not a curve:
        # a missing retain is "not established", not below-liquidus.
        self._melt_redox_gate_authority_this_tick = (
            _RESOLVE_MELT_REDOX_GATE_AUTHORITY
        )
        self._melt_redox_gate_authority_tick_hour = None
        self._melt_redox_gate_authority_tick_verdict_identity = None
        self._liquid_feo_resolved_curve_hour = None
        self._liquid_feo_resolved_curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
        self._liquid_feo_resolved_curve_domain_identity = None
        self._liquid_feo_resolved_curve_replay_key = None
        self._liquid_feo_resolved_curve_redox_state = None
        self._poisoned_hour = None
        label = str(feedstock.get('label', feedstock_key))
        oxidation_specs, oxidized_offgas_kg = (
            self._stage0_oxidation_transition_specs(feedstock))
        carbon_specs = list(self._stage0_carbon_cleanup_specs)
        carbonate_specs = list(self._stage0_carbonate_decomposition_specs)
        carbon_offgas_kg: Dict[str, float] = {}
        for spec in carbon_specs:
            self._merge_masses(carbon_offgas_kg, spec['products_kg'])
        carbonate_offgas_kg: Dict[str, float] = {}
        carbonate_oxide_kg: Dict[str, float] = {}
        for spec in carbonate_specs:
            self._merge_masses(
                carbonate_offgas_kg, spec.get('offgas_products_kg') or {})
            self._merge_masses(
                carbonate_oxide_kg, spec.get('oxide_products_kg') or {})
        cation_sulfate_oxide_kg: Dict[str, float] = {}
        cation_sulfate_sulfide_kg: Dict[str, float] = {}
        for spec in carbon_specs:
            self._merge_masses(
                cation_sulfate_oxide_kg, spec.get('oxide_products_kg') or {})
            self._merge_masses(
                cation_sulfate_sulfide_kg, spec.get('sulfide_products_kg') or {})
        perchlorate_specs = list(self._stage0_perchlorate_cleanup_specs)
        perchlorate_salt_kg: Dict[str, float] = {}
        for spec in perchlorate_specs:
            self._merge_masses(perchlorate_salt_kg, spec['salt_products_kg'])
        chloride_external_before_foulant = self._subtract_species_kg(
            self.inventory.chloride_salt_phase_kg,
            perchlorate_salt_kg,
            context=f'{label} Stage 0 chloride salt products',
        )
        (
            foulant_specs,
            terminal_chloride_external,
            foulant_offgas_kg,
        ) = self._stage0_foulant_transition_plan(
            chloride_external_before_foulant
        )
        if foulant_specs:
            self.inventory.chloride_salt_phase_kg = dict(
                terminal_chloride_external
            )
            self._merge_masses(
                self.inventory.chloride_salt_phase_kg,
                perchlorate_salt_kg,
            )
            self._merge_masses(
                self.inventory.gas_volatiles_kg,
                foulant_offgas_kg,
            )
        generated_offgas_kg = dict(oxidized_offgas_kg)
        self._merge_masses(generated_offgas_kg, carbon_offgas_kg)
        self._merge_masses(generated_offgas_kg, carbonate_offgas_kg)
        self._merge_masses(generated_offgas_kg, foulant_offgas_kg)
        terminal_offgas_external = self._subtract_species_kg(
            self.inventory.gas_volatiles_kg,
            generated_offgas_kg,
            context=f'{label} Stage 0 oxidation products',
        )
        direct_volatile_specs, terminal_offgas_external = (
            self._stage0_direct_volatile_transition_plan(
                terminal_offgas_external
            )
        )
        terminal_salt_external = dict(self.inventory.salt_phase_kg)
        kernel_credited_melt_kg = dict(carbonate_oxide_kg)
        self._merge_masses(kernel_credited_melt_kg, cation_sulfate_oxide_kg)
        terminal_melt_external = self._subtract_species_kg(
            self.inventory.melt_oxide_kg,
            kernel_credited_melt_kg,
            context=f'{label} Stage 0 melt oxide products',
        )
        self._merge_masses(
            terminal_melt_external,
            self.inventory.inert_melt_components_kg,
        )
        terminal_sulfide_external = self._subtract_species_kg(
            self.inventory.sulfide_matte_kg,
            cation_sulfate_sulfide_kg,
            context=f'{label} Stage 0 sulfide matte products',
        )
        from simulator.subsolidus_bakeout import (
            BAKEOUT_SULFIDE_HOSTS,
            SALT_FEED_ACCOUNT,
        )

        # Retained Stage 0 salts stay in inventory denominator fields and
        # move to the mutable salt account; the terminal load must not keep
        # a second copy.
        retained_salt_feed_kg: Dict[str, float] = {}
        for species in sorted(BAKEOUT_SULFIDE_HOSTS):
            kg = float(terminal_sulfide_external.pop(species, 0.0) or 0.0)
            if kg > 1e-12:
                retained_salt_feed_kg[species] = kg
        for species in sorted(self.inventory.cation_sulfate_feed_kg):
            kg = float(
                self.inventory.cation_sulfate_feed_kg.get(species, 0.0) or 0.0
            )
            if kg > 1e-12:
                retained_salt_feed_kg[species] = (
                    retained_salt_feed_kg.get(species, 0.0) + kg
                )

        self._load_ledger_account(
            'process.cleaned_melt',
            terminal_melt_external,
            source=f'{label} cleaned melt',
        )
        # Elemental C from refractory organic partition is credited by the
        # complete_oxidation transition into process.solid_char_carbon;
        # strip it from residual so raw_feedstock does not double-count.
        residual_for_raw = dict(self.inventory.residual_components_kg)
        residual_for_raw.pop(CHAR_SPECIES, None)
        residual_for_raw.pop('organic_tar', None)
        self._load_ledger_account(
            'process.raw_feedstock',
            residual_for_raw,
            source=f'{label} Stage 0 residual',
        )
        self._load_ledger_account(
            'terminal.offgas',
            terminal_offgas_external,
            source=f'{label} Stage 0 volatiles',
        )
        self._load_ledger_account(
            'terminal.stage0_salt_phase',
            terminal_salt_external,
            source=f'{label} Stage 0 salt phase',
        )
        self._load_ledger_account(
            STAGE0_CHLORIDE_SALT_ACCOUNT,
            terminal_chloride_external,
            source=(
                f'{label} Stage 0 separated chloride salt '
                '(re-condensation/fouling risk)'
            ),
        )
        self._load_ledger_account(
            'terminal.stage0_sulfide_matte',
            terminal_sulfide_external,
            source=f'{label} Stage 0 sulfide matte',
        )
        self._load_ledger_account(
            SALT_FEED_ACCOUNT,
            retained_salt_feed_kg,
            source=f'{label} Stage 0 retained salt feed',
        )
        self._load_ledger_account(
            'terminal.drain_tap_material',
            self.inventory.metal_alloy_kg,
            source=f'{label} Stage 0 metal alloy',
        )
        self._load_ledger_account(
            'terminal.slag',
            self.inventory.terminal_slag_components_kg,
            source=f'{label} Stage 0 terminal slag',
        )

        for species, kg in self._positive_species_kg(additives_kg).items():
            account = f'reservoir.reagent.{species}'
            self.atom_ledger.load_external(
                account,
                {species: kg},
                source=f'batch additive {species}',
                material_origin='reagent',
            )
            self.cost_ledger.seed_external_material(
                account=account,
                species=species,
                quantity_kg=kg,
                provenance={
                    'source': f'batch additive {species}',
                    'source_tag': 'owner-ratify-placeholder:external-reagent-seed',
                    'ticket': 'COST-PARAM-REAGENT-KG',
                },
            )

        self._record_stage0_oxidation_transitions(label, oxidation_specs)
        self._record_stage0_carbonate_decomposition_transitions(
            label, carbonate_specs)
        self._record_stage0_carbon_cleanup_transitions(label, carbon_specs)
        self._record_stage0_perchlorate_cleanup_transitions(
            label, perchlorate_specs)
        self._record_stage0_volatilization_transitions(
            label,
            [*foulant_specs, *direct_volatile_specs],
        )
        # SULFUR_SATURATION_GATE — Stage 0 hook. Refines the sulfate /
        # sulfide partitioning diagnostic when PySulfSat is available;
        # otherwise records an 'unavailable' result so the builtin Stage
        # 0 bucketing remains authoritative.
        self._run_stage0_sulfsat_gate()

    def _load_ledger_account(
        self, account: str, species_kg: Mapping[str, float], *, source: str
    ) -> None:
        payload = self._ledger_species_kg(species_kg)
        if payload:
            self.atom_ledger.load_external(
                account,
                payload,
                source=source,
                material_origin='feedstock',
            )

    def _ledger_species_kg(self, values: Mapping[str, float]) -> Dict[str, float]:
        payload: Dict[str, float] = {}
        for species, kg in self._positive_species_kg(values).items():
            if species not in self.species_formula_registry:
                raise AccountingError(
                    f"cannot account species {species!r}; declare its "
                    "formula in data/species_catalog.yaml or the feedstock "
                    "formula_inventory"
                )
            try:
                resolve_species_formula(species, self.species_formula_registry)
            except AccountingError as exc:
                raise AccountingError(
                    f"cannot account species {species!r}; add an exact or "
                    "estimated formula to data/species_catalog.yaml"
                ) from exc
            payload[species] = kg
        return payload

    @staticmethod
    def _subtract_species_kg(
        values: Mapping[str, float],
        subtract: Mapping[str, float],
        *,
        context: str,
    ) -> Dict[str, float]:
        result: Dict[str, float] = {}
        missing = {
            species: kg
            for species, kg in subtract.items()
            if float(kg) > 1e-12 and species not in values
        }
        if missing:
            details = ', '.join(
                f'{species}={float(kg):.6g} kg'
                for species, kg in sorted(missing.items())
            )
            raise AccountingError(
                f'{context} expected products absent from destination: {details}'
            )
        for species, kg in values.items():
            remaining = float(kg) - float(subtract.get(species, 0.0))
            if remaining < -1e-8:
                raise AccountingError(
                    f'{context} subtracts more {species} than exists '
                    f'({float(subtract.get(species, 0.0)):.6g} kg > '
                    f'{float(kg):.6g} kg)'
                )
            if remaining > 1e-12:
                result[species] = remaining
        return result

    def _stage0_oxidation_transition_specs(
        self,
        feedstock: Mapping[str, Any],
    ) -> Tuple[list[dict], Dict[str, float]]:
        entries = self._feedstock_formula_entries(feedstock)
        feedstock_key = str(getattr(self, '_batch_feedstock_key', '') or '')
        refractory_fraction = self._refractory_organic_c_fraction(
            feedstock_key
        )
        specs: list[dict] = []
        product_totals: Dict[str, float] = {}
        for species, entry in entries.items():
            mode = str(entry.get('offgas_mode', '')).lower()
            kg = float(self.inventory.raw_components_kg.get(species, 0.0))
            if kg <= 1e-12:
                continue
            if mode == 'vacuum_pyrolysis':
                spec = self._organic_source_spec(species, kg, entry, feedstock)
                if spec is not None:
                    specs.append(spec)
                    self._merge_masses(product_totals, spec['products_kg'])
                continue
            if mode not in {'complete_oxidation', 'oxidized'}:
                continue
            products_kg, oxidant_kg, solid_char_c_kg = (
                self._oxidized_stage0_products(
                    species, kg, refractory_c_fraction=0.0
                )
            )
            if not products_kg and solid_char_c_kg <= 1e-12:
                continue
            specs.append({
                'species': species,
                'feed_kg': kg,
                'products_kg': products_kg,
                'oxidant_kg': oxidant_kg,
                'solid_char_c_kg': solid_char_c_kg,
            })
            self._merge_masses(product_totals, products_kg)
        return specs, product_totals

    def _record_stage0_oxidation_transitions(
        self,
        label: str,
        specs: list[dict],
    ) -> None:
        """Kernel-route the Stage 0 complete-oxidation transitions.

        STAGE0_PRETREATMENT intent -- kernel-authoritative since
        ``\\goal BUILTIN-ENGINE-EXTRACTION`` (#7) seventh flip.  The
        :class:`BuiltinStage0PretreatmentProvider` mirrors the legacy
        ``complete_oxidation`` stoichiometry line-for-line and emits
        one :class:`LedgerTransitionProposal` per spec entry
        (per-species) debiting ``process.stage0_volatile_feed`` (and
        ``reservoir.stage0_oxidant`` when O2-deficient) and crediting
        ``terminal.offgas`` (CO2/H2O/N2) + ``terminal.oxygen_stage0_stored``
        (O2 coproduct when the feed is O2-surplus, e.g. peroxides).
        :meth:`ChemistryKernel.commit_batch` is the sole writable path
        into the ledger for this intent after the flip; the legacy
        ``self.atom_ledger.record`` direct mutation is gone.

        The ``load_external`` calls are kept here -- they bring source
        mass IN to the process accounts from the feedstock inventory
        (legacy seeding semantics), which is distinct from the
        chemistry-transition payload the kernel commits.
        """
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_COMPLETE_OXIDATION,
            REACTION_FAMILY_ORGANIC_SOURCE_TERM,
        )

        feed_account = 'process.stage0_volatile_feed'
        oxidant_account = 'reservoir.stage0_oxidant'
        for spec in specs:
            species = str(spec['species'])
            feed_kg = float(spec['feed_kg'])
            products_kg = dict(spec['products_kg'])
            oxidant_kg = float(spec.get('oxidant_kg') or 0.0)
            if spec.get('reaction_family') == REACTION_FAMILY_ORGANIC_SOURCE_TERM:
                self.atom_ledger.load_external(
                    feed_account,
                    {species: feed_kg},
                    source=f'{label} Stage 0 {species} organic feed',
                    material_origin='feedstock',
                )
                self._dispatch_and_commit(
                    ChemistryIntent.STAGE0_PRETREATMENT,
                    control_inputs={
                        'reaction_family': REACTION_FAMILY_ORGANIC_SOURCE_TERM,
                        'species': species,
                        'feed_kg': feed_kg,
                        'products_kg': products_kg,
                        'solid_char_c_kg': float(
                            spec.get('solid_char_c_kg') or 0.0
                        ),
                        'tar_kg': float(spec.get('tar_kg') or 0.0),
                        'wall_tar_kg': float(spec.get('wall_tar_kg') or 0.0),
                    },
                )
                continue

            # Seed the feed + oxidant accounts (legacy
            # load_external semantics; the proposal layer expects the
            # accounts to hold material before it debits them).
            self.atom_ledger.load_external(
                feed_account,
                {species: feed_kg},
                source=f'{label} Stage 0 {species} feed',
                material_origin='feedstock',
            )
            if oxidant_kg > 1e-12:
                self.atom_ledger.load_external(
                    oxidant_account,
                    {'O2': oxidant_kg},
                    source=f'{label} Stage 0 controlled O2 oxidant',
                    material_origin='reagent',
                )

            # F-B1: dispatch + commit through the shared helper.  The
            # kernel's commit_batch path is still the ONLY writable
            # entry into the AtomLedger for STAGE0_PRETREATMENT.
            self._dispatch_and_commit(
                ChemistryIntent.STAGE0_PRETREATMENT,
                control_inputs={
                    'reaction_family': REACTION_FAMILY_COMPLETE_OXIDATION,
                    'species': species,
                    'feed_kg': feed_kg,
                    'products_kg': products_kg,
                    'oxidant_kg': oxidant_kg,
                    'solid_char_c_kg': float(
                        spec.get('solid_char_c_kg') or 0.0
                    ),
                },
            )

    def _record_stage0_carbonate_decomposition_transitions(
        self,
        label: str,
        specs: list[dict],
    ) -> None:
        """Kernel-route Stage 0 carbonate thermal-decomposition transitions."""
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_CARBONATE_DECOMPOSITION,
        )

        feed_account = 'process.stage0_carbonate_feed'
        for spec in specs:
            species = str(spec['species'])
            feed_kg = float(spec['feed_kg'])
            oxide_products_kg = dict(spec.get('oxide_products_kg') or {})
            offgas_products_kg = dict(spec.get('offgas_products_kg') or {})
            if feed_kg <= 1e-12:
                continue
            self.atom_ledger.load_external(
                feed_account,
                {species: feed_kg},
                source=f'{label} Stage 0 {species} carbonate feed',
                material_origin='feedstock',
            )
            self._dispatch_and_commit(
                ChemistryIntent.STAGE0_PRETREATMENT,
                control_inputs={
                    'reaction_family': REACTION_FAMILY_CARBONATE_DECOMPOSITION,
                    'species': species,
                    'feed_kg': feed_kg,
                    'oxide_products_kg': oxide_products_kg,
                    'offgas_products_kg': offgas_products_kg,
                },
            )

    def _record_stage0_carbon_cleanup_transitions(
        self,
        label: str,
        specs: list[dict],
    ) -> None:
        """Kernel-route Stage 0 carbon cleanup transitions.

        STAGE0_PRETREATMENT intent -- kernel-authoritative since
        ``\\goal BUILTIN-ENGINE-EXTRACTION`` (#7) seventh flip.  Each
        spec is dispatched as either ``sulfate_carbon`` (SO3 + C ->
        SO2 + CO) or ``boudouard`` (C + CO2 -> 2 CO) family based on
        the legacy spec name; the provider emits a
        :class:`LedgerTransitionProposal` debiting the spec's feed
        accounts and crediting ``terminal.offgas`` with the reactions'
        products.  :meth:`ChemistryKernel.commit_batch` is the sole
        writable path into the ledger for this intent after the flip;
        the legacy ``self.atom_ledger.record`` direct mutation is gone.

        The ``load_external`` calls are kept here for legacy seeding
        semantics (process.stage0_salt_feed, reservoir.stage0_process_gas)
        -- bringing source mass IN from the feedstock inventory is
        distinct from the chemistry-transition payload the kernel
        commits.  C reductant is drawn from ``reservoir.reagent.C`` into
        ``process.reagent_inventory`` before the transition loop (not
        per-transition ``load_external``).
        """
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_BOUDOUARD,
            REACTION_FAMILY_CATION_SULFATE_CARBON,
            REACTION_FAMILY_SULFATE_CARBON,
        )

        required_c_kg = float(self.inventory.carbon_reductant_required_kg)
        if specs and required_c_kg > 1e-12:
            self._activate_stage0_carbon_reagent(required_c_kg)

        # Map legacy spec names to provider reaction-family
        # discriminators.  The provider rejects anything outside
        # VALID_REACTION_FAMILIES as ``unsupported``; the map below
        # mirrors the two carbon-cleanup reaction IDs the legacy
        # ``_stage0_carbon_cleanup_reaction_ids`` validates exactly.
        SPEC_FAMILY = {
            'stage0_sulfate_carbon_cleanup': REACTION_FAMILY_SULFATE_CARBON,
            'stage0_cation_sulfate_carbon_cleanup': (
                REACTION_FAMILY_CATION_SULFATE_CARBON
            ),
            'stage0_boudouard_carbon_cleanup': REACTION_FAMILY_BOUDOUARD,
        }

        for spec in specs:
            name = str(spec.get('name') or '')
            family = SPEC_FAMILY.get(name)
            if family is None:
                raise AccountingError(
                    f'unsupported Stage 0 carbon cleanup spec {name!r}'
                )
            debits_payload: list[tuple[str, dict[str, float]]] = []
            for debit in spec['debits']:
                if not isinstance(debit, (tuple, list)) or len(debit) != 3:
                    raise MaterialOriginError(
                        f"{name} debit requires account, species, and "
                        "material_origin"
                    )
                account, species_kg, material_origin = debit
                material_origin = str(material_origin).strip()
                if material_origin not in MATERIAL_ORIGINS:
                    raise MaterialOriginError(
                        f"{name} debit material_origin must be one of "
                        f"{sorted(MATERIAL_ORIGINS)}, got {material_origin!r}"
                    )
                payload = self._ledger_species_kg(species_kg)
                if not payload:
                    continue
                account_name = str(account)
                if account_name == 'process.reagent_inventory':
                    debits_payload.append((account_name, dict(payload)))
                    continue
                self.atom_ledger.load_external(
                    account_name,
                    payload,
                    source=f"{label} {name} feed",
                    material_origin=material_origin,
                )
                debits_payload.append((account_name, dict(payload)))
            if not debits_payload:
                continue

            control_inputs = {
                'reaction_family': family,
                'debits': tuple(debits_payload),
                'products_kg': dict(spec.get('products_kg') or {}),
            }
            if family == REACTION_FAMILY_CATION_SULFATE_CARBON:
                control_inputs['oxide_products_kg'] = dict(
                    spec.get('oxide_products_kg') or {})
                control_inputs['sulfide_products_kg'] = dict(
                    spec.get('sulfide_products_kg') or {})
            self._dispatch_and_commit(
                ChemistryIntent.STAGE0_PRETREATMENT,
                control_inputs=control_inputs,
            )

    def _record_stage0_perchlorate_cleanup_transitions(
        self,
        label: str,
        specs: list[dict],
    ) -> None:
        """Kernel-route Stage 0 perchlorate cleanup transitions.

        STAGE0_PRETREATMENT intent -- kernel-authoritative since
        ``\\goal BUILTIN-ENGINE-EXTRACTION`` (#7) seventh flip.  Each
        spec is dispatched as ``perchlorate`` family (ClO4 -> Cl +
        2 O2) -- the provider emits a :class:`LedgerTransitionProposal`
        debiting ``process.stage0_perchlorate_feed`` (ClO4) and
        crediting ``terminal.stage0_chloride_salt_phase`` (Cl) + ``terminal.
        oxygen_stage0_stored`` (O2).
        :meth:`ChemistryKernel.commit_batch` is the sole writable path
        into the ledger for this intent after the flip; the legacy
        ``self.atom_ledger.record`` direct mutation is gone.

        The ``load_external`` call is kept here for legacy seeding
        semantics (process.stage0_perchlorate_feed) -- bringing source
        mass IN from the salt-phase inventory is distinct from the
        chemistry-transition payload the kernel commits.
        """
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_PERCHLORATE,
        )

        for spec in specs:
            debits_payload: list[tuple[str, dict[str, float]]] = []
            for account, species_kg in spec['debits']:
                payload = self._ledger_species_kg(species_kg)
                if not payload:
                    continue
                self.atom_ledger.load_external(
                    account,
                    payload,
                    source=f"{label} {spec['name']} feed",
                    material_origin='feedstock',
                )
                debits_payload.append((str(account), dict(payload)))
            if not debits_payload:
                continue

            # F-B1: dispatch + commit through the shared helper.
            self._dispatch_and_commit(
                ChemistryIntent.STAGE0_PRETREATMENT,
                control_inputs={
                    'reaction_family': REACTION_FAMILY_PERCHLORATE,
                    'debits': tuple(debits_payload),
                    'salt_products_kg': dict(
                        spec.get('salt_products_kg') or {}),
                    'oxygen_products_kg': dict(
                        spec.get('oxygen_products_kg') or {}),
                },
            )

    # ------------------------------------------------------------------
    # SULFUR_SATURATION_GATE — PySulfSat hook
    # ------------------------------------------------------------------

    def _stage0_sulfur_input_ppm(self) -> float:
        """
        Estimate the total-S concentration (ppm by cleaned-melt mass)
        carried in the Stage 0 sulfate / sulfide inventory.

        ``inventory.salt_phase_kg`` may carry SO3 / SO4 from carbonaceous
        feedstocks; ``inventory.sulfide_matte_kg`` carries FeS / oldhamite
        / elemental S. Both are folded onto an equivalent S mass and
        divided by the cleaned-melt mass to give a per-million-of-melt
        concentration the gate can use as ``S_input_ppm``. Returns 0 when
        Stage 0 produced no sulfur-bearing inventory.
        """
        melt_total_kg = sum(self.inventory.melt_oxide_kg.values())
        if melt_total_kg <= 0.0:
            return 0.0
        sulfur_kg = 0.0
        for source in (
            self.inventory.salt_phase_kg,
            self.inventory.sulfide_matte_kg,
        ):
            for species, kg in source.items():
                if kg is None or float(kg) <= 0.0:
                    continue
                fraction = _SULFUR_FRACTION_BY_CARRIER.get(
                    str(species),
                    None,
                )
                if fraction is None:
                    key = str(species).lower()
                    # Best-effort fallback: any *S-bearing* component
                    # name (sulfate / sulfide variants) contributes its
                    # full mass as the upper bound on the S input — the
                    # gate clamps against SCSS/SCAS afterwards.
                    if 'so3' in key or 'so4' in key or 'sulfate' in key:
                        fraction = _SULFUR_FRACTION_BY_CARRIER['SO3']
                    elif 'sulfide' in key or 'fes' in key or 'cas' in key:
                        fraction = _SULFUR_FRACTION_BY_CARRIER['FeS']
                    elif key == 's' or key.startswith('s_'):
                        fraction = 1.0
                    else:
                        continue
                sulfur_kg += float(kg) * fraction
        if sulfur_kg <= 0.0:
            return 0.0
        return (sulfur_kg / melt_total_kg) * 1.0e6

    def _melt_oxide_wt_pct(self) -> Dict[str, float]:
        """Return cleaned-melt oxide composition in wt% (zero-total safe)."""
        total = sum(self.inventory.melt_oxide_kg.values())
        if total <= 0.0:
            return {}
        return {
            species: (kg / total) * 100.0
            for species, kg in self.inventory.melt_oxide_kg.items()
            if kg > 0.0
        }

    def _run_stage0_sulfsat_gate(self) -> None:
        """
        Run the SULFUR_SATURATION_GATE at the end of Stage 0.

        Records the result on ``self._last_sulfur_saturation_result`` so
        the UI / diagnostics can read the SCSS / SCAS / S6+ partitioning
        without re-running the gate. The result never mutates the atom
        ledger; Stage 0 keeps its builtin sulfate / sulfide bucketing
        authoritative. When the gate reports ``out_of_range`` the
        warning is preserved on the result; the caller is expected to
        log it but not redirect inventory.
        """
        if getattr(self, '_c0_forecast_context', False):
            raise _C0ForecastSulfsatRefusal(
                'C0 forecast cannot invoke the Stage 0 SulfSat gate'
            )
        s_input_ppm = self._stage0_sulfur_input_ppm()
        if s_input_ppm <= 0.0:
            self._last_sulfur_saturation_result = None
            return
        comp_wt = self._melt_oxide_wt_pct()
        if not comp_wt:
            self._last_sulfur_saturation_result = None
            return
        # The Stage 0 reload pinpoints the melt at room temperature; the
        # SCSS / SCAS empirical fits are calibrated above ~1000 K. Using
        # a representative liquidus temperature (1473 K) for the Stage 0
        # diagnostic keeps the gate output meaningful before the melt
        # has been heated, without claiming a temperature it has not
        # reached. Post-equilibrium calls override this with the actual
        # melt T.
        T_K = 1473.0
        P_bar = max(self.melt.p_total_mbar / 1000.0, 1.0e-6)
        fO2_log = self._current_melt_redox_fO2_log()
        self._sync_oxygen_reservoir_mirror()
        self._last_sulfur_saturation_result = (
            self._sulfsat_gate.compute_sulfur_saturation(
                liquid_comp_wt=comp_wt,
                T_K=T_K,
                P_bar=P_bar,
                fO2_log=fO2_log,
                S_input_ppm=s_input_ppm,
            )
        )

    def _attach_post_equilibrium_sulfsat(
        self, result: 'Any'
    ) -> None:
        """
        Post-equilibrium SULFUR_SATURATION_GATE hook.

        Called from ``_get_equilibrium`` after a successful backend
        equilibration. If Stage 0 sulfide / sulfate inventory is
        non-zero, calls the gate at the melt's current T / P / fO2 and
        attaches the result to ``result.sulfur_saturation`` (and
        ``self._last_sulfur_saturation_result``). When the gate reports
        ``out_of_range`` or ``unavailable`` the warning is appended to
        ``result.warnings`` so existing diagnostic surfaces (UI,
        telemetry) pick it up without a schema change. The atom ledger
        is never mutated here — the gate has no ledger authority
        (binding spec §4 forbids it).
        """
        if getattr(self, '_c0_forecast_context', False):
            raise _C0ForecastSulfsatRefusal(
                'C0 forecast cannot invoke the post-equilibrium SulfSat gate'
            )
        s_input_ppm = self._stage0_sulfur_input_ppm()
        if s_input_ppm <= 0.0:
            return
        comp_wt = self._melt_oxide_wt_pct()
        if not comp_wt:
            return
        T_K = float(self.melt.temperature_C) + 273.15
        if T_K <= 0.0:
            return
        P_bar = max(self.melt.p_total_mbar / 1000.0, 1.0e-6)
        fO2_log = self._current_melt_redox_fO2_log()
        self._sync_oxygen_reservoir_mirror()
        sulfur_result = self._sulfsat_gate.compute_sulfur_saturation(
            liquid_comp_wt=comp_wt,
            T_K=T_K,
            P_bar=P_bar,
            fO2_log=fO2_log,
            S_input_ppm=s_input_ppm,
        )
        self._last_sulfur_saturation_result = sulfur_result
        try:
            result.sulfur_saturation = sulfur_result
        except AttributeError:
            # Older EquilibriumResult variants (test fakes) may not have
            # the field; the gate's diagnostic still lives on the
            # simulator and the test-suite mocks can pick it up there.
            pass
        if sulfur_result.calibration_status != 'in_range':
            warnings_list = getattr(result, 'warnings', None)
            if isinstance(warnings_list, list):
                for note in sulfur_result.warnings:
                    warnings_list.append(
                        f'SulfSat gate ({sulfur_result.calibration_status}): '
                        f'{note}'
                    )
            self._note_sulfur_saturation_step(sulfur_result)

    def _note_sulfur_saturation_step(self, sulfur_result: 'Any') -> None:
        """Keep out-of-range / unavailable SulfSat gate notices for the run rollup."""

        status = str(getattr(sulfur_result, 'calibration_status', '') or '')
        if status in ('', 'in_range'):
            return
        warnings = [
            str(item)
            for item in list(getattr(sulfur_result, 'warnings', ()) or ())
            if str(item).strip()
        ]
        step = {
            'hour': int(self.melt.hour) + 1,
            'notice': {
                'calibration_status': status,
                'warnings': warnings,
            },
        }
        steps = getattr(self, '_sulfur_saturation_steps', None)
        if not isinstance(steps, list):
            steps = []
            self._sulfur_saturation_steps = steps
        steps.append(step)

    def stage0_carbon_allocation_run_notice(self) -> Dict[str, Any] | None:
        """Out-of-domain or refused stage-0 sulfate carbon ranking.

        In-domain rankings stay off the report. An extrapolated ranking
        is a flagged best estimate and must be visible. A scarce budget
        with no reaction-specific dG is a typed refusal of that quantity.
        """
        notices = getattr(self, '_stage0_carbon_allocation_notices', None)
        if not isinstance(notices, list) or not notices:
            return None
        notice = notices[0]
        if not isinstance(notice, dict):
            return None
        payload = copy.deepcopy(notice)
        claims = payload.get('claims') or []
        out_of_domain = [
            str(claim['species'])
            for claim in claims
            if isinstance(claim, dict)
            and claim.get('confidence') == 'out_of_domain'
        ]
        payload['out_of_domain'] = bool(out_of_domain)
        payload['out_of_domain_species'] = list(
            payload.get('out_of_domain_species') or out_of_domain
        )
        if payload.get('reason') == (
            'stage0_cation_sulfate_carbon_ranking_refused'
        ):
            return payload
        if not payload['out_of_domain']:
            return None
        return payload

    def sulfur_saturation_run_notice(self) -> Dict[str, Any] | None:
        """Run-level SulfSat notice, or None when every step was in range."""

        steps = getattr(self, '_sulfur_saturation_steps', ())
        if not isinstance(steps, (list, tuple)) or not steps:
            return None
        hours: list[int] = []
        notices: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for step in steps:
            if not isinstance(step, dict):
                continue
            notice = step.get('notice')
            if not isinstance(notice, dict):
                continue
            status = str(notice.get('calibration_status') or '').strip()
            if not status or status == 'in_range':
                continue
            try:
                hour = int(step['hour'])
            except (KeyError, TypeError, ValueError):
                continue
            hours.append(hour)
            warning_key = tuple(str(item) for item in list(notice.get('warnings') or ()))
            identity = (status, warning_key)
            if identity in seen:
                continue
            seen.add(identity)
            notices.append(
                {
                    'calibration_status': status,
                    'warnings': list(warning_key),
                }
            )
        if not hours or not notices:
            return None
        statuses = {item['calibration_status'] for item in notices}
        payload: Dict[str, Any] = {
            'notices': notices,
            'first_hour': min(hours),
            'last_hour': max(hours),
            'count': len(hours),
        }
        if len(statuses) == 1:
            payload['calibration_status'] = next(iter(statuses))
        return payload

    def rump_expectation_run_notice(self) -> Dict[str, Any] | None:
        """Run-level rump-expectation warning notice, or None when none fired."""

        warnings = [
            str(item)
            for item in list(getattr(self, '_rump_expectation_warnings', ()) or ())
            if str(item).strip()
        ]
        if not warnings:
            return None
        # Preserve first-seen order while dropping exact duplicates.
        unique: list[str] = []
        seen: set[str] = set()
        for warning in warnings:
            if warning in seen:
                continue
            seen.add(warning)
            unique.append(warning)
        return {
            'warnings': unique,
            'count': len(warnings),
        }

    def _note_high_t_melt_activity_fallback(
        self,
        authority: Any,
        vapor_pressure_provenance: Any,
    ) -> None:
        record_high_t_melt_activity_fallback(
            self, authority, vapor_pressure_provenance
        )

    def high_t_melt_activity_run_notice(self) -> Dict[str, Any] | None:
        """Aggregate flagged high-T melt-activity substitutions for the run artifact."""

        return aggregate_high_t_melt_activity_run_notice(self)

    def high_t_melt_activity_table_fallback_run_notice(self) -> Dict[str, Any] | None:
        return aggregate_high_t_melt_activity_table_fallback_run_notice(self)

    def _project_cleaned_melt_from_atom_ledger(self) -> None:
        ledger_melt = self.atom_ledger.project_account_kg('process.cleaned_melt')
        spent_reductant_residue = self.atom_ledger.project_account_kg(
            SPENT_REDUCTANT_RESIDUE_ACCOUNT)
        projected_melt = {
            species: float(kg)
            for species, kg in ledger_melt.items()
        }
        for species, kg in spent_reductant_residue.items():
            projected_melt[species] = projected_melt.get(species, 0.0) + float(kg)
        # Project the *full* cleaned_melt account, not just OXIDE_SPECIES: a
        # FactSAGE LIQUID/SOLID phase can legitimately carry non-oxide species
        # (dissolved metallic Fe/Si, a solid mineral). Truncating to oxides
        # would drop that mass.  Na spent-reductant residue is also
        # melt-resident, but kept in its own ledger account so vapor/yield
        # completeness cannot mistake it for feedstock Na.
        self.melt.composition_kg = projected_melt
        # melt_oxide_kg keeps its oxide-only contract (Stage 0 reload path,
        # feedstock inventory snapshots); the non-oxide remainder stays in
        # melt.composition_kg / total_mass_kg only.
        self.inventory.melt_oxide_kg = {
            oxide: float(projected_melt.get(oxide, 0.0))
            for oxide in OXIDE_SPECIES
        }
        self.melt.update_total_mass()

    def _project_drain_tap_from_atom_ledger(self) -> None:
        self.inventory.metal_alloy_kg = {
            species: float(kg)
            for species, kg in self.atom_ledger.project_account_kg(
                'terminal.drain_tap_material').items()
        }

    def _backend_composition_mol(self) -> Dict[str, float]:
        totals: Dict[str, float] = {}
        for species_mol in self._backend_composition_mol_by_account().values():
            for species, mol in species_mol.items():
                totals[species] = totals.get(species, 0.0) + mol
        return {
            species: mol
            for species, mol in totals.items()
            if mol > 0.0
        }

    def _backend_composition_mol_by_account(
        self,
    ) -> Dict[str, Dict[str, float]]:
        composition: Dict[str, Dict[str, float]] = {}
        for account in BACKEND_REACTIVE_ACCOUNTS:
            species_mol = {
                species: mol
                for species, raw_mol in self.atom_ledger.project_account_mol(
                    account).items()
                if (mol := float(raw_mol)) > 0.0
            }
            if account == 'process.overhead_gas':
                # Overhead metal vapor is already-evaporated product, not a
                # melt-equilibrium input to feed back into the backend solve.
                for species in METAL_SPECIES:
                    species_mol.pop(species, None)
                species_mol.pop(OXYGEN_SPECIES, None)
            if species_mol:
                composition[account] = species_mol
        return composition

    def _validate_backend_account_scope_support(
        self,
        composition_by_account: Mapping[str, Mapping[str, float]],
    ) -> None:
        if self._backend_accepts_kwarg('composition_mol_by_account'):
            return
        unsupported = {
            account: sorted(species_mol)
            for account, species_mol in composition_by_account.items()
            if account in BACKEND_ACCOUNT_SCOPED_ONLY and species_mol
        }
        if unsupported:
            raise AccountingError(
                'backend must accept composition_mol_by_account before '
                f'consuming account-scoped metal/gas inputs; got {unsupported}'
            )

    def _get_equilibrium(
        self,
        *,
        run_post_equilibrium_sulfsat: bool = True,
        bypass_interpolation: bool = False,
        flux_consumer: bool = True,
    ):
        """
        Query backend with the mol inventory from the atom ledger.

        Kg composition remains available as an adapter projection for legacy
        helper surfaces, but MeltState kg is not authoritative.

        ``EquilibriumResult.status`` is recorded on
        ``_last_backend_status`` for diagnostics.  It is descriptive only:
        the fallback decisions below are still driven by ``is_available()``
        and the raised-exception handlers, exactly as before.  Status
        surfaces existing state at the consumption point; it does not
        introduce a new control-flow branch.

        A forecast can disable the post-equilibrium SulfSat hook because its
        candidate temperatures are not realized run steps.

        Replay, write-through, and the live solve share one bind. A hit that
        returns before the bind drops its stored disclosure: re-registration
        has no registry, and the owner's snapshot is published on the way out.
        """
        from simulator.vapour_rail.run_disclosure import (
            bind_simulation_run,
            open_computation,
        )

        with bind_simulation_run(self):
            store = _pt0_determinism_store_for(self)
            if (
                store is not None
                and getattr(store, 'replay_enabled', False)
                and not bypass_interpolation
            ):
                return store.replay_equilibrium(self)
            cache_write_through = (
                store is not None
                and getattr(store, 'write_through_enabled', False)
            )
            if cache_write_through and not bypass_interpolation:
                cached_result = store.cached_equilibrium(
                    self,
                    flux_consumer=flux_consumer,
                )
                if cached_result is not None:
                    from simulator.reduced_real_cache_interpolation import (
                        is_interpolated_equilibrium,
                    )

                    vapor_pressure_diagnostic = getattr(
                        self, '_last_vapor_pressure_diagnostic', {}
                    )
                    is_interpolated = is_interpolated_equilibrium(
                        cached_result,
                        vapor_pressure_diagnostic=(
                            vapor_pressure_diagnostic
                            if isinstance(vapor_pressure_diagnostic, Mapping)
                            else {}
                        ),
                    )
                    if not is_interpolated or not flux_consumer:
                        return cached_result
            # The live solve is one computation. Its cache row stores only the
            # laws this solve executes. A bound session receives those counts.
            # With no session, the simulator registry keeps them.
            with open_computation():
                return self._get_equilibrium_live(
                    store,
                    cache_write_through=cache_write_through,
                    run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
                )

    def _get_equilibrium_live(
        self,
        store,
        *,
        cache_write_through: bool,
        run_post_equilibrium_sulfsat: bool,
    ):
        if self.backend is None:
            if cache_write_through:
                raise RuntimeError(
                    'reduced-real cache miss requires a live backend; '
                    'no backend is configured'
                )
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )
        if self._backend_failed:
            if cache_write_through:
                raise RuntimeError(
                    self._last_backend_error
                    or 'reduced-real cache miss requires a live backend'
                )
            if not self._backend_allows_internal_analytical_fallback():
                raise RuntimeError(
                    self._last_backend_error
                    or 'configured backend is disabled after failure'
                )
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )
        if not self.backend.is_available():
            if cache_write_through:
                raise RuntimeError(
                    self._last_backend_error
                    or f'{type(self.backend).__name__} is unavailable'
                )
            if not self._backend_allows_internal_analytical_fallback():
                raise RuntimeError(
                    self._last_backend_error
                    or f'{type(self.backend).__name__} is unavailable'
                )
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )

        diagnostic_silicate_equilibrium = False
        try:
            backend_composition_by_account = (
                self._backend_composition_mol_by_account())
            self._validate_backend_account_scope_support(
                backend_composition_by_account)
            intrinsic_fO2_log = float(
                self.melt.oxygen_reservoir.melt_intrinsic_fO2_log)
            temperature_C = float(self.melt.temperature_C)
            pressure_bar = float(self.melt.p_total_mbar) / 1000.0
            canonicalize_pt0_inputs = store is not None and getattr(
                store,
                'quantize_live_controls',
                False,
            )
            if canonicalize_pt0_inputs:
                controls = store.quantized_controls(
                    self,
                    fO2_log=intrinsic_fO2_log,
                )
                temperature_C = float(controls['temperature_C'])
                pressure_bar = float(controls['pressure_bar'])
                intrinsic_fO2_log = controls['fO2_log']
                canonicalizer = getattr(
                    store,
                    'canonical_composition_mol_by_account',
                    None,
                )
                if not callable(canonicalizer):
                    raise RuntimeError(
                        'PT-0 live-control quantization requires composition '
                        'canonicalization support'
                    )
                backend_composition_by_account = canonicalizer(
                    self,
                    backend_composition_by_account,
                )
            if canonicalize_pt0_inputs:
                backend_composition_mol: Dict[str, float] = {}
                for species_mol in backend_composition_by_account.values():
                    for species, mol in species_mol.items():
                        backend_composition_mol[species] = (
                            backend_composition_mol.get(species, 0.0)
                            + float(mol)
                        )
                backend_composition_mol = {
                    species: mol
                    for species, mol in backend_composition_mol.items()
                    if mol > 0.0
                }
            else:
                backend_composition_mol = self._backend_composition_mol()
            # Phase 3 owns cache-key identity for this live reservoir control;
            # Phase 1 only mirrors the material-exchange reservoir state.
            self._sync_oxygen_reservoir_mirror()
            request_controls = {
                'temperature_C': temperature_C,
                'pressure_bar': pressure_bar,
                'fO2_log': intrinsic_fO2_log,
                'fe_redox_policy': 'intrinsic',
            }
            if (
                self._chem_registry.authoritative_for(
                    ChemistryIntent.SILICATE_EQUILIBRIUM
                ) is not None
            ):
                from engines.alphamelts.parser import (
                    diagnostics_to_equilibrium,
                )
                from engines.alphamelts.result import LiquidusDiagnostics

                kernel_result = self._dispatch_only(
                    ChemistryIntent.SILICATE_EQUILIBRIUM,
                    control_inputs={
                        'pO2_bar': self._vapor_pressure_dispatch_pO2_bar(),
                        'vacuum_floor_bar': self._vacuum_floor_bar(),
                        'pO2_admission': 'environment',
                    },
                    fO2_log=intrinsic_fO2_log,
                    fe_redox_policy='intrinsic',
                )
                if kernel_result.transition is not None:
                    raise RuntimeError(
                        'SILICATE_EQUILIBRIUM returned a ledger transition; '
                        'silicate equilibrium is diagnostic-only'
                    )
                diagnostic = dict(kernel_result.diagnostic or {})
                result = diagnostics_to_equilibrium(
                    LiquidusDiagnostics(**diagnostic),
                    request_controls,
                )
                setattr(result, 'alphamelts_diagnostics', diagnostic)
                diagnostic_silicate_equilibrium = True
            else:
                is_alphamelts_backend = self._is_alphamelts_backend(
                    self.backend
                )
                backend_pressure_bar = (
                    alphamelts_condensed_phase_pressure_bar(
                        pressure_bar,
                        transport=getattr(self.backend, '_mode', None),
                    )
                    if is_alphamelts_backend
                    else pressure_bar
                )
                backend_kwargs = {
                    'temperature_C': temperature_C,
                    'composition_mol': backend_composition_mol,
                    'species_formula_registry': self.species_formula_registry,
                    'fO2_log': intrinsic_fO2_log,
                    'pressure_bar': backend_pressure_bar,
                }
                if self._backend_accepts_kwarg('vapor_transport_pO2_bar'):
                    backend_kwargs['vapor_transport_pO2_bar'] = (
                        self._vapor_pressure_dispatch_pO2_bar()
                    )
                if self._backend_accepts_kwarg('vapor_transport_floor_bar'):
                    backend_kwargs['vapor_transport_floor_bar'] = (
                        self._vacuum_floor_bar()
                    )
                if self._backend_accepts_kwarg('vapor_transport_pO2_admission'):
                    backend_kwargs['vapor_transport_pO2_admission'] = 'environment'
                if self._backend_accepts_kwarg('composition_mol_by_account'):
                    backend_kwargs['composition_mol_by_account'] = (
                        backend_composition_by_account)
                if is_alphamelts_backend and self._backend_accepts_kwarg(
                    'subprocess_run_mode'
                ):
                    backend_kwargs['subprocess_run_mode'] = 'isothermal'
                result = self.backend.equilibrate(**backend_kwargs)
                if is_alphamelts_backend:
                    result = annotate_alphamelts_reference_pressure(
                        result,
                        physical_pressure_bar=pressure_bar,
                        evaluation_pressure_bar=backend_pressure_bar,
                    )
        except AccountingError:
            raise
        except BACKEND_FALLBACK_EXCEPTIONS as exc:
            self._last_backend_error = str(exc)
            self._disable_backend_after_failure()
            if cache_write_through:
                raise
            if not self._backend_allows_internal_analytical_fallback():
                raise
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )
        except ValueError as exc:
            self._last_backend_error = str(exc)
            self._disable_backend_after_failure()
            if cache_write_through:
                raise
            if not self._backend_allows_internal_analytical_fallback():
                raise
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )

        transition = getattr(result, 'ledger_transition', None)
        if (
            transition is None
            and not diagnostic_silicate_equilibrium
            and self._equilibrium_result_has_phase_species(result)
        ):
            backend_name = getattr(self.backend, 'backend_name', None)
            producer = (
                backend_name
                if backend_name and backend_name != 'unknown'
                else getattr(self.backend, 'name', None)
                or backend_name
                or type(self.backend).__name__
            )
            self._last_backend_error = (
                f'{producer} returned post-equilibrium phase material without '
                'an AtomLedger transition'
            )
            allows_fallback = self._backend_allows_internal_analytical_fallback()
            if allows_fallback:
                self._last_backend_error += '; using internal-analytical fallback'
            self._disable_backend_after_failure()
            if not allows_fallback:
                raise RuntimeError(self._last_backend_error)
            return self._record_equilibrium_status(
                self._internal_analytical_equilibrium(),
                run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
            )
        if transition is not None:
            self._validate_backend_ledger_transition(transition)
            balances_before = self.atom_ledger.kg_by_account()
            self._require_chem_kernel().commit_validated_transition(
                ChemistryIntent.BACKEND_EQUILIBRIUM,
                transition,
            )
            self._observe_reagent_provenance_transition(
                transition,
                balances_before,
            )
            self._project_cleaned_melt_from_atom_ledger()
        return self._record_equilibrium_status(
            result,
            run_post_equilibrium_sulfsat=run_post_equilibrium_sulfsat,
        )

    def _record_equilibrium_status(
        self,
        result,
        *,
        run_post_equilibrium_sulfsat: bool = True,
    ):
        """Record backend status and optionally run the post-equilibrium gate."""
        if self._feedstock_fe_redox_split_unknown:
            diagnostics = dict(getattr(result, 'diagnostics', {}) or {})
            diagnostics['feedstock_iron_notice'] = {
                'code': 'fe_redox_split_unknown',
                'message': (
                    'Iron was treated as all-ferrous using the existing FeO '
                    'value because fe_redox_split_unknown is true.'
                ),
            }
            result.diagnostics = diagnostics
        self._last_backend_status = getattr(result, 'status', 'ok')
        self._backend_status_history.append(str(self._last_backend_status))
        self._last_backend_diagnostics = dict(
            getattr(result, 'diagnostics', {}) or {}
        )
        if (
            str(self._last_backend_status) == 'out_of_domain'
            and self._last_backend_diagnostics
        ):
            self._last_out_of_domain_diagnostics = dict(
                self._last_backend_diagnostics
            )
        # VAPOR_PRESSURE intent — kernel-authoritative.
        #
        # \goal BUILTIN-ENGINE-EXTRACTION (#7), first flip landed. The
        # BuiltinVaporPressureProvider is the authoritative source for
        # vapor pressures; this call replaces result.vapor_pressures_Pa
        # with the kernel diagnostic so downstream consumers
        # (_calculate_evaporation, _route_to_condensation) read from the
        # kernel-owned path. The legacy _internal_analytical_equilibrium still computes
        # vapor pressures (the Antoine/Ellingham math IS the underlying
        # implementation behind the kernel) but that result is overwritten
        # here. Shadow parity verified clean across a full smoke run
        # (lunar + Mars + asteroid feedstocks, tolerance 1e-9 Pa rel +
        # 1e-9 Pa abs) before this flip landed; the shadow comparator was
        # removed at flip time per the goal spec ("comparing against the
        # same source is moot"). Subsequent intent flips
        # (EVAPORATION_FLUX, ...) sit on top of this same kernel.
        self._refresh_vapor_pressures_from_kernel(result)
        # SULFUR_SATURATION_GATE — post-equilibrium hook. Runs only when
        # Stage 0 left sulfide / sulfate inventory behind; otherwise
        # short-circuits without touching PySulfSat. Never mutates the
        # ledger (the gate has no LedgerTransition authority).
        if run_post_equilibrium_sulfsat:
            self._attach_post_equilibrium_sulfsat(result)
        store = _pt0_determinism_store_for(self)
        if store is not None and getattr(store, 'capture_enabled', False):
            store.capture_equilibrium(self, result)
            self._last_reduced_real_cache_state = getattr(
                store,
                'last_cache_state',
                None,
            )
        self._note_engine_commissioning_from_last_diagnostics()
        return result

    def _note_engine_commissioning_from_last_diagnostics(self) -> None:
        """Keep this step's commissioning notice after diagnostics are overwritten."""

        from engines.engine_commissioning import (
            commissioning_step_from_diagnostics,
        )

        step = commissioning_step_from_diagnostics(
            getattr(self, '_last_backend_diagnostics', None),
            # The snapshot hour is assigned after this equilibrium, by
            # incrementing the pre-step hour.
            hour=int(self.melt.hour) + 1,
        )
        if step is None:
            return
        steps = getattr(self, '_engine_commissioning_steps', None)
        if not isinstance(steps, list):
            steps = []
            self._engine_commissioning_steps = steps
        steps.append(step)

    def engine_commissioning_run_notice(self) -> Dict[str, Any] | None:
        """Run-level commissioning notice, or None when every step was in band."""

        from engines.engine_commissioning import (
            aggregate_engine_commissioning_notice,
        )

        return aggregate_engine_commissioning_notice(
            getattr(self, '_engine_commissioning_steps', ())
        )

    def diagnostic_gate_authority_run_notice(self) -> Dict[str, Any] | None:
        """Notice when the authoritative freeze gate is dispatch-only."""

        intent = ChemistryIntent.GATE_LIQUID_FRACTION
        provider = self._chem_registry.authoritative_for(intent)
        if provider is None:
            return None
        profile = provider.capability_profile()
        if not profile.is_authoritative(intent):
            return None
        if profile.may_emit_ledger_transition(intent):
            return None
        return {
            'kind': 'diagnostic_provider_gate_authority',
            'intent': intent.value,
            'provider_id': profile.provider_id,
            'authority_scope': 'dispatch_only',
            'ledger_transition_authority': False,
            'message': (
                f'The authoritative freeze-gate liquid-fraction provider '
                f'`{profile.provider_id}` is '
                'diagnostic-only for ledger transitions; it controls dispatch '
                'for this gate but cannot write authoritative ledger transitions.'
            ),
        }

    def _dispatch_vapor_pressure_kernel_at_current_state(
        self,
        result=None,
        *,
        include_diagnostic_shadows: bool = True,
        observation_pO2_bar: float | None = None,
    ):
        """Dispatch the authoritative vapor provider with the current melt controls."""
        T_C = float(self.melt.temperature_C)
        pO2_bar = (
            self._vapor_pressure_dispatch_pO2_bar()
            if observation_pO2_bar is None else observation_pO2_bar
        )
        reservoir = getattr(self.melt, 'oxygen_reservoir', None)
        intrinsic_fO2_log = getattr(
            reservoir,
            'melt_intrinsic_fO2_log',
            None,
        )
        if intrinsic_fO2_log is None:
            intrinsic_fO2_log = getattr(self.melt, 'melt_fO2_log', None)
        if intrinsic_fO2_log is not None:
            intrinsic_fO2_log = float(intrinsic_fO2_log)
        vacuum_floor = (
            float(self._oxygen_numerical_floor_bar())
            if callable(getattr(self, '_oxygen_numerical_floor_bar', None))
            else DEFAULT_VACUUM_FLOOR_BAR
        )
        ambient_pressure_bar = (
            float(getattr(self.melt, 'ambient_pressure_mbar', 0.0) or 0.0)
            / 1000.0
        )
        campaign = getattr(self.melt, 'campaign', None)
        campaign_name = str(getattr(campaign, 'name', '') or '')
        process_phase = (
            'stage0' if campaign_name in {'C0', 'C0B'} else 'hot_train'
        )
        high_t_control_inputs: dict[str, Any] = {}
        from engines.builtin.vapor_pressure import openimcc_binding_selected_by_inputs

        if openimcc_binding_selected_by_inputs(
            temperature_K=T_C + 273.15, controls={},
            quantity_class="activity",
        ):
            high_t_control_inputs = {
                'high_t_melt_activity': getattr(
                    self, '_high_t_melt_activity', 'openimcc'
                ),
            }
        redox_state = (
            RedoxState.absolute(intrinsic_fO2_log)
            if intrinsic_fO2_log is not None
            else None
        )
        dispatch_kwargs = {
            'control_inputs': {
                'pO2_bar': pO2_bar,
                **({'pO2_admission': 'observation'}
                   if observation_pO2_bar is not None else {}),
                'intrinsic_fO2_log': intrinsic_fO2_log,
                'vacuum_floor_bar': vacuum_floor,
                'body': getattr(self.melt, 'body', ''),
                'process_phase': process_phase,
                'ambient_pressure_bar': (
                    ambient_pressure_bar if ambient_pressure_bar > 0.0 else None
                ),
                'liquid_feo_domain': self.liquid_feo_domain_at(T_C + 273.15),
                **high_t_control_inputs,
            },
            'redox_state': redox_state,
        }
        dispatch_only = getattr(self, '_dispatch_only', None)
        if (
            not include_diagnostic_shadows
            and getattr(dispatch_only, '__func__', None)
            is PyrolysisSimulator._dispatch_only
        ):
            # Keep the default dispatch signature for substituted dispatchers;
            # only shadow-suppressing callers need a dispatcher that accepts it.
            dispatch_kwargs['include_diagnostic_shadows'] = False
        return (
            self._dispatch_only(
                ChemistryIntent.VAPOR_PRESSURE,
                **dispatch_kwargs,
            ),
            pO2_bar,
        )

    def _refresh_vapor_pressures_from_kernel(
        self,
        result,
        *,
        include_diagnostic_shadows: bool = True,
        observation_pO2_bar: float | None = None,
    ) -> None:
        """Refresh ``result.vapor_pressures_Pa`` from the kernel dispatch.

        Belongs to the VAPOR_PRESSURE flip in
        \\goal BUILTIN-ENGINE-EXTRACTION (#7). Called from
        :meth:`_record_equilibrium_status` after the backend (or the
        legacy internal analytical path) produces an EquilibriumResult.

        Behaviour:
          - Below 400 K this method skips kernel vapor evaluation and preserves
            the backend vapor-pressure surface and matching activity-source
            notices. An empty surface on this path means no prediction, not a
            measured zero. The diagnostic records only this call's CO2 notice,
            when present; it never reuses an earlier kernel diagnostic.
          - When the kernel returns a populated ``vapor_pressures_Pa``
            it replaces the equilibrium-result dict in place. For
            ThermoEngine-sourced species whose backend value agrees with
            the kernel diagnostic within parity tolerance, the Pa value
            still stays kernel-owned but the source tag is promoted to
            ``thermoengine`` so the report can prove the L5 activity path
            reached the evaporation surface without changing flux values.
            The activities dict is replaced too (the internal analytical path
            set both
            atomically and downstream code keys off the same source).
          - If the equilibrium result proves zero liquid fraction,
            no liquid surface exists.  Clear any backend vapor pressures
            and skip the kernel dispatch so the refractory rump is a
            physical zero, not a bulk-composition vapor source.
          - The kernel may return an empty dict legitimately (e.g. before
            the melt is seeded, or for an exotic feedstock with no known
            volatile species); leave the legacy result in that case so
            the existing zero-state behaviour is preserved.
          - If the kernel raises, propagate — silent fallback was
            explicitly forbidden by the goal spec.

        Published vapor and high-temperature diagnostics are cleared at
        entry so a failure cannot expose a prior call's result.
        """

        # This hour's evaluation has not consumed a transport pO2 yet.
        # Early exits (sub-400 K, frozen melt) leave that absence. A
        # previous hour's pressure must not survive them. The success
        # path below overwrites it with the pressure the dispatch used.
        remember_evaluated_transport_pO2(self, None)
        consumed_transport_pO2_bar: float | None = None
        self._last_vapor_pressure_diagnostic = {}
        self._last_vapor_pressures_source = {}
        self._last_high_t_melt_activity = {}
        backend_diagnostics = dict(
            getattr(self, '_last_backend_diagnostics', {}) or {}
        )
        backend_activity_sources = backend_diagnostics.pop(
            'activity_source_by_species', {}
        )
        self._last_backend_diagnostics = backend_diagnostics
        backend_vp = dict(getattr(result, 'vapor_pressures_Pa', {}) or {})

        def restore_retained_backend_activity_sources() -> None:
            if not isinstance(backend_activity_sources, Mapping):
                return
            retained_activity_sources = {
                str(species): dict(activity_source)
                for species, activity_source in backend_activity_sources.items()
                if (
                    str(species) in backend_vp
                    and isinstance(activity_source, Mapping)
                )
            }
            if retained_activity_sources:
                self._last_backend_diagnostics[
                    'activity_source_by_species'
                ] = retained_activity_sources

        T_C = float(self.melt.temperature_C)
        co2_diagnostic = getattr(self, '_headspace_co2_dissociation_diagnostic', {})
        if co2_diagnostic:
            for notice in co2_diagnostic['notices']:
                warning = f"{notice['code']}: T_gas={notice['temperature_K']:g} K; {notice['reason']}"
                if warning not in result.warnings:
                    result.warnings.append(warning)
        if T_C + 273.15 < 400:
            restore_retained_backend_activity_sources()
            self._last_vapor_pressures_source = dict(
                getattr(result, 'vapor_pressures_source', {}) or {}
            )
            if co2_diagnostic:
                self._last_vapor_pressure_diagnostic = {'co2_dissociation': dict(co2_diagnostic)}
            return

        backend_sources = dict(
            getattr(result, 'vapor_pressures_source', {}) or {}
        )
        raw_liquid_fraction = getattr(result, 'liquid_fraction', None)
        regime_diagnostic: dict[str, Any] = {}
        # H1 permits None only for vapor-only results with no phase
        # assemblage.  That is not proof of a no-liquid rump, so the
        # physical-zero branch is exact-zero only.
        if raw_liquid_fraction is not None:
            try:
                liquid_fraction = float(raw_liquid_fraction)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    'Authoritative VAPOR_PRESSURE liquid_fraction_invalid: '
                    f'{raw_liquid_fraction!r}'
                ) from exc
            if liquid_fraction_invalidity(liquid_fraction) is not None:
                raise RuntimeError(
                    'Authoritative VAPOR_PRESSURE liquid_fraction_invalid: '
                    f'{raw_liquid_fraction!r}'
                )
            if (
                melt_regime(
                    liquid_fraction=liquid_fraction,
                    epsilon=0.0,
                    diagnostic=regime_diagnostic,
                    diagnostic_site='core.vapor_pressure.no_liquid_phase',
                    legacy_predicate='liquid_fraction == 0.0',
                )
                == MeltRegime.FROZEN
            ):
                result.vapor_pressures_Pa = {}
                result.vapor_pressures_source = {}
                diagnostic = {
                    'status': 'ok',
                    'vapor_pressures_Pa': {},
                    'vapor_pressures_source': {},
                    'vapor_pressure_zero_reason': 'no_liquid_phase',
                    'liquid_fraction': 0.0,
                    'backend_vapor_pressures_source': dict(backend_sources),
                    'backend_vapor_pressures_Pa': dict(backend_vp),
                }
                if getattr(self, '_headspace_co2_dissociation_diagnostic', None):
                    diagnostic['co2_dissociation'] = dict(self._headspace_co2_dissociation_diagnostic)
                self._last_vapor_pressure_diagnostic = diagnostic
                return
        # F-B1: VAPOR_PRESSURE is read-only -- no commit_batch follows.
        # The shared dispatch uses the same current melt controls for initial
        # publication and a later carrier-local re-evaluation.
        dispatch_current = getattr(
            self, '_dispatch_vapor_pressure_kernel_at_current_state', None
        )
        dispatch_kwargs = {}
        if (
            not include_diagnostic_shadows
            and getattr(dispatch_current, '__func__', None)
            is PyrolysisSimulator._dispatch_vapor_pressure_kernel_at_current_state
        ):
            dispatch_kwargs['include_diagnostic_shadows'] = False
        if observation_pO2_bar is not None:
            dispatch_kwargs['observation_pO2_bar'] = observation_pO2_bar
        if callable(dispatch_current):
            kernel_result, consumed_transport_pO2_bar = dispatch_current(
                result, **dispatch_kwargs
            )
        else:
            kernel_result, consumed_transport_pO2_bar = (
                PyrolysisSimulator._dispatch_vapor_pressure_kernel_at_current_state(
                    self,
                    result,
                    **dispatch_kwargs,
                )
            )
        diagnostic = dict(kernel_result.diagnostic or {})
        kernel_warnings = getattr(kernel_result, 'warnings', ()) or ()

        diagnostic.update(regime_diagnostic)
        kernel_vp = diagnostic.get('vapor_pressures_Pa') or {}
        if kernel_vp:
            _publish_vapor_pressure_kernel_result(
                self,
                result,
                diagnostic,
                consumed_transport_pO2_bar=consumed_transport_pO2_bar,
                kernel_warnings=kernel_warnings,
                backend_vp=backend_vp,
                backend_sources=backend_sources,
            )
            return
        else:
            # Autoreview r8 P1 (2026-05-27, post-0.5.0): the prior code
            # silently kept the pre-kernel backend vapor-pressure
            # surface whenever the kernel returned no pressures --
            # treating ``status='unavailable'`` (the authoritative
            # VapoRock import succeeded but the adapter call yielded no
            # result) identically to ``status='ok'`` with no
            # evaporation expected. Under ``allow_fallback_vapor=False``
            # that is a silent downgrade: the run continues on
            # internal-analytical/AlphaMELTS pressures with no operator-visible
            # signal. Now we distinguish:
            #
            #   - status='ok' / empty kernel_vp: authoritative zero
            #     only when no carrier outcomes report unavailable prices.
            #   - status='unavailable' / 'failed' AND
            #     allow_fallback_vapor=False: raise loud so the
            #     operator sees the missing authoritative dispatch
            #     instead of inheriting silently.
            #   - status='unavailable' AND allow_fallback_vapor=True:
            #     keep backend with an explicit warning entry on the
            #     diagnostic (this is the documented fallback path).
            # Codex challenge pre-0.5.1 P1 (2026-05-27): malformed
            # status (None / "") must not authorise backend fallback.
            # The prior ``getattr(..., 'status', 'ok') or 'ok'`` form
            # treated missing OR empty status as success -- so any
            # provider that returned ``status=None`` (broken adapter)
            # or ``status=""`` (uninitialised) would silently appear
            # ``ok`` to the gate. Materialise the raw status first so
            # we can distinguish "missing/empty" from "ok".
            raw_status = getattr(kernel_result, 'status', None)
            if raw_status is None or str(raw_status).strip() == '':
                kernel_status = 'unknown'
            else:
                kernel_status = str(raw_status).strip().lower()
            # Autoreview pre-0.5.1 P1 (2026-05-27): the prior version only
            # caught {'unavailable', 'failed'}, but the VapoRock provider
            # also emits 'not_converged' and 'out_of_domain' (per
            # engines/vaporock/provider.py:211 the canonical kernel
            # status vocabulary is ``ok | not_converged | out_of_domain
            # | unavailable``). When kernel_vp is empty AND status is
            # ANY non-'ok' value, the run is silently downgrading to the
            # backend surface -- exactly what the r8 fix was meant to
            # prevent. Invert the check: anything non-'ok' (including
            # the new 'unknown' bucket for malformed status) with no
            # kernel pressures is a failure mode under
            # allow_fallback_vapor=False.
            if kernel_status == 'ok':
                result.vapor_pressures_Pa = {}
                result.vapor_pressures_source = {}
                diagnostic['vapor_pressures_Pa'] = {}
                diagnostic['vapor_pressures_source'] = {}
                from simulator.silent_zero import (
                    CATEGORY_PROVEN_ZERO,
                    CATEGORY_REFUSE,
                    ZeroBecause,
                    merge_notes_into_mapping,
                    record_on_host,
                )

                outcomes = diagnostic.get('provider_outcomes_by_species')
                if isinstance(outcomes, Mapping) and outcomes:
                    diagnostic.pop('vapor_pressure_zero_reason', None)
                    notes = [
                        record_on_host(
                            self,
                            ZeroBecause.REFUSED_UPSTREAM,
                            site='core.kernel_pressure_unavailable',
                            species=species,
                            field='vapor_pressures_Pa',
                            detail=(
                                outcome.get('reason')
                                if isinstance(outcome, Mapping) else None
                            ),
                            doctrine_category=CATEGORY_REFUSE,
                        )
                        for species, outcome in outcomes.items()
                    ]
                else:
                    diagnostic['vapor_pressure_zero_reason'] = 'kernel_ok_empty'
                    notes = [record_on_host(
                        self,
                        ZeroBecause.KERNEL_OK_EMPTY,
                        site='core.kernel_ok_empty',
                        field='vapor_pressures_Pa',
                        detail=(
                            'kernel_status=ok with empty pressures accepted as '
                            'authoritative zero (kernel_ok_empty); indistinguishable '
                            'from a computed empty without this typed note'
                        ),
                        doctrine_category=CATEGORY_PROVEN_ZERO,
                    )]
                merge_notes_into_mapping(diagnostic, notes)
            else:
                if not self._allow_fallback_vapor:
                    # Codex challenge pre-0.5.1 P2 (2026-05-27): keep the
                    # exception message bounded so operator logs stay
                    # readable. Surface the status + the diagnostic keys
                    # only; full diagnostic dict is on
                    # ``self._last_vapor_pressure_diagnostic`` for the
                    # caller that wants the full dump.
                    diagnostic_keys = sorted(diagnostic.keys())
                    raise RuntimeError(
                        f"Authoritative VAPOR_PRESSURE dispatch returned "
                        f"status={kernel_status!r} with no pressures and "
                        f"allow_fallback_vapor=False; refusing to silently "
                        f"continue on backend vapor pressures. Diagnostic "
                        f"keys: {diagnostic_keys!r}"
                    )
                fallback_warning = (
                    f"VAPOR_PRESSURE returned status={kernel_status!r}; "
                    f"falling back to backend vapor pressures under "
                    f"allow_fallback_vapor=True."
                )
                kernel_warnings = (
                    (*kernel_warnings, fallback_warning)
                    if not isinstance(kernel_warnings, str)
                    else (kernel_warnings, fallback_warning)
                )
                if backend_sources:
                    result.vapor_pressures_source = dict(backend_sources)
                diagnostic['vapor_pressures_source'] = dict(
                    getattr(result, 'vapor_pressures_source', {}) or {}
                )
                restore_retained_backend_activity_sources()
        _publish_vapor_pressure_kernel_result(
            self,
            result,
            diagnostic,
            consumed_transport_pO2_bar=consumed_transport_pO2_bar,
            kernel_warnings=kernel_warnings,
            backend_vp=backend_vp,
            backend_sources=backend_sources,
        )

    @staticmethod
    def _kernel_vapor_pressure_source(diagnostic: Mapping[str, Any]) -> str:
        provider = diagnostic.get('kernel_fallback_used')
        if provider == 'builtin-vapor-pressure':
            return 'builtin_fallback'
        sources = diagnostic.get('vapor_pressures_source')
        if isinstance(sources, Mapping):
            labels = {str(source) for source in sources.values() if source}
            if len(labels) == 1:
                return next(iter(labels))
        if 'vaporock_full_speciation_Pa' in diagnostic:
            return 'vaporock'
        return 'kernel_diagnostic'

    @staticmethod
    def _vapor_pressure_values_agree(left: Any, right: Any) -> bool:
        try:
            lhs = float(left)
            rhs = float(right)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(lhs) and math.isfinite(rhs)):
            return False
        tolerance = max(1e-9, 1e-9 * max(abs(lhs), abs(rhs)))
        return abs(lhs - rhs) <= tolerance

    def _backend_accepts_kwarg(self, name: str) -> bool:
        try:
            signature = inspect.signature(self.backend.equilibrate)
        except (TypeError, ValueError):
            return False
        return name in signature.parameters

    def _backend_allows_internal_analytical_fallback(self) -> bool:
        return (
            self.backend is None
            or isinstance(self.backend, InternalAnalyticalBackend)
        )

    def _disable_backend_after_failure(self) -> None:
        self._backend_failed = True
        if self.backend is not None and hasattr(self.backend, '_available'):
            setattr(self.backend, '_available', False)

    @staticmethod
    def _equilibrium_result_has_phase_species(result: Any) -> bool:
        for attr in ('phase_species_mol', 'phase_species_kg'):
            phase_species = getattr(result, attr, None)
            if not phase_species:
                continue
            for species in phase_species.values():
                if any(float(amount) > 0.0 for amount in dict(species).values()):
                    return True
        phase_masses = getattr(result, 'phase_masses_kg', None)
        if phase_masses and any(
            float(amount) > 0.0 for amount in dict(phase_masses).values()
        ):
            return True
        return False

    def _apply_stage0_carbon_reductant_reactions(
        self,
        feedstock: Mapping[str, Any],
        additives_kg: Dict[str, float],
    ) -> None:
        self._stage0_bakeout_reserved_carbon_kg = 0.0
        self._stage0_carbon_allocation_notices = []
        required_kg = max(0.0, float(
            self.inventory.carbon_reductant_required_kg))
        if required_kg <= 1e-12:
            return
        reaction_ids = self._stage0_carbon_cleanup_reaction_ids(feedstock)
        if not reaction_ids:
            raise AccountingError(
                'Stage 0 carbon cleanup requires explicit '
                'stage0_carbon_cleanup.reactions'
            )
        self._validate_stage0_carbon_reaction_order(reaction_ids)
        available_kg = max(0.0, float(additives_kg.get('C', 0.0)))
        if available_kg + 1e-12 < required_kg:
            raise AccountingError(
                f"Stage 0 carbon cleanup requires {required_kg:.6g} kg C; "
                f"only {available_kg:.6g} kg is available"
            )
        carbon_mol_remaining = required_kg / resolve_species_formula(
            'C', self.species_formula_registry).molar_mass_kg_per_mol()

        specs: list[dict] = []
        cation_sulfate_ran = False
        for reaction_id in reaction_ids:
            if reaction_id == 'sulfate_so3_to_so2_co':
                carbon_mol_remaining = self._apply_stage0_sulfate_carbon_reaction(
                    carbon_mol_remaining, specs)
            elif reaction_id == 'co2_boudouard_to_co':
                if not cation_sulfate_ran:
                    carbon_mol_remaining = (
                        self._apply_stage0_cation_sulfate_carbon_reactions(
                            feedstock, carbon_mol_remaining, specs))
                    cation_sulfate_ran = True
                if not self._has_stage0_co2_source(feedstock):
                    raise AccountingError(
                        'co2_boudouard_to_co requires a declared CO2 atmosphere '
                        'or stage0_carbon_cleanup.co2_source'
                    )
                carbon_mol_remaining = self._apply_stage0_boudouard_reaction(
                    carbon_mol_remaining, specs)
            else:
                raise AccountingError(
                    f'unsupported Stage 0 carbon cleanup reaction {reaction_id!r}'
                )
        if not cation_sulfate_ran:
            carbon_mol_remaining = (
                self._apply_stage0_cation_sulfate_carbon_reactions(
                    feedstock, carbon_mol_remaining, specs)
            )

        carbon_kg_remaining = carbon_mol_remaining * resolve_species_formula(
            'C', self.species_formula_registry).molar_mass_kg_per_mol()
        if carbon_kg_remaining > 1e-9:
            raise AccountingError(
                'Stage 0 carbon cleanup reactions do not consume required C: '
                f'{carbon_kg_remaining:.6g} kg remains'
            )

        claimed_kg = self._stage0_bakeout_reserved_carbon_kg + math.fsum(
            amounts.get('C', 0.0)
            for spec in specs
            for account, amounts, _origin in spec['debits']
            if account == 'process.reagent_inventory'
        )
        if claimed_kg > min(required_kg, available_kg) + 1e-12:
            raise AccountingError('Stage 0 carbon claims exceed the admitted C budget')
        self._stage0_carbon_cleanup_specs = specs

    @staticmethod
    def _validate_stage0_carbon_reaction_order(reaction_ids: list[str]) -> None:
        if (
            'sulfate_so3_to_so2_co' in reaction_ids
            and 'co2_boudouard_to_co' in reaction_ids
            and reaction_ids.index('co2_boudouard_to_co')
            < reaction_ids.index('sulfate_so3_to_so2_co')
        ):
            raise AccountingError(
                'stage0_carbon_cleanup.reactions must run '
                'sulfate_so3_to_so2_co before co2_boudouard_to_co'
            )

    @staticmethod
    def _has_stage0_co2_source(feedstock: Mapping[str, Any]) -> bool:
        cleanup = feedstock.get('stage0_carbon_cleanup') or {}
        if isinstance(cleanup, Mapping) and cleanup.get('co2_source'):
            return True
        environment = feedstock.get('environment') or {}
        atmosphere = str(feedstock.get('atmosphere') or '')
        if isinstance(environment, Mapping):
            atmosphere = str(environment.get('atmosphere') or atmosphere)
        return 'co2' in atmosphere.lower()

    @classmethod
    def _stage0_carbon_cleanup_reaction_ids(
        cls, feedstock: Mapping[str, Any]
    ) -> list[str]:
        cleanup = feedstock.get('stage0_carbon_cleanup') or {}
        if not isinstance(cleanup, Mapping):
            raise ValueError('stage0_carbon_cleanup must be a mapping')
        raw_reactions = cleanup.get('reactions') or []
        if not isinstance(raw_reactions, (list, tuple)):
            raise ValueError('stage0_carbon_cleanup.reactions must be a list')
        reactions: list[str] = []
        for item in raw_reactions:
            if isinstance(item, Mapping):
                reaction_id = str(item.get('id', '')).strip()
            else:
                reaction_id = str(item).strip()
            if reaction_id:
                reactions.append(reaction_id)
        return reactions

    def _apply_stage0_sulfate_carbon_reaction(
        self, carbon_mol_remaining: float, specs: list[dict]
    ) -> float:
        if carbon_mol_remaining <= 1e-12:
            return 0.0
        so3_kg = max(0.0, float(self.inventory.salt_phase_kg.get('SO3', 0.0)))
        if so3_kg <= 1e-12:
            return carbon_mol_remaining

        molar = {
            species: resolve_species_formula(
                species, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for species in ('C', 'SO3', 'SO2', 'CO')
        }
        extent_mol = min(carbon_mol_remaining, so3_kg / molar['SO3'])
        if extent_mol <= 1e-12:
            return carbon_mol_remaining

        so3_consumed_kg = extent_mol * molar['SO3']
        c_consumed_kg = extent_mol * molar['C']
        products_kg = {
            'SO2': extent_mol * molar['SO2'],
            'CO': extent_mol * molar['CO'],
        }
        self._decrease_inventory_species(
            self.inventory.salt_phase_kg, 'SO3', so3_consumed_kg)
        self._decrease_inventory_species(
            self.inventory.stage0_products_kg, 'SO3', so3_consumed_kg)
        self._merge_masses(self.inventory.gas_volatiles_kg, products_kg)
        self._merge_masses(self.inventory.stage0_products_kg, products_kg)
        specs.append({
            'name': 'stage0_sulfate_carbon_cleanup',
            'debits': (
                (
                    'process.stage0_salt_feed',
                    {'SO3': so3_consumed_kg},
                    'feedstock',
                ),
                ('process.reagent_inventory', {'C': c_consumed_kg}, 'reagent'),
            ),
            'products_kg': products_kg,
        })
        return carbon_mol_remaining - extent_mol

    def _reserve_stage0_bakeout_sulfate_carbon(
        self,
        species: str,
        extent_mol: float,
        c_per_mol: float,
        molar_c_kg: float,
        carbon_mol_remaining: float,
    ) -> tuple[bool, float]:
        """Hold the carbon a Ca/Mg sulfate cleanup would have consumed.

        The host stays in ``cation_sulfate_feed_kg`` and is seeded onto
        ``process.stage0_salt_feed``. Decrementing the carbon counter keeps
        FeSO4 and later reactions on the same remaining-carbon footing.
        The reserved mass stays in the reagent reservoir; it is not emitted
        as SO2, CO, oxide, or sulfide.
        """
        from simulator.subsolidus_bakeout import BAKEOUT_SULFATE_HOSTS

        if species not in BAKEOUT_SULFATE_HOSTS:
            return False, carbon_mol_remaining
        carbon_mol = min(
            max(0.0, carbon_mol_remaining),
            max(0.0, float(extent_mol) * float(c_per_mol)),
        )
        self._stage0_bakeout_reserved_carbon_kg = (
            float(getattr(self, '_stage0_bakeout_reserved_carbon_kg', 0.0))
            + carbon_mol * float(molar_c_kg)
        )
        return True, carbon_mol_remaining - carbon_mol

    def _stage0_cation_sulfate_allocation_order(
        self,
        cation_feed: Mapping[str, float],
        *,
        to_sulfide: bool,
        carbon_mol_remaining: float,
    ) -> list[str]:
        """Greedy carbon order: most negative dG per mol C, then species name.

        Dict insertion follows ``_processable_stage0_components``, which is
        a set, so insertion order is hash-seed dependent. Competing sulfates
        share one carbon budget and must not.
        """
        active = [
            (str(species), float(feed_kg))
            for species, feed_kg in cation_feed.items()
            if float(feed_kg) > 1e-12
        ]
        if len(active) <= 1:
            return [species for species, _feed_kg in active]

        from engines.builtin.foulant_disposition import (
            FoulantCarbonRankingRefusal,
            foulant_dg_kJ_per_mol_carbon,
        )

        temp_range = getattr(
            getattr(self, 'inventory', None), 'stage0_temp_range_C', None
        )
        if not isinstance(temp_range, (tuple, list)) or len(temp_range) != 2:
            raise AccountingError(
                'stage0 cation-sulfate carbon ranking requires '
                'stage0_temp_range_C'
            )
        try:
            final_c = float(temp_range[1])
        except (TypeError, ValueError) as exc:
            raise AccountingError(
                'stage0_temp_range_C final temperature must be a number'
            ) from exc
        if not math.isfinite(final_c):
            raise AccountingError(
                'stage0_temp_range_C final temperature must be finite'
            )
        temperature_K = final_c + 273.15
        registry = self._load_foulant_registry_cached()
        stoich_table = (
            STAGE0_CATION_SULFATE_SULFIDE_STOICH
            if to_sulfide
            else STAGE0_CATION_SULFATE_OXIDE_STOICH
        )
        claims: list[dict] = []
        refused: list[dict] = []
        carbon_mol_demand = 0.0
        for species, feed_kg in active:
            stoich = stoich_table.get(species)
            if stoich is None:
                kind = 'sulfide' if to_sulfide else 'oxide'
                raise AccountingError(
                    f'unsupported cation-sulfate {kind} stoich for {species!r}'
                )
            feed_coeff = float(stoich['feed'])
            if feed_coeff <= 0.0:
                raise AccountingError(
                    f'cation-sulfate stoich feed for {species!r} must be positive'
                )
            c_per_mol = float(stoich['C']) / feed_coeff
            feed_mol = feed_kg / resolve_species_formula(
                species, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            carbon_mol_demand += feed_mol * c_per_mol
            entry = registry.carriers.get(species)
            pointer = None if entry is None else entry.thermo.get('dG_row')
            dg_key = str(pointer).split('.', 1)[-1] if pointer else ''
            dg_row = registry.foulant_dG.get(dg_key) if dg_key else None
            if dg_row is None:
                raise AccountingError(
                    f'cation sulfate {species!r} has no foulant dG row '
                    'for carbon ranking'
                )
            reaction = str(dg_row.get('reaction') or '')
            # Sulfide cleanup is not the oxide-decomposition table. Dividing
            # that thermal dG by the sulfide carbon demand is not a ranking
            # input, even when the oxygen couple happens to be false.
            if to_sulfide:
                refused.append({
                    'species': species,
                    'basis': dg_key,
                    'reaction': reaction,
                    'detail': (
                        'sulfide cleanup has no reaction-specific dG; '
                        'the oxide decomposition table is a different reaction'
                    ),
                })
                continue
            try:
                dg_per_mol_c, confidence, oxygen_couple = (
                    foulant_dg_kJ_per_mol_carbon(
                        dg_row,
                        temperature_K,
                        species=species,
                        carbon_per_mol_feed=c_per_mol,
                    )
                )
            except FoulantCarbonRankingRefusal as exc:
                refused.append({
                    'species': species,
                    'basis': dg_key,
                    'reaction': exc.reaction,
                    'detail': exc.detail,
                })
                continue
            except (KeyError, ValueError) as exc:
                raise AccountingError(
                    f'cation sulfate {species!r} has no usable foulant '
                    f'dG per mol C: {exc}'
                ) from exc
            claims.append({
                'species': species,
                'dG_kJ_per_mol_C': dg_per_mol_c,
                'confidence': confidence,
                'basis': dg_key,
                'oxygen_couple': oxygen_couple,
                'carbon_mol_demand': feed_mol * c_per_mol,
            })
        rationed = carbon_mol_demand > float(carbon_mol_remaining) + 1e-9
        if refused:
            if rationed:
                self._stage0_carbon_allocation_notices = [{
                    'reason': 'stage0_cation_sulfate_carbon_ranking_refused',
                    'temperature_K': temperature_K,
                    'refused': refused,
                    'carbon_mol_demand': carbon_mol_demand,
                    'carbon_mol_supplied': float(carbon_mol_remaining),
                    'rationed': True,
                }]
                details = '; '.join(
                    f"{item['species']}: {item['detail']}" for item in refused
                )
                raise AccountingError(
                    'stage-0 cation-sulfate carbon ranking refused: '
                    f'{details}'
                )
            # Carbon covers every stoichiometric claim, so the missing
            # ranking input cannot change an extent. Do not sort on it.
            return sorted(species for species, _feed_kg in active)
        claims.sort(key=lambda claim: (
            float(claim['dG_kJ_per_mol_C']),
            str(claim['species']),
        ))
        out_of_domain_species = [
            str(claim['species'])
            for claim in claims
            if claim['confidence'] == 'out_of_domain'
        ]
        self._stage0_carbon_allocation_notices = [{
            'reason': 'stage0_cation_sulfate_carbon_ranked_by_dg',
            'temperature_K': temperature_K,
            'order': [str(claim['species']) for claim in claims],
            'claims': claims,
            'carbon_mol_demand': carbon_mol_demand,
            'carbon_mol_supplied': float(carbon_mol_remaining),
            'rationed': rationed,
            'out_of_domain': bool(out_of_domain_species),
            'out_of_domain_species': out_of_domain_species,
        }]
        return [str(claim['species']) for claim in claims]

    def _apply_stage0_cation_sulfate_carbon_reactions(
        self,
        feedstock: Mapping[str, Any],
        carbon_mol_remaining: float,
        specs: list[dict],
    ) -> float:
        self._stage0_carbon_allocation_notices = []
        if carbon_mol_remaining <= 1e-12:
            return 0.0
        cleanup = feedstock.get('stage0_carbon_cleanup') or {}
        if not isinstance(cleanup, Mapping):
            return carbon_mol_remaining
        product_mode = str(
            cleanup.get('cation_sulfate_product', 'oxide')
        ).lower()
        to_sulfide = product_mode == 'sulfide'
        cation_feed = {
            species: kg for species, kg in self.inventory.cation_sulfate_feed_kg.items()
            if kg > 1e-12
        }
        if not cation_feed:
            return carbon_mol_remaining

        molar_species = {'C', 'SO2', 'CO'}
        molar_species.update(STAGE0_CATION_SULFATE_OXIDE_PRODUCTS.values())
        molar_species.update(STAGE0_CATION_SULFATE_SULFIDE_PRODUCTS.values())
        molar = {
            species: resolve_species_formula(
                species, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for species in molar_species
        }
        # One sulfate has no competitor, so feed order cannot change the extent.
        active = [
            species
            for species, feed_kg in cation_feed.items()
            if float(feed_kg) > 1e-12
        ]
        if len(active) > 1:
            species_order = self._stage0_cation_sulfate_allocation_order(
                cation_feed,
                to_sulfide=to_sulfide,
                carbon_mol_remaining=carbon_mol_remaining,
            )
        else:
            species_order = active
        for species in species_order:
            feed_kg = float(cation_feed.get(species, 0.0))
            if feed_kg <= 1e-12:
                continue
            feed_formula = resolve_species_formula(
                species, self.species_formula_registry)
            feed_mol = feed_kg / feed_formula.molar_mass_kg_per_mol()
            if feed_mol <= 1e-12:
                continue
            products = (
                STAGE0_CATION_SULFATE_SULFIDE_PRODUCTS if to_sulfide
                else STAGE0_CATION_SULFATE_OXIDE_PRODUCTS
            )
            stoich_table = (
                STAGE0_CATION_SULFATE_SULFIDE_STOICH if to_sulfide
                else STAGE0_CATION_SULFATE_OXIDE_STOICH
            )
            product_species = products.get(species)
            stoich = stoich_table.get(species)
            mode = 'sulfide' if to_sulfide else 'oxide'
            if product_species is None:
                raise AccountingError(
                    f'unsupported cation-sulfate {mode} product for {species!r}'
                )
            if stoich is None:
                raise AccountingError(
                    f'unsupported cation-sulfate {mode} stoich for {species!r}'
                )
            feed_coeff = stoich['feed']
            c_per_mol = stoich['C'] / feed_coeff
            co_per_mol = stoich['CO'] / feed_coeff
            extent_mol = min(carbon_mol_remaining / c_per_mol, feed_mol)
            if extent_mol <= 1e-12:
                continue
            reserved, carbon_mol_remaining = (
                self._reserve_stage0_bakeout_sulfate_carbon(
                    species, extent_mol, c_per_mol, molar['C'],
                    carbon_mol_remaining,
                )
            )
            if reserved:
                continue
            c_consumed_kg = extent_mol * c_per_mol * molar['C']
            products_kg = {'CO': co_per_mol * extent_mol * molar['CO']}
            product_kg = {
                product_species: stoich[mode] / feed_coeff * extent_mol * molar[product_species],
            }
            if to_sulfide:
                sulfide_products_kg = product_kg
                oxide_products_kg: Dict[str, float] = {}
            else:
                products_kg = {
                    'SO2': stoich['SO2'] / feed_coeff * extent_mol * molar['SO2'],
                    **products_kg,
                }
                oxide_products_kg = product_kg
                sulfide_products_kg = {}

            consumed_kg = extent_mol * feed_formula.molar_mass_kg_per_mol()
            self._decrease_inventory_species(
                self.inventory.cation_sulfate_feed_kg, species, consumed_kg)
            self._merge_masses(self.inventory.gas_volatiles_kg, products_kg)
            self._merge_masses(self.inventory.stage0_products_kg, products_kg)
            self._merge_masses(
                self.inventory.melt_oxide_kg, oxide_products_kg)
            self._merge_masses(
                self.inventory.sulfide_matte_kg, sulfide_products_kg)
            specs.append({
                'name': 'stage0_cation_sulfate_carbon_cleanup',
                'debits': (
                    (
                        'process.stage0_salt_feed',
                        {species: consumed_kg},
                        'feedstock',
                    ),
                    ('process.reagent_inventory', {
                        'C': c_consumed_kg}, 'reagent'),
                ),
                'products_kg': products_kg,
                'oxide_products_kg': oxide_products_kg,
                'sulfide_products_kg': sulfide_products_kg,
            })
            carbon_mol_remaining -= extent_mol * c_per_mol
        return carbon_mol_remaining

    def _apply_stage0_boudouard_reaction(
        self, carbon_mol_remaining: float, specs: list[dict]
    ) -> float:
        if carbon_mol_remaining <= 1e-12:
            return 0.0
        molar = {
            species: resolve_species_formula(
                species, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for species in ('C', 'CO2', 'CO')
        }
        c_consumed_kg = carbon_mol_remaining * molar['C']
        co2_input_kg = carbon_mol_remaining * molar['CO2']
        products_kg = {'CO': 2.0 * carbon_mol_remaining * molar['CO']}
        self.inventory.stage0_external_inputs_kg['CO2'] = (
            self.inventory.stage0_external_inputs_kg.get('CO2', 0.0)
            + co2_input_kg
        )
        self._merge_masses(self.inventory.gas_volatiles_kg, products_kg)
        self._merge_masses(self.inventory.stage0_products_kg, products_kg)
        specs.append({
            'name': 'stage0_boudouard_carbon_cleanup',
            'debits': (
                ('process.reagent_inventory', {'C': c_consumed_kg}, 'reagent'),
                (
                    'reservoir.stage0_process_gas',
                    {'CO2': co2_input_kg},
                    'reagent',
                ),
            ),
            'products_kg': products_kg,
        })
        return 0.0

    def _apply_stage0_perchlorate_reactions(
        self,
        feedstock: Mapping[str, Any],
    ) -> None:
        cleanup = feedstock.get('stage0_perchlorate_cleanup') or {}
        if not cleanup:
            return
        if not isinstance(cleanup, Mapping):
            raise ValueError('stage0_perchlorate_cleanup must be a mapping')
        raw_reactions = cleanup.get('reactions') or []
        if not isinstance(raw_reactions, (list, tuple)):
            raise ValueError('stage0_perchlorate_cleanup.reactions must be a list')
        reactions = [str(item.get('id', '') if isinstance(item, Mapping) else item)
                     for item in raw_reactions]
        supported_reactions = {'perchlorate_to_chloride_o2'}
        for reaction_id in reactions:
            if reaction_id not in supported_reactions:
                raise AccountingError(
                    f"stage0_perchlorate_cleanup.reactions contains "
                    f"unsupported reaction {reaction_id!r}"
                )
        if 'perchlorate_to_chloride_o2' not in reactions:
            raise AccountingError(
                'stage0_perchlorate_cleanup.reactions must include '
                'perchlorate_to_chloride_o2'
            )
        clo4_kg = max(0.0, float(self.inventory.salt_phase_kg.get('ClO4', 0.0)))
        if clo4_kg <= 1e-12:
            return

        molar = {
            species: resolve_species_formula(
                species, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for species in ('ClO4', 'Cl', 'O2')
        }
        extent_mol = clo4_kg / molar['ClO4']
        salt_products_kg = {'Cl': extent_mol * molar['Cl']}
        oxygen_products_kg = {'O2': 2.0 * extent_mol * molar['O2']}
        self._decrease_inventory_species(
            self.inventory.salt_phase_kg, 'ClO4', clo4_kg)
        self._decrease_inventory_species(
            self.inventory.stage0_products_kg, 'ClO4', clo4_kg)
        self._merge_masses(
            self.inventory.chloride_salt_phase_kg, salt_products_kg)
        self._merge_masses(self.inventory.stage0_products_kg, salt_products_kg)
        specs = [{
            'name': 'stage0_perchlorate_cleanup',
            'debits': (
                ('process.stage0_perchlorate_feed', {'ClO4': clo4_kg}),
            ),
            'salt_products_kg': salt_products_kg,
            'oxygen_products_kg': oxygen_products_kg,
        }]
        self._stage0_perchlorate_cleanup_specs = specs

    @staticmethod
    def _decrease_inventory_species(
        values: Dict[str, float], species: str, kg: float
    ) -> None:
        remaining = float(values.get(species, 0.0)) - float(kg)
        if remaining < -1e-8:
            raise AccountingError(
                f'Stage 0 reaction consumes more {species} than available'
            )
        if remaining > 1e-12:
            values[species] = remaining
        else:
            values.pop(species, None)

    def _build_process_inventory(
        self,
        feedstock: Mapping[str, Any],
        mass_kg: float,
        *,
        feedstock_key: str | None = None,
    ) -> ProcessInventory:
        """Build raw, Stage 0, and cleaned melt inventories for a batch."""
        comp = feedstock.get('composition_wt_pct', {}) or {}
        raw = self._component_masses_from_wt_pct(comp, mass_kg)
        metallic_fe_wt_pct = fe_metal(feedstock)
        if metallic_fe_wt_pct is not None and metallic_fe_wt_pct > 0.0:
            raw['Fe'] = raw.get('Fe', 0.0) + mass_kg * metallic_fe_wt_pct / 100.0
        declared_stage0_buckets = self._declared_stage0_product_buckets(
            feedstock, mass_kg)

        for section_name in ('non_oxide_components', 'bulk_additions'):
            extra = self._component_masses_from_named_section(
                feedstock.get(section_name, {}) or {}, mass_kg)
            self._merge_masses(raw, extra)
        structural = self._component_masses_from_named_section(
            feedstock.get('structural_water', {}) or {}, mass_kg)
        self._merge_masses(raw, structural)
        normalize_component_masses_kg(raw, mass_kg)
        inert_melt = self._inert_trace_component_masses(feedstock, raw)
        self._validate_stage0_unmodeled_nitrate_components(
            raw,
            allowed_bare_elemental_traces=set(inert_melt),
        )
        unbacked_declared_kg = self._unbacked_declared_stage0_products_kg(
            declared_stage0_buckets, raw)
        if unbacked_declared_kg > 1e-9:
            raise ValueError(
                'declared Stage 0 products require raw source mass or '
                f'explicit accounting credit: {unbacked_declared_kg:.6g} kg'
            )

        profile = 'bulk_preservation'
        cleaned_melt_source = 'composition_wt_pct'
        stage0_temp_range = STAGE0_DEFAULT_TEMP_RANGE_C
        carbon_reductant_kg = 0.0

        if feedstock.get('anhydrous_silicate_after_degassing'):
            if not self._uses_carbonaceous_degas_cleanup(feedstock):
                raise ValueError(
                    "anhydrous_silicate_after_degassing requires explicit "
                    "stage0_profile: carbonaceous_degas_cleanup"
                )
            profile = 'carbonaceous_degas_cleanup'
            cleaned_melt_source = 'anhydrous_silicate_after_degassing'
            stage0_temp_range = self._stage0_temp_range_from_feedstock(
                feedstock,
                default=STAGE0_CARBON_CLEANUP_TEMP_RANGE_C,
                require_explicit=True,
            )
            processed_components = self._processable_stage0_components(raw)
            buckets = self._classify_stage0_components(
                self._subset_masses(raw, processed_components))
            cleaned_mass_kg = max(
                0.0,
                mass_kg
                - self._bucket_mass(buckets)
                - sum(
                    self._residual_components_after_stage0(
                        raw, processed_components).values()),
            )
            melt = self._melt_from_anhydrous_silicate(
                feedstock, mass_kg, raw=raw, cleaned_mass_kg=cleaned_mass_kg)
        else:
            melt = self._melt_from_raw_inventory(raw)
            processed_components = set()
            buckets = self._empty_stage0_buckets()
            if self._uses_mars_carbon_cleanup(feedstock):
                profile = 'mars_carbon_cleanup'
                stage0_temp_range = self._stage0_temp_range_from_feedstock(
                    feedstock,
                    default=STAGE0_CARBON_CLEANUP_TEMP_RANGE_C,
                    require_explicit=False,
                )
                processed_components = self._processable_stage0_components(raw)
                buckets = self._classify_stage0_components(
                    self._subset_masses(raw, processed_components))
                carbon_reductant_kg = self._carbon_reductant_required_kg(
                    feedstock, mass_kg)
            else:
                non_oxide = {
                    component: kg
                    for component, kg in raw.items()
                    if component not in OXIDE_SPECIES and kg > 0.0
                }
                buckets = self._classify_stage0_components(non_oxide)
                processed_components = self._processable_stage0_components(raw)

        processed_components.update(inert_melt)

        formula_species = set(raw)
        formula_species.update(self._bucket_species(buckets))
        formula_species.update(self._bucket_species(declared_stage0_buckets))
        self._validate_required_feedstock_formulas(feedstock, formula_species)
        foulant_carrier_snapshot = self._snapshot_stage0_foulant_carriers(
            buckets)
        stage0_external_inputs = self._apply_stage0_offgas_chemistry(
            feedstock, buckets)
        carbonate_specs: list[dict] = []
        self._decompose_stage0_carbonates(
            feedstock, buckets, melt, carbonate_specs, stage0_temp_range)
        self._stage0_carbonate_decomposition_specs = carbonate_specs

        residual = self._residual_components_after_stage0(
            raw, processed_components)
        self._merge_masses(
            residual,
            self._unsupported_cleaned_melt_components(
                feedstock, cleaned_melt_source, mass_kg))
        # Solid char parked by _apply_stage0_offgas_chemistry so inventory
        # mass closes; ledger credits process.solid_char_carbon via the
        # complete_oxidation transition (seed strips C from raw_feedstock).
        solid_char_park = dict(buckets.pop('_solid_char_carbon', {}) or {})
        if solid_char_park:
            self._merge_masses(residual, solid_char_park)
        organic_tar_park = dict(buckets.pop('_organic_tar', {}) or {})
        if organic_tar_park:
            self._merge_masses(residual, organic_tar_park)
        stage0_mass_balance_delta_kg = self._add_stage0_balance_residue(
            residual,
            mass_kg,
            melt,
            buckets,
            inert_melt=inert_melt,
            unbacked_declared_stage0_products_kg=unbacked_declared_kg,
            stage0_external_inputs_kg=sum(stage0_external_inputs.values()),
        )

        stage0_products = self._stage0_products_from_buckets(buckets)
        self._emit_stage0_foulant_diagnostics(
            feedstock,
            foulant_carrier_snapshot,
            melt,
            feedstock_key=feedstock_key,
        )

        return ProcessInventory(
            raw_components_kg=raw,
            melt_oxide_kg=melt,
            inert_melt_components_kg=inert_melt,
            residual_components_kg=residual,
            stage0_products_kg=stage0_products,
            gas_volatiles_kg=buckets['gas_volatiles'],
            salt_phase_kg=buckets['salt_phase'],
            chloride_salt_phase_kg=buckets['chloride_salt_phase'],
            cation_sulfate_feed_kg=buckets['cation_sulfate_feed'],
            sulfide_matte_kg=buckets['sulfide_matte'],
            metal_alloy_kg=buckets['metal_alloy'],
            terminal_slag_components_kg=buckets['terminal_slag'],
            stage0_external_inputs_kg=stage0_external_inputs,
            stage0_profile=profile,
            cleaned_melt_source=cleaned_melt_source,
            stage0_temp_range_C=stage0_temp_range,
            carbon_reductant_required_kg=carbon_reductant_kg,
            stage0_mass_balance_delta_kg=stage0_mass_balance_delta_kg,
        )

    @classmethod
    def _validate_feedstock_composition_declarations(
        cls, feedstock: Mapping[str, Any]
    ) -> None:
        sections = (
            ('composition_wt_pct', feedstock.get('composition_wt_pct', {}) or {}),
            (
                'non_oxide_components',
                feedstock.get('non_oxide_components', {}) or {},
            ),
            ('bulk_additions', feedstock.get('bulk_additions', {}) or {}),
            ('structural_water', feedstock.get('structural_water', {}) or {}),
        )
        stage0 = feedstock.get('anhydrous_silicate_after_degassing') or {}
        if stage0:
            if not isinstance(stage0, Mapping):
                raise ValueError(
                    'anhydrous_silicate_after_degassing must be a mapping'
                )
            sections += (
                (
                    'anhydrous_silicate_after_degassing.composition_wt_pct',
                    stage0.get('composition_wt_pct', {}) or {},
                ),
            )
        for section_name, values in sections:
            if not isinstance(values, Mapping):
                raise ValueError(f'{section_name} must be a mapping')
            for component, raw_value in values.items():
                cls._declared_nonnegative_number(
                    raw_value, f'{section_name}.{component}')

    @classmethod
    def _validate_stage0_preload_declarations(
        cls,
        feedstock: Mapping[str, Any],
        batch_mass_kg: float,
        additives_kg: Mapping[str, float],
    ) -> None:
        if feedstock.get('anhydrous_silicate_after_degassing'):
            if not cls._uses_carbonaceous_degas_cleanup(feedstock):
                raise ValueError(
                    "anhydrous_silicate_after_degassing requires explicit "
                    "stage0_profile: carbonaceous_degas_cleanup"
                )
            cls._stage0_temp_range_from_feedstock(
                feedstock,
                default=STAGE0_CARBON_CLEANUP_TEMP_RANGE_C,
                require_explicit=True,
            )

        if not cls._uses_mars_carbon_cleanup(feedstock):
            cls._validate_stage0_perchlorate_declarations(feedstock)
            return

        cls._stage0_temp_range_from_feedstock(
            feedstock,
            default=STAGE0_CARBON_CLEANUP_TEMP_RANGE_C,
            require_explicit=False,
        )
        required_kg = cls._carbon_reductant_required_kg(
            feedstock, batch_mass_kg)
        available_c_kg = float(additives_kg.get('C', 0.0))
        if required_kg > 1e-12 and available_c_kg + 1e-12 < required_kg:
            raise AccountingError(
                f"{feedstock.get('label', 'feedstock')} requires "
                f"{required_kg:.6g} kg C reductant for Stage 0 "
                "carbon cleanup; supply additives_kg={'C': ...}"
            )
        if required_kg > 1e-12:
            cls._validate_stage0_carbon_cleanup_declarations(feedstock)
        cls._validate_stage0_perchlorate_declarations(feedstock)

    @classmethod
    def _validate_stage0_carbon_cleanup_declarations(
        cls, feedstock: Mapping[str, Any]
    ) -> None:
        reaction_ids = cls._stage0_carbon_cleanup_reaction_ids(feedstock)
        if not reaction_ids:
            raise AccountingError(
                'Stage 0 carbon cleanup requires explicit '
                'stage0_carbon_cleanup.reactions'
            )
        cls._validate_stage0_carbon_reaction_order(reaction_ids)
        supported = {'sulfate_so3_to_so2_co', 'co2_boudouard_to_co'}
        for reaction_id in reaction_ids:
            if reaction_id not in supported:
                raise AccountingError(
                    f'unsupported Stage 0 carbon cleanup reaction {reaction_id!r}'
                )
        if (
            'co2_boudouard_to_co' in reaction_ids
            and not cls._has_stage0_co2_source(feedstock)
        ):
            raise AccountingError(
                'co2_boudouard_to_co requires a declared CO2 atmosphere '
                'or stage0_carbon_cleanup.co2_source'
            )

    @staticmethod
    def _validate_stage0_perchlorate_declarations(
        feedstock: Mapping[str, Any]
    ) -> None:
        cleanup = feedstock.get('stage0_perchlorate_cleanup') or {}
        if not cleanup:
            return
        if not isinstance(cleanup, Mapping):
            raise ValueError('stage0_perchlorate_cleanup must be a mapping')
        raw_reactions = cleanup.get('reactions') or []
        if not isinstance(raw_reactions, (list, tuple)):
            raise ValueError('stage0_perchlorate_cleanup.reactions must be a list')
        reactions = [
            str(item.get('id', '') if isinstance(item, Mapping) else item)
            for item in raw_reactions
        ]
        supported_reactions = {'perchlorate_to_chloride_o2'}
        for reaction_id in reactions:
            if reaction_id not in supported_reactions:
                raise AccountingError(
                    f"stage0_perchlorate_cleanup.reactions contains "
                    f"unsupported reaction {reaction_id!r}"
                )
        if 'perchlorate_to_chloride_o2' not in reactions:
            raise AccountingError(
                'stage0_perchlorate_cleanup.reactions must include '
                'perchlorate_to_chloride_o2'
            )

    @staticmethod
    def _bucket_species(
        buckets: Mapping[str, Mapping[str, float]]
    ) -> set[str]:
        return {
            species
            for bucket in buckets.values()
            for species, kg in bucket.items()
            if kg > 0.0
        }

    def _validate_required_feedstock_formulas(
        self, feedstock: Mapping[str, Any], species_names: set[str]
    ) -> None:
        entries = self._feedstock_formula_entries(feedstock)
        for species, entry in entries.items():
            if 'offgas_mode' in entry:
                self._validate_stage0_formula_metadata(
                    species, entry, feedstock=feedstock)
        for species in sorted(species_names):
            base_formula = self._base_species_formula_registry.get(species)
            requires_local_metadata = (
                self._normalized_component_key(species)
                in STRICT_STAGE0_FORMULA_COMPONENTS
            ) or bool(getattr(base_formula, 'requires_feedstock_metadata', False))
            if not requires_local_metadata:
                continue
            if species not in entries:
                raise ValueError(
                    f"{feedstock.get('label', 'feedstock')} uses mixed "
                    f"species {species!r}; declare "
                    f"stage0_formula_inventory.{species} with explicit "
                    "formula/template_formula and furnace offgas metadata"
                )
            self._validate_stage0_formula_metadata(
                species, entries[species], feedstock=feedstock)

    @classmethod
    def _validate_stage0_formula_metadata(
        cls,
        species: str,
        entry: Mapping[str, Any],
        *,
        feedstock: Mapping[str, Any] | None = None,
    ) -> None:
        legacy_template_keys = [
            key for key in ('template', 'generic_formula') if key in entry
        ]
        if legacy_template_keys:
            raise ValueError(
                f'stage0_formula_inventory.{species} must use '
                'template_formula instead of '
                + ', '.join(sorted(legacy_template_keys))
            )
        has_formula = any(
            key in entry
            for key in (
                'template_formula',
                'atoms',
                'elements',
                'formula',
                'atom_mass_fractions',
                'element_mass_fractions',
            )
        )
        if not has_formula:
            raise ValueError(
                f'stage0_formula_inventory.{species} must declare a formula '
                'or template_formula'
            )
        for key in ('decomposition_temp_range_C', 'final_temp_C',
                    'cap_kg_per_tonne', 'offgas_mode', 'source'):
            if key not in entry:
                raise ValueError(
                    f'stage0_formula_inventory.{species}.{key} is required')
        _temp_start, temp_final = cls._validate_temp_range(
            f'stage0_formula_inventory.{species}.decomposition_temp_range_C',
            entry['decomposition_temp_range_C'],
        )
        final_temp = float(entry['final_temp_C'])
        if not math.isfinite(final_temp) or final_temp < temp_final:
            raise ValueError(
                f'stage0_formula_inventory.{species}.final_temp_C must be '
                'finite and not below the decomposition range'
            )
        if feedstock and 'stage0_temp_range_C' in feedstock:
            stage_start, stage_final = cls._validate_temp_range(
                'stage0_temp_range_C',
                feedstock['stage0_temp_range_C'],
            )
            if _temp_start < stage_start - 1e-9 or temp_final > stage_final + 1e-9:
                raise ValueError(
                    f'stage0_formula_inventory.{species}.'
                    'decomposition_temp_range_C must be within stage0_temp_range_C'
                )
            if final_temp > stage_final + 1e-9:
                raise ValueError(
                    f'stage0_formula_inventory.{species}.final_temp_C must not '
                    'exceed stage0_temp_range_C final temperature'
                )
        cap = entry['cap_kg_per_tonne']
        cap_values = cap if isinstance(cap, (list, tuple)) else [cap]
        if not cap_values:
            raise ValueError(
                f'stage0_formula_inventory.{species}.cap_kg_per_tonne is empty'
            )
        for value in cap_values:
            number = float(value)
            if not math.isfinite(number) or number <= 0.0:
                raise ValueError(
                    f'stage0_formula_inventory.{species}.cap_kg_per_tonne '
                    'must be positive'
                )
        offgas_mode = str(entry['offgas_mode']).lower()
        if offgas_mode not in {'complete_oxidation', 'oxidized',
                               'native_mixture', 'vacuum_pyrolysis'}:
            raise ValueError(
                f'stage0_formula_inventory.{species}.offgas_mode is unknown'
            )
        needs_oxygen_source = offgas_mode in {'complete_oxidation', 'oxidized'}
        if needs_oxygen_source and not entry.get('oxygen_source'):
            raise ValueError(
                f'stage0_formula_inventory.{species}.oxygen_source is required'
            )
        if (
            offgas_mode == 'vacuum_pyrolysis'
            and cls._stage0_entry_declares_oxidant(entry)
        ):
            raise ValueError(
                f'stage0_formula_inventory.{species} cannot declare '
                f'offgas_mode=vacuum_pyrolysis with oxygen_source='
                f'{entry.get("oxygen_source")!r}'
            )

    @staticmethod
    def _validate_temp_range(name: str, value: Any) -> Tuple[float, float]:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f'{name} must be [start_C, final_C]')
        start, final = (float(value[0]), float(value[1]))
        if not math.isfinite(start) or not math.isfinite(final) or final <= start:
            raise ValueError(f'{name} must increase to a finite final temperature')
        return start, final

    def _apply_stage0_offgas_chemistry(
        self,
        feedstock: Mapping[str, Any],
        buckets: Dict[str, Dict[str, float]],
    ) -> Dict[str, float]:
        entries = self._feedstock_formula_entries(feedstock)
        feedstock_key = str(getattr(self, '_batch_feedstock_key', '') or '')
        refractory_fraction = self._refractory_organic_c_fraction(
            feedstock_key
        )
        external_inputs: Dict[str, float] = {}
        gas_bucket = buckets.get('gas_volatiles', {})
        # residual_components is assembled later; park solid char in a
        # dedicated side map that _build_process_inventory merges into
        # residual_components_kg after classification.
        solid_char_park = buckets.setdefault('_solid_char_carbon', {})
        organic_tar_park = buckets.setdefault('_organic_tar', {})
        for species, kg in list(gas_bucket.items()):
            entry = entries.get(species)
            if not entry:
                continue
            mode = str(entry.get('offgas_mode', '')).lower()
            if mode == 'vacuum_pyrolysis':
                spec = self._organic_source_spec(
                    species, kg, entry, feedstock
                )
                if spec is not None:
                    gas_bucket.pop(species, None)
                    self._merge_masses(gas_bucket, spec['products_kg'])
                    solid_char_c_kg = float(spec.get('solid_char_c_kg') or 0.0)
                    if solid_char_c_kg > 1e-12:
                        solid_char_park[CHAR_SPECIES] = (
                            solid_char_park.get(CHAR_SPECIES, 0.0) + solid_char_c_kg
                        )
                    tar_kg = float(spec.get('tar_kg') or 0.0) + float(
                        spec.get('wall_tar_kg') or 0.0
                    )
                    if tar_kg > 1e-12:
                        organic_tar_park['organic_tar'] = (
                            organic_tar_park.get('organic_tar', 0.0) + tar_kg
                        )
                continue
            if mode not in {'complete_oxidation', 'oxidized'}:
                continue
            products_kg, oxidant_kg, solid_char_c_kg = (
                self._oxidized_stage0_products(
                    species, kg, refractory_c_fraction=0.0
                )
            )
            gas_bucket.pop(species, None)
            self._merge_masses(gas_bucket, products_kg)
            if solid_char_c_kg > 1e-12:
                solid_char_park[CHAR_SPECIES] = (
                    solid_char_park.get(CHAR_SPECIES, 0.0) + solid_char_c_kg
                )
            if oxidant_kg > 0.0:
                external_inputs['O2'] = (
                    external_inputs.get('O2', 0.0) + oxidant_kg)
        return external_inputs

    def _oxidized_stage0_products(
        self,
        species: str,
        kg: float,
        *,
        refractory_c_fraction: float = 0.0,
    ) -> Tuple[Dict[str, float], float, float]:
        """Complete-oxidation products with optional refractory-C withhold.

        Algebra: labile_C = total_C * (1 - f); CO2_mol = labile_C;
        solid_C_mol = total_C * f; O2 demand uses labile C only.
        Unit check: mol * kg/mol -> kg. Sanity: f=0 recovers the pre-t-325
        full-oxidation products; f=0.39 on CI organics withholds ~11.5 kg C/t
        (repo arithmetic, 4.0 wt% x 0.74 x 0.39 x 10 kg/t = 11.54 -- a derived
        figure, not a literature measurement).

        ON THIS BRANCH ``f`` IS 0, AND THAT IS THE PHYSICS (b-206, 2026-08-18).
        The earlier text here cited Sephton (REF-024) as authority for applying
        a refractory-C withhold under complete oxidation. That reads the paper
        backwards. REF-024 is the 2004 GCA hydropyrolysis study
        (10.1016/j.gca.2003.08.019); "refractory" there is defined RELATIVE TO
        PYROLYSIS -- 15 MPa H2, MoS2 catalyst, ramp to 520 C -- and the very
        same HyPy residue that generates the 0.56 iom_anchor (2.46 / 4.39 wt% C,
        Table 1) is then stepped-combusted in 10 mbar O2 and recovered as CO2
        (Table 3, 2.17 wt% C). Sephton et al. 2003 state it directly: ROM
        survives solvents, HF/HCl and hydrous pyrolysis, and combusts at
        350-500 C. The data file says the same thing in its own field:
        ``regime_caveat: H2_pyrolysis_to_520C_not_O2_bake_to_1050C``.

        WHAT THAT DOES AND DOES NOT LICENCE (narrowed after independent
        verification, 2026-08-18). It establishes that the HyPy retained
        fraction is NOT transferable to oxidation stoichiometry: it was
        measured in the absence of an oxidant, and the same material yields
        CO2 once one is supplied. It does NOT establish that a process-scale
        O2 bake is complete -- Sephton's steps are milligram acid residues in
        a static mass-spectrometer inlet, not a furnace, and the paper's own
        EA/stepped-combustion totals for that residue differ (2.46 vs 2.17
        wt% C), so even the laboratory recovery is not closed. Nor is the
        earlier phrasing "a property of the atmosphere, not of the carbon"
        defensible as stated: the HyPy residue is also STRUCTURALLY different
        from the parent material, so atmosphere is not the only variable.
        The defensible claim is the narrow one -- carrying a HyPy char yield
        onto oxidation stoichiometry would be the coefficient-transplant the
        mandate forbids. Callers on
        ``{complete_oxidation, oxidized}`` therefore pass ``f=0`` explicitly;
        see ``test_oxidation_branch_does_not_apply_hypy_withhold``.

        What remains genuinely open is DIFFERENT and must not be answered by
        reviving 0.39: whether a process-scale O2 bake is kinetically complete
        at every grain surface (dwell, local pO2, grain size). That question is
        already queued in stage0_carbon_partition.yaml under
        ``uncertainty_policies.refractory_process_extent`` with
        ``certified_range: [0.0, 1.0]``. Evidence + limits:
        docs-private/research/2026-08-18-b206-sephton/findings.md.
        """
        formula = resolve_species_formula(species, self.species_formula_registry)
        species_mol = float(kg) / formula.molar_mass_kg_per_mol()
        atom_mol = formula.atom_moles(species_mol)
        unsupported = set(atom_mol) - {'C', 'H', 'O', 'N'}
        if unsupported:
            raise ValueError(
                f'{species} complete_oxidation does not support atoms: '
                + ', '.join(sorted(unsupported))
            )

        products_mol: Dict[str, float] = {}
        carbon_mol = atom_mol.get('C', 0.0)
        hydrogen_mol = atom_mol.get('H', 0.0)
        nitrogen_mol = atom_mol.get('N', 0.0)
        feed_oxygen_mol = atom_mol.get('O', 0.0)

        f_ref = max(0.0, min(1.0, float(refractory_c_fraction)))
        if not math.isfinite(f_ref):
            f_ref = 0.0
        refractory_c_mol = carbon_mol * f_ref
        labile_c_mol = max(0.0, carbon_mol - refractory_c_mol)

        if labile_c_mol > 0.0:
            products_mol['CO2'] = labile_c_mol
        if hydrogen_mol > 0.0:
            products_mol['H2O'] = hydrogen_mol / 2.0
        if nitrogen_mol > 0.0:
            products_mol['N2'] = nitrogen_mol / 2.0

        # O demand for labile CO2 + H2O only; solid char carries no O.
        product_oxygen_mol = 2.0 * labile_c_mol + hydrogen_mol / 2.0
        oxygen_deficit_mol = product_oxygen_mol - feed_oxygen_mol
        oxidant_o2_mol = max(0.0, oxygen_deficit_mol / 2.0)
        if oxygen_deficit_mol < -1e-12:
            products_mol['O2'] = products_mol.get('O2', 0.0) + (
                -oxygen_deficit_mol / 2.0)

        products_kg = {
            product: mol * resolve_species_formula(
                product, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for product, mol in products_mol.items()
            if mol > 0.0
        }
        oxidant_kg = oxidant_o2_mol * resolve_species_formula(
            'O2', self.species_formula_registry).molar_mass_kg_per_mol()
        solid_char_c_kg = refractory_c_mol * resolve_species_formula(
            CHAR_SPECIES, self.species_formula_registry
        ).molar_mass_kg_per_mol()
        return products_kg, oxidant_kg, solid_char_c_kg

    def _stage0_organics_temperature_C(
        self,
        entry: Mapping[str, Any],
        feedstock: Mapping[str, Any],
    ) -> float:
        final_temp = entry.get('final_temp_C')
        if final_temp is not None:
            return float(final_temp)
        range_C = feedstock.get('stage0_temp_range_C') or [20.0, 1050.0]
        return float(range_C[-1])

    def _stage0_organics_pO2_bar(self) -> float:
        from simulator.chemistry.organics_pyrolysis import (
            load_organics_pyrolysis_params,
        )

        fate = (load_organics_pyrolysis_params().get('char_fate') or {})
        row = fate.get('vacuum_pO2_bar')
        if isinstance(row, Mapping):
            return float(row.get('value') or 1.0e-12)
        return 1.0e-12

    def _install_organic_tar_formula(self, tar_atoms: Mapping[str, float]) -> None:
        from simulator.accounting.formulas import SpeciesFormula

        cleaned = {
            str(element): float(count)
            for element, count in dict(tar_atoms).items()
            if float(count) > 1e-18
        }
        if not cleaned:
            return
        self.species_formula_registry['organic_tar'] = SpeciesFormula.from_atoms(
            'organic_tar',
            cleaned,
            estimated=True,
            source='organics_pyrolysis leftover-atom formula',
        )

    @staticmethod
    def _stage0_entry_declares_oxidant(entry: Mapping[str, Any]) -> bool:
        """True when the formula row names a Stage-0 oxidant (complete oxidation)."""
        return bool(str(entry.get('oxygen_source') or '').strip())

    def _organic_partition_is_speciated(self, feedstock_key: str) -> bool:
        """Refuse the organics source term when the partition row is ungrounded.

        Same row ``_refractory_organic_c_fraction`` reads. ``not_speciated``
        or both anchors missing is AGENTS category 1: missing input → refuse,
        do not apply the Murchison class constant.
        """
        if not feedstock_key:
            return False
        partition_row = (
            self._load_carbon_partition_config()
            .get('phase_partitions', {})
            .get(feedstock_key, {})
            or {}
        )
        refractory = dict(partition_row.get('f_refractory_organic_C') or {})
        if str(refractory.get('status') or '') == 'not_speciated':
            return False
        if refractory.get('floor') is None and refractory.get('iom_anchor') is None:
            return False
        return True

    def _organic_source_spec(
        self,
        species: str,
        kg: float,
        entry: Mapping[str, Any],
        feedstock: Mapping[str, Any],
    ) -> Dict[str, Any] | None:
        """Primary pyrolysis + char fate + tar fate for one organic carrier."""
        from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_ORGANIC_SOURCE_TERM,
        )
        from simulator.chemistry.organics_pyrolysis import apply_organics_source

        feedstock_key = str(getattr(self, '_batch_feedstock_key', '') or '')
        if not self._organic_partition_is_speciated(feedstock_key):
            return None

        formula = resolve_species_formula(species, self.species_formula_registry)
        species_mol = float(kg) / formula.molar_mass_kg_per_mol()
        atoms = formula.atom_moles(species_mol)
        temperature_C = self._stage0_organics_temperature_C(entry, feedstock)
        wall_T = float(
            getattr(
                getattr(self, 'condensation_model', None),
                'wall_temperature_C',
                1500.0,
            )
            or 1500.0
        )
        result = apply_organics_source(
            atoms,
            temperature_C,
            self._stage0_organics_pO2_bar(),
            wall_T,
        )
        if not result.closed:
            raise AccountingError(
                'organic source term failed independent atom closure: '
                f'{result.atom_closure}'
            )
        tar_atoms = dict(result.final_tar_atoms)
        wall_atoms = dict(result.wall_tar_atoms)
        # One formula for leftover tar. Wall tar, if any, uses the same
        # ratio as remaining+coat combined so a single species id closes.
        combined_tar = dict(tar_atoms)
        for element, count in wall_atoms.items():
            combined_tar[element] = combined_tar.get(element, 0.0) + count
        self._install_organic_tar_formula(combined_tar or tar_atoms)

        def _atoms_to_kg(atom_map: Mapping[str, float]) -> float:
            total = 0.0
            for element, count in dict(atom_map).items():
                total += (
                    float(count) * ATOMIC_WEIGHTS_G_PER_MOL[str(element)] / 1000.0
                )
            return total

        products_kg = {
            product: mol * resolve_species_formula(
                product, self.species_formula_registry
            ).molar_mass_kg_per_mol()
            for product, mol in result.final_gas_mol.items()
            if mol > 0.0
        }
        char_kg = result.final_char_c_mol * resolve_species_formula(
            CHAR_SPECIES, self.species_formula_registry
        ).molar_mass_kg_per_mol()
        tar_kg = _atoms_to_kg(tar_atoms)
        wall_tar_kg = _atoms_to_kg(wall_atoms)
        self._last_organics_source = result.as_dict()
        if not products_kg and char_kg <= 1e-12 and tar_kg <= 1e-12:
            return None
        return {
            'reaction_family': REACTION_FAMILY_ORGANIC_SOURCE_TERM,
            'species': species,
            'feed_kg': kg,
            'products_kg': products_kg,
            'oxidant_kg': 0.0,
            'solid_char_c_kg': char_kg,
            'tar_kg': tar_kg,
            'wall_tar_kg': wall_tar_kg,
        }

    def _refractory_organic_c_fraction(self, feedstock_key: str) -> float:
        """Return Sephton-floor (or iom_anchor) f_refractory for feedstock."""
        if not feedstock_key:
            return 0.0
        partition_row = (
            self._load_carbon_partition_config()
            .get('phase_partitions', {})
            .get(feedstock_key, {})
            or {}
        )
        refractory = dict(partition_row.get('f_refractory_organic_C') or {})
        value = refractory.get('floor')
        if value is None:
            value = refractory.get('iom_anchor')
        if value is None:
            return 0.0
        fraction = float(value)
        if not math.isfinite(fraction) or fraction < 0.0 or fraction > 1.0:
            return 0.0
        return fraction

    @staticmethod
    def _species_is_carbonaceous_organic_carrier(species: str) -> bool:
        key = str(species or '').strip().lower()
        return key in {
            'c',
            'carbon_content',
            'carbonaceous_organic',
            'organics',
            'hydrocarbons',
            'organics_hydrocarbons',
            'generic_carbonaceous_organic',
        }

    def _char_lance_basis(self) -> tuple[str, float, str]:
        """Configured O2-lance oxidation basis: (name, O2_per_C_mol, product).

        Default C + O2 -> CO2 under an O2 lance (1 mol O2 / mol C). CO
        basis is available when data/stage0_carbon_partition.yaml sets
        lance_oxidation.basis = C_plus_half_O2_to_CO.
        """
        lance = (
            self._load_carbon_partition_config().get('lance_oxidation') or {}
        )
        basis = str(lance.get('basis') or CHAR_LANCE_BASIS_CO2)
        if basis == CHAR_LANCE_BASIS_CO:
            return basis, 0.5, 'CO'
        if basis == CHAR_LANCE_BASIS_CO2:
            return basis, 1.0, 'CO2'
        raise ValueError(f'unsupported char lance oxidation basis: {basis!r}')

    def _solid_char_carbon_mol(self) -> float:
        return max(
            0.0,
            float(
                self.atom_ledger.mol_by_account(
                    SOLID_CHAR_CARBON_ACCOUNT
                ).get(CHAR_SPECIES, 0.0)
                or 0.0
            ),
        )

    def _apply_char_lance_oxidation(
        self, *, o2_available_mol: float
    ) -> Dict[str, Any]:
        """Oxidize solid char with bubbler O2 (lance-first claim)."""
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_CHAR_LANCE_OXIDATION,
        )

        char_mol = self._solid_char_carbon_mol()
        o2_mol = max(0.0, float(o2_available_mol))
        basis_name, o2_per_c, product = self._char_lance_basis()
        diagnostic: Dict[str, Any] = {
            'status': 'ok',
            'basis': basis_name,
            'o2_per_c_mol': o2_per_c,
            'product_species': product,
            'char_c_mol_before': char_mol,
            'o2_available_mol': o2_mol,
            'o2_consumed_mol': 0.0,
            'extent_mol': 0.0,
        }
        if char_mol <= 1e-12 or o2_mol <= 1e-12:
            diagnostic['status'] = 'skipped'
            diagnostic['reason'] = 'no_char_or_o2'
            self._last_char_lance_diagnostic = diagnostic
            return diagnostic
        result = self._dispatch_and_commit(
            ChemistryIntent.STAGE0_PRETREATMENT,
            control_inputs={
                'reaction_family': REACTION_FAMILY_CHAR_LANCE_OXIDATION,
                'char_c_mol': char_mol,
                'o2_mol': o2_mol,
                'o2_per_c_mol': o2_per_c,
                'product_species': product,
            },
        )
        diag = dict(result.diagnostic or {})
        diagnostic.update({
            'o2_consumed_mol': float(diag.get('o2_consumed_mol', 0.0) or 0.0),
            'extent_mol': float(diag.get('extent_mol', 0.0) or 0.0),
            'char_c_mol_after': self._solid_char_carbon_mol(),
            'provider_status': result.status,
        })
        self._last_char_lance_diagnostic = diagnostic
        return diagnostic

    def _apply_char_feo_reduction(self) -> Dict[str, Any]:
        """Equilibrium-limited FeO + C -> Fe + CO when T exceeds Ellingham gate."""
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_CHAR_FEO_REDUCTION,
        )

        T_C = float(self.melt.temperature_C)
        char_mol = self._solid_char_carbon_mol()
        feo_mol = max(
            0.0,
            float(
                self.atom_ledger.mol_by_account('process.cleaned_melt').get(
                    'FeO', 0.0
                )
                or 0.0
            ),
        )
        fe2o3_mol = max(
            0.0,
            float(
                self.atom_ledger.mol_by_account('process.cleaned_melt').get(
                    'Fe2O3', 0.0
                )
                or 0.0
            ),
        )
        diagnostic: Dict[str, Any] = {
            'status': 'ok',
            'temperature_C': T_C,
            'min_T_C': FEO_CHAR_REDUCTION_MIN_T_C,
            'char_c_mol_before': char_mol,
            'feo_mol_before': feo_mol,
            'extent_mol': 0.0,
            'fe_product_mol': 0.0,
            'co_product_mol': 0.0,
        }
        diagnostic['contamination_risk'] = (
            self._update_char_contamination_diagnostic()
        )
        if T_C + 1e-9 < FEO_CHAR_REDUCTION_MIN_T_C:
            diagnostic['status'] = 'skipped'
            diagnostic['reason'] = 'below_ellingham_crossover_T'
            self._last_char_feo_reduction_diagnostic = diagnostic
            return diagnostic
        if char_mol <= 1e-12 or (feo_mol <= 1e-12 and fe2o3_mol <= 1e-12):
            diagnostic['status'] = 'skipped'
            diagnostic['reason'] = 'no_char_or_feo'
            self._last_char_feo_reduction_diagnostic = diagnostic
            return diagnostic
        result = self._dispatch_and_commit(
            ChemistryIntent.STAGE0_PRETREATMENT,
            control_inputs={
                'reaction_family': REACTION_FAMILY_CHAR_FEO_REDUCTION,
                'char_c_mol': char_mol,
                'feo_mol': feo_mol,
            },
        )
        diag = dict(result.diagnostic or {})
        extent = float(diag.get('extent_mol', 0.0) or 0.0)
        diagnostic.update({
            'extent_mol': extent,
            'fe_product_mol': extent,
            'co_product_mol': float(
                diag.get('co_product_mol', extent) or 0.0
            ),
            'char_c_mol_after': self._solid_char_carbon_mol(),
            'provider_status': result.status,
            'kinetics': diag.get('kinetics'),
            'kinetics_justification': diag.get('kinetics_justification'),
        })
        for key in (
            'ferric_extent_mol',
            'ferrous_oxide_released_mol',
            'remaining_fe2o3_mol',
            'notices',
        ):
            if key in diag:
                diagnostic[key] = diag[key]
        if result.transition is not None:
            self._project_cleaned_melt_from_atom_ledger()
        self._last_char_feo_reduction_diagnostic = diagnostic
        return diagnostic

    def _update_char_contamination_diagnostic(self) -> Dict[str, Any]:
        """WARN-only: un-lanced char can reduce P/Cr/Ti and form carbides.

        Thresholds are thermodynamic-onset (positive surviving char with
        susceptible melt inventory), not selectivity model. Full P/Cr/Ti
        competition and carbide speciation remain future work.
        """
        char_mol = self._solid_char_carbon_mol()
        melt = self.atom_ledger.project_account_mol('process.cleaned_melt')
        susceptible = {
            species: max(0.0, float(melt.get(species, 0.0) or 0.0))
            for species in ('P2O5', 'Cr2O3', 'TiO2')
        }
        present = {
            species: mol for species, mol in susceptible.items() if mol > 1e-12
        }
        warning = None
        status = 'OK'
        if char_mol > 1e-12:
            status = 'WARN'
            warning = (
                'WARNING: un-lanced solid char can reduce melt P/Cr/Ti oxides '
                'where present and form metal carbides (positive-char onset; '
                'no selectivity model applied).'
            )
        diagnostic = {
            'status': status,
            'diagnostic_only': True,
            'warning': warning,
            'p_cr_ti_reduction_status': (
                'WARN' if char_mol > 1e-12 and present else 'OK'
            ),
            'carbide_risk_status': 'WARN' if char_mol > 1e-12 else 'OK',
            'surviving_char_C_mol': char_mol,
            'susceptible_melt_mol': present,
            'threshold_basis': (
                'thermodynamic-onset: positive surviving char; susceptible '
                'P2O5/Cr2O3/TiO2 inventory reported separately'
            ),
            'threshold_source': (
                'Ellingham oxide stability vs C/CO; no sourced safe residual '
                'char allowance for P/Cr/Ti selectivity'
            ),
            'out_of_scope': (
                'vacuum SiO2+C->SiO(g); full selectivity/carbide speciation'
            ),
        }
        self._last_char_contamination_diagnostic = diagnostic
        return diagnostic

    def _decompose_stage0_carbonates(
        self,
        feedstock: Mapping[str, Any],
        buckets: Dict[str, Dict[str, float]],
        melt: Dict[str, float],
        specs: list[dict],
        stage0_temp_range: Tuple[float, float],
    ) -> None:
        carbonate_bucket = buckets.get('carbonate_feed') or {}
        stage0_final_temp_c = float(stage0_temp_range[1])
        for species, feed_kg in list(carbonate_bucket.items()):
            if feed_kg <= 1e-12:
                continue
            carbonate_bucket.pop(species, None)
            residual_carbonates_kg: Dict[str, float] = {}
            for component, component_kg in self._expand_carbonate_salts_foulant_feed(
                species, feed_kg,
            ):
                oxide_products_kg, offgas_products_kg, consumed_kg, residual_kg = (
                    self._carbonate_decomposition_products(
                        component, component_kg, melt, stage0_final_temp_c)
                )
                if consumed_kg > 1e-12:
                    self._merge_masses(melt, oxide_products_kg)
                    self._merge_masses(
                        buckets.setdefault('gas_volatiles', {}),
                        offgas_products_kg)
                    specs.append({
                        'species': component,
                        'feed_kg': consumed_kg,
                        'oxide_products_kg': oxide_products_kg,
                        'offgas_products_kg': offgas_products_kg,
                    })
                if residual_kg > 1e-12:
                    residual_carbonates_kg[component] = (
                        residual_carbonates_kg.get(component, 0.0)
                        + residual_kg
                    )
            self._merge_masses(
                buckets.setdefault('salt_phase', {}), residual_carbonates_kg)

    def _carbonate_decomposition_products(
        self,
        species: str,
        feed_kg: float,
        melt: Mapping[str, float],
        stage0_final_temp_c: float,
    ) -> Tuple[Dict[str, float], Dict[str, float], float, float]:
        return self._decompose_single_carbonate_species(
            species, feed_kg, melt, stage0_final_temp_c)

    def _decompose_single_carbonate_species(
        self,
        species: str,
        feed_kg: float,
        melt: Mapping[str, float],
        stage0_final_temp_c: float,
    ) -> Tuple[Dict[str, float], Dict[str, float], float, float]:
        formula = resolve_species_formula(
            species, self.species_formula_registry)
        feed_molar_mass = formula.molar_mass_kg_per_mol()
        species_mol = feed_kg / feed_molar_mass
        extent = self._stage0_carbonate_decomposition_extent(
            species, species_mol, melt, stage0_final_temp_c)
        if extent <= 1e-12:
            return {}, {}, 0.0, feed_kg
        consumed_mol = species_mol * extent
        consumed_kg = consumed_mol * feed_molar_mass
        residual_kg = max(0.0, feed_kg - consumed_kg)
        atom_mol = formula.atom_moles(consumed_mol)
        carbon_mol = atom_mol.get('C', 0.0)
        co2_kg = carbon_mol * resolve_species_formula(
            'CO2', self.species_formula_registry).molar_mass_kg_per_mol()
        oxide_kg: Dict[str, float] = {}
        for metal, oxide, atoms_per_oxide in STAGE0_CARBONATE_METAL_OXIDE_STOICH:
            metal_mol = atom_mol.get(metal, 0.0)
            if metal_mol <= 1e-12:
                continue
            oxide_mol = metal_mol / atoms_per_oxide
            oxide_kg[oxide] = (
                oxide_mol
                * resolve_species_formula(
                    oxide, self.species_formula_registry
                ).molar_mass_kg_per_mol()
            )
        return oxide_kg, {'CO2': co2_kg}, consumed_kg, residual_kg

    def _stage0_carbonate_decomposition_extent(
        self,
        species: str,
        species_mol: float,
        melt: Mapping[str, float],
        stage0_final_temp_c: float,
    ) -> float:
        if species_mol <= 1e-12:
            return 0.0

        from engines.builtin.foulant_disposition import chi_decomp

        registry = self._load_foulant_registry_cached()
        thermal_extent = chi_decomp(
            # data/foulant_thermo.yaml REF-012 NIST WebBook dG rows give
            # CaCO3 onset ~=814 C and MgCO3 onset ~=422 C (350-540 C band).
            species, stage0_final_temp_c, 0.0, 0.0, registry).extent
        if species != 'Na2CO3':
            return max(0.0, min(1.0, thermal_extent))
        sio2_mol_available = (
            float(melt.get('SiO2', 0.0))
            / resolve_species_formula(
                'SiO2', self.species_formula_registry).molar_mass_kg_per_mol()
        )
        sio2_gate = min(1.0, sio2_mol_available / species_mol)
        return max(0.0, min(1.0, thermal_extent * sio2_gate))

    @classmethod
    def _melt_from_raw_inventory(
        cls, raw: Mapping[str, float]
    ) -> Dict[str, float]:
        return {
            oxide: float(raw.get(oxide, 0.0))
            for oxide in OXIDE_SPECIES
        }

    @classmethod
    def _melt_from_anhydrous_silicate(
        cls,
        feedstock: Mapping[str, Any],
        batch_mass_kg: float,
        *,
        raw: Mapping[str, float],
        cleaned_mass_kg: Optional[float] = None,
    ) -> Dict[str, float]:
        stage0 = feedstock.get('anhydrous_silicate_after_degassing') or {}
        comp = stage0.get('composition_wt_pct', {}) or {}
        cleaned_mass = (
            cls._cleaned_melt_mass_kg(stage0, batch_mass_kg)
            if cleaned_mass_kg is None
            else cleaned_mass_kg
        )
        retained = {
            oxide: float(raw.get(oxide, 0.0))
            for oxide in ('Na2O', 'K2O')
            if oxide in raw or oxide in feedstock.get('composition_wt_pct', {})
        }
        # This projection has no alkali-removal reaction: the normalized bulk
        # owns declared Na2O/K2O, and the dry surrogate describes the remainder.
        # For cleaned mass M and retained alkali A [kg], m_i=(M-A)*w_i/sum(w).
        # Thus sum(m_i)+A=M [kg]; A=0 recovers the original projection.
        # Sanity: data/feedstocks.yaml, comet_nucleus bulk row, gives
        # 1000 kg * 0.32/100 = 3.2 kg Na2O, independent of the dry surrogate.
        projected_mass = cleaned_mass - sum(retained.values())
        comp = {oxide: value for oxide, value in comp.items() if oxide not in retained}
        melt = cls._component_masses_from_wt_pct(comp, projected_mass)
        normalize_component_masses_kg(melt, projected_mass)
        melt.update(retained)
        return {
            oxide: float(melt.get(oxide, 0.0))
            for oxide in OXIDE_SPECIES
        }

    @classmethod
    def _cleaned_melt_mass_kg(
        cls, stage0: Mapping[str, Any], batch_mass_kg: float
    ) -> float:
        mass_per_tonne = cls._representative_number(
            stage0.get('mass_per_tonne_kg'))
        if mass_per_tonne is None:
            mass_per_tonne = DEFAULT_CARBONACEOUS_MELT_KG_PER_TONNE
        return batch_mass_kg * mass_per_tonne / 1000.0

    @classmethod
    def _unsupported_cleaned_melt_components(
        cls, feedstock: Mapping[str, Any], source: str, batch_mass_kg: float
    ) -> Dict[str, float]:
        if source != 'anhydrous_silicate_after_degassing':
            return {}
        stage0 = feedstock.get('anhydrous_silicate_after_degassing') or {}
        comp = stage0.get('composition_wt_pct', {}) or {}
        cleaned_mass = cls._cleaned_melt_mass_kg(stage0, batch_mass_kg)
        residual: Dict[str, float] = {}
        for component, raw_value in comp.items():
            if component in OXIDE_SPECIES:
                continue
            kg = cls._mass_from_declared_wt_pct(
                raw_value, cleaned_mass,
                f'anhydrous_silicate_after_degassing.composition_wt_pct.{component}')
            if kg is not None and kg > 0.0:
                residual[f'cleaned_melt_{component}'] = kg
        return residual

    @classmethod
    def _uses_mars_carbon_cleanup(
        cls, feedstock: Mapping[str, Any]
    ) -> bool:
        profile_hint = str(
            feedstock.get('stage0_profile')
            or feedstock.get('stage0_process')
            or ''
        ).lower()
        return profile_hint == 'mars_carbon_cleanup'

    @classmethod
    def _uses_carbonaceous_degas_cleanup(
        cls, feedstock: Mapping[str, Any]
    ) -> bool:
        profile_hint = str(
            feedstock.get('stage0_profile')
            or feedstock.get('stage0_process')
            or ''
        ).lower()
        return profile_hint == 'carbonaceous_degas_cleanup'

    @classmethod
    def _stage0_temp_range_from_feedstock(
        cls,
        feedstock: Mapping[str, Any],
        *,
        default: Tuple[float, float],
        require_explicit: bool = False,
    ) -> Tuple[float, float]:
        raw = feedstock.get('stage0_temp_range_C')
        if raw is None:
            if require_explicit:
                raise ValueError(
                    'stage0_temp_range_C must be explicit for this Stage 0 profile'
                )
            return default
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise ValueError('stage0_temp_range_C must be [start_C, final_C]')
        start, final = (float(raw[0]), float(raw[1]))
        if not math.isfinite(start) or not math.isfinite(final) or final <= start:
            raise ValueError('stage0_temp_range_C must increase to a finite final temperature')
        return (start, final)

    @classmethod
    def _processable_stage0_components(
        cls, raw: Mapping[str, float]
    ) -> set:
        return {
            component
            for component in raw
            if component not in OXIDE_SPECIES
            and cls._stage0_bucket_for_name(component) is not None
        }

    @staticmethod
    def _subset_masses(
        values: Mapping[str, float], keys: set
    ) -> Dict[str, float]:
        return {key: values[key] for key in keys if key in values}

    @classmethod
    def _declared_stage0_product_buckets(
        cls, feedstock: Mapping[str, Any], batch_mass_kg: float
    ) -> Dict[str, Dict[str, float]]:
        buckets = cls._empty_stage0_buckets()
        seen = set()
        for section_name in ('declared_stage0_products',
                             'structural_water'):
            for raw_name, raw_value in (
                (feedstock.get(section_name, {}) or {}).items()
            ):
                if not str(raw_name).endswith('_kg_per_tonne'):
                    continue
                name = cls._component_name_from_field(str(raw_name))
                key = cls._normalized_component_key(name)
                if key in seen:
                    continue
                kg = cls._mass_from_kg_per_tonne(raw_value, batch_mass_kg)
                bucket_name = cls._stage0_bucket_for_name(name)
                if kg is None or kg <= 0.0 or bucket_name is None:
                    continue
                buckets[bucket_name][name] = (
                    buckets[bucket_name].get(name, 0.0) + kg)
                seen.add(key)
        return buckets

    @classmethod
    def _carbon_reductant_required_kg(
        cls, feedstock: Mapping[str, Any], batch_mass_kg: float
    ) -> float:
        raw_value = feedstock.get('stage0_carbon_reductant_kg_per_tonne')
        cleanup = feedstock.get('stage0_carbon_cleanup') or {}
        if not isinstance(cleanup, Mapping):
            raise ValueError('stage0_carbon_cleanup must be a mapping')
        if raw_value is None:
            raw_value = cleanup.get('carbon_reductant_kg_per_tonne')
        if raw_value is None:
            if cls._uses_mars_carbon_cleanup(feedstock):
                raise ValueError(
                    'mars_carbon_cleanup requires explicit '
                    'stage0_carbon_cleanup.carbon_reductant_kg_per_tonne'
                )
            return 0.0
        kg_per_tonne = cls._representative_number(raw_value)
        if kg_per_tonne is None or kg_per_tonne < 0.0:
            raise ValueError(
                'stage0_carbon_cleanup.carbon_reductant_kg_per_tonne '
                'must be a non-negative number or [low, high] range'
            )
        return batch_mass_kg * kg_per_tonne / 1000.0

    @classmethod
    def _residual_components_after_stage0(
        cls, raw: Mapping[str, float], processed_components: set
    ) -> Dict[str, float]:
        return {
            component: kg
            for component, kg in raw.items()
            if component not in OXIDE_SPECIES
            and component not in processed_components
            and kg > 0.0
        }

    @classmethod
    def _add_stage0_balance_residue(
        cls,
        residual: Dict[str, float],
        batch_mass_kg: float,
        melt: Mapping[str, float],
        buckets: Mapping[str, Mapping[str, float]],
        *,
        inert_melt: Mapping[str, float] | None = None,
        unbacked_declared_stage0_products_kg: float = 0.0,
        stage0_external_inputs_kg: float = 0.0,
    ) -> float:
        accounted = (
            sum(melt.values())
            + sum((inert_melt or {}).values())
            + cls._bucket_mass(buckets)
            + sum(residual.values())
        )
        unassigned = (
            batch_mass_kg + float(stage0_external_inputs_kg) - accounted
        )
        if abs(unassigned) > 1e-6:
            if unassigned < 0.0 and unbacked_declared_stage0_products_kg > 1e-9:
                detail = (
                    'declared Stage 0 products exceed available feedstock mass'
                )
            else:
                detail = 'Stage 0 products do not close against feedstock mass'
            raise ValueError(
                f'{detail}: delta={unassigned:.6g} kg; provide explicit '
                'source/product accounts instead of a balance plug'
            )
        return 0.0

    @classmethod
    def _unbacked_declared_stage0_products_kg(
        cls,
        declared_buckets: Mapping[str, Mapping[str, float]],
        raw: Mapping[str, float],
    ) -> float:
        raw_keys = {cls._normalized_component_key(component)
                    for component, kg in raw.items() if kg > 0.0}
        unbacked = 0.0
        for bucket_name, bucket in declared_buckets.items():
            for component, kg in bucket.items():
                key = cls._normalized_component_key(component)
                backed = key in raw_keys
                if bucket_name == 'metal_alloy':
                    if key in {'fe', 'iron'}:
                        backed = backed or bool(
                            raw_keys & {'fe', 'feo', 'fe2o3',
                                        'metallic_feni', 'fe_ni_alloy'}
                        )
                    elif key in {'ni', 'nickel'}:
                        backed = backed or bool(
                            raw_keys & {'ni', 'nio', 'metallic_feni',
                                        'fe_ni_alloy'}
                        )
                    elif key in {'co', 'cobalt'}:
                        backed = backed or bool(
                            raw_keys & {'co', 'coo', 'fe_ni_co'}
                        )
                    elif 'alloy' in key or 'feni' in key:
                        has_fe_source = bool(
                            raw_keys & {'fe', 'feo', 'fe2o3',
                                        'metallic_feni', 'fe_ni',
                                        'fe_ni_alloy', 'fe_ni_co'}
                        )
                        has_ni_source = bool(
                            raw_keys & {'ni', 'nio', 'metallic_feni',
                                        'fe_ni', 'fe_ni_alloy',
                                        'fe_ni_co'}
                        )
                        backed = backed or (has_fe_source and has_ni_source)
                if key in {'hydrocarbons', 'organics_hydrocarbons',
                           'co_ch4_propellant', 'ch4_nh3_hcn'}:
                    backed = backed or bool(
                        raw_keys & {'c', 'carbon_content',
                                    'carbonaceous_organic', 'organics'}
                    )
                if key in {'nh3', 'nh3_hcn'}:
                    backed = backed or bool(
                        raw_keys & {'nh3', 'ch4_nh3_hcn',
                                    'c', 'carbon_content',
                                    'carbonaceous_organic', 'organics'}
                    )
                if key in {'sulfuric_acid_feedstock'}:
                    backed = backed or bool(raw_keys & {'so3', 'sulfate',
                                                        'sulfates'})
                if key in {'nacl_kcl_salts'}:
                    backed = backed or bool(raw_keys & {'cl', 'halide',
                                                        'halides'})
                if key == 'o2_extra':
                    backed = backed or bool(
                        raw_keys & {'so3', 'clo4', 'perchlorate',
                                    'perchlorates'}
                    )
                if key == 'carbonate_salts':
                    backed = backed or bool(
                        raw_keys & {'c', 'carbon_content', 'carbonate',
                                    'carbonaceous_organic', 'carbonates'}
                    )
                if not backed:
                    unbacked += kg
        return unbacked

    @staticmethod
    def _empty_stage0_buckets() -> Dict[str, Dict[str, float]]:
        return {
            'gas_volatiles': {},
            'salt_phase': {},
            'chloride_salt_phase': {},
            'carbonate_feed': {},
            'cation_sulfate_feed': {},
            'sulfide_matte': {},
            'metal_alloy': {},
            'terminal_slag': {},
        }

    @classmethod
    def _merge_stage0_buckets(
        cls,
        target: Dict[str, Dict[str, float]],
        additions: Mapping[str, Mapping[str, float]],
    ) -> None:
        locations = {
            cls._normalized_component_key(component): (bucket_name, component)
            for bucket_name, bucket in target.items()
            for component in bucket
        }
        for bucket_name, bucket in additions.items():
            if bucket_name not in target:
                continue
            for component, kg in bucket.items():
                key = cls._normalized_component_key(component)
                if key in locations:
                    old_bucket, old_component = locations[key]
                    target[old_bucket].pop(old_component, None)
                target[bucket_name][component] = (
                    target[bucket_name].get(component, 0.0) + kg)
                locations[key] = (bucket_name, component)

    @staticmethod
    def _bucket_mass(buckets: Mapping[str, Mapping[str, float]]) -> float:
        return sum(sum(bucket.values()) for bucket in buckets.values())

    @staticmethod
    def _stage0_products_from_buckets(
        buckets: Mapping[str, Mapping[str, float]]
    ) -> Dict[str, float]:
        products: Dict[str, float] = {}
        # Ferry V / V1-S13: residual cation_sulfate_feed must appear in the
        # stage-0 product rollup so non-ledger mass checks see leftovers
        # instead of silently omitting sulfate inventory.
        for bucket_name in (
            'gas_volatiles', 'salt_phase', 'chloride_salt_phase', 'sulfide_matte',
            'cation_sulfate_feed',
        ):
            bucket = buckets.get(bucket_name, {})
            for component, kg in bucket.items():
                products[component] = products.get(component, 0.0) + kg
        return products

    @classmethod
    def _component_masses_from_wt_pct(
        cls, values: Mapping[str, Any], mass_kg: float
    ) -> Dict[str, float]:
        masses: Dict[str, float] = {}
        for component, raw_value in values.items():
            kg = cls._mass_from_declared_wt_pct(
                raw_value, mass_kg, f'composition_wt_pct.{component}')
            if kg is not None and kg > 0.0:
                masses[str(component)] = kg
        return masses

    @classmethod
    def _component_masses_from_named_section(
        cls, values: Mapping[str, Any], mass_kg: float
    ) -> Dict[str, float]:
        masses: Dict[str, float] = {}
        for raw_name, raw_value in values.items():
            name = cls._component_name_from_field(str(raw_name))
            if str(raw_name).endswith('_kg_per_tonne'):
                kg = cls._mass_from_declared_kg_per_tonne(
                    raw_value, mass_kg, str(raw_name))
            else:
                kg = cls._mass_from_declared_wt_pct(
                    raw_value, mass_kg, str(raw_name))
            if kg is not None and kg > 0.0:
                masses[name] = masses.get(name, 0.0) + kg
        return masses

    @staticmethod
    def _merge_masses(target: Dict[str, float],
                      additions: Mapping[str, float]) -> None:
        for component, kg in additions.items():
            target[component] = target.get(component, 0.0) + kg

    @classmethod
    def _classify_stage0_components(
        cls, components: Mapping[str, float]
    ) -> Dict[str, Dict[str, float]]:
        buckets = cls._empty_stage0_buckets()
        for component, kg in components.items():
            bucket_name = cls._stage0_bucket_for_name(component)
            if bucket_name is not None:
                buckets[bucket_name][component] = kg
        return buckets

    @classmethod
    def _is_stage0_carbonate_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        if key in STAGE0_CARBONATE_COMPONENTS:
            return True
        return key.startswith('carbonate_salt')

    @classmethod
    def _is_stage0_cation_sulfate_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        if key in STAGE0_CATION_SULFATE_COMPONENTS:
            return True
        return str(component).strip() in STAGE0_CATION_SULFATE_OXIDE_PRODUCTS

    @classmethod
    def _is_stage0_nitrate_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        if key in STAGE0_UNMODELED_NITRATE_MARKERS:
            return True
        if 'nitrate' in key:
            return True
        if key.endswith('no3') or key.endswith('_no3'):
            return True
        return False

    @classmethod
    def _validate_stage0_unmodeled_nitrate_components(
        cls,
        raw: Mapping[str, float],
        *,
        allowed_bare_elemental_traces: set[str] | None = None,
    ) -> None:
        allowed_traces = allowed_bare_elemental_traces or set()
        for component, kg in raw.items():
            if kg <= 0.0:
                continue
            if cls._is_stage0_nitrate_component(component):
                raise ValueError(
                    f'Stage 0 does not model nitrate component {component!r}; '
                    'nitrates are unmodeled — use an oxide surrogate or '
                    'remove the nitrate key'
                )
            key = cls._normalized_component_key(component)
            if key == 'f' and component not in allowed_traces:
                raise ValueError(
                    "Stage 0 fluoride routing requires an explicit key "
                    "(CaF2, NaF, fluorite, fluoride); bare 'f' is not accepted"
                )

    def _inert_trace_component_masses(
        self,
        feedstock: Mapping[str, Any],
        raw: Mapping[str, float],
    ) -> Dict[str, float]:
        if feedstock.get('anhydrous_silicate_after_degassing'):
            return {}
        trace_rows = feedstock.get('trace_elements') or {}
        if not isinstance(trace_rows, Mapping):
            return {}
        cited_elements = {
            str(element)
            for element, row in trace_rows.items()
            if isinstance(row, Mapping)
            and str(row.get('basis', '')).strip().lower() == 'element'
            and str(row.get('source', '')).strip()
        }
        if not cited_elements:
            return {}
        inert: Dict[str, float] = {}
        for component, kg in raw.items():
            if kg <= 0.0 or component in OXIDE_SPECIES:
                continue
            if self._stage0_bucket_for_name(component) is not None:
                continue
            formula = resolve_species_formula(
                component,
                self.species_formula_registry,
            )
            if cited_elements.intersection(formula.elements):
                inert[component] = float(kg)
        return inert

    @classmethod
    def _is_stage0_refractory_fluoride_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        return key in STAGE0_REFRACTORY_FLUORIDE_COMPONENTS

    @classmethod
    def _is_stage0_volatile_fluoride_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        return key in STAGE0_VOLATILE_FLUORIDE_COMPONENTS

    @classmethod
    def _is_stage0_chloride_salt_component(cls, component: str) -> bool:
        key = cls._normalized_component_key(component)
        if key in STAGE0_CHLORIDE_SALT_COMPONENTS:
            return True
        return key.startswith(('nacl', 'kcl'))

    @staticmethod
    def _foulant_thermo_path() -> "Path":
        from pathlib import Path

        return Path(__file__).resolve().parents[1] / "data" / "foulant_thermo.yaml"

    @staticmethod
    def _carbon_partition_path() -> "Path":
        from pathlib import Path

        return (
            Path(__file__).resolve().parents[1]
            / "data"
            / "stage0_carbon_partition.yaml"
        )

    def _load_foulant_registry_cached(self):
        from engines.builtin.foulant_disposition import load_foulant_registry

        cached = getattr(self, "_cached_foulant_registry", None)
        if cached is None:
            cached = load_foulant_registry(self._foulant_thermo_path())
            self._cached_foulant_registry = cached
        return cached

    def _load_carbon_partition_config(self) -> dict:
        from simulator.yaml_cache import load_cached_safe_yaml

        cached = getattr(self, "_cached_carbon_partition_config", None)
        if cached is None:
            with self._carbon_partition_path().open(encoding="utf-8") as handle:
                cached = load_cached_safe_yaml(handle.read()) or {}
            self._cached_carbon_partition_config = cached
        return cached

    @staticmethod
    def _foulant_volatilization_phase_specs() -> tuple[dict, ...]:
        return (
            {
                "phase": 1,
                "T_C": STAGE0_FOULANT_PHASE1_TEMP_C,
                "p_overhead_bar": STAGE0_FOULANT_PHASE1_OVERHEAD_BAR,
                "pO2_bar": STAGE0_FOULANT_PHASE1_OVERHEAD_BAR,
            },
            {
                "phase": 2,
                "T_C": STAGE0_FOULANT_PHASE2_TEMP_C,
                "p_overhead_bar": STAGE0_FOULANT_PHASE2_OVERHEAD_BAR,
                "pO2_bar": STAGE0_FOULANT_PHASE2_OVERHEAD_BAR,
            },
        )

    @staticmethod
    def _snapshot_stage0_foulant_carriers(
        buckets: Mapping[str, Mapping[str, float]],
    ) -> dict[str, dict[str, float]]:
        return {
            bucket: dict(species)
            for bucket, species in buckets.items()
            if species
        }

    def _expand_carbonate_salts_foulant_feed(
        self, component: str, feed_kg: float,
    ) -> list[tuple[str, float]]:
        key = self._normalized_component_key(component)
        if key != "carbonate_salts":
            return [(component, feed_kg)]
        component_specs = (
            ("MgCO3", 1.0),
            ("CaCO3", 1.0),
            ("Na2CO3", 1.0),
        )
        component_molar = [
            (
                comp_id,
                moles,
                resolve_species_formula(
                    comp_id, self.species_formula_registry,
                ).molar_mass_kg_per_mol(),
            )
            for comp_id, moles in component_specs
        ]
        total_group_mass = sum(
            moles * molar_mass for _, moles, molar_mass in component_molar)
        expanded: list[tuple[str, float]] = []
        for comp_id, moles, molar_mass in component_molar:
            comp_kg = feed_kg * (moles * molar_mass / total_group_mass)
            if comp_kg > 1e-12:
                expanded.append((comp_id, comp_kg))
        return expanded

    def _expand_chloride_foulant_feed(
        self,
        component: str,
        feed_kg: float,
        feedstock: Mapping[str, Any],
    ) -> list[tuple[str, float, dict[str, Any]]]:
        key = self._normalized_component_key(component)
        if key in {"nacl", "kcl"}:
            return [(
                component,
                feed_kg,
                {
                    "feed_basis": "salt_mass",
                    "source_feed_kg": feed_kg,
                },
            )]
        if key not in {"cl", "halide", "halides", "nacl_kcl_salts"}:
            return [(
                component,
                feed_kg,
                {
                    "feed_basis": "as_reported",
                    "source_feed_kg": feed_kg,
                },
            )]
        comp = feedstock.get("composition_wt_pct") or {}
        na = float(comp.get("Na2O", 0.0) or 0.0)
        k = float(comp.get("K2O", 0.0) or 0.0)
        if na + k < 1e-12:
            na_frac, k_frac = 0.5, 0.5
        else:
            total = na + k
            na_frac = na / total
            k_frac = k / total
        cl_molar_mass = resolve_species_formula(
            "Cl",
            self.species_formula_registry,
        ).molar_mass_kg_per_mol()
        expanded: list[tuple[str, float, dict[str, Any]]] = []
        if feed_kg * na_frac > 1e-12:
            cl_kg = feed_kg * na_frac
            salt_molar_mass = resolve_species_formula(
                "NaCl",
                self.species_formula_registry,
            ).molar_mass_kg_per_mol()
            expanded.append((
                "NaCl",
                cl_kg * salt_molar_mass / cl_molar_mass,
                {
                    "feed_basis": "elemental_Cl",
                    "source_feed_kg": feed_kg,
                    "source_cl_kg": cl_kg,
                    "chloride_split_fraction": na_frac,
                    "salt_mass_conversion": "M_NaCl/M_Cl",
                },
            ))
        if feed_kg * k_frac > 1e-12:
            cl_kg = feed_kg * k_frac
            salt_molar_mass = resolve_species_formula(
                "KCl",
                self.species_formula_registry,
            ).molar_mass_kg_per_mol()
            expanded.append((
                "KCl",
                cl_kg * salt_molar_mass / cl_molar_mass,
                {
                    "feed_basis": "elemental_Cl",
                    "source_feed_kg": feed_kg,
                    "source_cl_kg": cl_kg,
                    "chloride_split_fraction": k_frac,
                    "salt_mass_conversion": "M_KCl/M_Cl",
                },
            ))
        return expanded or [(
            component,
            feed_kg,
            {
                "feed_basis": "elemental_Cl",
                "source_feed_kg": feed_kg,
            },
        )]

    def _resolve_foulant_carrier_key(self, component: str) -> str | None:
        registry = self._load_foulant_registry_cached()
        key = self._normalized_component_key(component)
        if key in {"carbonate_salts", "carbonates"}:
            return None
        if key == "carbonate":
            return registry.alias_to_carrier.get(
                "carbonate",
                registry.alias_to_carrier.get("caco3"),
            )
        return registry.alias_to_carrier.get(
            component,
            registry.alias_to_carrier.get(key),
        )

    def _dispatch_stage0_foulant_diagnostic(
        self, control_inputs: Mapping[str, Any]
    ) -> dict | None:
        from engines.builtin.stage0_pretreatment import (
            BuiltinStage0PretreatmentProvider,
        )
        from simulator.chemistry.kernel.dto import ProviderAccountView

        provider = BuiltinStage0PretreatmentProvider()
        view = ProviderAccountView(
            accounts={},
            species_formula_registry=self.species_formula_registry,
        )
        request = IntentRequest(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            account_view=view,
            temperature_C=STAGE0_FOULANT_PHASE1_TEMP_C,
            pressure_bar=STAGE0_FOULANT_PHASE1_OVERHEAD_BAR,
            control_inputs=dict(control_inputs),
        )
        result = provider.dispatch(request)
        if result.status != "ok" or not result.diagnostic:
            return None
        return dict(result.diagnostic)

    def _emit_stage0_foulant_diagnostics(
        self,
        feedstock: Mapping[str, Any],
        carrier_snapshot: Mapping[str, Mapping[str, float]],
        melt: Mapping[str, float],
        *,
        feedstock_key: str | None,
    ) -> None:
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_CARBONATE_DECOMPOSITION,
            REACTION_FAMILY_INERT_TO_RUMP,
            REACTION_FAMILY_PARTITION_CARBON,
            REACTION_FAMILY_PERCHLORATE,
            REACTION_FAMILY_SILICATE_DISPLACEMENT,
            REACTION_FAMILY_SULFATE_DECOMP,
            REACTION_FAMILY_VOLATILIZATION,
        )

        self._stage0_foulant_diagnostics = []
        if not self._foulant_diagnostics_enabled:
            return

        foulant_registry = self._load_foulant_registry_cached()
        thermo_path = str(self._foulant_thermo_path())
        phase_specs = self._foulant_volatilization_phase_specs()
        common = {
            "foulant_registry": foulant_registry,
            "foulant_thermo_path": thermo_path,
        }

        for component, feed_kg in (
            carrier_snapshot.get("chloride_salt_phase") or {}
        ).items():
            for carrier_name, split_kg, basis in self._expand_chloride_foulant_feed(
                component, feed_kg, feedstock,
            ):
                systematic_carriers = STAGE0_FOULANT_CARRIERS_BY_SOURCE.get(
                    carrier_name
                )
                carrier_ids = systematic_carriers or (carrier_name,)
                for carrier_id in carrier_ids:
                    carrier_key = self._resolve_foulant_carrier_key(carrier_id)
                    if carrier_key is None:
                        carrier_key = carrier_id
                    entry = foulant_registry.carriers.get(carrier_key)
                    if (
                        entry is not None
                        and entry.reaction_family != "volatilization"
                    ):
                        continue
                    # Missing legacy foulant rows are permitted only for the
                    # explicit systematic carrier fan-out above.  Their
                    # pressure comes from the compiled four-strata catalog.
                    if (
                        entry is None
                        and systematic_carriers is None
                    ):
                        continue
                    diag = self._dispatch_stage0_foulant_diagnostic({
                        **common,
                        "reaction_family": REACTION_FAMILY_VOLATILIZATION,
                        "carrier": carrier_key,
                        "source_species": carrier_name,
                        "feed_kg": split_kg,
                        "source_component": component,
                        **basis,
                        "phase_specs": phase_specs,
                    })
                    if diag is not None:
                        diag.update({
                            "source_component": component,
                            **basis,
                        })
                        self._stage0_foulant_diagnostics.append(diag)

        for component, feed_kg in (carrier_snapshot.get("salt_phase") or {}).items():
            key = self._normalized_component_key(component)
            if key not in {"clo4", "perchlorate", "perchlorates"}:
                continue
            carrier_key = self._resolve_foulant_carrier_key(component)
            if carrier_key is None:
                continue
            entry = foulant_registry.carriers.get(carrier_key)
            if entry is None or entry.reaction_family != "perchlorate":
                continue
            molar = {
                species: resolve_species_formula(
                    species,
                    self.species_formula_registry,
                ).molar_mass_kg_per_mol()
                for species in ("ClO4", "Cl", "O2")
            }
            extent_mol = feed_kg / molar["ClO4"]
            diag = self._dispatch_stage0_foulant_diagnostic({
                **common,
                "reaction_family": REACTION_FAMILY_PERCHLORATE,
                "debits": (
                    ("process.stage0_perchlorate_feed", {"ClO4": feed_kg}),
                ),
                "salt_products_kg": {"Cl": extent_mol * molar["Cl"]},
                "oxygen_products_kg": {"O2": 2.0 * extent_mol * molar["O2"]},
            })
            if diag is not None:
                diag.update({
                    "carrier": entry.carrier_key,
                    "feed_kg": feed_kg,
                    "source_component": component,
                    "source_basis": "pseudo_ClO4",
                    "pseudo_species_caveat": (
                        "diagnostic mirrors legacy ClO4 -> Cl + 2 O2 "
                        "pseudo-species cleanup; no Mg/Ca cation route"
                    ),
                    "stage0_phase": "phase_1_oxidizing",
                    "phase": 1,
                    "T_C": STAGE0_FOULANT_PHASE1_TEMP_C,
                })
                self._stage0_foulant_diagnostics.append(diag)

        salt_phase_sulfate_proxy = {
            "so3": "CaSO4",
            "sulfate": "CaSO4",
            "sulfates": "CaSO4",
        }
        sulfate_sources: list[tuple[str, float, str]] = []
        for component, feed_kg in (
            carrier_snapshot.get("cation_sulfate_feed") or {}
        ).items():
            carrier_key = self._resolve_foulant_carrier_key(component)
            if carrier_key is not None:
                sulfate_sources.append((component, feed_kg, carrier_key))
        for component, feed_kg in (carrier_snapshot.get("salt_phase") or {}).items():
            key = self._normalized_component_key(component)
            proxy = salt_phase_sulfate_proxy.get(key)
            if proxy is not None:
                sulfate_sources.append((component, feed_kg, proxy))
        for component, feed_kg, carrier_key in sulfate_sources:
            entry = foulant_registry.carriers.get(carrier_key)
            if entry is None or entry.reaction_family != "sulfate_decomp":
                continue
            for phase in phase_specs:
                diag = self._dispatch_stage0_foulant_diagnostic({
                    **common,
                    "reaction_family": REACTION_FAMILY_SULFATE_DECOMP,
                    "carrier": entry.carrier_key,
                    "feed_kg": feed_kg,
                    "source_component": component,
                    "T_C": phase["T_C"],
                    "pO2_bar": phase["pO2_bar"],
                })
                if diag is not None:
                    diag["phase"] = phase["phase"]
                    diag["stage0_phase"] = (
                        "phase_1_oxidizing"
                        if int(phase["phase"]) == 1
                        else "phase_2_vacuum"
                    )
                    self._stage0_foulant_diagnostics.append(diag)

        for component, feed_kg in (carrier_snapshot.get("carbonate_feed") or {}).items():
            if feed_kg <= 1e-12:
                continue
            for carrier_name, split_kg in self._expand_carbonate_salts_foulant_feed(
                component, feed_kg,
            ):
                carrier_key = self._resolve_foulant_carrier_key(carrier_name)
                if carrier_key is None:
                    carrier_key = carrier_name
                entry = foulant_registry.carriers.get(carrier_key)
                if entry is None:
                    continue
                if entry.reaction_family == "silicate_displacement":
                    diag = self._dispatch_stage0_foulant_diagnostic({
                        **common,
                        "reaction_family": REACTION_FAMILY_SILICATE_DISPLACEMENT,
                        "carrier": entry.carrier_key,
                        "feed_kg": split_kg,
                        "source_component": component,
                        "T_C": STAGE0_FOULANT_PHASE2_TEMP_C,
                        "melt_sio2_kg": float(melt.get("SiO2", 0.0)),
                    })
                    if diag is not None:
                        diag["stage0_phase"] = "phase_2_vacuum"
                        self._stage0_foulant_diagnostics.append(diag)
                elif entry.reaction_family == "carbonate_decomposition":
                    diag = self._dispatch_stage0_foulant_diagnostic({
                        **common,
                        "reaction_family": REACTION_FAMILY_CARBONATE_DECOMPOSITION,
                        "diagnostic_only": True,
                        "species": entry.carrier_key,
                        "feed_kg": split_kg,
                        "source_component": component,
                        "T_C": STAGE0_FOULANT_PHASE1_TEMP_C,
                    })
                    if diag is not None:
                        diag["stage0_phase"] = "phase_1_oxidizing"
                        self._stage0_foulant_diagnostics.append(diag)

        for component, feed_kg in (carrier_snapshot.get("terminal_slag") or {}).items():
            if not self._is_stage0_refractory_fluoride_component(component):
                continue
            carrier_key = self._resolve_foulant_carrier_key(component) or component
            diag = self._dispatch_stage0_foulant_diagnostic({
                **common,
                "reaction_family": REACTION_FAMILY_INERT_TO_RUMP,
                "carrier": carrier_key,
                "feed_kg": feed_kg,
            })
            if diag is not None:
                self._stage0_foulant_diagnostics.append(diag)

        carbon_row = None
        if feedstock_key:
            carbon_row = (
                self._load_carbon_partition_config()
                .get("phase_partitions", {})
                .get(feedstock_key)
            )
        for component, feed_kg in (carrier_snapshot.get("gas_volatiles") or {}).items():
            key = self._normalized_component_key(component)
            if key not in {
                "c",
                "carbon_content",
                "carbonaceous_organic",
                "organics",
                "hydrocarbons",
            }:
                continue
            if carbon_row is None:
                continue
            diag = self._dispatch_stage0_foulant_diagnostic({
                **common,
                "reaction_family": REACTION_FAMILY_PARTITION_CARBON,
                "carrier": component,
                "feed_kg": feed_kg,
                "carbon_partition_row": carbon_row,
                "phase_specs": phase_specs,
            })
            if diag is not None:
                diag["stage0_phase"] = "phase_1_oxidizing"
                self._stage0_foulant_diagnostics.append(diag)

    @classmethod
    def _stage0_bucket_for_name(cls, component: str) -> Optional[str]:
        key = cls._normalized_component_key(component)
        if key in STAGE0_GAS_COMPONENTS or key.startswith('h2o'):
            return 'gas_volatiles'
        if key.startswith(('co_', 'ch4_', 'nh3_', 'hydrocarbon')):
            return 'gas_volatiles'
        if cls._is_stage0_carbonate_component(component):
            return 'carbonate_feed'
        if cls._is_stage0_cation_sulfate_component(component):
            return 'cation_sulfate_feed'
        if cls._is_stage0_refractory_fluoride_component(component):
            return 'terminal_slag'
        if cls._is_stage0_volatile_fluoride_component(component):
            return 'chloride_salt_phase'
        if cls._is_stage0_chloride_salt_component(component):
            return 'chloride_salt_phase'
        if key in STAGE0_SALT_COMPONENTS:
            return 'salt_phase'
        if key.startswith('sulfuric_acid'):
            return 'salt_phase'
        if key in STAGE0_SULFIDE_COMPONENTS:
            return 'sulfide_matte'
        if key.startswith('s_'):
            return 'sulfide_matte'
        if key in STAGE0_METAL_ALLOY_COMPONENTS:
            return 'metal_alloy'
        if 'alloy' in key or 'feni' in key:
            return 'metal_alloy'
        if key in STAGE0_TERMINAL_SLAG_COMPONENTS:
            return 'terminal_slag'
        if key.startswith(('ree', 'zr', 'th', 'u')):
            return 'terminal_slag'
        return None

    @classmethod
    def _mass_from_wt_pct(cls, value: Any, mass_kg: float) -> Optional[float]:
        number = cls._representative_number(value)
        if number is None:
            return None
        return mass_kg * number / 100.0

    @classmethod
    def _mass_from_kg_per_tonne(
        cls, value: Any, batch_mass_kg: float
    ) -> Optional[float]:
        number = cls._representative_number(value)
        if number is None:
            return None
        return batch_mass_kg * number / 1000.0

    @classmethod
    def _mass_from_declared_wt_pct(
        cls, value: Any, mass_kg: float, field: str
    ) -> Optional[float]:
        number = cls._declared_nonnegative_number(value, field)
        if number is None:
            return None
        return mass_kg * number / 100.0

    @classmethod
    def _mass_from_declared_kg_per_tonne(
        cls, value: Any, batch_mass_kg: float, field: str
    ) -> Optional[float]:
        number = cls._declared_nonnegative_number(value, field)
        if number is None:
            return None
        return batch_mass_kg * number / 1000.0

    @staticmethod
    def _declared_nonnegative_number(value: Any, field: str) -> Optional[float]:
        if value is None:
            raise ValueError(
                f'{field} must be a finite non-negative number or [low, high] range'
            )
        if is_declared_real_scalar(value) and isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                if not is_declared_real_scalar(
                    value[0],
                    allow_numeric_str=True,
                ) or not is_declared_real_scalar(
                    value[1],
                    allow_numeric_str=True,
                ):
                    raise TypeError
                low = float(value[0])
                high = float(value[1])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f'{field} must be a finite non-negative number or [low, high] range'
                ) from exc
            if (
                not math.isfinite(low)
                or not math.isfinite(high)
                or low < 0.0
                or high < 0.0
            ):
                raise ValueError(
                    f'{field} must be a finite non-negative number or [low, high] range'
                )
            number = (low + high) / 2.0
        else:
            raise ValueError(
                f'{field} must be a finite non-negative number or [low, high] range'
            )
        if not math.isfinite(number) or number < 0.0:
            raise ValueError(
                f'{field} must be a finite non-negative number or [low, high] range'
            )
        return number

    @staticmethod
    def _representative_number(value: Any) -> Optional[float]:
        if is_declared_real_scalar(value) and isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                if not is_declared_real_scalar(
                    value[0],
                    allow_numeric_str=True,
                ) or not is_declared_real_scalar(
                    value[1],
                    allow_numeric_str=True,
                ):
                    raise TypeError
                return (
                    float(value[0]) + float(value[1])
                ) / 2.0
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _component_name_from_field(raw_name: str) -> str:
        for suffix in ('_wt_pct', '_kg_per_tonne'):
            if raw_name.endswith(suffix):
                return raw_name[:-len(suffix)]
        return raw_name

    @staticmethod
    def _normalized_component_key(component: str) -> str:
        return component.strip().lower().replace('-', '_').replace(' ', '_')

    def start_campaign(self, campaign: CampaignPhase):
        """Begin a campaign phase.  Sets atmosphere, temp targets, etc."""
        if self.melt.hour == 0:
            self._resolve_liquid_fraction_provider()
        overhead_headspace_config = self._resolve_overhead_headspace_config(
            campaign
        )
        condenser_geometry_config = self._resolve_condenser_geometry_config(
            campaign
        )
        freeze_gate_config = self._resolve_freeze_gate_config(campaign)

        self.melt.campaign = campaign
        self.melt.campaign_hour = 0
        if campaign == CampaignPhase.C0:
            self.campaign_mgr.c0_exit_prediction = None
            self.campaign_mgr.last_c0_exit = None
            self.campaign_mgr.c0_remaining_budget_exit = None
            self.campaign_mgr.c0_forecast_adjustment_notices = []
            self._pending_c0_forecast_adjustment_notices = []
            # Train alkali only. Solid Na left on the cartridge residue
            # is excluded on purpose; this field is not total alkali capture.
            self._c0_start_train_alkali_kg = (
                self._c0_nak_mass_kg_from_atom_moles(
                    self.atom_ledger.atom_moles_by_account(
                        'process.condensation_train'
                    )
                )
            )
        self.paused_for_decision = False
        self.pending_decision = None

        # Record start state for campaign summary
        self._campaign_start_hour = self.melt.hour
        self._campaign_start_mass = self.melt.total_mass_kg
        self._campaign_start_composition = dict(self.melt.composition_kg)
        self._campaign_start_condensation = dict(self.train.total_by_species())
        self._campaign_start_electrical_plus_evaporation_energy = (
            self.energy_electrical_plus_evaporation_cumulative_kWh
        )
        self._campaign_start_O2 = self._oxygen_total_kg()

        # Configure atmosphere and targets from setpoints
        self.campaign_mgr.configure_campaign(self.melt, campaign)
        self.campaign_mgr.apply_collection_route(self.melt, self.train)
        self.melt.validate_melt_pressures()
        self._configure_overhead_headspace(
            campaign,
            headspace_config=overhead_headspace_config,
            condenser_geometry_config=condenser_geometry_config,
        )
        self._configure_freeze_gate(campaign, freeze_gate_config=freeze_gate_config)
        self._refresh_oxygen_reservoir_without_exchange(
            exchange_direction='none:campaign_start',
        )
        if campaign == CampaignPhase.C0:
            # Equipment sizing owns the runtime crucible area, pipe, and
            # condenser geometry used by the C0 transport calculation.
            # Apply it before forecasting so the predicted exit matches the
            # geometry the first C0 step will use.
            self._get_turbine_spec()
            self._refresh_c0_exit_prediction()

        # Initialize shuttle inventory when entering C3 phases
        if campaign in (CampaignPhase.C3_K, CampaignPhase.C3_NA):
            self._init_shuttle_inventory(campaign)
        if campaign == CampaignPhase.C3_NA and self.record.path == 'A_staged':
            self._recompute_staged_na_fe_hold_setpoint()

        if campaign == CampaignPhase.C4:
            self._last_c4_refusal_diagnostic = {}
            self._c4_campaign_refused = False

        # Initialize thermite Mg inventory when entering C6
        if campaign == CampaignPhase.C6:
            self._last_c6_refusal_diagnostic = {}
            self._c6_campaign_refused = False
            self._init_thermite_inventory()

        if campaign == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            self._c7_aluminothermic_applied = False
            self._c7_ca_shuttle_applied = False
            self._init_c7_al_credit()

        # Initialize MRE voltage sequence and reset step tracking      [Step 9c]
        if campaign in (CampaignPhase.MRE_BASELINE, CampaignPhase.C5):
            self._mre_voltage_sequence = self._build_mre_voltage_sequence()
            self._mre_voltage_step_idx = 0
            self._mre_hold_hours = 0
            self._mre_effective_current_A = 0.0
            self._mre_rung_ever_effective = False
            self._mre_decomposition_voltage_status_by_oxide = {}
            self._mre_effective_voltage_margin_V_by_oxide = {}
            self._mre_effective_voltage_margin_temperature_C = None
            self.melt.mre_low_current_hours = 0
            # Ladder bookkeeping must not leak across campaign (re)starts:
            # a sticky complete flag/key would trip the C5 endpoint (or
            # short-circuit the ladder) on the first hour of a fresh C5.
            self.melt.mre_c5_ladder_complete = False
            self.melt.mre_c5_on_final_rung = None
            self.melt.mre_declared_rung_V = 0.0
            if hasattr(self, '_mre_c5_sequence_complete_key'):
                del self._mre_c5_sequence_complete_key

        # Pass C4 max temp to campaign manager
        self.campaign_mgr.c4_max_temp_C = self.c4_max_temp_C

    def _refresh_c0_exit_prediction(self) -> None:
        """Recompute the stored C0 exit after a live C0 setpoint change."""
        self.campaign_mgr.c0_exit_prediction = self._predict_c0_exit()

    @staticmethod
    def _c0_nak_mass_kg_from_atom_moles(
        atom_moles: Mapping[str, float],
        *,
        starting_mass_kg: float = 0.0,
    ) -> float:
        mass_kg = float(starting_mass_kg)
        for element in ('Na', 'K'):
            mass_kg += (
                float(atom_moles.get(element, 0.0))
                * ATOMIC_WEIGHTS_G_PER_MOL[element]
                / 1000.0
            )
        return mass_kg

    def _handle_c0_forecast_adjustment(self, adjusted_field: str) -> None:
        if self.melt.campaign != CampaignPhase.C0:
            return
        # CampaignManager's endpoint logic reads this campaign-local counter;
        # the core increments it only after a completed hourly snapshot.
        campaign_hour = int(self.melt.campaign_hour)
        if campaign_hour == 0:
            self._refresh_c0_exit_prediction()
            return
        remaining_hold_budget_hr = max(
            0.0,
            self.campaign_mgr._max_hold_hr(CampaignPhase.C0)
            - campaign_hour,
        )
        stored_prediction = self.campaign_mgr.c0_exit_prediction
        preferred_exit_temperature_C = (
            stored_prediction.get('T_exit_C')
            if isinstance(stored_prediction, Mapping)
            else None
        )
        prediction = self._predict_c0_exit(
            remaining_hold_budget_hr=remaining_hold_budget_hr,
            preferred_exit_temperature_C=preferred_exit_temperature_C,
        )
        self.campaign_mgr.c0_remaining_budget_exit = None
        prediction_status = prediction.get("prediction_status")
        unexpected_evaluation_failure = (
            isinstance(prediction_status, str)
            and prediction_status.startswith("unavailable:")
        )
        forecast_applied = prediction_status in {
            "ok",
            "no_candidate_fits_remaining_budget",
        }
        if forecast_applied or unexpected_evaluation_failure:
            self.campaign_mgr.c0_exit_prediction = prediction
        if (
            prediction_status == "no_candidate_fits_remaining_budget"
            or unexpected_evaluation_failure
        ):
            self.campaign_mgr.record_c0_remaining_budget_exit(
                prediction,
                campaign_hour=campaign_hour,
                remaining_budget_hr=remaining_hold_budget_hr,
            )
        notice = self.campaign_mgr.record_c0_forecast_adjustment(
            adjusted_field,
            campaign_hour,
            loss_budget_re_evaluated=forecast_applied,
        )
        self._pending_c0_forecast_adjustment_notices.append(notice)

    def is_complete(self) -> bool:
        # C4 typed endpoint refusal is a non-resumable terminal latch
        # (no AUTO_APPLY into C6). Bare step loops that only poll
        # is_complete() must terminate; otherwise post-refusal hours keep
        # advancing forever with next_campaign=None (b-147 C4 liveness hole:
        # acquisition refused while transport-throttled, then T coasts to the
        # hold target and spins). Run-executor already treated the latch as
        # terminal via _last_c4_refusal_diagnostic; is_complete must agree.
        return (
            self.melt.campaign == CampaignPhase.COMPLETE
            or bool(self._c4_campaign_refused)
        )

    @staticmethod
    def _diagnostic_target_species(value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,)
        if isinstance(value, (list, tuple)):
            targets = []
            for item in value:
                if item is None:
                    continue
                target = str(item)
                if target:
                    targets.append(target)
            return tuple(targets)
        return ()

    @staticmethod
    def _diagnostic_optional_float(
        cfg: Mapping[str, Any],
        key: str,
    ) -> tuple[Optional[float], str]:
        if key not in cfg or cfg.get(key) is None:
            return None, f"no {key} set"
        try:
            value = float(cfg[key])
        except (TypeError, ValueError) as exc:
            return None, f"invalid {key}: {exc}"
        if not math.isfinite(value):
            return None, f"invalid {key}: non-finite"
        return value, "set"

    _OVERLAP_EVAPORATION_RATE_EPS_KG_HR = 1e-6
    _EVAP_PLANE_SELECTIVITY_EPS_KG_HR = 1e-12

    def _c2a_staged_selectivity_targets(
        self,
        rates: Mapping[str, float],
    ) -> tuple[str, ...]:
        if self.melt.campaign != CampaignPhase.C2A_STAGED:
            return ()
        stage_getter = getattr(
            self.campaign_mgr,
            "_c2a_staged_active_stage",
            None,
        )
        stage = (
            stage_getter(self.melt.campaign_hour)
            if callable(stage_getter)
            else None
        )
        if not isinstance(stage, Mapping):
            return ()

        available_species = set(rates)
        return tuple(
            species
            for species in self._diagnostic_target_species(stage.get("target_species"))
            if species in available_species
        )

    def _evap_plane_selectivity_diagnostic(
        self, evap_flux: EvaporationFlux,
    ) -> Dict[str, Any]:
        rates: Dict[str, float] = {}
        for species, raw_rate in sorted((evap_flux.species_kg_hr or {}).items()):
            try:
                rate = float(raw_rate)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rate) or rate <= self._EVAP_PLANE_SELECTIVITY_EPS_KG_HR:
                continue
            rates[str(species)] = rate

        total_flux = sum(rates.values())
        diagnostic: Dict[str, Any] = {
            "total_flux_kg_hr": total_flux,
            "per_species_fraction": {},
        }
        if total_flux <= self._EVAP_PLANE_SELECTIVITY_EPS_KG_HR:
            return diagnostic

        diagnostic["per_species_fraction"] = {
            species: rate / total_flux
            for species, rate in rates.items()
        }
        target_species = self._c2a_staged_selectivity_targets(rates)
        if target_species:
            target_flux = sum(rates.get(species, 0.0) for species in target_species)
            diagnostic.update({
                "target_species": list(target_species),
                "target_flux_kg_hr": target_flux,
                "target_selectivity": target_flux / total_flux,
            })
        return diagnostic

    @staticmethod
    def _endpoint_species_monitored(cfg: Mapping[str, Any]) -> tuple[str, ...]:
        for key in ("endpoint", "soft_endpoint"):
            endpoint = cfg.get(key)
            if not isinstance(endpoint, Mapping):
                continue
            monitored = PyrolysisSimulator._diagnostic_target_species(
                endpoint.get("species_monitored"))
            if monitored:
                return monitored
        return ()

    def _update_overlap_evaporation_diagnostic(
        self, evap_flux: EvaporationFlux,
    ) -> None:
        """Report off-target evaporation without gating campaign completion.

        Campaign ``target_species`` drives completion contracts only. Species
        assigned to later campaigns (e.g. Mg during C2A) must remain visible
        when their vapor windows overlap the current thermal regime.
        """
        config_getter = getattr(self.campaign_mgr, "_campaign_config", None)
        cfg = config_getter(self.melt.campaign) if callable(config_getter) else {}
        if not isinstance(cfg, Mapping):
            cfg = {}
        target_species = self._diagnostic_target_species(cfg.get("target_species"))
        target_set = set(target_species)
        endpoint_watch = set(self._endpoint_species_monitored(cfg))
        off_target: Dict[str, Dict[str, Any]] = {}
        for species, raw_rate in sorted((evap_flux.species_kg_hr or {}).items()):
            rate_kg_hr = float(raw_rate)
            if rate_kg_hr <= self._OVERLAP_EVAPORATION_RATE_EPS_KG_HR:
                continue
            if species in target_set:
                continue
            stage_number = designated_stage_number(species)
            off_target[species] = {
                "rate_kg_hr": rate_kg_hr,
                "designated_stage_number": stage_number,
                "future_campaign_stage_targets": list(
                    target_species_for_stage_number(stage_number)
                ) if stage_number is not None else [],
                "listed_in_endpoint_watch": (
                    species in endpoint_watch if endpoint_watch else None
                ),
                "gates_completion": False,
            }
        self._last_overlap_evaporation_diagnostic = {
            "campaign": self.melt.campaign.name,
            "campaign_hour": self.melt.campaign_hour,
            "temperature_C": self.melt.temperature_C,
            "completion_target_species": target_species,
            "endpoint_species_monitored": tuple(sorted(endpoint_watch)),
            "off_target_evaporation": off_target,
            "off_target_total_kg_hr": sum(
                row["rate_kg_hr"] for row in off_target.values()
            ),
        }

    def _update_extraction_completeness_diagnostic(self) -> None:
        config_getter = getattr(self.campaign_mgr, "_campaign_config", None)
        cfg = config_getter(self.melt.campaign) if callable(config_getter) else {}
        if not isinstance(cfg, Mapping):
            cfg = {}
        target_species = self._diagnostic_target_species(
            cfg.get("target_species"))
        if not target_species:
            self._last_extraction_completeness_diagnostic = {}
            return

        threshold, threshold_status = self._diagnostic_optional_float(
            cfg, "target_yield_threshold")
        if threshold is None and threshold_status == "no target_yield_threshold set":
            threshold_status = "no threshold set"
        max_hold_hr, max_hold_status = self._diagnostic_optional_float(
            cfg, "max_hold_hr")
        base = {
            "campaign": self.melt.campaign.name,
            "campaign_hour": self.melt.campaign_hour,
            "target_species": target_species,
            "target_yield_threshold": threshold,
            "target_yield_threshold_status": threshold_status,
            "max_hold_hr": max_hold_hr,
            "max_hold_hr_status": max_hold_status,
        }

        try:
            queries = AccountingQueries(self)
            products = queries.product_ledger()
            rump = queries.terminal_rump_by_species()
            spent_reductant_residue = (
                queries.spent_reductant_residue_by_species()
            )
            by_target = extraction_completeness_by_target(
                target_species,
                DEFAULT_RESIDUAL_SPECIES_BY_TARGET,
                products,
                rump,
                process_inventory_residual_kg=spent_reductant_residue,
                require_residual_species=True,
            )
            campaign_key = self.campaign_mgr._campaign_config_key(
                self.melt.campaign)
            contract_by_target = {
                contract.target_key: contract
                for contract in completion_contracts_for_campaign(
                    self.setpoints,
                    campaign_key,
                )
            }
            for target in target_species:
                contract = contract_by_target.get(target)
                if contract is None:
                    by_target[target] = TargetExtractionCompleteness(
                        target,
                        None,
                        0.0,
                        0.0,
                        0.0,
                        "unknown: no completion contract",
                    )
                    continue
                try:
                    by_target[target] = vapor_contract_completeness(
                        contract,
                        queries,
                    )
                except CompletionContractBlocked as exc:
                    by_target[target] = TargetExtractionCompleteness(
                        target,
                        None,
                        0.0,
                        0.0,
                        0.0,
                        f"blocked: {exc}",
                        contract_id=contract.contract_id,
                    )
        except Exception as exc:
            by_target = {
                target: None
                for target in target_species
            }
            query_error = f"unknown: {exc}"
        else:
            query_error = ""

        completeness: Dict[str, Optional[float]] = {}
        detail: Dict[str, Dict[str, Any]] = {}
        soft: Dict[str, Dict[str, Any]] = {}
        for target in target_species:
            result = by_target.get(target)
            if result is None:
                fraction = None
                reason = query_error or "unknown: no result"
                product_mol = residual_mol = denom_mol = None
                wall_mol = reagent_mol = gross_product_mol = None
                contract_id = ""
                feedstock_recovered_reagent_mol = None
                credit_line_reagent_mol = None
                external_additive_reagent_mol = None
                denominator_basis_source = None
            else:
                fraction = result.completeness_fraction
                reason = result.reason
                product_mol = result.product_target_equiv_mol
                residual_mol = result.residual_target_equiv_mol
                denom_mol = result.denominator_target_equiv_mol
                wall_mol = result.wall_deposit_target_equiv_mol
                reagent_mol = result.reagent_target_equiv_mol
                gross_product_mol = result.gross_product_target_equiv_mol
                contract_id = result.contract_id
                feedstock_recovered_reagent_mol = (
                    result.feedstock_recovered_reagent_target_equiv_mol
                )
                credit_line_reagent_mol = result.credit_line_reagent_target_equiv_mol
                external_additive_reagent_mol = (
                    result.external_additive_reagent_target_equiv_mol
                )
                denominator_basis_source = result.denominator_basis_source
            completeness[target] = fraction
            detail[target] = {
                "product_target_equiv_mol": product_mol,
                "residual_target_equiv_mol": residual_mol,
                "denominator_target_equiv_mol": denom_mol,
                "wall_deposit_target_equiv_mol": wall_mol,
                "reagent_target_equiv_mol": reagent_mol,
                "gross_product_target_equiv_mol": gross_product_mol,
                "contract_id": contract_id,
                "feedstock_recovered_reagent_target_equiv_mol": (
                    feedstock_recovered_reagent_mol
                ),
                "credit_line_reagent_target_equiv_mol": credit_line_reagent_mol,
                "external_additive_reagent_target_equiv_mol": (
                    external_additive_reagent_mol
                ),
                "denominator_basis_source": denominator_basis_source,
                "reason": reason,
            }
            if fraction is None:
                soft[target] = {
                    "would_advance": None,
                    "reason": reason,
                }
            elif threshold is None:
                soft[target] = {
                    "would_advance": None,
                    "reason": threshold_status,
                }
            else:
                soft[target] = {
                    "would_advance": fraction >= threshold,
                    "reason": "threshold set",
                }

        aggregate = aggregate_extraction_completeness(by_target, target_species)
        aggregate_status = (
            "n/a"
            if aggregate.completeness_fraction is None
            else "ok"
        )
        if aggregate.completeness_fraction is None:
            aggregate_soft = {
                "would_advance": None,
                "reason": aggregate.reason,
            }
        elif threshold is None:
            aggregate_soft = {
                "would_advance": None,
                "reason": threshold_status,
            }
        else:
            aggregate_soft = {
                "would_advance": aggregate.completeness_fraction >= threshold,
                "reason": "threshold set",
            }

        liquid_fraction = None
        hard_would_advance = None
        hard_reason = "freeze gate disabled"
        if self._freeze_gate_enabled():
            try:
                raw_liquid_fraction = self._freeze_gate_liquid_fraction_factor()
            except Exception as exc:
                hard_reason = f"unknown: {exc}"
            else:
                liquid_fraction = float(raw_liquid_fraction)
                hard_regime_diagnostic: dict[str, Any] = {}
                hard_would_advance = (
                    melt_regime(
                        liquid_fraction=liquid_fraction,
                        epsilon=0.0,
                        invalid_liquid_fraction_regime=MeltRegime.PARTIAL,
                        diagnostic=hard_regime_diagnostic,
                        diagnostic_site='core.extraction_hard_floor',
                        legacy_predicate='liquid_fraction == 0.0',
                    )
                    == MeltRegime.FROZEN
                )
                hard_reason = "freeze gate enabled"

        cap_would_advance = None
        cap_reason = max_hold_status
        if max_hold_hr is not None:
            cap_would_advance = self.melt.campaign_hour >= max_hold_hr
            cap_reason = "max_hold_hr set"

        self._last_extraction_completeness_diagnostic = {
            **base,
            "completeness_by_target_species": completeness,
            "aggregate_completeness_fraction": aggregate.completeness_fraction,
            "aggregate_worst_target_species": aggregate.worst_target_species,
            "aggregate_status": aggregate_status,
            "aggregate_reason": aggregate.reason,
            "aggregate_policy": aggregate.aggregation,
            "detail_by_target_species": detail,
            "process_inventory_spent_reductant_kg": spent_reductant_residue,
            "would_be_soft_advance_by_target_species": soft,
            "would_be_soft_advance_aggregate": aggregate_soft,
            "liquid_fraction": liquid_fraction,
            "would_be_hard_floor_advance": hard_would_advance,
            "hard_floor_status": hard_reason,
            "would_be_cap_advance": cap_would_advance,
            "cap_status": cap_reason,
        }
        if self._freeze_gate_enabled() and 'hard_regime_diagnostic' in locals():
            self._last_extraction_completeness_diagnostic.update(
                hard_regime_diagnostic
            )

    def _record_subsolidus_bakeout(self, diagnostic: Dict[str, Any]) -> Dict[str, Any]:
        """Keep C0 bakeout evidence. A later non-C0 hour must not wipe it."""
        self._last_subsolidus_bakeout = diagnostic
        if diagnostic.get("skipped") == "not_c0":
            return diagnostic
        history = getattr(self, "_subsolidus_bakeout_by_hour", None)
        if not isinstance(history, list):
            history = []
            self._subsolidus_bakeout_by_hour = history
        history.append(diagnostic)
        return diagnostic

    def _apply_c0_bakeout(
        self,
        *,
        liquid_fraction: Any,
        evaluator_loader=None,
        seam_refusal_for=None,
        headspace_mbar: Mapping[str, Any] | None = None,
        temperature_K: float | None = None,
        admitted_gas_kg_hr: Mapping[str, Any] | None = None,
        solid_host_area_m2: Any = None,
        alpha: Mapping[str, Any] | None = None,
        commit_release: bool = True,
    ) -> Dict[str, Any]:
        """Price C0 subsolidus hosts and commit only an admitted extent.

        S2 and SO2 are refused at the channel seam until a runtime owner
        and a C0 temperature domain exist. A refused row does not call
        the flux provider and does not change the ledger. First melt
        moves the remaining hosts and CaO/MgO once; metal iron stays.
        """
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_SUBSOLIDUS_HANDOFF,
        )
        from simulator.subsolidus_bakeout import (
            BAKEOUT_HOST_IDENTITY,
            FOULANT_ACCOUNT,
            OPENIMCC_UNAVAILABLE_REASON,
            SALT_FEED_ACCOUNT,
            SUBSOLIDUS_STEP_DURATION_HR,
            first_melt_backstop,
            gas_partials_Pa_from_headspace_mbar,
            handoff_mol_maps,
            host_inventory_row,
            load_subsolidus_evaluator,
            mol_maps_for_extents,
            partition_openimcc_results,
            production_seam_refusal,
            reactions_at_accepted_extents,
            redox_notice_for_feedstock,
        )

        self._subsolidus_pending_release = None
        if temperature_K is None:
            temperature_K = float(self.melt.temperature_C) + 273.15
        feedstock_key = str(
            getattr(self.record, "feedstock_key", "")
            or getattr(self, "_batch_feedstock_key", "")
            or ""
        )
        melting = first_melt_backstop(liquid_fraction)
        if self.melt.campaign == CampaignPhase.C0:
            self.campaign_mgr.c0_first_melt_backstop = melting
        if melting and not self._subsolidus_handed_off:
            debits, credits = handoff_mol_maps(
                self.atom_ledger.mol_by_account(SALT_FEED_ACCOUNT),
                self.atom_ledger.mol_by_account(FOULANT_ACCOUNT),
            )
            if debits or credits:
                self._dispatch_and_commit(
                    ChemistryIntent.STAGE0_PRETREATMENT,
                    control_inputs={
                        "reaction_family": REACTION_FAMILY_SUBSOLIDUS_HANDOFF,
                        "mol_debits": debits,
                        "mol_credits": credits,
                    },
                    transition_source="subsolidus_handoff",
                )
            self._subsolidus_handed_off = True
            self._subsolidus_committed_kg_hr_by_species = {}
            return self._record_subsolidus_bakeout({
                "temperature_K": float(temperature_K),
                "kinetics": STAGE0_RELEASE_KINETICS,
                "notice": redox_notice_for_feedstock(feedstock_key),
                "reactions": [],
                "provider_status": None,
                "provider_reason": None,
                "committed": False,
                "handoff": True,
                "released_kg_hr_by_species": {},
            })
        if self.melt.campaign != CampaignPhase.C0:
            self._subsolidus_committed_kg_hr_by_species = {}
            diagnostic = {
                "skipped": "not_c0",
                "committed": False,
                "handoff": False,
            }
            self._last_subsolidus_bakeout = diagnostic
            return diagnostic

        salt_mol = dict(self.atom_ledger.mol_by_account(SALT_FEED_ACCOUNT) or {})
        hosts = []
        host_remaining: Dict[str, float] = {}
        for species_id in sorted(BAKEOUT_HOST_IDENTITY):
            remaining = float(salt_mol.get(species_id, 0.0) or 0.0)
            if remaining <= 0.0:
                continue
            hosts.append(host_inventory_row(species_id, remaining))
            host_remaining[species_id] = remaining

        rows: list[Dict[str, Any]] = []
        provider_reactions: list[Dict[str, Any]] = []
        pressures_Pa: Dict[str, float] = {}
        if hosts:
            loader = evaluator_loader or load_subsolidus_evaluator
            evaluator = loader()
            if evaluator is None:
                rows = [
                    {
                        "host_species_id": str(host["species_id"]),
                        "status": "unavailable",
                        "reason": OPENIMCC_UNAVAILABLE_REASON,
                    }
                    for host in hosts
                ]
            else:
                headspace = (
                    self._melt_headspace_composition_mbar
                    if headspace_mbar is None
                    else headspace_mbar
                )
                results = evaluator(
                    hosts=hosts,
                    temperature_K=float(temperature_K),
                    gas_partial_pressures_Pa=gas_partials_Pa_from_headspace_mbar(
                        headspace
                    ),
                    condensed_phase_activities={},
                    oxygen_fugacity_Pa=None,
                )
                partitioned = partition_openimcc_results(
                    hosts,
                    results,
                    host_remaining_mol=host_remaining,
                    temperature_K=float(temperature_K),
                    seam_refusal_for=seam_refusal_for or production_seam_refusal,
                )
                rows = list(partitioned["rows"])
                provider_reactions = list(partitioned["provider_reactions"])
                pressures_Pa = dict(partitioned["vapour_batch_flux_pressures_Pa"])

        provider_status = None
        provider_reason = None
        provider_diagnostic: Dict[str, Any] = {}
        committed = False
        if provider_reactions:
            molar_mass_kg_mol: Dict[str, float] = {}
            for reaction in provider_reactions:
                for term in reaction.get("stoichiometry") or ():
                    species = str(term.get("species_id") or "")
                    if not species or species in molar_mass_kg_mol:
                        continue
                    molar_mass_kg_mol[species] = resolve_species_formula(
                        species,
                        self.species_formula_registry,
                    ).molar_mass_kg_per_mol()
            train = getattr(self, "_volatiles_train_spec", None)
            throughput = getattr(train, "max_throughput_kg_hr", None)
            if not isinstance(throughput, (int, float)) or isinstance(throughput, bool):
                throughput = 0.0
            headspace = (
                self._melt_headspace_composition_mbar
                if headspace_mbar is None
                else headspace_mbar
            )
            flux_controls: Dict[str, Any] = {
                "solid_host_bakeout": True,
                "vapour_batch_flux_pressures_Pa": pressures_Pa,
                "overhead_partials_Pa": gas_partials_Pa_from_headspace_mbar(
                    headspace
                ),
                "molar_mass_kg_mol": molar_mass_kg_mol,
                "reactions": provider_reactions,
                "max_throughput_kg_hr": float(throughput),
                "dt_hr": SUBSOLIDUS_STEP_DURATION_HR,
                "admitted_gas_kg_hr": dict(admitted_gas_kg_hr or {}),
            }
            if solid_host_area_m2 is not None:
                flux_controls["solid_host_area_m2"] = solid_host_area_m2
            if alpha is not None:
                flux_controls["alpha"] = dict(alpha)
            flux_result = self._dispatch_only(
                ChemistryIntent.EVAPORATION_FLUX,
                control_inputs=flux_controls,
            )
            provider_status = flux_result.status
            provider_diagnostic = dict(flux_result.diagnostic or {})
            provider_reason = provider_diagnostic.get("reason")
            if flux_result.status == "ok":
                selected = reactions_at_accepted_extents(
                    provider_reactions,
                    provider_diagnostic.get("accepted_extent_mol_by_reaction") or {},
                )
                debits, credits = mol_maps_for_extents(selected)
                if debits or credits:
                    if commit_release:
                        self._commit_subsolidus_bakeout_release(debits, credits)
                        committed = True
                    else:
                        # The step commits this after the combined-species
                        # transport decision, and not before it.
                        self._subsolidus_pending_release = (debits, credits)

        released_kg = {}
        if committed or self._subsolidus_pending_release is not None:
            released_kg = dict(
                provider_diagnostic.get("released_kg_hr_by_species") or {}
            )
        self._subsolidus_committed_kg_hr_by_species = released_kg

        diagnostic = {
            "temperature_K": float(temperature_K),
            "kinetics": STAGE0_RELEASE_KINETICS,
            "notice": redox_notice_for_feedstock(feedstock_key),
            "reactions": rows,
            "provider_status": provider_status,
            "provider_reason": provider_reason,
            "committed": committed,
            "handoff": False,
            "released_kg_hr_by_species": released_kg,
        }
        if provider_status == "ok":
            for key in (
                "hk_demand_mol_by_species",
                "hk_demand_mol_hr_by_species",
                "hk_demand_peak_mol_hr_by_species",
                "hk_demand_kg_hr_by_species",
                "hk_demand_peak_kg_hr_by_species",
                "pump_peak_demand_kg_hr",
                "released_mol_by_species",
                "release_mol_hr_by_species",
                "accepted_extent_mol_by_reaction",
                "pump_scale",
            ):
                if key in provider_diagnostic:
                    diagnostic[key] = provider_diagnostic[key]
        return self._record_subsolidus_bakeout(diagnostic)

    def _c0_pipe_capacity_kg_hr(
        self,
        inlet_flux: EvaporationFlux,
    ) -> float:
        """Return C0 exhaust capacity from the same owner used by the live cap."""
        state = self.overhead_model.estimate_transport_state(
            inlet_flux,
            self.melt,
            p_downstream_bar=self._headspace_downstream_pressure_bar(None),
        )
        capacity = float(state["pipe_conductance_kg_hr"])
        if not math.isfinite(capacity) or capacity < 0.0:
            raise ValueError(
                "pipe_conductance_kg_hr must be finite and non-negative; "
                f"got {capacity!r}"
            )
        return capacity

    @staticmethod
    def _c0_capacity_scale(demand_kg_hr: float, capacity_kg_hr: float) -> float:
        if demand_kg_hr <= 0.0 or demand_kg_hr <= capacity_kg_hr:
            return 1.0
        return 0.0 if capacity_kg_hr == 0.0 else capacity_kg_hr / demand_kg_hr

    def _predict_c0_exit(
        self,
        *,
        alkali_retention_budget_fraction: float | None = None,
        p_total_mbar: float | None = None,
        pO2_mbar: float | None = None,
        remaining_hold_budget_hr: float | None = None,
        preferred_exit_temperature_C: float | None = None,
    ) -> dict[str, Any]:
        """Predict C0 exit in a detached simulator context."""
        context, unavailable_status = self._build_c0_forecast_context()
        if context is None:
            prediction_status = unavailable_status
            refusal_detail = None
            if isinstance(unavailable_status, _C0ForecastContextRefusal):
                prediction_status = unavailable_status.prediction_status
                refusal_detail = dict(unavailable_status.detail)
            cfg = self.campaign_mgr._campaign_config(CampaignPhase.C0)
            budget_raw = (
                cfg.get('alkali_retention_budget_fraction')
                if alkali_retention_budget_fraction is None
                else alkali_retention_budget_fraction
            )
            try:
                budget = float(budget_raw)
            except (TypeError, ValueError):
                budget = None
            return {
                'T_exit_C': None,
                't_evac_hr': None,
                'Na_plus_K_to_train_kg': None,
                'Na_plus_K_feed_loss_fraction': None,
                'alkali_retention_budget_fraction': budget,
                'budget_authority': 'owner:d-244',
                'budget_provenance': 'owner d-244, purity limit',
                'phase_state': 'unknown; analytical liquid-law extrapolated',
                'phase_state_ticket': 't-1460',
                'release_curves': 'uncertified (t-1417)',
                'prediction_status': prediction_status,
                **(
                    {'remaining_hold_budget_hr': float(remaining_hold_budget_hr)}
                    if remaining_hold_budget_hr is not None
                    else {}
                ),
                **(
                    {'forecast_context_refusal_detail': refusal_detail}
                    if refusal_detail is not None
                    else {}
                ),
            }
        try:
            prediction = context._evaluate_c0_exit_forecast(
                alkali_retention_budget_fraction=(
                    alkali_retention_budget_fraction
                ),
                p_total_mbar=p_total_mbar,
                pO2_mbar=pO2_mbar,
                remaining_hold_budget_hr=remaining_hold_budget_hr,
                preferred_exit_temperature_C=preferred_exit_temperature_C,
            )
        finally:
            # The context is dropped with the prediction. Publish the
            # parent registry, which the forecast shares, onto this simulator.
            from simulator.vapour_rail.run_disclosure import RunDisclosure

            parent_registry = getattr(self, '_law_disclosure_registry', None)
            if (
                isinstance(parent_registry, RunDisclosure)
                and not parent_registry.computation
            ):
                self.law_disclosures = parent_registry.snapshot()
        forecast_engine = getattr(context, '_c0_forecast_engine', None)
        if forecast_engine is not None:
            prediction['forecast_engine'] = forecast_engine
        return prediction

    @staticmethod
    def _c0_forecast_engine_name(backend: Any) -> str | None:
        if backend is None:
            return ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
        name = getattr(backend, 'backend_name', None)
        if not name or str(name).strip().lower() == 'unknown':
            name = getattr(backend, 'name', None)
        if not name:
            return None
        canonical_name = canonical_backend_name(str(name))
        if canonical_name not in C0_FORECAST_ENGINE_NAMES:
            return None
        return canonical_name

    def _build_c0_forecast_context(
        self,
    ) -> tuple['PyrolysisSimulator | None', str | _C0ForecastContextRefusal]:
        """Build an evaluator with private mutable owners for a C0 forecast."""
        backend_factory = getattr(self, '_c0_forecast_backend_factory', None)
        try:
            if self.backend is None:
                # backend=None is the live internal-analytical execution path;
                # keep the forecast on that same path, not another engine.
                forecast_backend = None
                forecast_engine = ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
            elif type(self.backend) is InternalAnalyticalBackend:
                # This backend delegates equilibrium to the same core
                # internal-analytical model, so give the forecast a fresh handle.
                forecast_backend = InternalAnalyticalBackend()
                forecast_backend.initialize({})
                forecast_engine = ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
            elif callable(backend_factory):
                forecast_backend = backend_factory()
                forecast_engine = self._c0_forecast_engine_name(
                    forecast_backend
                )
                live_engine = self._c0_forecast_engine_name(self.backend)
                if (
                    forecast_backend is None
                    or forecast_backend is self.backend
                    or type(forecast_backend) is not type(self.backend)
                    or forecast_engine is None
                    or live_engine is None
                    or forecast_engine != live_engine
                ):
                    return None, 'unavailable_forecast_backend'
            else:
                return None, 'unavailable_forecast_backend'
        except Exception as exc:
            return None, _C0ForecastContextRefusal(
                exc,
                prediction_status='unavailable_forecast_backend',
            )

        live_store = getattr(self, '_pt0_determinism_store', None)
        forecast_store = None
        if live_store is not None:
            clone_store = getattr(live_store, 'clone_for_forecast', None)
            if not callable(clone_store):
                return None, 'unavailable_forecast_cache'
            try:
                forecast_store = clone_store()
            except Exception as exc:
                return None, _C0ForecastContextRefusal(
                    exc,
                    prediction_status='unavailable_forecast_cache',
                )
            if forecast_store is live_store:
                return None, 'unavailable_forecast_cache'

        context = type(self).__new__(type(self))
        try:
            # C0 forecasts sweep temperature on a detached copy of this same
            # melt composition. Reuse only an authority record already pinned
            # for this hour and still admitted by the gate owner. Resolving
            # here mutates parent cache and replay state; without an admitted
            # pin, the forecast's normal owner path resolves it when needed.
            current_hour = int(self.melt.hour)
            gate_authority = getattr(
                self,
                '_melt_redox_gate_authority_this_tick',
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
            )
            gate_authority_hour = getattr(
                self,
                '_melt_redox_gate_authority_tick_hour',
                None,
            )
            # Admission rebuilds producer configuration, whose key helper
            # registers the gate provider lazily. A present fallback makes
            # that existing registration path return without writing.
            gate_provider_registered = (
                self._chem_registry.fallback_for(
                    ChemistryIntent.GATE_LIQUID_FRACTION
                )
                is not None
            )
            reuse_gate_authority = (
                gate_provider_registered
                and gate_authority_hour == current_hour
                and isinstance(gate_authority, Mapping)
                and self._melt_redox_gate_record_is_admitted(gate_authority)
                and self._melt_redox_gate_verdict_matches_current()
            )
            if not reuse_gate_authority:
                gate_authority = _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            ledger = snapshot_atom_ledger(self.atom_ledger)
            memo = {id(self): context, id(self.atom_ledger): ledger}
            # A copied registry would record forecast evaluations on an
            # object this method drops. Share the parent's run registry.
            from simulator.vapour_rail.run_disclosure import RunDisclosure

            parent_registry = getattr(self, '_law_disclosure_registry', None)
            if (
                isinstance(parent_registry, RunDisclosure)
                and not parent_registry.computation
            ):
                memo[id(parent_registry)] = parent_registry
            if reuse_gate_authority:
                # The forecast's temperature sweep does not change this
                # composition-derived curve. Preserve the admitted record and
                # curve through the deepcopy memo, so its origin, notices,
                # and provider admission remain intact.
                memo[id(gate_authority)] = gate_authority
                gate_curve = gate_authority.get('curve')
                if isinstance(gate_curve, Mapping):
                    memo[id(gate_curve)] = gate_curve
            if self.backend is not None:
                memo[id(self.backend)] = forecast_backend
            from simulator.reduced_real_determinism import _sulfsat_identity

            sulfsat_identity = _sulfsat_identity(
                getattr(self, '_sulfsat_gate', None)
            )
            if live_store is not None:
                memo[id(live_store)] = forecast_store
            forecast_state = dict(self.__dict__)
            forecast_state['_melt_redox_gate_authority_this_tick'] = (
                gate_authority
            )
            forecast_state['_melt_redox_gate_authority_tick_hour'] = (
                current_hour if reuse_gate_authority else None
            )
            forecast_state['_sulfsat_gate'] = None
            forecast_state['_c0_forecast_sulfsat_identity'] = (
                sulfsat_identity
            )
            # The forecast gets independent provider registrations. Deep-copying
            # the live registry would traverse engine subprocess/warm pools;
            # sharing it would let forecast dispatch mutate live providers.
            forecast_state['_chem_registry'] = ProviderRegistry()
            forecast_state['_chem_kernel'] = None
            context.__dict__.update(
                _deepcopy_refusal_state(forecast_state, memo)
            )
            if (
                isinstance(parent_registry, RunDisclosure)
                and not parent_registry.computation
            ):
                context._law_disclosure_registry = parent_registry
            context._c0_forecast_context = True
            context._c0_forecast_engine = forecast_engine
            context._c0_forecast_backend_factory = None
            context._chem_kernel = context._build_chemistry_kernel()
            # Shadow outputs are parity diagnostics only; the C0 decision
            # consumes authoritative results. Keep their engines out of this
            # detached evaluator, including direct kernel-dispatch call sites.
            context._chem_registry._shadows.clear()
            live_registry = self._chem_registry
            if (
                live_registry.authoritative_for(
                    ChemistryIntent.GATE_LIQUID_FRACTION
                ) is not None
                or live_registry.fallback_for(
                    ChemistryIntent.GATE_LIQUID_FRACTION
                ) is not None
            ):
                context._register_freeze_gate_liquid_fraction_providers()
        except Exception as exc:
            return None, _C0ForecastContextRefusal(exc)
        return context, ''

    def _evaluate_c0_exit_forecast(
        self,
        *,
        alkali_retention_budget_fraction: float | None = None,
        p_total_mbar: float | None = None,
        pO2_mbar: float | None = None,
        remaining_hold_budget_hr: float | None = None,
        preferred_exit_temperature_C: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate C0 temperature and evacuation bounds on private owners.

        Each integer ramp temperature is evaluated with the analytical
        equilibrium, evaporation, finite-parent depletion, and C0 pipe-cap
        owners. At startup, the accepted point is the highest sampled
        temperature whose capped Na+K source stays inside the configured
        feed-loss budget. Mid-C0, the stored temperature is checked first and
        retained while prior plus projected train loss and its evacuation
        window still fit their budgets; otherwise the candidates are searched
        from highest to lowest. A mid-C0 call also requires its projected
        hold to fit the remaining C0 hold allowance.
        """
        cfg = self.campaign_mgr._campaign_config(CampaignPhase.C0)
        budget_raw = (
            cfg.get('alkali_retention_budget_fraction')
            if alkali_retention_budget_fraction is None
            else alkali_retention_budget_fraction
        )
        budget = float(budget_raw)
        if not math.isfinite(budget) or budget <= 0.0:
            raise ValueError(
                'C0.alkali_retention_budget_fraction must be finite and positive'
            )

        temperature_range = cfg.get('temp_range_C')
        if (
            not isinstance(temperature_range, (list, tuple))
            or len(temperature_range) != 2
        ):
            return {
                'T_exit_C': None,
                't_evac_hr': None,
                'Na_plus_K_to_train_kg': None,
                'Na_plus_K_feed_loss_fraction': None,
                'alkali_retention_budget_fraction': budget,
                'budget_authority': 'owner:d-244',
                'budget_provenance': 'owner d-244, purity limit',
                'prediction_status': 'unavailable_invalid_temperature_range',
            }
        low_C = float(temperature_range[0])
        high_C, ramp_C_per_hr = self.campaign_mgr._configured_temperature_ramp(
            CampaignPhase.C0
        )
        _, ramp_C_per_hr = self.campaign_mgr._apply_ramp_override(
            CampaignPhase.C0, high_C, ramp_C_per_hr
        )
        high_C = min(float(high_C), float(self.campaign_mgr.furnace_max_T_C))
        start_temperature_C = float(self.melt.temperature_C)
        total_pressure_mbar = float(
            self.melt.p_total_mbar if p_total_mbar is None else p_total_mbar
        )
        oxygen_pressure_mbar = float(
            self.melt.pO2_mbar if pO2_mbar is None else pO2_mbar
        )
        if (
            not math.isfinite(total_pressure_mbar)
            or total_pressure_mbar < 0.0
            or not math.isfinite(oxygen_pressure_mbar)
            or oxygen_pressure_mbar < 0.0
            or oxygen_pressure_mbar > total_pressure_mbar
        ):
            raise ValueError('C0 cover pressures must be finite and 0 <= pO2 <= p_total')

        initial_inventory = getattr(
            getattr(self, 'record', None), 'initial_inventory', None
        )
        gas_species = (
            getattr(initial_inventory, 'gas_volatiles_kg', {}) or {}
        )
        gas_mass_kg = initial_c0_gas_inventory_kg(initial_inventory)
        atom_accounts = self.atom_ledger.mol_by_account()
        alkali_feed_mass_kg = 0.0
        for account in atom_accounts:
            if str(account).startswith('reservoir.'):
                continue
            alkali_feed_mass_kg = self._c0_nak_mass_kg_from_atom_moles(
                self.atom_ledger.atom_moles_by_account(account),
                starting_mass_kg=alkali_feed_mass_kg,
            )
        # Train alkali only. Solid Na left on the cartridge residue
        # is excluded on purpose; this field is not total alkali capture.
        alkali_already_to_train_kg = max(
            0.0,
            self._c0_nak_mass_kg_from_atom_moles(
                self.atom_ledger.atom_moles_by_account(
                    'process.condensation_train'
                )
            )
            - float(getattr(self, '_c0_start_train_alkali_kg', 0.0)),
        )

        max_hold_hr = self.campaign_mgr._max_hold_hr(CampaignPhase.C0)
        max_runtime_hr = float(math.ceil(max_hold_hr))
        hold_budget_hr = max_runtime_hr
        if remaining_hold_budget_hr is not None:
            remaining_hold_budget_hr = float(remaining_hold_budget_hr)
            if (
                not math.isfinite(remaining_hold_budget_hr)
                or remaining_hold_budget_hr < 0.0
            ):
                raise ValueError(
                    'C0 remaining hold budget must be finite and non-negative'
                )
            hold_budget_hr = min(max_runtime_hr, remaining_hold_budget_hr)
        self.melt.atmosphere = Atmosphere.ARGON_FLOW
        self.melt.background_gas_species = 'Ar'
        self.melt.p_total_mbar = total_pressure_mbar
        self.melt.pO2_mbar = oxygen_pressure_mbar

        def evaluate(temperature_C: float) -> dict[str, Any]:
            self.melt.temperature_C = float(temperature_C)
            self.melt.atmosphere = (
                Atmosphere.CONTROLLED_O2_FLOW
                if oxygen_pressure_mbar > 0.0
                else Atmosphere.ARGON_FLOW
            )
            self._refresh_oxygen_reservoir_transport_pO2_for_vapor()
            equilibrium = self._get_equilibrium(
                run_post_equilibrium_sulfsat=False
            )
            flux = self._calculate_evaporation(equilibrium)
            inlet = self._subsolidus_transport_inlet_flux(flux)
            demand_kg_hr = float(inlet.total_kg_hr)
            # Use the load-time mixture at startup and mid-run: the ledger has
            # no evacuated load-gas progress measure. A one-hour normalization
            # supplies kg/h to the transport owner's composition calculation;
            # pipe capacity is independent of the normalization's magnitude.
            evacuation_flux = EvaporationFlux(
                species_kg_hr={
                    str(species): float(kg)
                    for species, kg in gas_species.items()
                    if float(kg) > 0.0
                }
            )
            if not evacuation_flux.species_kg_hr:
                evacuation_flux = inlet
            evacuation_flux.update_totals()
            # The sensitivity's O2 branch changes source equilibrium above;
            # the Ar-flow boundary still owns C_evac with the same pump side.
            self.melt.atmosphere = Atmosphere.ARGON_FLOW
            capacity_kg_hr = self._c0_pipe_capacity_kg_hr(evacuation_flux)
            scale = self._c0_capacity_scale(demand_kg_hr, capacity_kg_hr)
            limited_flux = EvaporationFlux(
                species_kg_hr={
                    species: float(rate) * scale
                    for species, rate in inlet.species_kg_hr.items()
                    if float(rate) > 0.0
                }
            )
            limited_flux.update_totals()
            t_temperature_hr = max(
                0.0,
                (float(temperature_C) - start_temperature_C)
                / float(ramp_C_per_hr),
            )
            # Premise: startup uses the fiat Stage-0 load; a mid-C0 forecast
            # uses the remaining overhead-gas ledger. The live pipe owner
            # supplies its evacuation mass capacity. Algebra:
            # t_evac = M_C0_gas / C_evac. Units:
            # kg / (kg/h) = h. Sanity: lunar M_C0_gas is approximately zero,
            # so t_evac is approximately zero and the T_exit term decides.
            t_evac_hr = (
                gas_mass_kg / capacity_kg_hr
                if capacity_kg_hr > 0.0
                else (0.0 if gas_mass_kg <= 0.0 else math.inf)
            )
            campaign_elapsed_hr = 0.0
            if remaining_hold_budget_hr is not None:
                campaign_elapsed_hr = float(self.melt.campaign_hour)
                # The fiat Stage-0 gas is recorded as terminal offgas and
                # C0 does not ledger evacuation progress. Keep its duration
                # anchored to campaign start instead of restarting it.
                t_evac_hr = max(0.0, t_evac_hr - campaign_elapsed_hr)
            exit_window_hr = max(t_temperature_hr, t_evac_hr)
            runtime_exit_campaign_hour = None
            if math.isfinite(exit_window_hr):
                if remaining_hold_budget_hr is None:
                    runtime_exit_window_hr = float(math.ceil(exit_window_hr))
                else:
                    # Round the absolute deadline so repeated forecasts do
                    # not restart the fractional-hour ceiling allowance.
                    absolute_deadline_hr = (
                        campaign_elapsed_hr + exit_window_hr
                    )
                    runtime_exit_campaign_hour = float(
                        math.ceil(absolute_deadline_hr)
                    )
                    runtime_exit_window_hr = (
                        runtime_exit_campaign_hour
                        - campaign_elapsed_hr
                    )
            else:
                runtime_exit_window_hr = math.inf
                if remaining_hold_budget_hr is not None:
                    runtime_exit_campaign_hour = math.inf
            hold_hr = min(runtime_exit_window_hr, hold_budget_hr)
            # Estimate the forecast mixture remaining after the capped hold
            # using the candidate-temperature capacity owner. This is notice
            # data only; it does not mutate the ledgered gas inventory.
            evacuated_gas_mass_kg = min(
                gas_mass_kg,
                capacity_kg_hr * (campaign_elapsed_hr + hold_hr),
            )
            unreleased_gas_mass_kg = max(
                0.0,
                gas_mass_kg - evacuated_gas_mass_kg,
            )
            unreleased_gas_fraction = (
                unreleased_gas_mass_kg / gas_mass_kg
                if gas_mass_kg > 0.0
                else 0.0
            )
            unreleased_gas_inventory_kg = {
                str(species): float(kg) * unreleased_gas_fraction
                for species, kg in gas_species.items()
                if float(kg) > 0.0 and unreleased_gas_fraction > 0.0
            }
            integrated = (
                EvaporationFlux()
                if (
                    remaining_hold_budget_hr is not None
                    and hold_hr <= 0.0
                )
                else self._apply_analytic_evaporation_depletion(
                    limited_flux,
                    dt_hr=hold_hr,
                )
            )
            alkali_to_train_kg = alkali_already_to_train_kg
            for species, rate in integrated.species_kg_hr.items():
                atom_moles = self._atom_moles_for_kg(
                    species, float(rate) * hold_hr
                )
                alkali_to_train_kg = (
                    self._c0_nak_mass_kg_from_atom_moles(
                        atom_moles,
                        starting_mass_kg=alkali_to_train_kg,
                    )
                )
            loss_fraction = (
                alkali_to_train_kg / alkali_feed_mass_kg
                if alkali_feed_mass_kg > 0.0
                else None
            )
            candidate = {
                'T_exit_C': float(temperature_C),
                'T_exit_reached_hr': t_temperature_hr,
                't_evac_hr': t_evac_hr,
                'M_C0_gas_kg': gas_mass_kg,
                'C_evac_kg_hr': capacity_kg_hr,
                'C_evac_temperature_C': float(temperature_C),
                'requested_exit_window_hr': exit_window_hr,
                'runtime_exit_window_hr': runtime_exit_window_hr,
                'hold_used_for_budget_hr': hold_hr,
                'evacuation_max_hold_hr': max_hold_hr,
                'evacuation_bound_unmet': t_evac_hr > max_hold_hr,
                'evacuation_bound_unmet_hr': max(
                    0.0,
                    t_evac_hr - max_hold_hr,
                ),
                'evacuation_unreleased_gas_mass_kg': unreleased_gas_mass_kg,
                'evacuation_unreleased_gas_inventory_kg': (
                    unreleased_gas_inventory_kg
                ),
                'Na_plus_K_to_train_kg': alkali_to_train_kg,
                'Na_plus_K_feed_mass_kg': alkali_feed_mass_kg,
                'Na_plus_K_feed_loss_fraction': loss_fraction,
                'alkali_retention_budget_fraction': budget,
                'budget_authority': 'owner:d-244',
                'budget_provenance': (
                    'owner d-244, purity limit'
                    if alkali_retention_budget_fraction is None
                    else 'sensitivity; owner d-244 purity limit'
                ),
                'cover': {
                    'carrier_gas': 'Ar',
                    'p_total_mbar': total_pressure_mbar,
                    'pO2_mbar': oxygen_pressure_mbar,
                },
                'liquid_fraction': getattr(equilibrium, 'liquid_fraction', None),
                'phase_state': 'unknown; analytical liquid-law extrapolated',
                'phase_state_ticket': 't-1460',
                'release_curves': 'uncertified (t-1417)',
            }
            if remaining_hold_budget_hr is not None:
                candidate['remaining_hold_budget_hr'] = hold_budget_hr
                candidate['runtime_exit_campaign_hour'] = (
                    runtime_exit_campaign_hour
                )
            return candidate

        try:
            self.melt.campaign = CampaignPhase.C0
            if alkali_feed_mass_kg <= 0.0:
                result = evaluate(high_C)
                result.update({
                    'T_exit_C': None,
                    'T_exit_reached_hr': None,
                    'Na_plus_K_to_train_kg': None,
                    'Na_plus_K_feed_loss_fraction': None,
                    'hold_used_for_budget_hr': None,
                    'prediction_status': 'unavailable_no_initial_NaK_inventory',
                })
                return result

            first_C = int(math.floor(high_C))
            last_C = int(math.ceil(max(low_C, start_temperature_C)))
            selected = None
            best_alkali_candidate = None
            best_hold_candidate = None
            best_hold_shortfall_hr = math.inf
            candidate_temperatures = list(
                range(first_C, last_C - 1, -1)
            )
            if (
                remaining_hold_budget_hr is not None
                and preferred_exit_temperature_C is not None
            ):
                preferred_temperature = float(
                    preferred_exit_temperature_C
                )
                if (
                    math.isfinite(preferred_temperature)
                    and preferred_temperature.is_integer()
                    and first_C >= preferred_temperature >= last_C
                ):
                    preferred_temperature_C = int(preferred_temperature)
                    candidate_temperatures = [
                        preferred_temperature_C,
                        *(
                            temperature_C
                            for temperature_C in candidate_temperatures
                            if temperature_C != preferred_temperature_C
                        ),
                    ]
            for temperature_C in candidate_temperatures:
                candidate = evaluate(float(temperature_C))
                loss_fraction = candidate['Na_plus_K_feed_loss_fraction']
                if loss_fraction is None:
                    continue
                if (
                    best_alkali_candidate is None
                    or loss_fraction
                    < best_alkali_candidate['Na_plus_K_feed_loss_fraction']
                ):
                    best_alkali_candidate = candidate
                if loss_fraction <= budget:
                    if (
                        remaining_hold_budget_hr is None
                        or candidate['runtime_exit_window_hr']
                        <= hold_budget_hr
                    ):
                        selected = candidate
                        break
                    hold_shortfall_hr = max(
                        0.0,
                        float(candidate['runtime_exit_window_hr'])
                        - hold_budget_hr,
                    )
                    if (
                        best_hold_candidate is None
                        or hold_shortfall_hr < best_hold_shortfall_hr
                    ):
                        best_hold_candidate = candidate
                        best_hold_shortfall_hr = hold_shortfall_hr
            if selected is None:
                if remaining_hold_budget_hr is not None:
                    if best_hold_candidate is not None:
                        best_candidate = best_hold_candidate
                        exit_reason = 'no_candidate_fits_remaining_hold'
                        hold_shortfall = best_hold_shortfall_hr
                        alkali_shortfall = 0.0
                    elif best_alkali_candidate is not None:
                        best_candidate = best_alkali_candidate
                        exit_reason = 'no_candidate_satisfies_alkali_budget'
                        hold_shortfall = max(
                            0.0,
                            float(best_candidate['runtime_exit_window_hr'])
                            - hold_budget_hr,
                        )
                        alkali_shortfall = max(
                            0.0,
                            float(
                                best_candidate[
                                    'Na_plus_K_feed_loss_fraction'
                                ]
                            )
                            - budget,
                        )
                    else:
                        best_candidate = None
                        exit_reason = 'forecast_unavailable'
                        hold_shortfall = None
                        alkali_shortfall = None
                    return {
                        'T_exit_C': None,
                        't_evac_hr': None,
                        'M_C0_gas_kg': gas_mass_kg,
                        'C_evac_kg_hr': (
                            best_candidate['C_evac_kg_hr']
                            if best_candidate is not None
                            else None
                        ),
                        'requested_exit_window_hr': (
                            best_candidate['requested_exit_window_hr']
                            if best_candidate is not None
                            else None
                        ),
                        'runtime_exit_window_hr': (
                            best_candidate['runtime_exit_window_hr']
                            if best_candidate is not None
                            else None
                        ),
                        'remaining_hold_budget_hr': hold_budget_hr,
                        'best_candidate_temperature_C': (
                            best_candidate['T_exit_C']
                            if best_candidate is not None
                            else None
                        ),
                        'best_candidate_required_hold_hr': (
                            best_candidate['runtime_exit_window_hr']
                            if best_candidate is not None
                            else None
                        ),
                        'best_candidate_hold_shortfall_hr': hold_shortfall,
                        'best_candidate_alkali_shortfall_fraction': (
                            alkali_shortfall
                        ),
                        'remaining_budget_exit_reason': exit_reason,
                        'Na_plus_K_to_train_kg': (
                            best_candidate['Na_plus_K_to_train_kg']
                            if best_candidate is not None
                            else None
                        ),
                        'Na_plus_K_feed_mass_kg': alkali_feed_mass_kg,
                        'Na_plus_K_feed_loss_fraction': (
                            best_candidate[
                                'Na_plus_K_feed_loss_fraction'
                            ]
                            if best_candidate is not None
                            else None
                        ),
                        'alkali_retention_budget_fraction': budget,
                        'budget_authority': 'owner:d-244',
                        'budget_provenance': 'owner d-244, purity limit',
                        'cover': {
                            'carrier_gas': 'Ar',
                            'p_total_mbar': total_pressure_mbar,
                            'pO2_mbar': oxygen_pressure_mbar,
                        },
                        'phase_state': (
                            'unknown; analytical liquid-law extrapolated'
                        ),
                        'phase_state_ticket': 't-1460',
                        'release_curves': 'uncertified (t-1417)',
                        'prediction_status': (
                            'no_candidate_fits_remaining_budget'
                        ),
                    }
                return {
                    'T_exit_C': None,
                    't_evac_hr': None,
                    'M_C0_gas_kg': gas_mass_kg,
                    'C_evac_kg_hr': None,
                    'requested_exit_window_hr': None,
                    'runtime_exit_window_hr': None,
                    'Na_plus_K_to_train_kg': None,
                    'Na_plus_K_feed_mass_kg': alkali_feed_mass_kg,
                    'Na_plus_K_feed_loss_fraction': None,
                    'alkali_retention_budget_fraction': budget,
                    'budget_authority': 'owner:d-244',
                    'budget_provenance': 'owner d-244, purity limit',
                    'cover': {
                        'carrier_gas': 'Ar',
                        'p_total_mbar': total_pressure_mbar,
                        'pO2_mbar': oxygen_pressure_mbar,
                    },
                    'phase_state': 'unknown; analytical liquid-law extrapolated',
                    'phase_state_ticket': 't-1460',
                    'release_curves': 'uncertified (t-1417)',
                    'prediction_status': 'no_ramp_temperature_satisfies_budget',
                }
            selected['prediction_status'] = 'ok'
            selected['T_exit_resolution_C'] = 1.0
            return selected
        except Exception as exc:
            prediction_status = getattr(
                exc,
                'prediction_status',
                f'unavailable:{type(exc).__name__}:{exc}',
            )
            return {
                'T_exit_C': None,
                't_evac_hr': None,
                'M_C0_gas_kg': gas_mass_kg,
                'C_evac_kg_hr': None,
                'requested_exit_window_hr': None,
                'runtime_exit_window_hr': None,
                'Na_plus_K_to_train_kg': None,
                'Na_plus_K_feed_mass_kg': alkali_feed_mass_kg,
                'Na_plus_K_feed_loss_fraction': None,
                'alkali_retention_budget_fraction': budget,
                'budget_authority': 'owner:d-244',
                'budget_provenance': 'owner d-244, purity limit',
                'cover': {
                    'carrier_gas': 'Ar',
                    'p_total_mbar': total_pressure_mbar,
                    'pO2_mbar': oxygen_pressure_mbar,
                },
                'phase_state': 'unknown; analytical liquid-law extrapolated',
                'phase_state_ticket': 't-1460',
                'release_curves': 'uncertified (t-1417)',
                'prediction_status': prediction_status,
            }

    def _cap_c0_joint_release_to_pipe_capacity(
        self,
        evap_flux: EvaporationFlux,
    ) -> EvaporationFlux:
        """Scale this C0 step's joint release down to pipe capacity.

        Physics ruling A (2026-10-22). Gas that cannot leave would raise
        the headspace partial pressure and suppress further release in
        the same step. Under fiat ledgering the reduced form is: release
        beyond this step's capacity stays in the melt. It is not
        released, not ledgered, and not carried as an overshoot.

        Capacity is ``pipe_conductance_kg_hr`` from
        ``OverheadGasModel.estimate_transport_state`` (the pressure-branch
        pipe owner). This method does not compute a conductance.

        Outside C0 the flux is returned unchanged. Ordinary evaporation
        there is still not clipped to pipe kg/h; saturation above 100%
        remains a next-step flag.
        """
        if self.melt.campaign != CampaignPhase.C0:
            return evap_flux
        inlet = self._subsolidus_transport_inlet_flux(evap_flux)
        demand = float(inlet.total_kg_hr)
        if not math.isfinite(demand) or demand <= 0.0:
            return evap_flux
        capacity = self._c0_pipe_capacity_kg_hr(inlet)
        if demand <= capacity:
            return evap_flux
        scale = self._c0_capacity_scale(demand, capacity)
        self._scale_c0_joint_release(evap_flux, scale, demand, capacity)
        return evap_flux

    def _scale_c0_joint_release(
        self,
        evap_flux: EvaporationFlux,
        scale: float,
        demand_kg_hr: float,
        capacity_kg_hr: float,
    ) -> None:
        """Apply one joint scale to ordinary gas and the pending solid release."""

        def _positive(mapping: Mapping[str, Any] | None) -> dict[str, float]:
            scaled: dict[str, float] = {}
            for key, value in (mapping or {}).items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                amount = float(value) * scale
                if math.isfinite(amount) and amount > 0.0:
                    scaled[str(key)] = amount
            return scaled

        def _positive_accounts(
            mapping: Mapping[str, Any] | None,
        ) -> dict[str, dict[str, float]]:
            scaled_accounts: dict[str, dict[str, float]] = {}
            for account, species_mol in (mapping or {}).items():
                if not isinstance(species_mol, Mapping):
                    continue
                species_scaled = _positive(species_mol)
                if species_scaled:
                    scaled_accounts[str(account)] = species_scaled
            return scaled_accounts

        evap_flux.species_kg_hr = {
            species: rate * scale
            for species, rate in evap_flux.species_kg_hr.items()
            if rate * scale > 1.0e-15
        }
        evap_flux.update_totals()
        # Same scale on the supply map, without the 1e-15 debit floor.
        self._scale_wall_supply_computed(scale)
        pending = getattr(self, "_subsolidus_pending_release", None)
        if scale <= 0.0 or not pending:
            self._subsolidus_pending_release = None
        else:
            debits, credits = pending
            scaled_debits = _positive_accounts(debits)
            scaled_credits = _positive_accounts(credits)
            self._subsolidus_pending_release = (
                (scaled_debits, scaled_credits)
                if scaled_debits or scaled_credits
                else None
            )
        solid = _positive(
            getattr(self, "_subsolidus_committed_kg_hr_by_species", None)
        )
        self._subsolidus_committed_kg_hr_by_species = solid
        diagnostic = getattr(self, "_last_subsolidus_bakeout", None)
        if isinstance(diagnostic, dict):
            diagnostic["released_kg_hr_by_species"] = dict(solid)
            for key in (
                "accepted_extent_mol_by_reaction",
                "released_mol_by_species",
                "release_mol_hr_by_species",
            ):
                value = diagnostic.get(key)
                if isinstance(value, Mapping):
                    diagnostic[key] = _positive(value)
            diagnostic["transport_cap"] = {
                "demand_kg_hr": demand_kg_hr,
                "capacity_kg_hr": capacity_kg_hr,
                "scale": scale,
            }

    def _subsolidus_transport_inlet_flux(self, evap_flux: EvaporationFlux) -> EvaporationFlux:
        """Ordinary gas plus admitted solid-host gas, for transport only.

        The returned object is not a condensation or melt-debit flux.
        With no solid-host gas it is the ordinary flux itself.
        """
        solid = getattr(self, "_subsolidus_committed_kg_hr_by_species", None) or {}
        extra: Dict[str, float] = {}
        for species, rate in solid.items():
            if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                continue
            number = float(rate)
            if number > 0.0:
                extra[str(species)] = number
        if not extra:
            return evap_flux
        species_kg_hr = {
            str(species): float(rate)
            for species, rate in evap_flux.species_kg_hr.items()
        }
        for species, rate in extra.items():
            species_kg_hr[species] = species_kg_hr.get(species, 0.0) + rate
        inlet = EvaporationFlux(species_kg_hr=species_kg_hr)
        inlet.update_totals()
        return inlet

    def _commit_subsolidus_bakeout_release(self, debits, credits) -> None:
        """Commit one admitted subsolidus bakeout extent.

        The immediate path and the deferred step path both use this.
        First-melt handoff is a different family and stays separate.
        """
        from engines.builtin.stage0_pretreatment import (
            REACTION_FAMILY_SUBSOLIDUS_BAKEOUT,
        )

        self._dispatch_and_commit(
            ChemistryIntent.STAGE0_PRETREATMENT,
            control_inputs={
                "reaction_family": REACTION_FAMILY_SUBSOLIDUS_BAKEOUT,
                "mol_debits": debits,
                "mol_credits": credits,
            },
            transition_source="subsolidus_bakeout",
        )

    def _commit_pending_subsolidus_release(self) -> bool:
        pending = getattr(self, "_subsolidus_pending_release", None)
        self._subsolidus_pending_release = None
        if not pending:
            return False
        debits, credits = pending
        self._commit_subsolidus_bakeout_release(debits, credits)
        last = getattr(self, "_last_subsolidus_bakeout", None)
        if isinstance(last, dict):
            last["committed"] = True
        return True

    def _update_target_inventory_diagnostic(self) -> None:
        inventory = getattr(getattr(self, "record", None), "initial_inventory", None)
        ledger = getattr(self, "atom_ledger", None)
        if inventory is None or ledger is None:
            self._last_target_inventory_diagnostic = {}
            return
        try:
            record = depletion_record(
                hour=int(getattr(self.melt, "hour", 0) or 0),
                campaign=str(getattr(self.melt.campaign, "name", "") or ""),
                temperature_C=float(getattr(self.melt, "temperature_C", 0.0) or 0.0),
                ledger=ledger,
                initial_inventory=inventory,
                registry=getattr(ledger, "registry", None),
                setpoints=getattr(self, "setpoints", None),
                feedstocks=getattr(self, "feedstocks", None),
                feedstock_key=str(
                    getattr(self.record, "feedstock_key", "")
                    or getattr(self, "_batch_feedstock_key", "")
                    or ""
                ),
                previous_depletion_hour=getattr(
                    self, "_target_inventory_depletion_hour", None
                ),
            )
        except Exception as exc:
            record = {
                "hour": int(getattr(self.melt, "hour", 0) or 0),
                "campaign": str(getattr(self.melt.campaign, "name", "") or ""),
                "T_C": float(getattr(self.melt, "temperature_C", 0.0) or 0.0),
                "targets": [],
                "error": f"unknown: {exc}",
                "stage0_release_kinetics": STAGE0_RELEASE_KINETICS,
                "would_be_inventory_advance": False,
                "depleted": False,
                "depletion_hour": getattr(
                    self, "_target_inventory_depletion_hour", None
                ),
            }
        self._last_target_inventory_diagnostic = record
        self._target_inventory_depletion_hour = record.get("depletion_hour")
        history = getattr(self, "_target_inventory_by_hour", None)
        if not isinstance(history, list):
            history = []
            self._target_inventory_by_hour = history
        history.append(record)

    def product_ledger(self) -> Dict[str, float]:
        """
        Return output products accumulated outside the remaining melt.

        The atom ledger is the source of truth. Condenser stage dictionaries are
        UI projections and must not mint product mass.
        """
        return AccountingQueries(self).product_ledger()

    def _terminal_slag_kg(self) -> float:
        return (
            self.atom_ledger.projected_total_kg_by_account('process.cleaned_melt')
            + self.atom_ledger.projected_total_kg_by_account('terminal.slag')
        )

    def _terminal_rump_by_species(self) -> Dict[str, float]:
        return AccountingQueries(self).terminal_rump_by_species()

    def _terminal_rump_by_class(self) -> Dict[str, float]:
        return AccountingQueries(self).terminal_rump_by_class()

    def _spent_reductant_residue_by_species(self) -> Dict[str, float]:
        return AccountingQueries(self).spent_reductant_residue_by_species()

    def _terminal_residual_buckets(self) -> Dict[str, Dict[str, float]]:
        return AccountingQueries(self).terminal_residual_buckets()

    def _ledger_total_mass_kg(self) -> float:
        return sum(self.atom_ledger.total_kg_by_account().values())

    def _flow_mass_out_kg(self) -> float:
        totals = self.atom_ledger.total_kg_by_account()
        accounts = set(FLOW_MASS_ACCOUNTS)
        accounts.update(
            account for account in totals
            if account.startswith('reservoir.')
            or account.startswith(PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX)
        )
        return sum(float(totals.get(account, 0.0)) for account in sorted(accounts))

    def _finalize_record(self) -> None:
        """Populate final batch ledger fields when a batch completes."""
        oxygen_partition = self._oxygen_terminal_partition_kg()
        self._sync_oxygen_kg_counters(oxygen_partition)
        self.record.products_kg = self.product_ledger()
        self.record.oxygen_total_kg = oxygen_partition['total']
        self.record.oxygen_stored_kg = oxygen_partition['stored']
        self.record.oxygen_vented_kg = oxygen_partition['vented']
        self.record.terminal_slag_kg = self._terminal_slag_kg()
        self.record.energy_electrical_plus_evaporation_kWh = (
            self.energy_electrical_plus_evaporation_cumulative_kWh
        )
        energy_breakdown = dict(self.energy_cumulative_breakdown_kWh)
        self.record.energy_breakdown_kWh = energy_breakdown
        self.record.energy_electrical_kWh = energy_breakdown.get('electrical', 0.0)
        self.record.energy_evaporation_thermal_kWh = energy_breakdown.get(
            'evaporation_thermal', 0.0)
        self.record.energy_latent_kWh = energy_breakdown.get('latent', 0.0)
        self.record.energy_dissociation_kWh = energy_breakdown.get(
            'dissociation', 0.0)
        self.record.energy_scope = 'electrical_plus_known_evaporation_enthalpy'
        self.record.furnace_heat_status = 'partial'
        tracker = self._energy_tracker
        self.record.energy_by_campaign = (
            dict(tracker.by_campaign) if tracker is not None else {})
        self.record.energy_by_campaign_breakdown = (
            {
                campaign: dict(values)
                for campaign, values in tracker.by_campaign_breakdown.items()
            }
            if tracker is not None
            else {}
        )
        self.record.cost_rollup = self.cost_ledger.summary()
        self.record.total_hours = self.melt.hour
        self.record.completed = True

    def _ledger_o2_kg(self, account: str) -> float:
        species_kg = self.atom_ledger.project_account_kg(account)
        return float(species_kg.get(OXYGEN_SPECIES, 0.0))

    def _train_o2_kg(self) -> float:
        return sum(
            max(0.0, float(stage.collected_kg.get(OXYGEN_SPECIES, 0.0)))
            for stage in self.train.stages
        )

    def _oxygen_terminal_partition_kg(self) -> Dict[str, float]:
        return AccountingQueries(self).oxygen_terminal_partition_kg()

    def _sync_oxygen_kg_counters(
        self, partition: Optional[Mapping[str, float]] = None
    ) -> None:
        oxygen_partition = partition or self._oxygen_terminal_partition_kg()
        self.O2_stored_cumulative_kg = oxygen_partition['stored']
        self.O2_vented_cumulative_kg = oxygen_partition['vented']
        self.oxygen_cumulative_kg = oxygen_partition['total']

    def _oxygen_stored_kg(self) -> float:
        return self._oxygen_terminal_partition_kg()['stored']

    def _oxygen_vented_kg(self) -> float:
        return self._oxygen_terminal_partition_kg()['vented']

    def _oxygen_total_kg(self) -> float:
        return self._oxygen_terminal_partition_kg()['total']

    def _condensation_totals_with_terminal_oxygen(self) -> Dict[str, float]:
        return AccountingQueries(self).condensation_totals_with_terminal_oxygen()

    def _overhead_gas_totals(self) -> Dict[str, float]:
        return {
            species: float(kg)
            for species, kg in self.atom_ledger.project_account_kg(
                'process.overhead_gas').items()
            if kg > 1e-12 and species != OXYGEN_SPECIES
        }

    def _validate_backend_ledger_transition(
        self, transition: LedgerTransition
    ) -> None:
        if transition.name not in BACKEND_LEDGER_TRANSITION_NAMES:
            raise AccountingError(
                'backend equilibrium transition name must be one of '
                f'{list(BACKEND_LEDGER_TRANSITION_NAMES)}; got '
                f'{transition.name!r}'
            )
        allowed_accounts = set(BACKEND_REACTIVE_ACCOUNTS) | {FO2_BUFFER_ACCOUNT}
        forbidden_accounts = sorted({
            str(lot.account)
            for lot in tuple(transition.debits) + tuple(transition.credits)
            if str(lot.account) not in allowed_accounts
        })
        if forbidden_accounts:
            raise AccountingError(
                'backend equilibrium transition may only touch '
                f'{sorted(allowed_accounts)}; got {forbidden_accounts}'
            )
        touches_fo2_buffer = any(
            str(lot.account) == FO2_BUFFER_ACCOUNT
            for lot in tuple(transition.debits) + tuple(transition.credits)
        )
        if touches_fo2_buffer and not self.atom_ledger.account_policy(
            FO2_BUFFER_ACCOUNT).allow_negative:
            raise AccountingError(
                f'{FO2_BUFFER_ACCOUNT} requires an explicit backend account '
                'policy before backend equilibrium may debit or credit it'
            )

    def _unspent_additive_reagents_kg(self) -> Dict[str, float]:
        reagents = (
            set(self.record.additives_kg)
            | set(self._activated_additive_reagents)
        )
        unspent: Dict[str, float] = {}
        for reagent in sorted(reagents):
            kg = (
                self.atom_ledger.project_account_kg(
                    f'reservoir.reagent.{reagent}').get(reagent, 0.0)
                + self.atom_ledger.project_account_kg(
                    'process.reagent_inventory').get(reagent, 0.0)
            )
            if kg > 1e-9:
                unspent[f'unspent_{reagent}_reagent'] = kg
        return unspent

    def _consumed_additive_reagents_kg(self) -> Dict[str, float]:
        consumed: Dict[str, float] = {}
        if 'C' in self._activated_additive_reagents:
            required_kg = float(self.inventory.carbon_reductant_required_kg)
            if required_kg > 1e-9:
                consumed['consumed_C_reagent'] = required_kg
        return consumed

    def _capture_campaign_summary(self, campaign_name: str) -> dict:
        """Capture a summary of what happened during the just-completed campaign."""
        from simulator.campaigns import (
            CAMPAIGN_STOP_ENDPOINT_MET,
            CAMPAIGN_STOP_REFUSED,
            CAMPAIGN_STOP_TIME_CAP,
            CAMPAIGN_STOP_UNRECORDED,
        )

        duration_h = self.melt.hour - self._campaign_start_hour + 1
        end_mass = self.melt.total_mass_kg
        mass_lost = self._campaign_start_mass - end_mass

        # Species extracted this campaign (delta in condensation totals)
        current_cond = self.train.total_by_species()
        species_extracted = {}
        for sp, kg in current_cond.items():
            start_kg = self._campaign_start_condensation.get(sp, 0.0)
            delta = kg - start_kg
            if delta > 0.001:
                species_extracted[sp] = round(delta, 3)

        rump_expectation = self._rump_expectation_diagnostic(campaign_name)
        warning = rump_expectation.get('warning')
        if warning:
            self._rump_expectation_warnings.append(str(warning))

        summary = {
            'campaign': campaign_name,
            'duration_h': duration_h,
            'start_mass_kg': round(self._campaign_start_mass, 1),
            'end_mass_kg': round(end_mass, 1),
            'mass_lost_kg': round(mass_lost, 1),
            'energy_electrical_plus_evaporation_kWh': round(
                self.energy_electrical_plus_evaporation_cumulative_kWh
                - self._campaign_start_electrical_plus_evaporation_energy,
                1,
            ),
            'energy_scope': 'electrical_plus_known_evaporation_enthalpy',
            'furnace_heat_status': 'partial',
            'O2_kg': round(
                self._oxygen_total_kg() - self._campaign_start_O2, 2),
            'species_extracted': species_extracted,
            'rump_expectation': rump_expectation,
        }
        if campaign_name == 'C7_CA_ALUMINOTHERMIC':
            summary['c7_product_report'] = dict(
                getattr(self, '_c7_product_report', {}) or {})
        elif campaign_name == 'C4':
            c4_refusal = dict(
                getattr(self, '_last_c4_refusal_diagnostic', {}) or {})
            if c4_refusal:
                summary['c4_refusal_diagnostic'] = c4_refusal
        elif campaign_name == 'C6':
            summary['c6_refusal_diagnostic'] = dict(
                getattr(self, '_last_c6_refusal_diagnostic', {}) or {})
        elif campaign_name == 'C0':
            c0_exit = getattr(self.campaign_mgr, 'last_c0_exit', None)
            if c0_exit:
                summary['c0_exit'] = dict(c0_exit)
            history = getattr(self, '_subsolidus_bakeout_by_hour', None) or []
            if history:
                summary['subsolidus_bakeout'] = [dict(item) for item in history]
        elif campaign_name == 'C2A_STAGED':
            staged = getattr(self.campaign_mgr, 'last_c2a_staged_termination', None)
            if staged:
                summary['c2a_staged_termination'] = dict(staged)
        # Every completed step names endpoint_met, time_cap, or refused.
        # A missing token stays stop_reason_unrecorded. It is not endpoint_met.
        stop_reason = CAMPAIGN_STOP_UNRECORDED
        stop_detail = None
        refusal = None
        if campaign_name == 'C4':
            refusal = getattr(self, '_last_c4_refusal_diagnostic', None)
        elif campaign_name == 'C6':
            refusal = getattr(self, '_last_c6_refusal_diagnostic', None)
        if (
            isinstance(refusal, Mapping)
            and refusal.get('status') == CAMPAIGN_STOP_REFUSED
        ):
            stop_reason = CAMPAIGN_STOP_REFUSED
            diagnostic = refusal.get('diagnostic')
            if isinstance(diagnostic, Mapping):
                stop_detail = (
                    diagnostic.get('reason_refused') or diagnostic.get('reason')
                )
            if not stop_detail:
                stop_detail = (
                    refusal.get('reason_refused') or refusal.get('reason')
                )
        else:
            recorded = getattr(self.campaign_mgr, 'last_campaign_stop', None)
            if isinstance(recorded, Mapping):
                token = str(recorded.get('stop_reason') or '')
                if token in (
                    CAMPAIGN_STOP_ENDPOINT_MET,
                    CAMPAIGN_STOP_TIME_CAP,
                    CAMPAIGN_STOP_REFUSED,
                ):
                    stop_reason = token
                    stop_detail = recorded.get('detail')
        summary['stop_reason'] = stop_reason
        if stop_detail:
            summary['stop_detail'] = str(stop_detail)
        return summary

    def _attach_campaign_stop_flags(
        self,
        summary: dict[str, Any],
        campaign_name: str,
        *,
        successor: CampaignPhase | None,
        pending_decision: Any | None,
    ) -> None:
        from simulator.campaigns import CAMPAIGN_STOP_TIME_CAP

        c4_termination_unresolved = None
        if campaign_name == 'C4':
            c4_refusal = summary.get('c4_refusal_diagnostic', {})

            def _capture_c4_termination() -> dict[str, Any]:
                termination = getattr(
                    self.campaign_mgr,
                    'last_c4_termination',
                    None,
                )
                if termination is None and c4_refusal:
                    return {'termination': {}}
                if not isinstance(termination, Mapping) or not termination:
                    raise TypeError('invalid C4 termination metadata')
                return {'termination': copy.deepcopy(termination)}

            captured_termination = guard_run_diagnostic(
                _capture_c4_termination
            )
            if (
                isinstance(captured_termination, Mapping)
                and 'termination' in captured_termination
            ):
                summary['c4_termination'] = captured_termination[
                    'termination'
                ]
            else:
                summary['c4_termination'] = {}
                c4_termination_unresolved = captured_termination

        stop_reason = summary.get('stop_reason')
        flags: list[dict[str, Any]] = []
        if stop_reason == CAMPAIGN_STOP_TIME_CAP:
            def _campaign_time_cap_flag() -> dict[str, Any]:
                successor_name = (
                    successor.name
                    if successor is not None
                    and successor is not CampaignPhase.COMPLETE
                    else None
                )
                detail: dict[str, Any] = {
                    'campaign': campaign_name,
                    'stop_detail': summary.get('stop_detail'),
                    'successor': successor_name,
                }
                if pending_decision is not None:
                    detail['pending_decision'] = (
                        pending_decision.decision_type.name
                    )
                return {
                    'kind': 'campaign_stop',
                    'code': 'campaign_time_cap_unconverged',
                    'detail': detail,
                }

            flags.append(guard_run_diagnostic(_campaign_time_cap_flag))
        if c4_termination_unresolved is not None:
            flags.append(c4_termination_unresolved)
        if (
            stop_reason == CAMPAIGN_STOP_TIME_CAP
            and campaign_name == 'C4'
        ):
            def _c4_time_cap_flag() -> dict[str, Any]:
                termination = getattr(
                    self.campaign_mgr,
                    'last_c4_termination',
                    None,
                )
                if not isinstance(termination, Mapping):
                    raise TypeError('invalid C4 termination metadata')
                residual = termination['residual_melt']
                if not isinstance(residual, Mapping):
                    raise TypeError('invalid C4 residual metadata')
                residual_na_kg = residual['Na_kg']
                threshold = termination['na_endpoint_threshold_atom_mol']
                for value in (residual_na_kg, threshold):
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                    ):
                        raise TypeError(
                            'C4 endpoint diagnostics must be finite numbers'
                        )
                return {
                    'kind': 'campaign_stop',
                    'code': 'c4_time_capped_without_na_endpoint',
                    'detail': {
                        'residual_Na_kg': residual_na_kg,
                        'na_endpoint_threshold_atom_mol': threshold,
                    },
                }

            flags.append(guard_run_diagnostic(_c4_time_cap_flag))
        if flags:
            summary['flags'] = flags

    def campaign_endpoint_refused(self) -> bool:
        """True when a typed C4 endpoint refusal latched this batch non-resumably.

        C6 thermite/window refusal is campaign-scoped: boilrump continues the
        configured batch sequence, so it must not latch the session as
        non-resumable for later campaigns. C4 acquisition/window refusal is
        the non-resumable terminal latch (no AUTO_APPLY into C6).
        """
        return bool(self._c4_campaign_refused)

    def _record_campaign_endpoint_refusal(
        self,
        diagnostic: Mapping[str, Any],
    ) -> None:
        campaign = self.melt.campaign
        if campaign == CampaignPhase.C6:
            # C6 endpoint/thermite refusal is campaign-scoped (boilrump):
            # record diagnostic; campaign_done path still advances to the
            # configured next campaign. Do not set a C4-style non-resumable
            # latch (campaign_endpoint_refused is C4-only).
            self._record_c6_refusal(diagnostic)
            self.pending_decision = None
            self.paused_for_decision = False
            return
        if campaign != CampaignPhase.C4:
            raise RuntimeError(
                f'Unsupported campaign endpoint refusal for {campaign.name}'
            )
        refusal = {
            'status': 'refused',
            'reaction_family': 'c4_mg_selective_pyrolysis',
            'hour': int(self.melt.hour),
            'campaign_hour': int(self.melt.campaign_hour),
            'campaign': campaign.name,
            'temperature_C': float(self.melt.temperature_C),
            'diagnostic': dict(diagnostic),
        }
        self._last_c4_refusal_diagnostic = dict(refusal)
        self._c4_campaign_refused = True
        # Endpoint refusal is terminal: never expose a next decision.
        self.pending_decision = None
        self.paused_for_decision = False

    def _check_campaign_endpoint(self, evap_flux: EvaporationFlux) -> bool:
        """Evaluate the endpoint and record typed campaign refusals."""
        from simulator.campaigns import CampaignEndpointRefusal

        try:
            return self.campaign_mgr.check_endpoint(
                self.melt,
                evap_flux,
                self.train,
                self.record,
                atom_ledger=getattr(self, 'atom_ledger', None),
                vapour_overlay=(
                    getattr(self, '_last_vapour_batch_flux_overlay', {}) or {}
                ),
                transport_state={
                    'binding_cause': str(getattr(
                        self.overhead,
                        'transport_binding_cause',
                        'unknown',
                    )),
                    'saturation_pct': float(getattr(
                        self.overhead,
                        'transport_saturation_pct',
                        0.0,
                    )),
                    'evap_exceeds_transport': bool(getattr(
                        self.overhead,
                        'evap_exceeds_transport',
                        False,
                    )),
                    'turbine_limited': bool(getattr(
                        self.overhead,
                        'turbine_limited',
                        False,
                    )),
                    # This-hour Loop-3/4 ramp telemetry (applied at step start
                    # from prior-hour sat). C4 acquisition opportunity uses
                    # these so full transport holds do not burn the preheat
                    # budget (b-147 Mg Pref_GF holdup → controlled_o2 sat).
                    'nominal_ramp_rate_C_hr': float(
                        getattr(self, '_last_nominal_ramp', 0.0) or 0.0
                    ),
                    'actual_ramp_rate_C_hr': float(
                        getattr(self, '_last_actual_ramp', 0.0) or 0.0
                    ),
                    'throttle_reason': str(
                        getattr(self, '_last_throttle_reason', '') or ''
                    ),
                    **(
                        {
                            'target_inventory_diagnostic': dict(
                                getattr(
                                    self,
                                    '_last_target_inventory_diagnostic',
                                    {},
                                )
                                or {}
                            )
                        }
                        if self.melt.campaign == CampaignPhase.C0
                        else {}
                    ),
                },
            )
        except CampaignEndpointRefusal as exc:
            self._record_campaign_endpoint_refusal(exc.diagnostic)
            return True

    # ------------------------------------------------------------------
    # THE CORE LOOP
    # ------------------------------------------------------------------

    def _snapshot_terminal_refusal_hour_state(
        self,
        *,
        defer_committed_history: bool = False,
    ) -> tuple[Dict[str, Any], Any, Optional[Dict[str, Any]]]:
        memo = {id(self): self}
        # This explicit write set is limited to read-only constructor config
        # and diagnostics replaced by step(); every other root is deep-copied.
        for name in _TERMINAL_REFUSAL_RETAINED_ROOT_NAMES:
            value = self.__dict__.get(name, _REFUSAL_MISSING)
            if value is not _REFUSAL_MISSING:
                # The entry value is also stored in state_source below, so a
                # refused hour restores it even when the live attribute is
                # rebound. Memoizing its identity skips only this root's copy.
                memo[id(value)] = value
        record = getattr(self, 'record', None)
        record_snapshots = getattr(record, 'snapshots', None)
        if (
            defer_committed_history
            and isinstance(record, BatchRecord)
            and isinstance(record_snapshots, list)
        ):
            # BatchRecord history is append-only in the core loop.  Preserve
            # its committed prefix by reference and copy only the live mutable
            # frontier.  On terminal refusal step() materializes this prefix
            # before handing the legacy payload to the restore consumer.
            memo[id(record_snapshots)] = _RefusalSnapshotHistoryPrefix(
                record_snapshots,
                memo,
            )
        if defer_committed_history:
            condensation_model = getattr(self, '_condensation_model', None)
            # Operating history edits its last row. The other three lists are
            # append-only for the hour, so the whole list committed at hour
            # start is shared instead of deep-copied.
            _share_append_only_refusal_history(
                getattr(condensation_model, 'operating_history', None),
                memo,
                mutable_tail=1,
                freeze_committed=True,
            )
            for history_name in (
                'vapour_fog_history',
                'stage_bulk_gas_history',
                'cold_spot_history',
            ):
                _share_append_only_refusal_history(
                    getattr(condensation_model, history_name, None),
                    memo,
                    mutable_tail=0,
                    freeze_committed=False,
                )
        yield_rows = getattr(
            self, '_yield_disposition_ledger_snapshots', None,
        )
        if defer_committed_history and type(yield_rows) is dict:
            # Terminal refusal copies the captured rows; non-dict values use
            # the ordinary deepcopy path.
            _RefusalSnapshotInsertedMapping(yield_rows, memo)
        state_source = {
            name: value
            for name, value in self.__dict__.items()
            if name not in _TERMINAL_REFUSAL_SNAPSHOT_SEPARATE_ROOT_NAMES
        }
        state = _deepcopy_refusal_state(state_source, memo)
        registry = getattr(self, '_chem_registry', None)
        registry_tables = (
            {
                '_authoritative': dict(registry._authoritative),
                '_fallback': dict(registry._fallback),
                # The table values are provider lists. Copy the containers so
                # a refused registration cannot append into the snapshot.
                '_shadows': {
                    intent: list(providers)
                    for intent, providers in registry._shadows.items()
                },
            }
            if registry is not None
            and all(
                hasattr(registry, table_name)
                for table_name in (
                    '_authoritative',
                    '_fallback',
                    '_shadows',
                )
            )
            else None
        )
        if registry_tables is not None:
            # A refused hour leaves no registry trace; restore every mutable
            # provider table before rebuilding the chemistry kernel.
            state['_terminal_refusal_chem_registry_tables'] = registry_tables
        ledger = snapshot_atom_ledger(self.atom_ledger)
        cost_state = None
        if hasattr(self, 'cost_ledger'):
            cost_state = {
                name: (
                    value
                    if name == 'import_context'
                    else list(value)
                    if isinstance(value, list)
                    else copy.deepcopy(value)
                )
                for name, value in self.cost_ledger.__dict__.items()
            }
        return state, ledger, cost_state

    def _restore_terminal_refusal_hour_state(
        self,
        state: Mapping[str, Any],
        ledger: Any,
        cost_state: Optional[Mapping[str, Any]],
    ) -> None:
        registry_tables = state.get(
            '_terminal_refusal_chem_registry_tables'
        )
        restored_state = {
            name: value
            for name, value in state.items()
            if name != '_terminal_refusal_chem_registry_tables'
        }
        preserved = {
            name: self.__dict__[name]
            for name in _TERMINAL_REFUSAL_LIVE_ROOT_NAMES
            if name in self.__dict__
        }
        self.__dict__.clear()
        self.__dict__.update(preserved)
        self.__dict__.update(restored_state)
        self.atom_ledger = ledger
        if registry_tables is not None:
            for table_name, table_snapshot in registry_tables.items():
                table = getattr(self._chem_registry, table_name)
                table.clear()
                table.update(table_snapshot)
        if cost_state is not None:
            self.cost_ledger.__dict__.clear()
            self.cost_ledger.__dict__.update(cost_state)
        self._chem_kernel = self._build_chemistry_kernel()

    def step(self) -> HourSnapshot:
        """Advance one hour, refusing replay after a partial commit."""
        poisoned = self._poisoned_hour
        if poisoned is not None:
            raise PoisonedHourError(poisoned)

        # Conservative fail-closed residuals accepted for future hardening:
        # completion-bookkeeping failures can poison an advanced hour,
        # load_external* mutations are uncounted, and empty appended
        # transitions can poison unchanged balances.
        attempt_hour = int(self.melt.hour)
        transition_count_before = len(self.atom_ledger.transitions)
        (
            terminal_refusal_state,
            terminal_refusal_ledger,
            terminal_refusal_cost_state,
        ) = (
            self._snapshot_terminal_refusal_hour_state(
                defer_committed_history=True,
            )
        )
        snapshot_model = terminal_refusal_state.get('_condensation_model')
        terminal_refusal_histories = (
            getattr(terminal_refusal_state.get('record'), 'snapshots', None),
            getattr(snapshot_model, 'operating_history', None),
            getattr(snapshot_model, 'vapour_fog_history', None),
            getattr(snapshot_model, 'stage_bulk_gas_history', None),
            getattr(snapshot_model, 'cold_spot_history', None),
            terminal_refusal_state.get('_yield_disposition_ledger_snapshots'),
        )
        try:
            return self._step_one_hour()
        except BaseException as exc:
            self._pending_shuttle_bakeout_cycle_increment = ''
            committed_transition_count = max(
                0,
                len(self.atom_ledger.transitions) - transition_count_before,
            )
            terminal_refusal = bool(
                getattr(type(exc), 'terminal_refusal', False)
            )
            if terminal_refusal:
                wall_refusals = getattr(
                    self._condensation_model, 'last_sticking_alpha_provenance_notice', {},
                ).get(
                    'wall_saturation_pressure_refusals_by_species'
                )
                _materialize_refusal_snapshot_history(terminal_refusal_state)
                self._restore_terminal_refusal_hour_state(
                    terminal_refusal_state,
                    terminal_refusal_ledger,
                    terminal_refusal_cost_state,
                )
                # Roll back quantities, but retain the reason the wall channel refused.
                if wall_refusals:
                    model = self._condensation_model
                    if model is None:
                        model = self.condensation_model
                    model.last_sticking_alpha_provenance_notice[
                        'wall_saturation_pressure_refusals_by_species'
                    ] = wall_refusals
            elif committed_transition_count:
                # AtomLedger is append-only. Whole-hour rollback would require
                # compensating transitions and is a separate design change.
                self._poisoned_hour = PoisonedHourState(
                    hour=attempt_hour,
                    committed_transition_count=committed_transition_count,
                    aborting_exception_summary='exception summary unavailable',
                )
                try:
                    self._poisoned_hour = PoisonedHourState(
                        hour=attempt_hour,
                        committed_transition_count=committed_transition_count,
                        aborting_exception_summary=(
                            f'{type(exc).__name__}: {exc}'
                        ),
                        aborting_exception_type=type(exc),
                    )
                except BaseException:
                    pass
            raise
        finally:
            for history in terminal_refusal_histories:
                if isinstance(
                    history,
                    (
                        _RefusalSnapshotHistoryPrefix,
                        _RefusalSnapshotInsertedMapping,
                    ),
                ):
                    history.release()

    def _step_one_hour(self) -> HourSnapshot:
        """
        Advance the simulation by one hour.

        This is the main simulation loop.  Each call:

        1. Check if paused for a decision
        2. Update temperature (ramp toward campaign target)
        3. Apply passive oxygen-reservoir exchange from carried-in headspace
        4. Apply configured O2 bubbler redox source/pass-through
        5. Commit C3/MRE/C6/C7 source-producing reactions
        6. Repartition FeO/Fe2O3 from the post-source redox state
        7. Apply native-Fe split from the re-speciated melt state
        8. Refresh thermodynamic equilibrium (via melt backend)
        9. Calculate evaporation flux and route it through condensation
        10. Repartition any evaporation-induced FeO/Fe2O3 redox shift
        11. Update overhead gas & turbine pressure
        12. Calculate energy consumption this hour
        13. Check campaign endpoint criteria
        14. Record snapshot

        Returns:
            HourSnapshot with full system state at this hour
        """
        # A paused poll is observational: preserve the last committed hour's
        # diagnostics and return a detached snapshot without clearing evidence.
        if self.paused_for_decision:
            return self._make_snapshot()
        self._last_imcc_activity_shadow = {}
        o2_bubbler_refusal = self._o2_bubbler_control_refusal()
        if o2_bubbler_refusal is not None:
            self._last_o2_bubbler_diagnostic = o2_bubbler_refusal
            return self._make_snapshot()
        self._last_condensed_by_stage_species_delta = {}
        self._last_wall_deposit_by_segment_species_delta = {}
        self._last_impurity_delta = {}
        self._last_native_fe_partition_diagnostic = {}
        self._last_native_fe_saturation_event = {}
        self._native_fe_vapor_residual_capacity_mol_this_hr = None
        self._last_partial_melt_offgassing_diagnostic = {}
        self._silent_zero_notes = []
        # Drop the previous hour before this hour's vapour evaluation.
        # A path that snapshots without evaluating must not reuse it.
        self._evaluated_transport_pO2_bar = None
        self._evaluated_transport_pO2_recorded = False
        self._vapour_closure_transport_pO2_bar = None
        self._vapour_closure_transport_pO2_recorded = False
        self._last_extraction_completeness_diagnostic = {}
        self._last_target_inventory_diagnostic = {}
        self._last_overlap_evaporation_diagnostic = {}
        self._last_metal_phase_stratification_diagnostic = {}
        self._last_phase_context_diagnostic = {}
        self._pending_shuttle_bakeout_cycle_increment = ''
        self._reset_redox_source_diagnostics_for_hour()
        self._reset_o2_bubbler_telemetry_for_hour()

        # --- 1. Decision check ---
        self._restore_metal_phase_staging()
        self._mre_anode_O2_kg_this_hr = 0.0

        sample_time_h = float(self.melt.campaign_hour) + 1.0
        self.campaign_mgr.apply_lab_schedule_controls(
            self.melt,
            self.melt.campaign,
            sample_time_h=sample_time_h,
        )
        self.campaign_mgr.apply_c2a_staged_gas_controls(self.melt)
        self._sync_c2a_staged_overhead_gas_control()
        self.melt.validate_melt_pressures()

        # --- 2. Temperature ramp and carried-in passive exchange ---
        self._update_temperature()
        self._apply_c2a_knudsen_pressure_adjustment()
        self._apply_teststand_chamber_pressure()
        self._establish_melt_redox_gate_authority_for_current_hour()
        self._apply_oxygen_reservoir_exchange()
        self._apply_o2_bubbler()
        # t-325: un-lanced solid char reduces melt FeO at T >= 700 C
        # (Ellingham C/CO vs Fe/FeO). Equilibrium-limited one-step.
        self._apply_char_feo_reduction()

        c3_shuttle_campaign = self.melt.campaign in (
            CampaignPhase.C3_K, CampaignPhase.C3_NA,
        )
        mre_O2_kg = 0.0
        mre_energy_kWh = 0.0

        # --- 3. Source-producing reactions before native Fe split ---
        # Alkali shuttle injection (C3 only) ---                 [THERMO-5]
        # During C3, the shuttle cycle alternates between injection
        # (alkali reduces target oxides) and bakeout (alkali oxide
        # evaporates, alkali recovered).  Injection modifies the melt
        # composition directly; bakeout uses normal evaporation.
        if c3_shuttle_campaign:
            self._step_shuttle()
        else:
            self._shuttle_injected_this_hr = 0.0
            self._shuttle_reduced_this_hr = 0.0
            self._shuttle_metal_this_hr = 0.0
            self._shuttle_phase = ''

        if self.melt.campaign in MRE_ANODE_OXYGEN_PHASES:
            mre_O2_kg = self._step_mre(sample_time_h=sample_time_h)
            self._mre_anode_O2_kg_this_hr = mre_O2_kg
            mre_energy_kWh = self._mre_energy_this_hr
        else:
            self._mre_voltage_V = 0.0
            self._mre_current_A = 0.0
            self._mre_effective_current_A = 0.0
            self._mre_metals_this_hr = {}
            self._mre_decomposition_voltage_status_by_oxide = {}
            self._mre_ellingham_ladder_diagnostic = {}
            self._mre_energy_this_hr = 0.0
            self._mre_anode_O2_kg_this_hr = 0.0

        c6_hold_reached = False
        if self.melt.campaign == CampaignPhase.C6:
            c6_target_T, _ = self.campaign_mgr.get_temp_target(
                self.melt.campaign, self.melt.campaign_hour, self.melt)
            c6_hold_reached = self.campaign_mgr.c6_at_hold_target(
                c6_target_T,
                self.melt.temperature_C,
            )
        self._c6_at_hold_target_this_hr = c6_hold_reached
        if c6_hold_reached:
            self._step_thermite()
        else:
            self._thermite_Al2O3_reduced_this_hr = 0.0
            self._thermite_Al_produced_this_hr = 0.0
            self._thermite_Mg_consumed_this_hr = 0.0

        if self.melt.campaign == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            self._step_c7_ca_aluminothermic()

        evaporation_campaign = self.melt.campaign in EVAPORATION_ROUTE_PHASES
        self._apply_fe_redox_respeciation()
        self._apply_native_fe_saturation_split(sample_time_h=sample_time_h)
        self._refresh_oxygen_reservoir_transport_pO2_for_vapor()

        # --- 4. Thermodynamic equilibrium ---
        # Query the melt backend for phase assemblage, activities,
        # and vapor pressures at the post-source, post-native composition.
        equilibrium = self._get_equilibrium()
        if evaporation_campaign:
            from simulator.evaporation import (
                _solve_live_equilibrium_after_interpolated_hit,
            )

            equilibrium, _, _ = (
                _solve_live_equilibrium_after_interpolated_hit(
                    self, equilibrium
                )
            )

        # --- 4b. Evaporation flux ---
        # Hertz-Knudsen-Langmuir: how fast each species leaves the melt.
        # Only during pyrolysis campaigns (C0, C2A, C2B, C3 bakeout, C4).
        # Not during MRE (C5) — electrolysis produces O₂ at the anode.
        # Drop the previous hour before this hour's publisher runs. A
        # non-evaporation campaign leaves the rate map empty and stamps
        # the interval physical zero, so the empty map is not a gap.
        self._wall_supply_computed_kg_hr = {}
        self._wall_supply_interval_physical_zero = None
        self._pre_evaporation_melt_oxide_kg = None
        evap_flux = evaporation_flux_for_campaign_hour(
            evaporation_campaign=evaporation_campaign,
            host=self,
        )
        capacity_result = None
        capacity_bound_notice = None
        cap_proofs = {}
        cap_proof_kwargs = {}
        capacity_refusal_to_raise = None
        if evaporation_campaign:
            try:
                inspect.getattr_static(equilibrium, 'vapor_pressures_Pa')
            except AttributeError:
                has_static_vapor_pressures = False
            else:
                has_static_vapor_pressures = True
            if (
                self._overhead_headspace_enabled()
                and has_static_vapor_pressures
            ):
                from simulator.capacity_coupling import (
                    CapacityCouplingRefusalError,
                    CapacityShadowRefusal,
                )
                from simulator.evaporation import EvaporationFluxRefusal

                from simulator.thermal_train import FiniteCapacity

                capacity, cold_train = self._cold_train_capacity_policy()
                if isinstance(capacity, FiniteCapacity):
                    assert cold_train is not None
                    availability_snapshot = (
                        self._snapshot_step_capacity_availability()
                    )
                    try:
                        capacity_result = (
                            self._compute_capacity_coupling_shadow(equilibrium)
                        )
                    except EvaporationFluxRefusal:
                        # A failed capacity solve must not skip the live
                        # path's closure publication. Resolve its state here
                        # without dispatching or committing a second flux.
                        self._resolve_evaporation_batch_flux_state(
                            equilibrium,
                            temperature_K=(
                                float(self.melt.temperature_C)
                                + CELSIUS_TO_KELVIN_OFFSET
                            ),
                        )
                        raise
                    (
                        cap_proofs,
                        capacity_bound_notice,
                        capacity_refusal_to_raise,
                    ) = self._reconcile_step_capacity_availability(
                        capacity_result, availability_snapshot
                    )
                    if cap_proofs:
                        cap_proof_kwargs['cap_proven_zero_proofs'] = cap_proofs
                    if isinstance(capacity_result, CapacityShadowRefusal):
                        # Capacity needs a debiting pressure result, while
                        # the live calculation has its own continuation rules.
                        capacity_result = None
            if capacity_result is not None:
                live_raw_flux = self._calculate_evaporation(
                    equilibrium,
                    overhead_partials_override_Pa=(
                        capacity_result.partial_pressures_Pa
                    ),
                    capacity_bound_notice=capacity_bound_notice,
                    **cap_proof_kwargs,
                )
                live_effective_flux = (
                    self._apply_analytic_evaporation_depletion(live_raw_flux)
                )
                solved_rates = {
                    species: float(rate)
                    for species, rate in (
                        capacity_result.evaporation_flux_kg_hr.items()
                    )
                    if float(rate) > 1.0e-12
                }
                live_rates = {
                    species: float(rate)
                    for species, rate in live_effective_flux.species_kg_hr.items()
                    if float(rate) > 1.0e-12
                }
                assert set(live_rates) == set(solved_rates)
                assert all(
                    math.isclose(
                        live_rates[species],
                        solved_rates[species],
                        rel_tol=1.0e-12,
                        abs_tol=1.0e-15,
                    )
                    for species in solved_rates
                )
                evap_flux.species_kg_hr = {
                    species: float(rate)
                    for species, rate in (
                        solved_rates.items()
                    )
                    if float(rate) > 1.0e-12
                }
                evap_flux.alpha_authority_status_by_species = {
                    species: status
                    for species, status in (
                        live_effective_flux.alpha_authority_status_by_species.items()
                    )
                    if species in evap_flux.species_kg_hr
                }
                evap_flux.carrier_authority_by_species = copy.deepcopy(
                    live_effective_flux.carrier_authority_by_species
                )
                evap_flux.update_totals()
            else:
                evap_flux = self._calculate_evaporation(
                    equilibrium,
                    **cap_proof_kwargs,
                )
                if capacity_refusal_to_raise is not None:
                    raise CapacityCouplingRefusalError(
                        capacity_refusal_to_raise
                    )
                evap_flux = self._apply_analytic_evaporation_depletion(
                    evap_flux
                )
        # Hertz-Knudsen reads the headspace persisted last step. A same-step
        # ordinary-only provisional would replace that combined basis.
        bakeout_diag = self._apply_c0_bakeout(
            liquid_fraction=getattr(equilibrium, "liquid_fraction", None),
            headspace_mbar=None,
            admitted_gas_kg_hr=dict(evap_flux.species_kg_hr),
            commit_release=False,
        )
        if bakeout_diag.get("provider_status") == "ok":
            joint_scale = bakeout_diag.get("pump_scale")
            if (
                isinstance(joint_scale, (int, float))
                and not isinstance(joint_scale, bool)
                and math.isfinite(float(joint_scale))
                and 0.0 <= float(joint_scale) < 1.0
            ):
                joint_scale = float(joint_scale)
                evap_flux.species_kg_hr = {
                    species: rate * joint_scale
                    for species, rate in evap_flux.species_kg_hr.items()
                    if rate * joint_scale > 1.0e-15
                }
                evap_flux.update_totals()
                self._scale_wall_supply_computed(joint_scale)
        # Ruling A: C0 joint release (ordinary gas plus solid-host gas)
        # is capped this step. Outside C0 this leaves the flux alone.
        evap_flux = self._cap_c0_joint_release_to_pipe_capacity(evap_flux)
        overhead_flux = evap_flux
        inlet_flux = self._subsolidus_transport_inlet_flux(evap_flux)
        self._commit_pending_subsolidus_release()
        effective_transport_capacity = (
            self._controlled_o2_transport_capacity(inlet_flux)
        )
        self._effective_transport_capacity_this_tick = (
            effective_transport_capacity
        )

        # --- 5. Condensation routing ---
        # Send evaporated species through the 8-stage train.
        # Each stage collects species based on its temperature.
        self._ledger_committed_evap_flux_this_tick = evap_flux
        if (
            evap_flux.total_kg_hr > 0
            or bool(evap_flux.carrier_authority_by_species)
        ):
            self._configure_condensation_operating_conditions(evap_flux)
            self._apply_lab_surface_temperatures(sample_time_h=float(self.melt.hour) + 1.0)
            overhead_flux = self._route_to_condensation(evap_flux)
            evap_flux = self._ledger_committed_evap_flux_this_tick
            inlet_flux = self._subsolidus_transport_inlet_flux(evap_flux)
            effective_transport_capacity = (
                self._controlled_o2_transport_capacity(inlet_flux)
            )
            self._effective_transport_capacity_this_tick = (
                effective_transport_capacity
            )
        if evap_flux.alpha_authority_status_by_species:
            engaged_alpha_authority = dict(
                getattr(
                    self,
                    '_alpha_authority_status_by_species_engaged',
                    {},
                )
                or {}
            )
            engaged_alpha_authority.update(
                evap_flux.alpha_authority_status_by_species
            )
            self._alpha_authority_status_by_species_engaged = dict(
                sorted(engaged_alpha_authority.items())
            )
        self._pending_knudsen_zero_overhead_flow_marker = None

        # --- 6. Update melt composition ---
        # Subtract evaporated mass from the melt. The note is the
        # pre-debit inventory; the projection that follows is the
        # remainder the snapshot copies.
        note_pre_evaporation_melt_oxide_kg(self)
        self._update_melt_composition(evap_flux)
        self._settle_evaporative_redox_after_batch()

        # --- 7. Overhead gas (with cold-train capacity feedback) ---   [LOOP-2]
        # Equipment sizing also supplies the runtime pipe/throat geometry used
        # by transport saturation. The returned turbine record no longer owns
        # O2 partition authority, but the geometry side effect remains required.
        self._get_turbine_spec()
        # The AtomLedger is the canonical quantity authority (see AGENTS.md),
        # so the turbine/vent decision is fed strictly the actual finite O2
        # holdup in process.overhead_gas. This is NOT max()'d with a per-tick
        # production counter: the holdup already includes this tick's real
        # overhead O2 plus any O2 carried over from prior ticks not yet drained.
        # max()-ing the two
        # overlapping quantities would let the turbine see carried-over O2 as
        # fresh throughput, or mask the case where holdup < this-hour output.
        from simulator.thermal_train import FiniteCapacity

        finite_headspace_enabled = self._overhead_headspace_enabled()
        configured_capacity, _cold_train = self._cold_train_capacity_policy()
        bleed_result = None
        if finite_headspace_enabled:
            bleed_result = self._dispatch_overhead_bleed(
                capacity_result=capacity_result,
                effective_transport_capacity=effective_transport_capacity,
            )
            self._attribute_o2_bubbler_vented_from_bleed(bleed_result)
            self._refresh_oxygen_reservoir_transport_pO2_for_vapor()
            bleed_diag = dict(bleed_result.diagnostic or {})
            melt_offgas_O2_kg_hr = (
                float(bleed_diag.get('melt_o2_bled_mol', 0.0) or 0.0)
                * OXYGEN_MOLAR_MASS_KG_PER_MOL
                if isinstance(configured_capacity, FiniteCapacity)
                else float(bleed_diag.get('bled_o2_kg', 0.0) or 0.0)
            )
        else:
            melt_offgas_O2_kg_hr = self._ledger_o2_kg(
                'process.overhead_gas')
        self.overhead = self.overhead_model.update(
            overhead_flux,
            self.melt,
            self.train,
            actual_O2_kg_hr=melt_offgas_O2_kg_hr,
            actual_O2_mol_hr=melt_offgas_O2_kg_hr / OXYGEN_MOLAR_MASS_KG_PER_MOL,
            mre_anode_O2_mol_hr=(
                self._mre_anode_O2_kg_this_hr / OXYGEN_MOLAR_MASS_KG_PER_MOL),
            overhead_holdup_mol=self._overhead_holdup_mol(),
            existing_gas=self.overhead,
            headspace_volume_m3=self._headspace_volume_m3(),
            p_downstream_bar=self._headspace_downstream_pressure_bar(
                effective_transport_capacity
            ),
            bleed_conductance_kg_s=(
                effective_transport_capacity.pipe_capacity_kg_hr / 3600.0
                if effective_transport_capacity is not None
                else self._headspace_bleed_conductance_kg_s()),
            cold_train_capacity=(
                configured_capacity
            ),
            # F-317 derivation: the melt-to-train duct is upstream of capture,
            # so m_dot_pipe = sum(m_dot_evolved); downstream reporting instead
            # uses y_i = m_dot_residual_i / sum(m_dot_residual). Both fluxes are
            # kg/hr, and near-total capture must not erase the upstream load.
            transport_inlet_kg_hr=inlet_flux.total_kg_hr,
            transport_inlet_flux=inlet_flux,
            effective_transport_capacity=effective_transport_capacity,
        )
        upstream_transport = self.overhead_model.estimate_transport_state(
            inlet_flux,
            self.melt,
            p_downstream_bar=self._headspace_downstream_pressure_bar(
                effective_transport_capacity
            ),
            effective_transport_capacity=effective_transport_capacity,
        )
        self._melt_headspace_composition_mbar = (
            self.overhead_model.species_partial_pressures(
                inlet_flux,
                upstream_transport['vapor_pressure_mbar'],
                self.species_formula_registry,
            )
        )
        if capacity_result is not None and effective_transport_capacity is None:
            self.overhead.transport_saturation_pct = (
                capacity_result.saturation.combined * 100.0
            )
            self.overhead.transport_binding_cause = (
                capacity_result.saturation.binding_cause
            )
            self.overhead.evap_exceeds_transport = (
                capacity_result.saturation.combined > 1.0
            )

        # Track cumulative O₂ vented and stored
        if not finite_headspace_enabled:
            bleed_result = self._dispatch_overhead_bleed(
                force_drain_all=True,
            )
            self._attribute_o2_bubbler_vented_from_bleed(bleed_result)
            self._refresh_oxygen_reservoir_transport_pO2_for_vapor()
        assert bleed_result is not None
        self._project_overhead_bleed_partition(bleed_result)
        self._sync_oxygen_kg_counters()
        self._refresh_knudsen_zero_overhead_flow_marker(evap_flux)

        # --- 8. Energy ---
        energy = self.energy_tracker.calculate_hour(
            self.melt, self.overhead, evap_flux,
            mre_kWh=mre_energy_kWh,  # Actual MRE energy this hour
            vapor_pressures=self.vapor_pressures,
        )
        self.energy_electrical_plus_evaporation_cumulative_kWh += (
            energy.electrical_plus_evaporation_kWh
        )
        self.energy_cumulative_breakdown_kWh = (
            self.energy_tracker.cumulative_breakdown())

        self._update_overlap_evaporation_diagnostic(evap_flux)
        self._update_extraction_completeness_diagnostic()
        self._update_target_inventory_diagnostic()
        evap_plane_selectivity = self._evap_plane_selectivity_diagnostic(
            evap_flux,
        )
        fe_redox_split = self._compute_fe_redox_split_diagnostic()

        # --- 9. Endpoint check ---
        next_campaign: CampaignPhase | None = None
        pending_decision: Any | None = None
        complete_after_snapshot = False
        # C4 non-resumable latch vs C6 campaign-scoped refusal (boilrump).
        c4_refused = bool(self._c4_campaign_refused)
        c6_refused = (
            self.melt.campaign == CampaignPhase.C6
            and self._c6_campaign_refused
        )
        campaign_done = (
            c4_refused
            or c6_refused
            or self._check_campaign_endpoint(evap_flux)
        )
        if campaign_done:
            finishing_campaign = self.melt.campaign.name

            # Preserve the green ordering: the established summary capture
            # runs before routing mutates the batch path or scoped overrides.
            self._last_campaign_summary = self._capture_campaign_summary(
                finishing_campaign,
            )

            # C4 typed endpoint refusal is non-resumable: capture the
            # summary, never open a pending decision, and never start a
            # later campaign (C4 refusal must not AUTO_APPLY into C6).
            # C6 thermite/window refusal is campaign-scoped (boilrump):
            # advance to the configured next campaign in the batch.
            try:
                if self._c4_campaign_refused:
                    next_campaign = None
                    pending_decision = None
                    self.pending_decision = None
                    self.paused_for_decision = False
                else:
                    next_campaign = self.campaign_mgr.get_next_campaign(
                        self.melt.campaign, self.record)
                    if next_campaign == CampaignPhase.COMPLETE:
                        complete_after_snapshot = True
                        next_campaign = None
                    elif next_campaign is None:
                        # Decision needed before proceeding
                        pending_decision = self.campaign_mgr.get_decision(
                            self.melt.campaign, self.record)
            finally:
                self._attach_campaign_stop_flags(
                    self._last_campaign_summary,
                    finishing_campaign,
                    successor=next_campaign,
                    pending_decision=pending_decision,
                )

        backend_transition = getattr(equilibrium, 'ledger_transition', None)
        backend_controls_metal_phase = (
            backend_transition is not None
            and any(
                str(lot.account) == METAL_PHASE_ACCOUNT
                for lot in (
                    tuple(backend_transition.debits)
                    + tuple(backend_transition.credits)
                )
            )
        )
        # Stratification remains an hour-boundary diagnostic: all legacy
        # physics has read the canonical staging account before this point.
        # A backend-authored metal-phase transition is authoritative for that
        # account, so the builtin provider may instrument but not commit its
        # derived disposition on this tick.
        self._step_metal_phase_stratification(
            equilibrium,
            commit_disposition=not backend_controls_metal_phase,
            account_state_source=(
                'backend-authored'
                if backend_controls_metal_phase
                else 'builtin-authored'
            ),
        )

        # --- 10. Record snapshot ---
        completed_hour = int(self.melt.hour)
        self.melt.hour += 1
        self.melt.campaign_hour += 1
        self._stamp_redox_source_context_for_current_state(force=True)
        snapshot = self._make_snapshot()
        if getattr(self, "_imcc_activity_shadow_enabled", False):
            snapshot.imcc_activity_shadow = self._imcc_activity_shadow_for_hour(
                snapshot
            )
        # Routing writes the supply map when it runs. This call is the
        # same writer: it covers a skipped route and does not scale an
        # already published map a second time. The interval zero is
        # copied here, after condensation may have replaced the flux
        # object, so a known non-evaporating hour still carries it.
        attach_wall_supply_interval_physical_zero(evap_flux, self)
        # After the bleed refresh. The reservoir on the snapshot is the
        # later oxygen state; this copies the pressure vapour evaluation
        # consumed. The oxide map was noted before the evaporation
        # projection, so the remainder on the snapshot is not the charge.
        attach_pre_evaporation_melt_oxide_kg(evap_flux, self)
        attach_evaluated_transport_pO2(evap_flux, self)
        publish_wall_supply_on_flux(
            evap_flux,
            getattr(self, "_wall_supply_computed_kg_hr", None),
        )
        # HourSnapshot does not carry melt area. A refused interval's
        # supply bound converts the activity-1 flux density to kg/h with
        # the area this hour's kernel integrated over.
        raw_area = getattr(self.melt, "melt_surface_area_m2", None)
        if not isinstance(raw_area, bool) and isinstance(raw_area, (int, float)):
            area_m2 = float(raw_area)
            if math.isfinite(area_m2) and area_m2 > 0.0:
                evap_flux.melt_surface_area_m2 = area_m2
        snapshot.evap_flux = evap_flux
        snapshot.melt_headspace_composition_mbar = dict(
            self._melt_headspace_composition_mbar
        )
        snapshot.evap_plane_selectivity = evap_plane_selectivity
        snapshot.partial_melt_offgassing_diagnostic = dict(
            self._last_partial_melt_offgassing_diagnostic
        )
        bakeout_diagnostic = getattr(self, "_last_subsolidus_bakeout", {})
        bakeout_diagnostic = dict(bakeout_diagnostic or {})
        if self._pending_c0_forecast_adjustment_notices:
            adjustment_notices = [
                dict(notice)
                for notice in self._pending_c0_forecast_adjustment_notices
            ]
            bakeout_diagnostic["forecast_adjustment_notices"] = (
                adjustment_notices
            )
            current_bakeout_diagnostic = getattr(
                self, "_last_subsolidus_bakeout", None
            )
            if (
                isinstance(current_bakeout_diagnostic, dict)
                and current_bakeout_diagnostic.get("skipped") != "not_c0"
            ):
                current_bakeout_diagnostic[
                    "forecast_adjustment_notices"
                ] = adjustment_notices
            self._pending_c0_forecast_adjustment_notices = []
        snapshot.subsolidus_bakeout_diagnostic = bakeout_diagnostic
        snapshot.fe_redox_split = fe_redox_split
        snapshot.redox_source_breakdown = self._redox_source_breakdown_diagnostic()
        snapshot.energy = energy
        snapshot.energy_electrical_plus_evaporation_cumulative_kWh = (
            self.energy_electrical_plus_evaporation_cumulative_kWh
        )
        snapshot.energy_cumulative_breakdown_kWh = dict(
            self.energy_cumulative_breakdown_kWh)
        snapshot.oxygen_produced_kg = self._oxygen_total_kg()
        self.record.snapshots.append(snapshot)
        pending_shuttle_cycle = str(
            getattr(self, '_pending_shuttle_bakeout_cycle_increment', '') or '')
        if pending_shuttle_cycle == CampaignPhase.C3_K.name:
            self.shuttle_cycle_K += 1
        elif pending_shuttle_cycle == CampaignPhase.C3_NA.name:
            self.shuttle_cycle_Na += 1
        self._pending_shuttle_bakeout_cycle_increment = ''
        self._clear_melt_redox_gate_authority_for_completed_hour(completed_hour)

        if complete_after_snapshot:
            self.melt.campaign = CampaignPhase.COMPLETE
        elif pending_decision is not None:
            self.pending_decision = pending_decision
            self.paused_for_decision = True
        elif next_campaign is not None:
            self.start_campaign(next_campaign)

        if self.is_complete():
            self._finalize_record()

        return snapshot

    # ------------------------------------------------------------------
    # Step sub-methods
    # ------------------------------------------------------------------

    def _imcc_activity_shadow_for_hour(
        self,
        snapshot: HourSnapshot,
    ) -> dict[str, Any]:
        """Return the current-hour IMCC payload, with a no-batch fallback."""

        cached = dict(getattr(self, "_last_imcc_activity_shadow", {}) or {})
        if cached:
            return cached
        try:
            from simulator.vapour_rail.melt_activity_resolver import (
                build_imcc_activity_shadow,
            )

            composition = self.atom_ledger.project_account_mol(
                "process.cleaned_melt"
            )
            payload = build_imcc_activity_shadow(
                composition_mol=composition,
                temperature_K=float(snapshot.temperature_C) + 273.15,
            )
            self._last_imcc_activity_shadow = dict(payload)
            return dict(payload)
        except Exception as exc:  # noqa: BLE001 - shadow must not stop a run
            payload = {
                "schema": "imcc_activity_shadow.v1",
                "behavior_authority": False,
                "status": "refused",
                "reason": "IMCC shadow infrastructure refused",
                "reason_code": "imcc_activity_shadow_internal_refusal",
                "refusal": {
                    "code": "imcc_activity_shadow_internal_refusal",
                    "type": type(exc).__name__,
                    "detail": str(exc),
                },
            }
            self._last_imcc_activity_shadow = payload
            return payload

    def _update_temperature(self):
        """
        Ramp temperature toward the campaign's target.

        The ramp rate (°C/hr) is set by the campaign setpoints,
        then throttled based on gas train feedback:

        Loop 3 — Metals train throttle:                       [LOOP-3]
            When evaporation exceeds pipe transport capacity,
            ΔT/dt is scaled down proportionally:
                scale = max(0, 2.0 - transport_saturation / 100)
            At 100% saturation → nominal ramp
            At 200% saturation → ramp = 0 (hold T)

        Loop 4 — Volatiles train throttle (C0/C0b only):      [LOOP-4]
            For volatile-heavy feedstocks (KREEP, highland),
            the C0 ramp is modulated to keep offgas rate within
            the volatiles train capacity.  Same formula as Loop 3
            but keyed to volatiles-specific flow.

        The primary control is throttling; venting is the safety valve.
        """
        target_T, ramp_rate = self.campaign_mgr.get_temp_target(
            self.melt.campaign, self.melt.campaign_hour, self.melt)

        if target_T is None:
            self._last_nominal_ramp = 0.0
            self._last_actual_ramp = 0.0
            self._last_throttle_reason = ''
            return  # Isothermal hold or MRE — no ramp

        target_T = float(target_T)
        ramp_rate = float(ramp_rate)
        if not math.isfinite(target_T):
            raise ValueError(
                f'campaign temperature target must be finite; got {target_T!r}')
        if not math.isfinite(ramp_rate) or ramp_rate < 0.0:
            raise ValueError(
                f'campaign ramp rate must be finite and non-negative; got {ramp_rate!r}')

        nominal_ramp = ramp_rate
        actual_ramp = ramp_rate
        throttle_reason = ''

        # --- Loop 3: Metals train transport saturation throttle ---
        sat_pct = float(self.overhead.transport_saturation_pct)
        if math.isnan(sat_pct) or sat_pct < 0.0:
            raise ValueError(
                'overhead.transport_saturation_pct must be non-negative before '
                f'temperature mutation; got {sat_pct!r}')
        if sat_pct > 100.0:
            # Linear scale: 100% → full ramp, 200% → zero ramp
            scale = (
                0.0
                if math.isinf(sat_pct)
                else max(0.0, 2.0 - sat_pct / 100.0)
            )
            actual_ramp *= scale
            binding_cause = getattr(
                self.overhead, 'transport_binding_cause', 'pipe'
            )
            if binding_cause == 'oxygen':
                saturation_label = 'O2 capacity'
            elif str(binding_cause).startswith('controlled_o2_'):
                saturation_label = f'equipment incompatibility [{binding_cause}]'
            else:
                saturation_label = 'pipe'
            throttle_reason = (
                f'{saturation_label} saturated (infinite)'
                if math.isinf(sat_pct)
                else f'{saturation_label} saturated ({sat_pct:.0f}%)'
            )

        # --- Loop 3b: Turbine overload (milder throttle) ---
        if self.overhead.turbine_limited:
            turb_util = float(self.overhead.turbine_utilization_pct)
            if not math.isfinite(turb_util):
                raise ValueError(
                    'overhead.turbine_utilization_pct must be finite before '
                    f'temperature mutation; got {turb_util!r}')
            if turb_util > 120.0:
                # Gentle throttle: only kicks in above 120% utilization
                turb_scale = max(0.3, 2.2 - turb_util / 100.0)
                actual_ramp *= turb_scale
                if throttle_reason:
                    throttle_reason += f'; turbine overloaded ({turb_util:.0f}%)'
                else:
                    throttle_reason = f'turbine overloaded ({turb_util:.0f}%)'

        # --- Loop 4: Volatiles train throttle (C0/C0b only) ---
        if self.melt.campaign in (CampaignPhase.C0, CampaignPhase.C0B):
            vol_train = getattr(self, '_volatiles_train_spec', None)
            if vol_train and vol_train.max_throughput_kg_hr > 0:
                # Last hour's committed Na, K, S2, SO2, and H2O. A
                # non-positive train still skips this ramp throttle;
                # the bakeout release path refuses that train instead.
                from simulator.subsolidus_bakeout import (
                    throttle_mass_rate_kg_hr,
                )

                evap_kg_hr = {}
                if self.record.snapshots:
                    evap_kg_hr = (
                        self.record.snapshots[-1].evap_flux.species_kg_hr
                        or {}
                    )
                vol_rate = throttle_mass_rate_kg_hr(
                    evap_kg_hr,
                    getattr(self, '_subsolidus_committed_kg_hr_by_species', {}),
                )
                vol_sat = (vol_rate / vol_train.max_throughput_kg_hr) * 100.0
                if not math.isfinite(vol_sat):
                    raise ValueError(
                        'volatiles transport saturation must be finite before '
                        f'temperature mutation; got {vol_sat!r}')
                if vol_sat > 100.0:
                    vol_scale = max(0.0, 2.0 - vol_sat / 100.0)
                    actual_ramp *= vol_scale
                    vol_msg = f'volatiles train saturated ({vol_sat:.0f}%)'
                    if throttle_reason:
                        throttle_reason += f'; {vol_msg}'
                    else:
                        throttle_reason = vol_msg

        # Store for snapshot
        self._last_nominal_ramp = nominal_ramp
        self._last_actual_ramp = actual_ramp
        self._last_throttle_reason = throttle_reason

        # Apply the (possibly throttled) ramp
        delta = target_T - self.melt.temperature_C
        if abs(delta) < 0.1:
            self.melt.temperature_C = target_T
        elif actual_ramp > 0:
            step = min(abs(delta), actual_ramp)
            self.melt.temperature_C += math.copysign(step, delta)

    def _get_turbine_spec(self):
        """
        Size the plant equipment (side effect) and return its turbine record.

        The load-bearing part is the sizing side effect: it populates
        self._equipment, whose pipe/throat geometry the overhead transport
        model consumes. The returned turbine record is display metadata
        only — O2 capacity authority moved to the cold-train partition
        (_cold_train_capacity_policy / OVERHEAD_BLEED), so no caller
        enforces limits from it anymore.
        """
        if self._equipment is None:
            # Auto-size equipment for this batch
            from simulator.equipment import EquipmentDesigner
            equipment_setpoints = dict(self.setpoints)
            equipment_setpoints['condenser_geometry'] = copy.deepcopy(
                self._overhead_condenser_geometry_config
            )
            designer = EquipmentDesigner(equipment_setpoints)
            feedstock = self.feedstocks.get(self.record.feedstock_key, {})
            self._equipment = designer.design_for_batch(
                self.record.batch_mass_kg,
                feedstock,
                lab_geometry=self.lab_geometry,
            )
            # Also store volatiles train spec for Loop 4 throttle
            self._volatiles_train_spec = self._equipment.volatiles_train
        self._apply_equipment_runtime_geometry()
        return self._equipment.turbine

    def _apply_equipment_runtime_geometry(self) -> None:
        if self._equipment is None:
            return
        crucible_area_m2 = max(
            0.0,
            float(self._equipment.crucible.melt_surface_area_m2 or 0.0),
        )
        current_area_m2 = max(
            0.0,
            float(getattr(self.melt, 'melt_surface_area_m2', 0.0) or 0.0),
        )
        if crucible_area_m2 > 0.0 and (
            current_area_m2 <= 0.0
            or math.isclose(current_area_m2, 0.2, rel_tol=0.0, abs_tol=1e-12)
        ):
            # condensation imports core at module level.
            from simulator.condensation import read_gram_lab_exposed_melt_area

            declared_area_m2 = read_gram_lab_exposed_melt_area(
                self.setpoints.get('lab_geometry'),
            )
            self.melt.melt_surface_area_m2 = (
                crucible_area_m2
                if declared_area_m2 is None
                else declared_area_m2
            )

        pipe = self._equipment.pipe
        geometry_config = copy.deepcopy(self._overhead_condenser_geometry_config)
        throat_area_m2 = max(
            0.0,
            float(getattr(pipe, 'initial_throat_area_m2', 0.0) or 0.0),
        )
        if throat_area_m2 > 0.0:
            geometry_config['initial_throat_area_m2'] = throat_area_m2
        stage_ratios = getattr(pipe, 'stage_area_ratios', None)
        if isinstance(stage_ratios, Mapping) and stage_ratios:
            geometry_config['stage_area_ratios'] = dict(stage_ratios)
        from simulator.overhead import validate_condenser_geometry_config

        geometry_config = validate_condenser_geometry_config(
            _canonicalize_condenser_geometry_stage_keys(geometry_config)
        )
        self._overhead_condenser_geometry_config = geometry_config
        self.overhead_model.configure_condenser_geometry(geometry_config)

        pipe_length_m = max(0.0, float(getattr(pipe, 'length_m', 0.0) or 0.0))
        if pipe_length_m > 0.0:
            self.overhead_model.pipe_length_m = pipe_length_m

    # ------------------------------------------------------------------
    # Decision handling
    # ------------------------------------------------------------------

    def apply_decision(self, decision_type: DecisionType, choice: str):
        """
        Apply an operator decision and resume simulation.

        Args:
            decision_type: Which decision was made
            choice:        The chosen option string
        """
        choice = str(choice)
        if self.campaign_endpoint_refused():
            raise RuntimeError(
                'campaign endpoint refused; session is non-resumable'
            )
        if decision_type not in _VALID_DECISION_CHOICES:
            raise ValueError(f"unsupported decision type {decision_type.name}")
        pending = self.pending_decision
        if pending is not None:
            if pending.decision_type is not decision_type:
                raise ValueError(
                    f"pending decision is {pending.decision_type.name}, "
                    f"got {decision_type.name}"
                )
            valid_choices = tuple(str(option) for option in pending.options)
        else:
            valid_choices = _VALID_DECISION_CHOICES.get(decision_type, ())
        if valid_choices and choice not in valid_choices:
            raise ValueError(
                f"invalid {decision_type.name} choice {choice!r}; "
                f"valid choices: {', '.join(valid_choices)}"
            )
        from simulator.campaigns import decision_successor

        next_campaign, record_updates, complete = decision_successor(
            decision_type,
            choice,
            c5_enabled=bool(self.melt.c5_enabled),
        )

        if next_campaign is not None:
            self.start_campaign(next_campaign)
        if complete:
            self.melt.campaign = CampaignPhase.COMPLETE
        self.record.decisions.append((decision_type, choice))
        for field_name, field_value in record_updates.items():
            setattr(self.record, field_name, field_value)
        self.paused_for_decision = False
        self.pending_decision = None
        if self.is_complete():
            self._finalize_record()

    # ------------------------------------------------------------------
    # Snapshot construction
    # ------------------------------------------------------------------

    def _refresh_knudsen_zero_overhead_flow_marker(
        self,
        evap_flux: EvaporationFlux,
    ) -> None:
        if not self._total_overhead_flow_is_finite_zero(evap_flux):
            self._pending_knudsen_zero_overhead_flow_marker = None
            return
        self._pending_knudsen_zero_overhead_flow_marker = {
            'status': 'not_applicable',
            'reason': KNUDSEN_NOT_APPLICABLE_ZERO_OVERHEAD_FLOW,
            'provenance': KNUDSEN_NOT_APPLICABLE_ZERO_OVERHEAD_FLOW,
            'evap_flux_total_kg_hr': 0.0,
            'O2_vented_kg_hr': 0.0,
            'O2_vented_mol_hr': 0.0,
            'melt_offgas_O2_mol_hr': 0.0,
            'mre_anode_O2_mol_hr': 0.0,
            'turbine_flow_kg_hr': 0.0,
            'turbine_flow_mol_hr': 0.0,
        }

    def _total_overhead_flow_is_finite_zero(
        self,
        evap_flux: EvaporationFlux,
    ) -> bool:
        overhead = self.overhead
        return (
            self._evap_flux_is_finite_zero(evap_flux)
            and self._mapping_is_finite_zero(self._last_condensed_by_stage_species_delta)
            and self._mapping_is_finite_zero(
                self._last_wall_deposit_by_segment_species_delta
            )
            and self._mapping_is_finite_zero(getattr(overhead, 'composition', {}))
            and self._value_is_finite_zero(getattr(overhead, 'O2_vented_kg_hr', None))
            and self._value_is_finite_zero(getattr(overhead, 'O2_vented_mol_hr', None))
            and self._value_is_finite_zero(
                getattr(overhead, 'melt_offgas_O2_mol_hr', None)
            )
            and self._value_is_finite_zero(
                getattr(overhead, 'mre_anode_O2_mol_hr', None)
            )
            and self._value_is_finite_zero(getattr(overhead, 'turbine_flow_kg_hr', None))
            and self._value_is_finite_zero(
                getattr(overhead, 'turbine_flow_mol_hr', None)
            )
        )

    @classmethod
    def _mapping_is_finite_zero(cls, value: object) -> bool:
        if not isinstance(value, Mapping):
            return False
        return all(cls._value_is_finite_zero(item) for item in value.values())

    @classmethod
    def _value_is_finite_zero(cls, value: object) -> bool:
        return cls._finite_float_or_none(value) == 0.0

    def _latest_knudsen_summary(self) -> Dict[str, Any]:
        """0.5.4.1 E3: project the latest Knudsen-regime diagnostic
        from the condensation model into the snapshot-facing summary
        dict shape documented on ``HourSnapshot.
        knudsen_regime_summary``.

        Returns an empty dict when the condensation model hasn't
        run yet (degenerate tick — e.g., a pre-C2A warmup before any
        evap flux fires). Otherwise pulls the canonical fields off
        ``CondensationModel.last_knudsen_regime_diagnostic`` and
        normalises into a JSON-serialisable shape so the snapshot
        round-trips cleanly through ``runner.py`` output.
        """
        marker = getattr(self, '_pending_knudsen_zero_overhead_flow_marker', None)
        if isinstance(marker, Mapping):
            return dict(marker)
        model = self._condensation_model
        if model is None:
            return {}
        diag = dict(getattr(model, 'last_knudsen_regime_diagnostic', {}) or {})
        if not diag:
            return {}
        # Project the diagnostic into the documented summary shape.
        summary: Dict[str, Any] = {}
        if 'status' in diag:
            summary['status'] = str(diag['status'])
        # Prefer the diagnostic's JSON-safe projection: the model may carry
        # ``math.inf`` for zero-pressure/free-molecular ticks, while runner
        # exports require finite values or omission.
        kn = diag.get('knudsen_number', getattr(model, 'knudsen_number', None))
        if kn is not None:
            try:
                finite_kn = float(kn)
            except (TypeError, ValueError):
                finite_kn = None
            if finite_kn is not None and math.isfinite(finite_kn):
                summary['knudsen_number'] = finite_kn
        regime = getattr(model, 'knudsen_regime', None)
        if regime is not None:
            summary['knudsen_regime'] = getattr(
                regime, 'value', str(regime)
            )
        regime_factor = getattr(model, 'regime_factor', None)
        if regime_factor is not None:
            try:
                summary['regime_factor'] = float(regime_factor)
            except (TypeError, ValueError):
                pass
        warnings = diag.get('warnings', ())
        summary['warnings'] = tuple(str(w) for w in warnings)
        return summary

    @staticmethod
    def _evap_flux_is_finite_zero(evap_flux: EvaporationFlux) -> bool:
        try:
            total = float(getattr(evap_flux, 'total_kg_hr', None))
        except (TypeError, ValueError):
            return False
        if not math.isfinite(total) or total != 0.0:
            return False
        species = getattr(evap_flux, 'species_kg_hr', {}) or {}
        if not isinstance(species, Mapping):
            return False
        for value in species.values():
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return False
            if not math.isfinite(numeric) or numeric != 0.0:
                return False
        return True

    def _make_snapshot(self) -> HourSnapshot:
        """Build an HourSnapshot from current state."""
        oxygen_partition = self._oxygen_terminal_partition_kg()
        condensation_totals = self._condensation_totals_with_terminal_oxygen()
        self._stamp_redox_source_context_for_current_state()
        redox_source_breakdown = self._redox_source_breakdown_diagnostic()
        oxygen_reservoir_snapshot = dict(vars(self.melt.oxygen_reservoir))
        liquid_fraction_gate = {
            'provider': self._liquid_fraction_provider,
            'redox': copy.deepcopy(
                self._last_melt_redox_liquidus_gate_diagnostic
            ),
            'evaporation': copy.deepcopy(self._last_freeze_gate_diagnostic),
            'liquid_fraction': copy.deepcopy(
                self._last_melt_redox_liquid_fraction_diagnostic
            ),
        }
        if self._liquid_fraction_provider == 'analytical':
            liquid_fraction_gate['qualification'] = (
                'analytical_kress91_floor_prediction'
            )
        melt_redox_fallback_summary = (
            self._melt_redox_liquidus_gate_fallback_summary()
        )
        if melt_redox_fallback_summary:
            oxygen_reservoir_snapshot['melt_redox_gate_fallback'] = (
                melt_redox_fallback_summary
            )
        if redox_source_breakdown:
            source_context = dict(
                redox_source_breakdown.get('source_context', {}) or {}
            )
            oxygen_reservoir_snapshot.update({
                'redox_source_terms_mol_o2_equiv': dict(
                    redox_source_breakdown.get('terms_mol_o2_equiv_by_label', {})
                ),
                'redox_source_net_mol_o2_equiv': float(
                    redox_source_breakdown.get('net_mol_o2_equiv', 0.0)
                ),
                'redox_source_delta_ln_fO2': float(
                    redox_source_breakdown.get('delta_ln_fO2', 0.0)
                ),
                'redox_source_delta_log10_fO2': float(
                    redox_source_breakdown.get('delta_log10_fO2', 0.0)
                ),
                'redox_source_applied_terms_mol_o2_equiv': dict(
                    redox_source_breakdown.get(
                        'applied_terms_mol_o2_equiv_by_label',
                        {},
                    )
                ),
                'redox_source_skipped_terms_mol_o2_equiv': dict(
                    redox_source_breakdown.get(
                        'skipped_terms_mol_o2_equiv_by_label',
                        {},
                    )
                ),
                'redox_source_skipped_reasons_by_label': dict(
                    redox_source_breakdown.get('skipped_reasons_by_label', {})
                ),
                'redox_source_terms_applied': bool(
                    redox_source_breakdown.get(
                        'redox_source_terms_applied',
                        False,
                    )
                ),
                'redox_source_skip_reason': str(
                    redox_source_breakdown.get('redox_source_skip_reason', '')
                ),
                'ferric_divergence': dict(
                    redox_source_breakdown.get('ferric_divergence', {})
                ),
                'redox_source_context': source_context,
                'redox_source_campaign': str(source_context.get('campaign', '')),
                'redox_source_hour': int(source_context.get('hour', 0)),
                'redox_source_campaign_hour': int(
                    source_context.get('campaign_hour', 0)
                ),
            })
        # Mass balance check
        mass_in = sum(
            self.atom_ledger.external_load_mass_kg_by_origin().values()
        )
        mass_out = self._flow_mass_out_kg()
        error_pct = 0.0
        error_category = ''
        if mass_in > 0:
            error_pct = abs(mass_in - mass_out) / mass_in * 100.0
        elif mass_out > 0:
            error_pct = None
            error_category = 'zero_input_basis_breach'

        snapshot = HourSnapshot(
            liquid_fraction_gate=liquid_fraction_gate,
            hour=self.melt.hour,
            duration_h=1.0,
            campaign=self.melt.campaign,
            temperature_C=self.melt.temperature_C,
            melt_mass_kg=self.melt.total_mass_kg,
            composition_wt_pct=self.melt.composition_wt_pct(),
            inventory=self.inventory.copy(),
            c6_at_hold_target=(
                self.melt.campaign == CampaignPhase.C6
                and bool(getattr(
                    self,
                    '_c6_at_hold_target_this_hr',
                    False,
                ))
            ),
            overhead=copy.deepcopy(self.overhead),
            condensation_totals=condensation_totals,
            condensed_by_stage_species_delta=dict(
                self._last_condensed_by_stage_species_delta),
            wall_deposit_by_segment_species_delta=dict(
                self._last_wall_deposit_by_segment_species_delta),
            wall_deposition_rate_shadow_candidate=copy.deepcopy(
                getattr(
                    self.condensation_model,
                    'last_wall_deposition_rate_shadow_candidate',
                    {},
                )
            ),
            impurity_delta=dict(self._last_impurity_delta),
            energy_electrical_plus_evaporation_cumulative_kWh=(
                self.energy_electrical_plus_evaporation_cumulative_kWh
            ),
            energy_cumulative_breakdown_kWh=dict(
                self.energy_cumulative_breakdown_kWh),
            oxygen_produced_kg=oxygen_partition['total'],
            mass_in_kg=mass_in,
            mass_out_kg=mass_out,
            mass_balance_error_pct=error_pct,
            # Gas train feedback
            ramp_throttled=self._last_actual_ramp < self._last_nominal_ramp * 0.99,
            nominal_ramp_rate_C_hr=self._last_nominal_ramp,
            actual_ramp_rate_C_hr=self._last_actual_ramp,
            throttle_reason=self._last_throttle_reason,
            O2_vented_kg_hr=self.overhead.O2_vented_kg_hr,
            O2_vented_mol_hr=self.overhead.O2_vented_mol_hr,
            O2_vented_cumulative_kg=oxygen_partition['vented'],
            O2_stored_kg=oxygen_partition['stored'],
            stage0_O2_stored_kg=oxygen_partition['stage0_stored'],
            melt_offgas_O2_stored_kg=oxygen_partition['melt_offgas_stored'],
            melt_offgas_O2_vented_kg=oxygen_partition['melt_offgas_vented'],
            mre_anode_O2_stored_kg=oxygen_partition['mre_anode_stored'],
            melt_offgas_O2_mol_hr=self.overhead.melt_offgas_O2_mol_hr,
            mre_anode_O2_mol_hr=self.overhead.mre_anode_O2_mol_hr,
            turbine_shaft_power_kW=self.overhead.turbine_shaft_power_kW,
            # Alkali shuttle
            shuttle_phase=self._shuttle_phase,
            shuttle_injected_kg_hr=self._shuttle_injected_this_hr,
            shuttle_reduced_kg_hr=self._shuttle_reduced_this_hr,
            shuttle_metal_produced_kg_hr=self._shuttle_metal_this_hr,
            shuttle_K_inventory_kg=self.shuttle_K_inventory_kg,
            shuttle_Na_inventory_kg=self.shuttle_Na_inventory_kg,
            c3_alkali_credit_drawn_kg_by_species=dict(
                getattr(self, '_c3_alkali_credit_drawn_kg_by_species', {}) or {}
            ),
            c3_alkali_credit_outstanding_kg_by_species=(
                self._c3_alkali_credit_outstanding_kg_by_species()
            ),
            feedstock_recovered_reagent_kg_by_species=dict(
                getattr(
                    self,
                    '_feedstock_recovered_reagent_kg_by_species',
                    {},
                ) or {}
            ),
            non_feedstock_reagent_element_kg_by_account={
                str(account): dict(element_kg)
                for account, element_kg in (
                    getattr(
                        self,
                        '_non_feedstock_reagent_element_kg_by_account',
                        {},
                    ) or {}
                ).items()
            },
            shuttle_cycle=(
                self.shuttle_cycle_K
                + (
                    1
                    if getattr(
                        self,
                        '_pending_shuttle_bakeout_cycle_increment',
                        '',
                    ) == CampaignPhase.C3_K.name
                    else 0
                )
                if self.melt.campaign == CampaignPhase.C3_K
                else self.shuttle_cycle_Na
                + (
                    1
                    if getattr(
                        self,
                        '_pending_shuttle_bakeout_cycle_increment',
                        '',
                    ) == CampaignPhase.C3_NA.name
                    else 0
                )
            ),
            # MRE electrolysis
            mre_voltage_V=self._mre_voltage_V,
            mre_current_A=self._mre_effective_current_A,
            mre_declared_rung_V=float(
                getattr(self.melt, 'mre_declared_rung_V', 0.0)
            ),
            mre_metals_kg_hr=dict(self._mre_metals_this_hr),
            mre_decomposition_voltage_status_by_oxide=dict(
                self._mre_decomposition_voltage_status_by_oxide
            ),
            mre_uncertified_yield=dict(self._mre_uncertified_yield),
            mre_ellingham_ladder_diagnostic=dict(
                self._mre_ellingham_ladder_diagnostic
            ),
            metal_phase_stratification=dict(
                self._last_metal_phase_stratification_diagnostic
            ),
            c2a_staged_gas=dict(
                getattr(
                    self.campaign_mgr,
                    'last_c2a_staged_gas_control',
                    {},
                ) or {}
            ),
            redox_source_breakdown=redox_source_breakdown,
            o2_bubbler_injected_kg=float(
                getattr(self, '_o2_bubbler_injected_kg', 0.0) or 0.0
            ),
            o2_bubbler_absorbed_kg=float(
                getattr(self, '_o2_bubbler_absorbed_kg', 0.0) or 0.0
            ),
            o2_bubbler_passthrough_kg=float(
                getattr(self, '_o2_bubbler_passthrough_kg', 0.0) or 0.0
            ),
            o2_bubbler_vented_kg=float(
                getattr(self, '_o2_bubbler_vented_kg', 0.0) or 0.0
            ),
            o2_bubbler_diagnostic=dict(
                getattr(self, '_last_o2_bubbler_diagnostic', {}) or {}
            ),
            # 0.5.4 W8 (M2 historical-audit closure): per-species drift
            # for condenser-train backing and stage-routed metal products
            # against their separate shares of the stage UI. Intentionally
            # unprojected metal products are excluded. Diagnostic only —
            # the global ``mass_balance_error_pct`` ≤5e-12 % gate remains hard.
            metal_projection_drift_kg=self._audit_metal_projection_drift(),
            oxygen_reservoir=oxygen_reservoir_snapshot,
            # 0.5.4.1 E3: Knudsen-regime warning sticker from the
            # latest condensation pass. Empty dict on ticks that
            # didn't trigger a condensation route.
            knudsen_regime_summary=self._latest_knudsen_summary(),
            # b-149 silent-zero class (diagnostic only).
            silent_zero_diagnostic=self._silent_zero_diagnostic_payload(),
        )
        if error_category:
            setattr(snapshot, 'mass_balance_error_category', error_category)
        return snapshot
