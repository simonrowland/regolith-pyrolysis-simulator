from __future__ import annotations

import copy
import gc
import inspect
import math
import pickle
from collections import deque
from types import MappingProxyType, SimpleNamespace

import pytest
import simulator.core as simulator_core
import simulator.reduced_real_determinism as reduced_real_determinism

from engines.builtin.metallothermic_step import _time_integrated_inventory_fraction
from engines.builtin.overhead_bleed import BuiltinOverheadBleedProvider
from engines.builtin.vapor_pressure import VaporPressureRangeError
from simulator.accounting.queries import AccountingQueries
from simulator.accounting.exceptions import AccountingError, OverdraftError
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger_api import LedgerAPI
from simulator.accounting.ledger import (
    KNOWN_LEDGER_ACCOUNT_PREFIXES,
    KNOWN_LEDGER_ACCOUNTS,
    AtomLedger,
    LedgerTransition,
    _clone_owned_ledger_state,
)
from simulator.accounting.lots import MaterialLot
from simulator.chemistry.kernel.config import normalize_chemistry_kernel_config
from simulator.chemistry.kernel import ChemistryIntent, ProviderRegistry
from simulator.condensation import knudsen_regime_diagnostic
from simulator.campaigns import CampaignManager
from simulator.core import (
    FLOW_MASS_ACCOUNTS,
    MeltHeadspaceProjectionError,
    PyrolysisSimulator,
    RefusalStateSnapshotError,
    _deepcopy_refusal_state,
)
from simulator.equilibrium import EquilibriumMixin
from simulator.evaporation import EvaporationFluxRefusal, EvaporationMixin
from simulator.extraction import ExtractionMixin
from simulator.interpolation_uncertainty import _nonlinearity_component
from simulator.optimize.evaluate import _trace_with_optimizer_coating_report
from simulator.optimize.objective import _ledger_mol_by_accounts
from simulator.optimize.physics import GateMargin, PhysicsConstraintSet, ThresholdSpec
from simulator.optimize.strategy.bayesian import _constraint_values
from simulator.overhead import OverheadConfigurationError, OverheadGasModel
from simulator.reduced_real_determinism import PT0DeterminismStore
from simulator.runner import _final_state_from_ledger
from simulator.state import (
    Atmosphere,
    BatchRecord,
    CampaignPhase,
    CondensationTrain,
    EvaporationFlux,
    HourSnapshot,
    MeltState,
)
from simulator.thermal_train import (
    integrate_molar_sensible_enthalpy_j_per_mol,
    oxygen_cp_shomate_j_per_mol_k,
)
from engines.magemin import MAGEMinShadowProvider


def test_authority_opt_ins_reject_truthy_strings() -> None:
    for key in ("allow_fallback_vapor", "allow_unmeasured_alpha_fallback"):
        with pytest.raises(TypeError, match=rf"{key} must be bool"):
            normalize_chemistry_kernel_config({key: "false"})


@pytest.mark.parametrize(
    "refusal",
    (
        EvaporationFluxRefusal("missing_alpha", {"missing_alpha": ["CrO2"]}),
        VaporPressureRangeError(
            "metal_vapor_pressure_out_of_source_certified_range: species=Mg"
        ),
    ),
    ids=("evaporation-flux", "vapor-pressure-range"),
)
def test_typed_refusal_rolls_back_entire_hour(refusal: Exception) -> None:
    class SlottedScheduleHolder:
        __slots__ = ("schedule",)

        def __init__(self, schedule):
            self.schedule = schedule

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.overhead = SimpleNamespace(pressure_mbar=2.0)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(last_sticking_alpha_provenance_notice={})
    schedule_backing = {"points": [{"temperature_C": 25.0}]}
    schedule = MappingProxyType(schedule_backing)
    schedule_backing["self"] = schedule
    nested_backing = {"points": [{"temperature_C": 50.0}]}
    nested_inner = MappingProxyType(nested_backing)
    nested_outer = MappingProxyType(nested_inner)
    nested_backing["outer_cycle"] = nested_outer
    slotted_backing = {"points": [{"temperature_C": 75.0}]}
    slotted_proxy = MappingProxyType(slotted_backing)
    slotted_holder = SlottedScheduleHolder(slotted_proxy)
    sim.runtime_state = {
        "schedule": schedule,
        "schedule_backing": schedule_backing,
        "nested_backing": nested_backing,
        "nested_inner": nested_inner,
        "nested_outer": nested_outer,
        "nested_outer_alias": nested_outer,
        "slotted_holder": slotted_holder,
    }
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()

    def refuse_after_commit() -> None:
        sim.atom_ledger._transitions.append(object())
        sim.melt.hour = 5
        sim.overhead.pressure_mbar = 99.0
        sim.record.snapshots.append(object())
        sim.runtime_state["schedule"]["points"][0]["temperature_C"] = 625.0
        sim.runtime_state["nested_outer"]["points"][0]["temperature_C"] = 650.0
        sim.runtime_state["slotted_holder"].schedule["points"][0][
            "temperature_C"
        ] = 675.0
        raise refusal

    sim._step_one_hour = refuse_after_commit
    with pytest.raises(type(refusal)) as raised:
        sim.step()
    assert sim._poisoned_hour is None
    assert raised.value is refusal
    assert sim.atom_ledger.transitions == []
    assert sim.melt.hour == 4
    assert sim.overhead.pressure_mbar == pytest.approx(2.0)
    assert sim.record.snapshots == []
    schedule = sim.runtime_state["schedule"]
    schedule_backing = sim.runtime_state["schedule_backing"]
    assert isinstance(schedule, MappingProxyType)
    assert schedule["points"] == [{"temperature_C": 25.0}]
    assert schedule["self"] is schedule
    schedule_backing["rollback_proof"] = True
    assert schedule["rollback_proof"] is True
    with pytest.raises(TypeError):
        schedule["points"] = []
    nested_backing = sim.runtime_state["nested_backing"]
    nested_inner = sim.runtime_state["nested_inner"]
    nested_outer = sim.runtime_state["nested_outer"]
    assert isinstance(nested_inner, MappingProxyType)
    assert isinstance(nested_outer, MappingProxyType)
    assert nested_outer is sim.runtime_state["nested_outer_alias"]
    assert any(
        referent is nested_inner for referent in gc.get_referents(nested_outer)
    )
    assert any(
        referent is nested_backing for referent in gc.get_referents(nested_inner)
    )
    assert nested_outer["points"] == [{"temperature_C": 50.0}]
    assert nested_outer["outer_cycle"] is nested_outer
    nested_backing["rollback_proof"] = True
    assert nested_inner["rollback_proof"] is True
    assert nested_outer["rollback_proof"] is True
    with pytest.raises(TypeError):
        nested_outer["points"] = []
    slotted_schedule = sim.runtime_state["slotted_holder"].schedule
    assert isinstance(slotted_schedule, MappingProxyType)
    assert slotted_schedule["points"] == [{"temperature_C": 75.0}]


def test_terminal_refusal_restores_incremental_accounting_prefixes() -> None:
    class TerminalRefusal(RuntimeError):
        terminal_refusal = True

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    def snapshot(species: str, kg: float) -> SimpleNamespace:
        return SimpleNamespace(
            condensed_by_stage_species_delta={(0, species): kg},
        )

    def transition(species: str, kg: float) -> SimpleNamespace:
        debit = SimpleNamespace(
            account="process.condensation_train",
            species_kg={species: kg},
        )
        credit = SimpleNamespace(
            account="process.reagent_inventory",
            species_kg={species: kg},
        )
        return SimpleNamespace(debits=(debit,), credits=(credit,))

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[snapshot("Na", 1.0)])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={}
    )
    sim.atom_ledger = FakeLedger()
    sim.atom_ledger._transitions.append(transition("Na", 0.5))
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()

    queries = AccountingQueries(sim)
    assert queries.condensation_train_kg_cumulative() == {"Na": 1.0}
    assert queries.recycled_to_reagent_kg_cumulative() == {"Na": 0.5}

    refusal = TerminalRefusal("terminal")

    def refuse_after_advancing_prefixes() -> None:
        sim.record.snapshots.append(snapshot("Na", 2.0))
        sim.atom_ledger._transitions.append(transition("Na", 1.0))
        assert AccountingQueries(sim).condensation_train_kg_cumulative() == {
            "Na": 3.0
        }
        assert AccountingQueries(sim).recycled_to_reagent_kg_cumulative() == {
            "Na": 1.5
        }
        raise refusal

    sim._step_one_hour = refuse_after_advancing_prefixes
    with pytest.raises(TerminalRefusal) as raised:
        sim.step()
    assert raised.value is refusal
    assert AccountingQueries(sim).condensation_train_kg_cumulative() == {
        "Na": 1.0
    }
    assert AccountingQueries(sim).recycled_to_reagent_kg_cumulative() == {
        "Na": 0.5
    }

    sim.record.snapshots.append(snapshot("Na", 3.0))
    sim.atom_ledger._transitions.append(transition("Na", 0.25))
    assert AccountingQueries(sim).condensation_train_kg_cumulative() == {
        "Na": 4.0
    }
    assert AccountingQueries(sim).recycled_to_reagent_kg_cumulative() == {
        "Na": 0.75
    }


def test_refusal_snapshot_does_not_patch_global_deepcopy_dispatch() -> None:
    missing = object()
    original_dispatch = copy._deepcopy_dispatch.get(MappingProxyType, missing)
    probe = object()

    class DispatchProbe:
        def __deepcopy__(self, memo):
            assert (
                copy._deepcopy_dispatch.get(MappingProxyType, missing)
                is original_dispatch
            )
            with pytest.raises(TypeError):
                copy.deepcopy(MappingProxyType({"value": 1}))
            return probe

    state = {
        "probe": DispatchProbe(),
        "proxy": MappingProxyType({"value": 1}),
    }
    copied = _deepcopy_refusal_state(state, {})

    assert copied["probe"] is probe
    assert (
        copy._deepcopy_dispatch.get(MappingProxyType, missing)
        is original_dispatch
    )


def test_refusal_snapshot_reuses_immutable_scalar_leaves_only() -> None:
    immutable_leaves = {
        "none": None,
        "bool": True,
        "int": 1_000_000_000,
        "float": 1.25,
        "complex": 2 + 3j,
        "str": "immutable-leaf",
        "bytes": bytes(bytearray(b"immutable-leaf")),
    }
    source = {
        **immutable_leaves,
        "list": [6, {"nested": [1]}],
        "tuple": (2, [{"nested": [3]}]),
        "proxy": MappingProxyType({"scalar": 4, "nested": [{"value": 5}]}),
    }

    copied = _deepcopy_refusal_state(source, {})

    # Exact built-in scalar leaves cannot be mutated; sharing them preserves
    # deepcopy's identity result without entering the recursive copier.
    for key, value in immutable_leaves.items():
        assert copied[key] is value
        copied_key = next(output_key for output_key in copied if output_key == key)
        assert copied_key is key
    assert copied["list"] is not source["list"]
    assert copied["tuple"] is not source["tuple"]
    assert copied["proxy"] is not source["proxy"]
    assert copied["list"][0] is source["list"][0]
    assert copied["tuple"][0] is source["tuple"][0]
    assert copied["proxy"]["scalar"] is source["proxy"]["scalar"]
    assert next(iter(copied["proxy"])) is next(iter(source["proxy"]))

    copied["list"][1]["nested"].append(2)
    copied["tuple"][1][0]["nested"].append(4)
    copied["proxy"]["nested"][0]["value"] = 6

    assert source["list"] == [6, {"nested": [1]}]
    assert source["tuple"] == (2, [{"nested": [3]}])
    assert source["proxy"]["nested"] == [{"value": 5}]

    memoized_scalar = 2_000_000_000
    memo_replacement = object()
    memoized_copy = _deepcopy_refusal_state(
        {
            "scalar": memoized_scalar,
            "list": [memoized_scalar],
            "tuple": (memoized_scalar,),
            "proxy": MappingProxyType({"scalar": memoized_scalar}),
        },
        {id(memoized_scalar): memo_replacement},
    )
    assert memoized_copy["scalar"] is memo_replacement
    assert memoized_copy["list"][0] is memo_replacement
    assert memoized_copy["tuple"][0] is memo_replacement
    assert memoized_copy["proxy"]["scalar"] is memo_replacement


def test_refusal_dict_copy_preserves_value_before_key_memo_order() -> None:
    key = "scalar-key"

    class MemoizesKey:
        def __deepcopy__(self, memo):
            memo[id(key)] = "replacement-key"
            return "copied-value"

    source = {key: MemoizesKey()}
    expected = copy.deepcopy(source)

    assert _deepcopy_refusal_state(source, {}) == expected
    assert expected == {"replacement-key": "copied-value"}

    proxy_copy = _deepcopy_refusal_state(
        MappingProxyType({key: MemoizesKey()}),
        {},
    )
    assert dict(proxy_copy) == {"replacement-key": "copied-value"}


def test_terminal_refusal_restores_copied_roots_byte_identically() -> None:
    class ImmutableOwner:
        def __deepcopy__(self, _memo):
            raise AssertionError("preserved owner must not enter the snapshot")

        def __setattr__(self, _name, _value):
            raise AssertionError("preserved owner is not hour-mutable")

    class SlottedState:
        __slots__ = ("payload",)

        def __init__(self, payload):
            self.payload = payload

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    def snapshot_bytes(value):
        def freeze(candidate):
            if isinstance(candidate, MappingProxyType):
                referents = [
                    item
                    for item in gc.get_referents(candidate)
                    if isinstance(item, (dict, MappingProxyType))
                ]
                assert len(referents) == 1
                return ("mappingproxy", freeze(referents[0]))
            if isinstance(candidate, dict):
                return (
                    "dict",
                    tuple(
                        (freeze(key), freeze(item))
                        for key, item in sorted(
                            candidate.items(), key=lambda pair: repr(pair[0])
                        )
                    ),
                )
            if isinstance(candidate, list):
                return ("list", tuple(freeze(item) for item in candidate))
            if isinstance(candidate, tuple):
                return ("tuple", tuple(freeze(item) for item in candidate))
            if isinstance(candidate, (set, frozenset)):
                return (
                    type(candidate).__name__,
                    tuple(sorted((freeze(item) for item in candidate), key=repr)),
                )
            if isinstance(candidate, deque):
                return ("deque", tuple(freeze(item) for item in candidate))
            if isinstance(candidate, (str, bytes, int, float, bool, type(None))):
                return (type(candidate).__name__, candidate)
            attributes = getattr(candidate, "__dict__", None)
            if isinstance(attributes, dict):
                return (
                    type(candidate).__module__,
                    type(candidate).__qualname__,
                    freeze(attributes),
                )
            slots = {}
            for cls in type(candidate).__mro__:
                names = getattr(cls, "__slots__", ())
                if isinstance(names, str):
                    names = (names,)
                for name in names:
                    if name in ("__dict__", "__weakref__"):
                        continue
                    if hasattr(candidate, name):
                        slots[name] = freeze(getattr(candidate, name))
            return (
                type(candidate).__module__,
                type(candidate).__qualname__,
                freeze(slots),
            )

        return pickle.dumps(freeze(value), protocol=5)

    refusal = EvaporationFluxRefusal("terminal", {"reason": "byte-proof"})
    owner = ImmutableOwner()
    backing = {"nested": [{"value": 1}]}
    proxy = MappingProxyType(backing)
    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.overhead = SimpleNamespace(pressure_mbar=2.0)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        operating_history=[],
        last_sticking_alpha_provenance_notice={},
    )
    sim.runtime_state = {
        "plain": {"value": 1},
        "proxy": proxy,
        "slotted": SlottedState({"value": 2}),
        "deque": deque([1, 2]),
    }
    sim.setpoints = {"nested": {"value": "entry"}}
    sim.feedstocks = {"entry": {"density": 1.0}}
    sim.vapor_pressure_catalog_data = {"families": {"entry": [1.0]}}
    sim.vapor_pressures = {"metals": {"entry": {"A": 1.0}}}
    sim.materials = {"stages": {"entry": {"alpha": 0.5}}}
    sim.lab_geometry = ("entry", 1.0)
    sim._last_vapor_pressure_diagnostic = {"entry": {"pressure_Pa": 1.0}}
    sim.vapour_rail_catalog = owner
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()

    non_graph_roots = {
        "backend",
        "_sulfsat_gate",
        "_base_species_formula_registry",
        "species_formula_registry",
        "_chem_registry",
        "_chem_kernel",
        "cost_ledger",
        "vapour_rail_catalog",
        "atom_ledger",
    }

    def refuse_after_mutating_every_copied_root() -> None:
        sim.created_during_failed_hour = {"must": "be removed"}
        sim.setpoints = {"nested": {"value": "refused"}}
        sim.feedstocks = {"refused": {"density": 2.0}}
        sim.vapor_pressure_catalog_data = {"families": {"refused": [2.0]}}
        sim.vapor_pressures = {"metals": {"refused": {"A": 2.0}}}
        sim.materials = {"stages": {"refused": {"alpha": 0.25}}}
        sim.lab_geometry = ("refused", 2.0)
        sim._last_vapor_pressure_diagnostic = {
            "refused": {"pressure_Pa": 2.0}
        }
        sim.atom_ledger._transitions.append(object())
        sim.melt.hour = 5
        sim.overhead.pressure_mbar = 99.0
        sim.record.snapshots.append(object())
        sim._condensation_model.operating_history.append(object())
        sim.runtime_state["plain"]["value"] = 9
        backing["nested"][0]["value"] = 9
        sim.runtime_state["slotted"].payload["value"] = 9
        sim.runtime_state["deque"].append(3)
        raise refusal

    sim._step_one_hour = refuse_after_mutating_every_copied_root
    expected_state, expected_ledger, _cost = (
        sim._snapshot_terminal_refusal_hour_state()
    )
    expected_roots = {
        name: value
        for name, value in expected_state.items()
        if name not in non_graph_roots
    }
    expected_fingerprint = snapshot_bytes(expected_roots)
    original_proxy = proxy
    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert not hasattr(sim, "created_during_failed_hour")
    restored_roots = {
        name: value
        for name, value in sim.__dict__.items()
        if name not in non_graph_roots
    }
    assert snapshot_bytes(restored_roots) == expected_fingerprint
    restored_proxy = sim.runtime_state["proxy"]
    assert restored_proxy is not original_proxy
    assert restored_proxy["nested"][0]["value"] == 1
    assert original_proxy["nested"][0]["value"] == 9
    assert sim.atom_ledger.__dict__ == expected_ledger.__dict__
    assert sim.vapour_rail_catalog is owner


def _terminal_refusal_writer_sim() -> PyrolysisSimulator:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(
        hour=4,
        campaign_hour=4,
        temperature_C=700.0,
        p_total_mbar=1.0,
        campaign=CampaignPhase.C0,
    )
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={},
    )
    sim.atom_ledger = FakeLedger()
    sim._build_chemistry_kernel = lambda: object()
    return sim


def _assert_real_writer_refusal_rollback(
    sim: PyrolysisSimulator,
    root_name: str,
    writer,
    changed,
) -> None:
    before = copy.deepcopy(getattr(sim, root_name))
    refusal = EvaporationFluxRefusal("terminal", {"reason": root_name})

    def write_then_refuse() -> None:
        writer()
        assert changed(getattr(sim, root_name))
        raise refusal

    sim._step_one_hour = write_then_refuse
    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert getattr(sim, root_name) == before


def test_terminal_refusal_restores_phase_context_writer_root() -> None:
    sim = _terminal_refusal_writer_sim()
    sim._last_phase_context_diagnostic = {"before": {"status": "kept"}}
    sim._backend_composition_mol = lambda: {}
    sim._current_melt_redox_fO2_log = lambda: -10.0

    _assert_real_writer_refusal_rollback(
        sim,
        "_last_phase_context_diagnostic",
        lambda: sim._record_phase_context_diagnostic("refused-hour-probe"),
        lambda diagnostic: "refused-hour-probe" in diagnostic,
    )


def test_terminal_refusal_restores_bakeout_transport_writer_root() -> None:
    sim = _terminal_refusal_writer_sim()
    sim._last_subsolidus_bakeout = {
        "accepted_extent_mol_by_reaction": {"reaction": {"H2O": 2.0}},
        "committed": False,
    }
    sim._subsolidus_pending_release = None
    sim._subsolidus_committed_kg_hr_by_species = {"H2O": 1.0}
    flux = EvaporationFlux(species_kg_hr={"H2O": 2.0})

    _assert_real_writer_refusal_rollback(
        sim,
        "_last_subsolidus_bakeout",
        lambda: sim._scale_c0_joint_release(flux, 0.5, 2.0, 1.0),
        lambda diagnostic: diagnostic.get("transport_cap", {}).get("scale")
        == 0.5,
    )


def test_terminal_refusal_restores_freeze_gate_writer_root() -> None:
    sim = _terminal_refusal_writer_sim()
    sim._last_freeze_gate_diagnostic = {"before": {"source": "kept"}}
    curve = {
        "source": "refused-hour-probe",
        "solidus_T_C": 500.0,
        "liquidus_T_C": 1000.0,
    }
    sim._resolved_melt_redox_gate_authority = lambda *_args: curve
    sim._interpolate_freeze_gate_curve = lambda *_args: 0.25

    _assert_real_writer_refusal_rollback(
        sim,
        "_last_freeze_gate_diagnostic",
        lambda: sim._freeze_gate_liquid_fraction_factor(),
        lambda diagnostic: diagnostic.get("source") == "refused-hour-probe",
    )


def test_ledger_snapshot_skips_memo_probes_for_immutable_leaves() -> None:
    class CountingMemo(dict):
        probes = 0

        def __contains__(self, key):
            self.probes += 1
            return super().__contains__(key)

    memo = CountingMemo()
    values = (None, False, 7, 1.5, 2j, "leaf", b"leaf")

    assert [
        _clone_owned_ledger_state(value, memo) for value in values
    ] == list(values)
    assert memo.probes == 0


def test_terminal_refusal_rolls_back_chemistry_registry_fallback() -> None:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    intent = ChemistryIntent.GATE_LIQUID_FRACTION
    registry = ProviderRegistry()
    shadow = MAGEMinShadowProvider()
    registry.register(shadow, [intent], shadow=True)
    registry_before = registry.capability_summary()

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={},
    )
    sim.backend = None
    sim._liquid_fraction_provider = "magemin"
    sim._chem_registry = registry
    sim._chem_kernel = object()
    sim.atom_ledger = FakeLedger()
    sim._build_chemistry_kernel = lambda: object()

    refusal = EvaporationFluxRefusal("terminal", {"reason": "test"})

    def refuse_after_registering_fallback() -> None:
        sim._register_freeze_gate_liquid_fraction_providers()
        assert registry.fallback_for(intent) is not None
        registry.register(
            MAGEMinShadowProvider(),
            [intent],
            shadow=True,
        )
        assert len(registry.shadows_for(intent)) == 2
        raise refusal

    sim._step_one_hour = refuse_after_registering_fallback

    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert registry.capability_summary() == registry_before
    assert registry.authoritative_for(intent) is None
    assert registry.shadows_for(intent) == (shadow,)
    assert registry.fallback_for(intent) is None


@pytest.mark.parametrize("backend_name", ("alphamelts", "thermoengine"))
def test_terminal_refusal_rolls_back_chemistry_registry_authority(
    backend_name: str,
) -> None:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    intent = ChemistryIntent.GATE_LIQUID_FRACTION
    registry = ProviderRegistry()
    registry_before = registry.capability_summary()
    assert registry_before == {}

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={},
    )
    sim.backend = SimpleNamespace(backend_name=backend_name)
    sim._liquid_fraction_provider = "magemin"
    sim._chem_registry = registry
    sim._chem_kernel = object()
    sim.atom_ledger = FakeLedger()
    sim._build_chemistry_kernel = lambda: object()

    refusal = EvaporationFluxRefusal("terminal", {"reason": "test"})

    def refuse_after_registering_authority() -> None:
        sim._register_freeze_gate_liquid_fraction_providers()
        assert registry.authoritative_for(intent) is None
        assert registry.fallback_for(intent) is not None
        raise refusal

    sim._step_one_hour = refuse_after_registering_authority

    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert registry.capability_summary() == registry_before
    assert registry.authoritative_for(intent) is None
    assert registry.fallback_for(intent) is None


def test_terminal_refusal_rolls_back_metal_phase_authority() -> None:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

        def mol_by_account(self, account):
            if account == "process.metal_phase_bottom_pool":
                return {"Fe": 1.0}
            return {}

    intent = ChemistryIntent.METAL_PHASE_STRATIFICATION
    registry = ProviderRegistry()
    registry_before = registry.capability_summary()
    assert registry_before == {}

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={},
    )
    sim.backend = None
    sim._chem_registry = registry
    sim._chem_kernel = object()
    sim.atom_ledger = FakeLedger()
    sim._dispatch_only = lambda *args, **kwargs: SimpleNamespace(
        transition=None,
    )
    sim._build_chemistry_kernel = lambda: object()

    refusal = EvaporationFluxRefusal("terminal", {"reason": "test"})

    def refuse_after_registering_authority() -> None:
        sim._restore_metal_phase_staging()
        assert registry.authoritative_for(intent) is not None
        raise refusal

    sim._step_one_hour = refuse_after_registering_authority

    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert registry.capability_summary() == registry_before
    assert registry.authoritative_for(intent) is None


def test_successful_hour_keeps_chemistry_registry_registrations() -> None:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    intent = ChemistryIntent.GATE_LIQUID_FRACTION
    registry = ProviderRegistry()
    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = SimpleNamespace(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        last_sticking_alpha_provenance_notice={},
    )
    sim.backend = SimpleNamespace(backend_name="alphamelts")
    sim._liquid_fraction_provider = "magemin"
    sim._chem_registry = registry
    sim._chem_kernel = object()
    sim.atom_ledger = FakeLedger()
    sim._build_chemistry_kernel = lambda: object()

    def complete_after_registering_providers() -> HourSnapshot:
        sim._register_freeze_gate_liquid_fraction_providers()
        sim.created_during_successful_hour = {"committed": True}
        return HourSnapshot(hour=4)

    sim._step_one_hour = complete_after_registering_providers

    assert sim.step().hour == 4
    assert registry.capability_summary() == {
        "gate_liquid_fraction": {
            "authoritative": None,
            "fallback": "magemin-shadow",
            "shadows": (),
        },
    }
    assert sim.created_during_successful_hour == {"committed": True}


def test_shared_mappingproxy_diamond_is_copied_not_live_aliased() -> None:
    """Visited-set skip must not leave a shared proxy unseeded.

    Two paths reach the same MappingProxyType. copy.deepcopy without a
    memo seed returns that live proxy (a shared reference). After
    snapshot, both restored paths must be copies, aliased to each
    other, and detached from the live backing.
    """

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

    backing = {"points": [{"temperature_C": 25.0}]}
    proxy = MappingProxyType(backing)
    sim = object.__new__(PyrolysisSimulator)
    sim.runtime_state = {
        "path_a": {"proxy": proxy},
        "path_b": {"proxy": proxy, "alias": proxy},
    }
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()

    state, _ledger, _cost = sim._snapshot_terminal_refusal_hour_state()

    restored_a = state["runtime_state"]["path_a"]["proxy"]
    restored_b = state["runtime_state"]["path_b"]["proxy"]
    restored_alias = state["runtime_state"]["path_b"]["alias"]

    assert restored_a is not proxy
    assert restored_b is restored_a
    assert restored_alias is restored_a
    assert restored_a["points"] == [{"temperature_C": 25.0}]

    backing["points"][0]["temperature_C"] = 999.0
    assert restored_a["points"] == [{"temperature_C": 25.0}]
    assert proxy["points"] == [{"temperature_C": 999.0}]


def test_successful_step_structurally_shares_committed_history(monkeypatch) -> None:
    class HistoricalSnapshot:
        def __deepcopy__(self, _memo):
            raise AssertionError("committed history must stay off the hot deepcopy path")

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    created_prefixes = []

    class TrackingHistoryPrefix(simulator_core._RefusalSnapshotHistoryPrefix):
        def __init__(self, source, memo, **kwargs):
            super().__init__(source, memo, **kwargs)
            created_prefixes.append(self)

    monkeypatch.setattr(
        simulator_core,
        "_RefusalSnapshotHistoryPrefix",
        TrackingHistoryPrefix,
    )
    committed = HistoricalSnapshot()
    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[committed])
    sim._condensation_model = SimpleNamespace(
        operating_history=[committed, {"wall_temperature_C": 25.0}],
    )
    sim.runtime_state = {"nested": {"temperature_C": 25.0}}
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()

    sim._step_one_hour = lambda: HourSnapshot(hour=4)

    assert sim.step().hour == 4
    assert sim.runtime_state == {"nested": {"temperature_C": 25.0}}
    assert isinstance(sim.record.snapshots, list)
    assert sim.record.snapshots == [committed]
    assert sim.record.snapshots[0] is committed
    assert len(created_prefixes) == 2
    assert all(prefix._memo == {} for prefix in created_prefixes)
    with pytest.raises(RefusalStateSnapshotError) as direct_snapshot:
        sim._snapshot_terminal_refusal_hour_state()
    assert isinstance(direct_snapshot.value.__cause__, AssertionError)


def test_successful_step_shares_append_only_condenser_histories() -> None:
    """Fog, bulk-gas, and cold-spot rows committed before the hour stay shared."""

    class CommittedNotice:
        def __deepcopy__(self, _memo):
            raise AssertionError("committed condenser history must stay off the hot deepcopy path")

    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    committed = CommittedNotice()
    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        operating_history=[],
        vapour_fog_history=[committed],
        stage_bulk_gas_history=[committed],
        cold_spot_history=[committed],
        last_sticking_alpha_provenance_notice={},
    )
    sim.runtime_state = {"nested": {"temperature_C": 25.0}}
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()
    sim._step_one_hour = lambda: HourSnapshot(hour=4)

    assert sim.step().hour == 4
    model = sim._condensation_model
    assert model.vapour_fog_history == [committed]
    assert model.vapour_fog_history[0] is committed
    assert model.stage_bulk_gas_history[0] is committed
    assert model.cold_spot_history[0] is committed
    with pytest.raises(RefusalStateSnapshotError) as direct_snapshot:
        sim._snapshot_terminal_refusal_hour_state()
    assert isinstance(direct_snapshot.value.__cause__, AssertionError)


def _refusal_step_sim() -> PyrolysisSimulator:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        operating_history=[],
        last_sticking_alpha_provenance_notice={},
    )
    sim.runtime_state = {"plain": {"value": 1}}
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()
    return sim


@pytest.mark.parametrize("preexisting_model", [False, True])
def test_terminal_refusal_preserves_wall_evidence_after_lazy_model_rollback(
    monkeypatch, preexisting_model,
) -> None:
    sim = _refusal_step_sim()
    if not preexisting_model:
        sim._condensation_model = None

    def model(self):
        if self._condensation_model is None:
            self._condensation_model = SimpleNamespace(
                operating_history=[], last_sticking_alpha_provenance_notice={})
        return self._condensation_model

    monkeypatch.setattr(PyrolysisSimulator, "condensation_model", property(model))
    evidence = {"Fe": {"reason": "outside_certified_range"}}
    refusal = EvaporationFluxRefusal("terminal", {"reason": "wall-pressure"})

    def refuse():
        sim.condensation_model.last_sticking_alpha_provenance_notice[
            "wall_saturation_pressure_refusals_by_species"] = evidence
        sim.melt.hour += 1
        raise refusal

    sim._step_one_hour = refuse
    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()
    assert raised.value is refusal
    assert sim.melt.hour == 4
    assert sim.condensation_model.last_sticking_alpha_provenance_notice[
        "wall_saturation_pressure_refusals_by_species"] == evidence


def test_successful_step_shares_committed_yield_disposition_rows() -> None:
    class CommittedRow:
        deepcopy_count = 0

        def __deepcopy__(self, memo):
            type(self).deepcopy_count += 1
            copied = type(self)()
            memo[id(self)] = copied
            return copied

    CommittedRow.deepcopy_count = 0
    row = CommittedRow()
    key = (0, "C0", 0)
    sim = _refusal_step_sim()
    sim._yield_disposition_ledger_snapshots = {key: row}
    sim._step_one_hour = lambda: HourSnapshot(hour=4)

    assert sim.step().hour == 4

    assert CommittedRow.deepcopy_count == 0
    assert sim._yield_disposition_ledger_snapshots[key] is row
    assert sim.runtime_state == {"plain": {"value": 1}}


def test_terminal_refusal_restores_inserted_yield_rows_and_copies_other_roots(
    monkeypatch,
) -> None:
    def make_simulator():
        key = (3, "C0", 3)
        committed = {
            "gross_events": [
                {"account": "process.condensation_train", "n": 1},
            ],
        }
        sim = _refusal_step_sim()
        sim._yield_disposition_ledger_snapshots = {key: committed}
        refusal = EvaporationFluxRefusal(
            "terminal", {"reason": "yield-disposition-row"},
        )

        def refuse_after_append():
            sim._yield_disposition_ledger_snapshots[(4, "C0", 4)] = {
                "gross_events": [],
            }
            raise refusal

        sim._step_one_hour = refuse_after_append
        return sim, key, committed, refusal

    def assert_refusal_rolls_back(sim, key, committed, refusal):
        with pytest.raises(EvaporationFluxRefusal) as raised:
            sim.step()

        assert raised.value is refusal
        restored = sim._yield_disposition_ledger_snapshots
        assert list(restored) == [key]
        assert restored[key] == committed
        assert restored[key] is not committed
        assert restored[key]["gross_events"] is not committed["gross_events"]
        assert (
            restored[key]["gross_events"][0]
            is not committed["gross_events"][0]
        )
        assert sim.runtime_state == {"plain": {"value": 1}}

    sim, key, committed, refusal = make_simulator()
    assert_refusal_rolls_back(sim, key, committed, refusal)

    sim, key, committed, refusal = make_simulator()
    snapshot = sim._snapshot_terminal_refusal_hour_state

    def broken_snapshot(*, defer_committed_history=False):
        state, ledger, cost_state = snapshot(
            defer_committed_history=defer_committed_history,
        )
        state["_yield_disposition_ledger_snapshots"] = (
            sim._yield_disposition_ledger_snapshots
        )
        return state, ledger, cost_state

    monkeypatch.setattr(
        sim,
        "_snapshot_terminal_refusal_hour_state",
        broken_snapshot,
    )
    with pytest.raises(AssertionError):
        assert_refusal_rolls_back(sim, key, committed, refusal)


def test_terminal_refusal_materializes_detached_committed_history() -> None:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    refusal = EvaporationFluxRefusal("terminal", {"reason": "test"})
    committed = HourSnapshot(
        hour=3,
        composition_wt_pct={"FeO": 80.0, "SiO2": 20.0},
    )
    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[committed])
    operating_prefix = {"pressures": {"Na": 1.0}}
    operating_tail = {"pressures": {"Na": 2.0}}
    sim._condensation_model = SimpleNamespace(
        operating_history=[operating_prefix, operating_tail],
        last_sticking_alpha_provenance_notice={},
    )
    sim.runtime_state = {"nested": {"temperature_C": 25.0}}
    sim.runtime_state["operating_tail"] = operating_tail
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()

    def refuse_after_mutation() -> None:
        sim.runtime_state["nested"]["temperature_C"] = 900.0
        sim.record.snapshots.append(HourSnapshot(hour=4))
        with pytest.raises(TypeError):
            sim._condensation_model.operating_history[0]["pressures"]["Na"] = 777.0
        operating_prefix["pressures"]["Na"] = 888.0
        sim._condensation_model.operating_history[-1]["pressures"]["Na"] = 999.0
        sim._condensation_model.operating_history.append({"pressures": {"Na": 3.0}})
        raise refusal

    sim._step_one_hour = refuse_after_mutation

    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    assert sim.runtime_state["nested"] == {"temperature_C": 25.0}
    history = sim._condensation_model.operating_history
    assert isinstance(history, list)
    assert history == [{"pressures": {"Na": 1.0}}, {"pressures": {"Na": 2.0}}]
    assert history[0] is not operating_prefix
    assert history[0]["pressures"] is not operating_prefix["pressures"]
    assert history[1] is sim.runtime_state["operating_tail"]
    assert history[1] is not operating_tail
    assert isinstance(sim.record.snapshots, list)
    assert sim.record.snapshots == [committed]
    assert sim.record.snapshots[0] is not committed
    assert sim.record.snapshots[0].composition_wt_pct is not (
        committed.composition_wt_pct
    )


def _refusal_step_sim() -> PyrolysisSimulator:
    class FakeLedger:
        def __init__(self) -> None:
            self._balances = {}
            self._policies = {}
            self._transitions = []
            self._terminal_debit_authorized_transition_ids = set()
            self._external_loads = []

        @property
        def transitions(self):
            return self._transitions

    sim = object.__new__(PyrolysisSimulator)
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim.melt = SimpleNamespace(hour=4)
    sim.record = BatchRecord(snapshots=[])
    sim._condensation_model = SimpleNamespace(
        operating_history=[],
        last_sticking_alpha_provenance_notice={},
    )
    sim.runtime_state = {"plain": {"value": 1}}
    sim.atom_ledger = FakeLedger()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()
    return sim


def test_successful_step_shares_committed_yield_disposition_rows() -> None:
    class CommittedRow:
        def __deepcopy__(self, _memo):
            raise AssertionError(
                "committed yield row must stay off the hot deepcopy path"
            )

    row = CommittedRow()
    key = (0, "C0", 0)
    sim = _refusal_step_sim()
    sim._yield_disposition_ledger_snapshots = {key: row}
    sim._step_one_hour = lambda: HourSnapshot(hour=4)

    assert sim.step().hour == 4
    assert sim._yield_disposition_ledger_snapshots[key] is row
    assert sim.runtime_state == {"plain": {"value": 1}}


def test_terminal_refusal_restores_inserted_yield_rows_and_copies_other_roots() -> None:
    refusal = EvaporationFluxRefusal("terminal", {"reason": "yield-rows"})
    key = (0, "C0", 0)
    row = {
        "gross_events": [
            {"account": "process.condensation_train", "n": 1},
        ],
    }
    sim = _refusal_step_sim()
    sim._yield_disposition_ledger_snapshots = {key: row}
    # A list is not the insert-only dict contract, so rollback must copy it.
    unlisted = [{"n": 1}]
    sim._unlisted_yield_shape = unlisted

    def refuse_after_overwrite() -> None:
        sim.runtime_state["plain"]["value"] = 9
        sim._unlisted_yield_shape[0]["n"] = 9
        sim._unlisted_yield_shape.append({"n": 2})
        sim._yield_disposition_ledger_snapshots[(1, "C5", 0)] = {
            "gross_events": [],
        }
        sim._yield_disposition_ledger_snapshots[key] = {
            "gross_events": [{"n": 9}],
        }
        raise refusal

    sim._step_one_hour = refuse_after_overwrite

    with pytest.raises(EvaporationFluxRefusal) as raised:
        sim.step()

    assert raised.value is refusal
    restored = sim._yield_disposition_ledger_snapshots
    assert isinstance(restored, dict)
    assert list(restored) == [key]
    assert restored[key] == {
        "gross_events": [
            {"account": "process.condensation_train", "n": 1},
        ],
    }
    assert restored[key] is not row
    assert restored[key]["gross_events"] is not row["gross_events"]
    assert sim.runtime_state == {"plain": {"value": 1}}
    assert sim._unlisted_yield_shape == [{"n": 1}]
    assert sim._unlisted_yield_shape is not unlisted
    assert sim._unlisted_yield_shape[0] is not unlisted[0]


def test_step_shares_committed_flow_events_but_rollback_owns_them():
    sim = _refusal_step_sim()
    ledger = sim.atom_ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock", {"Na": 1.0},
        source="feedstock", material_origin="feedstock",
    )

    def move():
        ledger.move("transfer", "process.raw_feedstock", "process.condensation_train",
                    {"Na": 0.1})

    move()
    events = ledger.gross_account_flow_events()
    balances = ledger.mol_by_account()
    _, saved, _ = sim._snapshot_terminal_refusal_hour_state(defer_committed_history=True)
    assert saved._gross_account_flow_events is not ledger._gross_account_flow_events
    assert saved._gross_account_flow_events[0] is ledger._gross_account_flow_events[0]
    _, independent, _ = sim._snapshot_terminal_refusal_hour_state()
    assert independent._gross_account_flow_events[0] is not ledger._gross_account_flow_events[0]

    def refuse():
        move()
        raise EvaporationFluxRefusal("terminal", {"reason": "flow"})

    sim._step_one_hour = refuse
    with pytest.raises(EvaporationFluxRefusal):
        sim.step()
    assert len(ledger.gross_account_flow_events()) > len(events)
    assert sim.atom_ledger.gross_account_flow_events() == events
    assert sim.atom_ledger.mol_by_account() == balances
    assert sim.atom_ledger._gross_account_flow_events[0] is not ledger._gross_account_flow_events[0]


def test_refusal_defers_committed_inventory_and_shares_only_frozen_catalog_payload():
    from simulator.condensation import _freeze_catalog_value
    from simulator.vapour_rail.catalog import VaporPressureCompatibilityView

    sim = _refusal_step_sim()
    entry = {"targets": [{"Fe": 1.0}]}
    sim._target_inventory_by_hour = [entry]
    data = VaporPressureCompatibilityView({"Fe": {"A": 1}}, {})
    payload = _freeze_catalog_value({"families": {"Fe": [1]}})
    data.catalog_payload = payload
    model = sim._condensation_model
    model.vapor_pressure_data = data
    model.last_condensation_authority_by_species = {"Fe": {"active": True}}
    model.last_condensation_refusals_by_species = {"Si": {"reason": "entry"}}

    state, _, _ = sim._snapshot_terminal_refusal_hour_state(defer_committed_history=True)
    saved = state["_condensation_model"]
    assert next(iter(state["_target_inventory_by_hour"])) is entry
    assert saved.vapor_pressure_data.catalog_payload is payload
    assert saved.vapor_pressure_data["Fe"] is not data["Fe"]
    assert saved.last_condensation_authority_by_species is model.last_condensation_authority_by_species
    assert saved.last_condensation_refusals_by_species is model.last_condensation_refusals_by_species

    def refuse():
        sim._target_inventory_by_hour.append({"targets": []})
        data["Fe"]["A"] = 2
        model.last_condensation_authority_by_species = {}
        model.last_condensation_refusals_by_species = {}
        raise EvaporationFluxRefusal("terminal", {"reason": "inventory"})

    sim._step_one_hour = refuse
    with pytest.raises(EvaporationFluxRefusal):
        sim.step()
    assert sim._target_inventory_by_hour == [entry]
    assert sim._target_inventory_by_hour[0] is not entry
    restored = sim._condensation_model
    assert restored.vapor_pressure_data["Fe"]["A"] == 1
    assert restored.last_condensation_authority_by_species == {"Fe": {"active": True}}
    assert restored.last_condensation_refusals_by_species == {"Si": {"reason": "entry"}}


def test_unsupported_refusal_snapshot_graph_raises_typed_error() -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim.runtime_state = {"unsupported": memoryview(b"not-deepcopyable")}
    sim.atom_ledger = SimpleNamespace(
        _balances={},
        _policies={},
        _transitions=[],
        _terminal_debit_authorized_transition_ids=set(),
        _external_loads=[],
    )
    sim._chem_registry = object()
    sim._chem_kernel = object()

    with pytest.raises(RefusalStateSnapshotError, match="unsupported rollback"):
        sim._snapshot_terminal_refusal_hour_state()


def test_refusal_snapshot_preserves_compiled_vapour_catalog_owner(monkeypatch) -> None:
    class ImmutableCatalogOwner:
        def __deepcopy__(self, _memo):
            raise AssertionError("compiled catalog must not enter rollback deepcopy")

    sim = object.__new__(PyrolysisSimulator)
    catalog = ImmutableCatalogOwner()
    sim.vapour_rail_catalog = catalog
    sim.runtime_state = {"mutable": [1, 2, 3]}
    sim.atom_ledger = object()
    sim._chem_registry = object()
    sim._chem_kernel = object()
    rebuilt_kernel = object()
    sim._build_chemistry_kernel = lambda: rebuilt_kernel
    monkeypatch.setattr("simulator.core.snapshot_atom_ledger", lambda _ledger: {})

    state, ledger, cost_state = sim._snapshot_terminal_refusal_hour_state()

    assert "vapour_rail_catalog" not in state
    assert sim.vapour_rail_catalog is catalog
    assert state["runtime_state"] == {"mutable": [1, 2, 3]}
    assert ledger == {}
    assert cost_state is None

    sim.runtime_state["mutable"].append(4)
    sim._restore_terminal_refusal_hour_state(state, ledger, cost_state)

    assert sim.runtime_state == {"mutable": [1, 2, 3]}
    assert sim.vapour_rail_catalog is catalog
    assert sim.atom_ledger == {}
    assert sim._chem_kernel is rebuilt_kernel


def test_refusal_snapshot_preserves_immutable_vapour_rail_catalog() -> None:
    class ImmutableCatalog:
        def __deepcopy__(self, memo):
            raise AssertionError("compiled catalog must not enter hourly snapshot")

    class LedgerSnapshotStub:
        pass

    sim = object.__new__(PyrolysisSimulator)
    sim.vapour_rail_catalog = ImmutableCatalog()
    sim.runtime_state = {"hour": 1}
    sim.atom_ledger = LedgerSnapshotStub()
    sim.atom_ledger._balances = {}
    sim.atom_ledger._policies = {}
    sim.atom_ledger._transitions = []
    sim.atom_ledger._terminal_debit_authorized_transition_ids = set()
    sim.atom_ledger._external_loads = []
    sim._chem_registry = object()
    sim._chem_kernel = object()

    state, _ledger, _cost = sim._snapshot_terminal_refusal_hour_state()

    assert "vapour_rail_catalog" not in state
    assert sim.vapour_rail_catalog is not None


@pytest.mark.parametrize(
    ("hook", "error_type"),
    (("deepcopy", ValueError), ("reduce", RuntimeError)),
)
def test_adversarial_refusal_snapshot_failures_are_typed(
    hook: str,
    error_type: type[Exception],
) -> None:
    if hook == "deepcopy":
        class Adversarial:
            def __deepcopy__(self, memo):
                raise error_type("custom snapshot refusal")
    else:
        class Adversarial:
            def __reduce__(self):
                raise error_type("custom snapshot refusal")

    sim = object.__new__(PyrolysisSimulator)
    backing = {"adversarial": Adversarial()}
    sim.runtime_state = {"proxy": MappingProxyType(backing)}
    sim.atom_ledger = SimpleNamespace(
        _balances={},
        _policies={},
        _transitions=[],
        _terminal_debit_authorized_transition_ids=set(),
        _external_loads=[],
    )
    sim._chem_registry = object()
    sim._chem_kernel = object()

    with pytest.raises(RefusalStateSnapshotError) as refusal:
        sim._snapshot_terminal_refusal_hour_state()
    assert isinstance(refusal.value.__cause__, error_type)


def test_hybrid_keyboard_interrupt_escapes_snapshot_boundary_unchanged() -> None:
    class HybridInterrupt(KeyboardInterrupt, Exception):
        pass

    signal = HybridInterrupt("stop snapshot construction")

    class Adversarial:
        def __getstate__(self):
            raise signal

    with pytest.raises(HybridInterrupt, match="stop snapshot construction") as caught:
        _deepcopy_refusal_state(Adversarial(), {})
    assert caught.value is signal


def test_snapshot_error_translation_does_not_format_hostile_repr() -> None:
    class Hostile:
        def __repr__(self):
            raise RuntimeError("repr escaped")

    class Adversarial:
        def __deepcopy__(self, memo):
            raise ValueError(Hostile())

    with pytest.raises(RefusalStateSnapshotError) as refusal:
        _deepcopy_refusal_state(Adversarial(), {})
    assert isinstance(refusal.value.__cause__, ValueError)
    assert str(refusal.value) == "unsupported rollback snapshot graph"


def _restore_signed_dust(
    ledger: AtomLedger, account: str, credited_account: str, species: str,
) -> None:
    """Set the signed remainder an earlier ledger state can carry.

    A request 4e-13 kg above a 1 kg stock now takes exactly the stock, so a
    transition leaves no dust. The projection must still handle restored
    states: -4e-13 kg here and +4e-13 kg at the credit keep the total at 1 kg.
    """
    assert species not in ledger.mol_by_account(account)
    dust_mol = 4.0e-13 / resolve_species_formula(species).molar_mass_kg_per_mol()
    ledger._balances.setdefault(account, {})[species] = -dust_mol
    ledger._balances[credited_account][species] += dust_mol


def test_negative_ledger_dust_never_projects_as_product_mass() -> None:
    ledger = AtomLedger(
        allowed_accounts=KNOWN_LEDGER_ACCOUNTS,
        allowed_account_prefixes=KNOWN_LEDGER_ACCOUNT_PREFIXES,
    )
    ledger.load_external("process.overhead_gas", {"Cr": 1.0}, material_origin="feedstock")
    moved_kg = 1.0 + 4.0e-13
    ledger.apply(
        LedgerTransition(
            name="adversarial_dust_move",
            debits=(MaterialLot("process.overhead_gas", {"Cr": moved_kg}),),
            credits=(
                MaterialLot(
                    "process.wall_deposit_segment_dust_probe",
                    {"Cr": moved_kg},
                ),
            ),
        )
    )
    _restore_signed_dust(
        ledger, "process.overhead_gas",
        "process.wall_deposit_segment_dust_probe", "Cr",
    )
    sim = SimpleNamespace(
        atom_ledger=ledger,
        _unspent_additive_reagents_kg=lambda: {},
        _consumed_additive_reagents_kg=lambda: {},
    )

    canonical = ledger.kg_by_account("process.overhead_gas")
    assert canonical["Cr"] < 0.0
    assert abs(canonical["Cr"]) <= ledger.balance_tolerance_kg
    assert ledger.project_account_mol("process.overhead_gas") == {}
    assert ledger.account_species_kg()["process.overhead_gas"] == {}
    assert ledger.account_kg("process.overhead_gas") == 0.0
    assert AccountingQueries(sim).product_ledger().get("Cr", 0.0) == 0.0
    # The projection hides dust from readers. Closing the books does not.
    with pytest.raises(OverdraftError, match="process.overhead_gas"):
        ledger.close_report()
    assert math.fsum(
        kg
        for species_kg in ledger.kg_by_account().values()
        for kg in species_kg.values()
    ) == pytest.approx(1.0, abs=1.0e-15)


def _signed_dust_ledger(account: str = "process.cleaned_melt") -> AtomLedger:
    ledger = AtomLedger(
        allowed_accounts=KNOWN_LEDGER_ACCOUNTS,
        allowed_account_prefixes=KNOWN_LEDGER_ACCOUNT_PREFIXES,
    )
    ledger.load_external(account, {"FeO": 1.0}, material_origin="feedstock")
    ledger.move(
        "outward_mol_projection_dust_probe",
        account,
        "process.wall_deposit_segment_mol_projection_probe",
        {"FeO": 1.0 + 4.0e-13},
    )
    _restore_signed_dust(
        ledger, account,
        "process.wall_deposit_segment_mol_projection_probe", "FeO",
    )
    assert ledger.mol_by_account(account)["FeO"] < 0.0
    return ledger


def test_public_mol_serialization_projects_signed_dust() -> None:
    ledger = _signed_dust_ledger()
    sim = SimpleNamespace(
        atom_ledger=ledger,
        train=SimpleNamespace(stages=[]),
        _unspent_additive_reagents_kg=lambda: {},
        _terminal_rump_by_species=lambda: {},
        _terminal_rump_by_class=lambda: {},
    )

    assert LedgerAPI(sim).account("process.cleaned_melt", units="mol")[
        "species"
    ] == {}
    with pytest.raises(OverdraftError, match="process.cleaned_melt"):
        ledger.close_report()
    assert ledger.mol_by_account("process.cleaned_melt")["FeO"] < 0.0


def test_freeze_gate_has_no_direct_backend_liquidus_fallback() -> None:
    assert not hasattr(EvaporationMixin, '_freeze_gate_curve_from_backend_liquidus')


def test_legacy_backend_composition_projects_dust_and_refuses_real_negative() -> None:
    ledger = _signed_dust_ledger()
    sim = SimpleNamespace(atom_ledger=ledger)

    assert PyrolysisSimulator._backend_composition_mol_by_account(sim).get(
        "process.cleaned_melt"
    ) is None
    ledger._balances["process.cleaned_melt"]["FeO"] *= 10.0
    with pytest.raises(AccountingError, match="negative outward mass"):
        PyrolysisSimulator._backend_composition_mol_by_account(sim)


def test_pt0_ledger_overrides_project_dust_and_refuse_real_negative() -> None:
    ledger = _signed_dust_ledger()
    sim = SimpleNamespace(atom_ledger=ledger)
    store = PT0DeterminismStore("capture")

    projected = store.canonical_composition_mol_by_account(sim)
    assert projected["process.cleaned_melt"] == {}
    assert reduced_real_determinism._composition_mol_fraction(sim) == []

    ledger._balances["process.cleaned_melt"]["FeO"] *= 10.0
    with pytest.raises(AccountingError, match="negative outward mass"):
        store.canonical_composition_mol_by_account(sim)
    with pytest.raises(AccountingError, match="negative outward mass"):
        reduced_real_determinism._composition_mol_fraction(sim)


def test_remaining_outward_mol_consumer_classes_fail_closed() -> None:
    """Outward seams must project signed dust and refuse material negatives.

    In-loop physics consumers (availability, holdup, Fe inventory, parametric
    liquidus availability) intentionally read canonical raw mol so a future
    projection clamp-band change cannot path-depend the trajectory (t-342).
    Those are covered by test_in_loop_mol_consumers_use_canonical_raw.
    """
    consumers = (
        (
            "runner_final_state",
            "process.cleaned_melt",
            lambda sim: _final_state_from_ledger(sim),
            lambda result: result["process.cleaned_melt"] == {},
        ),
        (
            "optimizer_account_aggregation",
            "process.cleaned_melt",
            lambda sim: _ledger_mol_by_accounts(
                sim, ("process.cleaned_melt",)
            ),
            lambda result: result == {},
        ),
        (
            "public_plume_report",
            "process.overhead_gas",
            lambda sim: AccountingQueries(sim).lab_plume_product_partition(),
            lambda result: (
                result["near_melt"]["sio"]["species_mol"] == 0.0
                and result["near_melt"]["free_analyzer_oxygen"][
                    "species_mol"
                ] == {}
            ),
        ),
    )

    for seam, account, consume, accepts_dust in consumers:
        ledger = _signed_dust_ledger(account)
        sim = SimpleNamespace(
            atom_ledger=ledger,
            species_formula_registry=ledger.registry,
        )
        result = consume(sim)
        assert accepts_dust(result), seam
        assert ledger.mol_by_account(account)["FeO"] < 0.0, seam

        ledger._balances[account]["FeO"] *= 10.0
        with pytest.raises(AccountingError, match="negative outward mass"):
            consume(sim)


def test_in_loop_mol_consumers_use_canonical_raw() -> None:
    """In-loop reads stay on raw mol; local >0/max(0) filters make dust inert.

    Projection remains an outward/provider boundary only. These sites must not
    raise AccountingError via project_account_mol, because they no longer call it.
    """
    assert not hasattr(
        EvaporationMixin, "_freeze_gate_curve_from_parametric_liquidus"
    )
    assert "allow_parametric" not in inspect.signature(
        EvaporationMixin._freeze_gate_curve_from_kernel_liquidus
    ).parameters

    consumers = (
        (
            "extraction_availability",
            "process.cleaned_melt",
            lambda sim: ExtractionMixin._cleaned_melt_available_mol_by_species(
                sim, ("FeO",)
            ),
            lambda result: result == {"FeO": 0.0},
        ),
        (
            "headspace_holdup",
            "process.overhead_gas",
            lambda sim: PyrolysisSimulator._overhead_holdup_mol(sim),
            lambda result: result == {},
        ),
        (
            "cleaned_melt_fe_inventory",
            "process.cleaned_melt",
            lambda sim: PyrolysisSimulator._cleaned_melt_fe_atom_mol(sim),
            lambda result: result == 0.0,
        ),
    )

    for seam, account, consume, accepts_dust in consumers:
        ledger = _signed_dust_ledger(account)
        sim = SimpleNamespace(
            atom_ledger=ledger,
            species_formula_registry=ledger.registry,
        )
        result = consume(sim)
        assert accepts_dust(result), seam
        assert ledger.mol_by_account(account)["FeO"] < 0.0, seam

        # Material negative stays on the raw path: local clamps, no outward raise.
        ledger._balances[account]["FeO"] *= 10.0
        result_material = consume(sim)
        assert accepts_dust(result_material), seam
        assert ledger.mol_by_account(account)["FeO"] < 0.0, seam


def test_runtime_melt_and_c7_report_use_ledger_projection_policy() -> None:
    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"Cr": 1.0}, material_origin="feedstock")
    ledger.move(
        "cleaned_melt_dust_probe",
        "process.cleaned_melt",
        "process.wall_deposit_segment_dust_probe",
        {"Cr": 1.0 + 4.0e-13},
    )
    _restore_signed_dust(
        ledger, "process.cleaned_melt",
        "process.wall_deposit_segment_dust_probe", "Cr",
    )
    melt = SimpleNamespace(composition_kg=None, update_total_mass=lambda: None)
    sim = SimpleNamespace(
        atom_ledger=ledger,
        melt=melt,
        inventory=SimpleNamespace(melt_oxide_kg=None),
    )

    PyrolysisSimulator._project_cleaned_melt_from_atom_ledger(sim)
    assert melt.composition_kg == {}

    ledger._balances["process.cleaned_melt"]["Cr"] *= 10.0
    with pytest.raises(AccountingError, match="negative outward mass"):
        ExtractionMixin._c7_residual_ceramic_report(sim)


def test_oxygen_sensible_integral_uses_nist_high_temperature_shomate_band() -> None:
    total = integrate_molar_sensible_enthalpy_j_per_mol(
        "O2", 1900.0, 2023.15, segment_K=10.0, allow_low_temperature_o2=True
    )
    below = integrate_molar_sensible_enthalpy_j_per_mol(
        "O2", 1900.0, 2000.0, segment_K=10.0, allow_low_temperature_o2=True
    )
    assert oxygen_cp_shomate_j_per_mol_k(2023.15) == pytest.approx(
        37.802125563128,
        rel=1.0e-12,
    )
    assert total - below == pytest.approx(874.5559135898663, rel=2.0e-6)


@pytest.mark.parametrize("one_hour_fraction", [1.0 / 3.0, 0.01, 0.20, 0.25])
def test_metallothermic_inventory_fraction_is_cadence_invariant(
    one_hour_fraction: float,
) -> None:
    half = _time_integrated_inventory_fraction(one_hour_fraction, 0.5)
    full = _time_integrated_inventory_fraction(one_hour_fraction, 1.0)
    assert 1.0 - (1.0 - half) ** 2 == pytest.approx(full, rel=1.0e-14)


def test_pressure_curvature_is_invariant_to_pressure_units() -> None:
    query = {"controls": {"T_K": 1000.0}}

    def neighbors(scale: float) -> list[dict]:
        return [
            {
                "key": {"controls": {"T_K": temperature}},
                "payload": {
                    "equilibrium_result": {
                        "vapor_pressures_Pa": {
                            "SiO": scale * math.exp((temperature - 1000.0) ** 2 / 1.0e5)
                        }
                    }
                },
            }
            for temperature in (900.0, 1000.0, 1100.0)
        ]

    pascals = _nonlinearity_component(query, neighbors(1.0e5))
    bars = _nonlinearity_component(query, neighbors(1.0))
    assert pascals["value"] == pytest.approx(bars["value"], rel=1.0e-12)


def test_thermal_train_report_uses_upstream_state_with_upstream_flow(monkeypatch) -> None:
    snapshot = HourSnapshot(temperature_C=1700.0)
    snapshot.evap_flux = EvaporationFlux(species_kg_hr={"Fe": 2.0}, total_kg_hr=2.0)
    snapshot.melt_headspace_composition_mbar = {"Fe": 3.0, "O2": 2.0}
    snapshot.overhead.pressure_mbar = 0.01
    snapshot.overhead.composition = {"Fe": 0.001}
    captured: dict[str, object] = {}

    def capture(*_args, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr("simulator.thermal_train.report_from_recorded_series", capture)
    sim = SimpleNamespace(
        atom_ledger=None,
        record=SimpleNamespace(snapshots=[snapshot]),
        setpoints={},
    )
    AccountingQueries(sim).thermal_train_report()
    state = captured["overhead_state_series"][0]
    assert state["pressure_Pa"] == pytest.approx(500.0)
    assert state["composition_mbar"] == {"Fe": 3.0, "O2": 2.0}
    assert state["temperature_K"] == pytest.approx(1973.15)


def test_finite_headspace_requires_physical_volume_and_strict_bool() -> None:
    model = OverheadGasModel({"enabled": True, "volume_m3": None})
    with pytest.raises(OverheadConfigurationError, match="volume_m3"):
        model._resolve_headspace_volume(None)
    with pytest.raises(OverheadConfigurationError, match="volume_m3"):
        model._resolve_headspace_volume(0.0)
    with pytest.raises(OverheadConfigurationError, match="enabled must be bool"):
        OverheadGasModel({"enabled": "false", "volume_m3": 0.085})


def test_all_declared_terminal_accounts_have_flow_closure_disposition() -> None:
    expected = {
        "terminal.oxygen_bubbler_external_vented_to_vacuum",
        "terminal.stage0_residual_carbonate_carbon",
        "terminal.stage0_residual_refractory_carbon",
    }
    assert expected <= set(FLOW_MASS_ACCOUNTS)
    assert not {
        account
        for account in KNOWN_LEDGER_ACCOUNTS
        if account.startswith("terminal.") and account not in FLOW_MASS_ACCOUNTS
    }


def test_bleed_provider_does_not_apply_downstream_capacity_twice() -> None:
    base = {
        "bleed_conductance_kg_s": 1.0e-6,
        "p_total_bar": 1.0,
        "dt_hr": 1.0,
    }
    vacuum = BuiltinOverheadBleedProvider._bled_species_mol(
        {"Fe": 1.0}, total_mol=1.0, total_kg=0.055845,
        controls={**base, "p_downstream_bar": 0.0},
    )
    finite = BuiltinOverheadBleedProvider._bled_species_mol(
        {"Fe": 1.0}, total_mol=1.0, total_kg=0.055845,
        controls={**base, "p_downstream_bar": 0.8},
    )
    assert finite["Fe"] == pytest.approx(vacuum["Fe"] * (1.0 - 0.8 ** 2))


def test_core_headspace_volume_refuses_missing_or_invalid_live_volume() -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim._equipment = None
    sim._overhead_headspace_config = {"enabled": True, "volume_m3": None}

    def size_equipment() -> None:
        sim._equipment = SimpleNamespace(headspace_volume_m3=0.123)

    sim._get_turbine_spec = size_equipment
    assert sim._headspace_volume_m3() == pytest.approx(0.123)

    sim._equipment = None
    sim._get_turbine_spec = lambda: None
    with pytest.raises(OverheadConfigurationError):
        sim._headspace_volume_m3()

    sim._overhead_headspace_config["volume_m3"] = 0.0
    with pytest.raises(OverheadConfigurationError):
        sim._headspace_volume_m3()


def test_evaporation_total_pressure_ignores_downstream_residual() -> None:
    sim = SimpleNamespace(
        melt=SimpleNamespace(p_total_mbar=5.0),
        overhead=SimpleNamespace(pressure_mbar=900.0),
    )
    first = EvaporationMixin._evaporation_overhead_total_pressure_Pa(
        sim,
        {"Fe": 300.0},
    )
    sim.overhead.pressure_mbar = 0.001
    second = EvaporationMixin._evaporation_overhead_total_pressure_Pa(
        sim,
        {"Fe": 300.0},
    )
    assert first == second == pytest.approx(500.0)


@pytest.mark.parametrize("projection", [None, "missing"])
def test_authoritative_headspace_pressure_refuses_missing_projection(
    projection: object,
) -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim.melt = SimpleNamespace(p_total_mbar=5.0)
    sim.overhead = SimpleNamespace(pressure_mbar=900.0)
    if projection is None:
        sim._melt_headspace_composition_mbar = None

    with pytest.raises(
        MeltHeadspaceProjectionError,
        match="authoritative melt-headspace pressure",
    ):
        sim._compute_native_fe_saturation_extent(
            {"FeO": 1.0},
            fe3_over_sigma_fe=0.1,
            T_K=1873.15,
            fO2_log=-7.5,
        )


def test_c6_acquisition_timeout_ends_as_transport_bound_refusal() -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim.campaign_mgr = CampaignManager({
        "campaigns": {
            "C6": {
                "default_hold_T_C": 1400.0,
                "max_target_acquisition_hr": 120.0,
                "max_hold_hr": 20.0,
                "composition_endpoint": {
                    "species": ["SiO2", "Al2O3"],
                    "threshold_wt_pct": 17.5,
                },
            }
        }
    })
    sim.campaign_mgr.overrides["C6"] = {"max_hours": 1.0}
    sim.melt = MeltState(
        campaign=CampaignPhase.C6,
        campaign_hour=0,
        temperature_C=1150.0,
    )
    sim.train = CondensationTrain()
    sim.record = BatchRecord()
    sim.overhead = SimpleNamespace(
        transport_binding_cause="controlled_o2_no_equipment",
        transport_saturation_pct=202.0,
        evap_exceeds_transport=True,
        turbine_limited=False,
    )
    sim._last_c6_refusal_diagnostic = {}
    sim._c6_campaign_refused = False

    assert sim._check_campaign_endpoint(EvaporationFlux()) is True
    assert sim._c6_campaign_refused is True
    refusal = sim._last_c6_refusal_diagnostic
    assert refusal["status"] == "refused"
    assert refusal["diagnostic"]["reason_refused"] == (
        "c6_hold_target_not_acquired"
    )
    assert refusal["diagnostic"]["unacquired_hold_target_C"] == 1400.0
    # Target-inventory depletion diagnostics belong to the C0 endpoint only.
    assert "target_inventory_diagnostic" not in refusal[
        "diagnostic"]["binding_transport_state"]
    # 2026-08-07 b-147: transport_state now also carries this-hour ramp
    # telemetry (nominal/actual/throttle_reason) for the C4 acquisition
    # opportunity clock; this SimpleNamespace scenario sets none, so the
    # stamped defaults (0.0/0.0/"") ride along in the diagnostic copy.
    assert refusal["diagnostic"]["binding_transport_state"] == {
        "binding_cause": "controlled_o2_no_equipment",
        "saturation_pct": 202.0,
        "evap_exceeds_transport": True,
        "turbine_limited": False,
        "nominal_ramp_rate_C_hr": 0.0,
        "actual_ramp_rate_C_hr": 0.0,
        "throttle_reason": "",
    }


def test_uncontrolled_equilibrium_po2_ignores_downstream_residual() -> None:
    sim = SimpleNamespace(
        melt=SimpleNamespace(
            atmosphere=Atmosphere.HARD_VACUUM,
            pO2_mbar=0.0,
        ),
        overhead=SimpleNamespace(composition={"O2": 500.0}),
        _melt_headspace_composition_mbar={"O2": 2.0},
        _overhead_headspace_enabled=lambda: False,
        # This declared vacuum contributes no cover-gas oxygen.
        _headspace_equilibrated_pO2_bar=lambda pO2: pO2,
        _oxygen_numerical_floor_bar=lambda: 1.0e-12,
    )
    first = EquilibriumMixin._commanded_pO2_bar(sim)
    sim.overhead.composition["O2"] = 0.001
    second = EquilibriumMixin._commanded_pO2_bar(sim)
    assert first == second == pytest.approx(0.002)


@pytest.mark.parametrize("gate", ["coating", "knudsen_viscous"])
def test_qualified_continuous_negative_margin_is_priced_not_constrained(gate: str) -> None:
    margin = GateMargin(
        gate=gate,
        feasible=True,
        margin=-9.8,
        threshold=ThresholdSpec(
            id="test",
            value=0.0,
            units="dimensionless",
            source="engineering_envelope",
            source_ref="mutation-sensitive regression",
        ),
        observed=9.8,
        detail="continuous test",
        status_payload={"constraint_mode": "continuous"},
    )
    names, values = _constraint_values(
        SimpleNamespace(feasibility_margins={gate: margin}, feasible=True)
    )
    assert names == (gate,)
    assert values == pytest.approx((0.0,))


def test_first_snapshot_volatile_throttle_ignores_downstream_partials() -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim.campaign_mgr = SimpleNamespace(
        get_temp_target=lambda *_args: (100.0, 10.0)
    )
    sim.melt = SimpleNamespace(
        campaign=CampaignPhase.C0,
        campaign_hour=0,
        temperature_C=0.0,
    )
    sim.overhead = SimpleNamespace(
        transport_saturation_pct=0.0,
        turbine_limited=False,
        turbine_utilization_pct=0.0,
        composition={"Na": 1.0e9, "K": 1.0e9},
    )
    sim._volatiles_train_spec = SimpleNamespace(max_throughput_kg_hr=1.0)
    sim.record = SimpleNamespace(snapshots=[])

    sim._update_temperature()

    assert sim._last_actual_ramp == pytest.approx(10.0)
    assert sim.melt.temperature_C == pytest.approx(10.0)


def test_free_molecular_knudsen_is_continuous_warning_not_refusal() -> None:
    diagnostic = knudsen_regime_diagnostic(
        overhead_pressure_mbar=1.0e-8,
        gas_temperature_C=1700.0,
        pipe_diameter_m=0.12,
    )
    assert diagnostic["regime"] == "free_molecular"
    assert diagnostic["status"] == "warning"
    assert 0.0 < diagnostic["regime_factor"] <= 1.0


def test_knudsen_optimizer_margin_is_finite_continuous_not_boolean_exclusion() -> None:
    snapshot = SimpleNamespace(
        knudsen_regime_summary={
            "segments": [
                {"name": "hot_wall", "knudsen_number": 0.02, "regime": "transition"}
            ]
        }
    )
    margin = PhysicsConstraintSet().knudsen_viscous(
        SimpleNamespace(snapshots=(snapshot,))
    )
    assert margin.feasible
    assert math.isfinite(margin.margin)
    assert margin.margin < 0.0


def test_null_resinter_threshold_emits_finite_deposition_constraint() -> None:
    trace = SimpleNamespace(
        wall_deposit_by_segment_species_kg={("hot_wall", "SiO"): 0.5},
        wall_deposit_sticking_authority={},
    )
    overlay = _trace_with_optimizer_coating_report(
        SimpleNamespace(trace=trace, campaigns_elapsed=1.0),
        PhysicsConstraintSet(active_gates=("coating",)),
    )
    margin = PhysicsConstraintSet().coating(overlay)
    assert not margin.feasible
    assert margin.authoritative is False
    assert margin.status == "warning"
    assert margin.margin == pytest.approx(-0.5)
    assert margin.status_payload["coating_constraint_mode"] == (
        "no_unqualified_deposition"
    )
    names, values = _constraint_values(
        SimpleNamespace(feasibility_margins={"coating": margin}, feasible=False)
    )
    assert names == ("coating",)
    assert values == pytest.approx((0.5,))
