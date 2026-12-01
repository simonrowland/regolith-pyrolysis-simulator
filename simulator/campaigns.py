"""
Campaign Manager — Sequencing, Ramp Rates & Endpoint Detection
===============================================================

Manages the progression of campaigns (C0 → C0b → C2A/C2B → C3 → C4 → C5 → C6),
temperature ramp profiles, atmosphere configuration, and endpoint detection
for each campaign phase.

Each campaign has:
    - Temperature target(s) and ramp rate (°C/hr)
    - Atmosphere settings (vacuum, pO₂, pN₂)
    - Endpoint criteria (duration caps, armed kg/hr or current decay,
      C6 composition threshold — not IR peak fractions)
    - Next-campaign logic (may require operator decision)
"""

from __future__ import annotations

from simulator.condensation_routing import STAGE3_ROUTES, STAGE3_PURITY_FIELDS, validate_stage3_purity

import ast
import math
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, TypedDict

from simulator import mre_ladder
from simulator.accounting import UnknownSpeciesError, resolve_species_formula
from simulator.backend_names import C0_FORECAST_ENGINE_NAMES
from simulator.lab_schedule import (
    LAB_SCHEDULE_DEFAULT_GAS_BOUNDARY,
    LAB_SCHEDULE_OVERRIDE_KEY,
    LAB_SCHEDULE_PO2_SETPOINT_KEY,
    interpolate_schedule_points,
    normalize_lab_schedule,
    pO2_enforcement_row,
    pO2_setpoint_mbar_from_schedule,
    schedule_sample_time_h,
)
from simulator.process_timestep import PROCESS_HOUR_S
from simulator.furnace_materials import (
    FURNACE_CEILING_FALLBACK_C,
    FURNACE_MAX_T_BOUNDS_C,
    resolve_furnace_max_T_C,
    setpoints_furnace_ceiling_C,
)
from simulator.recipe_errors import MalformedRecipeError
from simulator.thermal_budget import (
    FURNACE_POWER_DRIVER_KEY,
    melt_temperature_from_furnace_power,
)
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.recipe import (
    C2A_STAGED_DEPLETION_LOG_SLOPE_EPSILON_FLOOR_PER_HR,
    C2A_STAGED_DEPLETION_LOG_SLOPE_FIELD,
    c2a_staged_stage_order,
    validate_c2a_staged_stage_order,
)
from simulator.condensation import _canonical_carrier_gas_key
from simulator.state import (
    Atmosphere,
    BatchRecord,
    CampaignPhase,
    TERMINAL_OXYGEN_ROUTE_PHASES,
    CondensationTrain,
    DecisionPoint,
    DecisionType,
    EvaporationFlux,
    MeltState,
    StirState,
    clamp_stir_factor,
    clamp_stir_state,
    partial_pressure_exceeds_total,
)

def campaign_evolves_terminal_oxygen(campaign_id: str) -> bool:
    """True when this campaign's hour-step routes credit O2 to a terminal account.

    Evaporation campaigns credit the oxide-reduction O2 coproduct, and
    OVERHEAD_BLEED moves it into the melt-offgas terminal bins. C5 and
    every MRE spelling credit anode O2 to
    ``terminal.oxygen_mre_anode_stored``. Phase membership is
    ``TERMINAL_OXYGEN_ROUTE_PHASES``, the same sets ``core._step_one_hour``
    runs. Identity is ``CampaignManager.campaign_phases_for_id``: a phase
    name, a setpoint key, an override key, and the ``MRE`` routing label
    of one route share that answer. C6 thermite and C7 aluminothermy keep
    the oxygen in the oxide product and return false.
    """

    if not isinstance(campaign_id, str) or not campaign_id.strip():
        return False
    phases = CampaignManager.campaign_phases_for_id(campaign_id)
    return any(phase in TERMINAL_OXYGEN_ROUTE_PHASES for phase in phases)


def parse_campaign_override_value(
    field: str, value: Any, label: str | None = None,
) -> float | str:
    """Parse scalar override values at every runtime boundary by field type."""
    from simulator.scalar_boundary import require_finite_float
    if field == 'stage3_route':
        if value not in STAGE3_ROUTES:
            raise ValueError('stage3_route must be divert or through')
        return value
    if field in STAGE3_PURITY_FIELDS:
        return validate_stage3_purity(value, field)
    return require_finite_float(value, label or str(field))


C2A_STAGED_DEPLETION_FLUX_DECAY_FRACTION_FLOOR = 0.01
C2A_STAGED_DEPLETION_YIELD_FLOOR_MOL = 1.0e-12
CAMPAIGN_CLOCK_TOLERANCE_HR = 1.0e-9
C2A_STAGED_GAS_COVER_PN2_SWEEP = 'pn2_sweep'
C2A_STAGED_GAS_COVER_PO2_HOLD = 'po2_hold'
C2A_STAGED_GAS_COVER_MODES = frozenset({
    C2A_STAGED_GAS_COVER_PN2_SWEEP,
    C2A_STAGED_GAS_COVER_PO2_HOLD,
})
C2A_STAGED_PN2_SWEEP_MIN_MBAR = 5.0
C2A_STAGED_PN2_SWEEP_MAX_MBAR = 15.0
C2A_STAGED_PN2_KNUDSEN_FLOOR_ACTION = (
    'adjusted_by_knudsen_pressure_floor'
)
C2A_STAGED_PN2_BAND_REFUSAL_REASON = (
    'c2a_staged_pn2_outside_operating_band'
)
C2A_STAGED_PRESSURE_PARTIAL_EXCEEDS_TOTAL_REASON = (
    'c2a_staged_pressure_partial_exceeds_total'
)
C6_HOLD_TARGET_INVALID_REFUSAL_REASON = 'c6_hold_target_nonfinite'
C6_HOLD_ACQUISITION_REFUSAL_REASON = 'c6_hold_target_not_acquired'
CAMPAIGN_DEPLETION_SIGNAL_INVALID_REFUSAL_REASON = (
    'campaign_depletion_signal_invalid'
)
C4_TARGET_WINDOW_ACQUISITION_REFUSAL_REASON = 'c4_target_window_not_acquired'
C4_PROCESS_WINDOW_LOST_REFUSAL_REASON = 'c4_process_window_lost'
C4_PROCESS_WALL_CLOCK_EXHAUSTED_REFUSAL_REASON = (
    'c4_process_wall_clock_exhausted'
)
C4_PREHEAT_WALL_CLOCK_EXHAUSTED_REFUSAL_REASON = (
    'c4_preheat_wall_clock_exhausted'
)


class C0ForecastAdjustmentNotice(TypedDict):
    type: Literal["c0_forecast_predates_adjustment"]
    adjusted_fields: list[str]
    campaign_hour: int
    loss_budget_re_evaluated: bool


class C0RemainingBudgetExit(TypedDict):
    type: Literal["c0_remaining_budget_exit"]
    reason: Literal[
        "no_candidate_fits_remaining_hold",
        "no_candidate_satisfies_alkali_budget",
        "forecast_unavailable",
    ]
    campaign_hour: int
    remaining_budget_hr: float
    best_candidate_temperature_C: float | None
    best_candidate_required_hold_hr: float | None
    best_candidate_shortfall: float | None
    best_candidate_shortfall_unit: Literal[
        "hold_hr", "Na_plus_K_feed_loss_fraction"
    ] | None


class CampaignPressureSetpointRefusal(ValueError):
    """Typed refusal for a campaign pressure request with an EMPTY feasible set.

    When the engineering band is computable and non-empty, an out-of-band
    request is honored with a notice. This refusal fires only when the band is
    empty or invalid; run_executor maps it into the structured failure
    envelope.
    """

    reason = C2A_STAGED_PN2_BAND_REFUSAL_REASON

    def __init__(self, diagnostic: Mapping[str, object]):
        self.diagnostic = dict(diagnostic)
        detail = self.diagnostic.get('detail')
        super().__init__(
            f'{self.reason}: {detail}' if detail else self.reason
        )


class CampaignStagedPressurePairRefusal(CampaignPressureSetpointRefusal):
    """A staged sweep cannot have an oxygen partial above total pressure."""

    reason = C2A_STAGED_PRESSURE_PARTIAL_EXCEEDS_TOTAL_REASON


class CampaignEndCapMissing(ValueError):
    """A phase has neither an endpoint nor a setpoint cap.

    The optimizer must not invent an hour budget for that phase. The
    message names the phase so a physics ruling can supply the missing
    end criterion.
    """

    def __init__(self, phase_name: str):
        self.phase_name = str(phase_name)
        super().__init__(
            f"campaign {self.phase_name} has neither an end criterion "
            "nor a cap; refusing to invent a duration"
        )


class CampaignSetpointMissingRefusal(ValueError):
    """Typed refusal when a campaign is missing a required setpoint row."""

    reason = 'campaign_setpoint_missing'
    terminal_refusal = True

    def __init__(self, diagnostic: Mapping[str, object]):
        self.diagnostic = dict(diagnostic)
        self.diagnostic.setdefault('status', 'refused')
        self.diagnostic.setdefault('reason', self.reason)
        detail = self.diagnostic.get('detail')
        super().__init__(
            f'{self.reason}: {detail}' if detail else self.reason
        )


def decision_successor(
    decision_type: DecisionType,
    choice: str,
    *,
    c5_enabled: bool,
) -> tuple[Optional[CampaignPhase], dict[str, str], bool]:
    """Next phase, record-field updates, and completion for one decision.

    ``PyrolysisSimulator.apply_decision`` and the AUTO_APPLY claim walk
    both use this table. Hour caps are not part of it: ``check_endpoint``
    ends each phase.
    """

    choice = str(choice)
    record_updates: dict[str, str] = {}
    next_campaign: Optional[CampaignPhase] = None
    complete = False
    if decision_type == DecisionType.ROOT_BRANCH:
        if choice == 'mre_baseline':
            record_updates['track'] = 'mre_baseline'
            next_campaign = CampaignPhase.MRE_BASELINE
        else:
            record_updates['track'] = 'pyrolysis'
            next_campaign = CampaignPhase.C0
    elif decision_type == DecisionType.PATH_AB:
        record_updates['path'] = choice
        if choice == 'A':
            next_campaign = CampaignPhase.C2A
        elif choice == 'A_staged':
            next_campaign = CampaignPhase.C2A_STAGED
        else:
            next_campaign = CampaignPhase.C2B
    elif decision_type == DecisionType.BRANCH_ONE_TWO:
        record_updates['branch'] = choice
        if choice == 'two':
            next_campaign = CampaignPhase.C4
        elif c5_enabled:
            next_campaign = CampaignPhase.C5
        else:
            complete = True
    elif decision_type == DecisionType.TI_RETENTION:
        pass
    elif decision_type == DecisionType.C6_PROCEED:
        if choice == 'yes':
            next_campaign = CampaignPhase.C6
        else:
            complete = True
    elif decision_type == DecisionType.C7_PROCEED:
        if choice == 'yes':
            next_campaign = CampaignPhase.C7_CA_ALUMINOTHERMIC
        else:
            complete = True
    else:
        raise ValueError(f"unsupported decision type {decision_type.name}")
    return next_campaign, record_updates, complete


def _runtime_pressure_override_refusal(
    reason_code: str,
    path: str,
    detail: str,
) -> ValueError:
    error = ValueError(f'{reason_code}: {path} {detail}')
    error.reason_code = reason_code
    return error


class CampaignHoldTargetRefusal(ValueError):
    """Typed refusal for a provided C6 hold target or temperature that is
    not a finite real.

    ``CampaignManager.c6_at_hold_target`` raises this class when a
    non-None argument fails ``float(...)`` or is non-finite. A missing
    target (``hold_target_C is None``) returns False from that helper
    rather than raising; it is not covered by this exception.
    """

    reason = C6_HOLD_TARGET_INVALID_REFUSAL_REASON
    terminal_refusal = True

    def __init__(self, diagnostic: Mapping[str, object]):
        self.diagnostic = dict(diagnostic)
        self.diagnostic.setdefault('status', 'refused')
        self.diagnostic.setdefault('reason', self.reason)
        super().__init__(f'{self.reason}: {self.diagnostic}')


class CampaignEndpointRefusal(ValueError):
    """Typed refusal when a campaign cannot establish or retain its process state."""

    reason = 'campaign_endpoint_refused'
    terminal_refusal = True

    def __init__(self, diagnostic: Mapping[str, object]):
        self.diagnostic = dict(diagnostic)
        self.diagnostic.setdefault('reason_refused', self.reason)
        self.reason = str(self.diagnostic['reason_refused'])
        super().__init__(f'{self.reason}: {self.diagnostic}')


class CampaignHoldAcquisitionRefusal(CampaignEndpointRefusal):
    """Typed refusal when C6 exhausts its wall clock before static hold."""

    reason = C6_HOLD_ACQUISITION_REFUSAL_REASON


class CampaignC4EndpointRefusal(CampaignEndpointRefusal):
    """Typed refusal when C4 cannot acquire or retain its process window."""


@lru_cache(maxsize=None)
def _species_molar_mass_kg_per_mol(species: str) -> float | None:
    try:
        return resolve_species_formula(species).molar_mass_kg_per_mol()
    except UnknownSpeciesError:
        return None


class _CampaignOverrideFields(dict):
    def __init__(self,
                 campaign_name: str,
                 validator,
                 values: Mapping[str, object] | None = None):
        self._campaign_name = str(campaign_name)
        self._validator = validator
        super().__init__()
        if values:
            self.update(values)

    def _validate(self, fields: Mapping[str, object]) -> None:
        if fields:
            self._validator(self._campaign_name, fields)

    def __setitem__(self, key: str, value: object) -> None:
        field = str(key)
        self._validate({field: value})
        super().__setitem__(field, value)

    def setdefault(self, key: str, default: object = None):
        field = str(key)
        if field not in self:
            self._validate({field: default})
        return super().setdefault(field, default)

    def update(self, *args, **kwargs) -> None:
        fields = {
            str(key): value
            for key, value in dict(*args, **kwargs).items()
        }
        self._validate(fields)
        for key, value in fields.items():
            super().__setitem__(key, value)


class _CampaignOverrideStore(dict):
    def __init__(self, validator):
        self._validator = validator
        super().__init__()

    def _coerce_fields(self, campaign_name: str, value: object):
        if isinstance(value, _CampaignOverrideFields):
            return value
        if not isinstance(value, Mapping):
            raise ValueError(
                f'runtime_campaign_overrides[{campaign_name!r}] must be a mapping')
        return _CampaignOverrideFields(
            campaign_name,
            self._validator,
            value,
        )

    def __setitem__(self, key: str, value: object) -> None:
        campaign_name = str(key)
        super().__setitem__(
            campaign_name,
            self._coerce_fields(campaign_name, value),
        )

    def setdefault(self, key: str, default: object = None):
        campaign_name = str(key)
        if campaign_name not in self:
            self[campaign_name] = {} if default is None else default
        return super().__getitem__(campaign_name)

    def update(self, *args, **kwargs) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[str(key)] = value


def c0_exit_record(
    kinetics: str,
    *,
    backstop: str,
    ramp_C_per_hr: float,
    prediction: Mapping[str, object],
    unreleased_inventory: Mapping[str, object] | None = None,
    forecast_adjustment_notices: Sequence[C0ForecastAdjustmentNotice] = (),
    remaining_budget_exit: C0RemainingBudgetExit | None = None,
) -> dict[str, object]:
    """One predict-and-flag record for any C0 exit.

    The release curves remain uncertified until t-1417. The analytical
    liquid-law continuation is extrapolated below the unverified feed
    solidus; the real engines refuse these full-catalog compositions.

    ``prediction`` is computed by the core physics and transport owners.
    This layer only records the result and flags inventory that remains.
    """
    from engines.engine_commissioning import PUBLISHED_AUTHORITY_OUTSIDE

    authority = PUBLISHED_AUTHORITY_OUTSIDE
    if backstop not in {
        "computed_exit",
        "maximum_hold",
        "first_melt",
        "remaining_budget",
    }:
        raise ValueError(f"unknown C0 exit backstop {backstop!r}")
    if backstop == "remaining_budget" and remaining_budget_exit is None:
        raise ValueError("C0 remaining-budget exit requires its typed event")
    ramp = float(ramp_C_per_hr)
    if not math.isfinite(ramp) or ramp <= 0.0:
        raise ValueError(
            f"C0 ramp must be finite and positive; got {ramp_C_per_hr!r}"
        )
    raw_targets = (
        unreleased_inventory.get("targets", [])
        if isinstance(unreleased_inventory, Mapping)
        else []
    )
    unreleased_targets = []
    if isinstance(raw_targets, (list, tuple)):
        unreleased_targets = [
            {
                "key": target.get("key"),
                "remaining_kg": target.get("remaining_kg"),
                "remaining_fraction": target.get("remaining_fraction"),
                "status": target.get("status"),
            }
            for target in raw_targets
            if isinstance(target, Mapping)
        ]
    prediction_payload = dict(prediction)
    forecast_engine = prediction_payload.pop("forecast_engine", None)
    forecast_refusal = prediction_payload.pop(
        "forecast_context_refusal_detail", None
    )
    if forecast_engine is not None and (
        not isinstance(forecast_engine, str)
        or forecast_engine not in C0_FORECAST_ENGINE_NAMES
    ):
        raise ValueError(f"unknown C0 forecast engine {forecast_engine!r}")
    message = (
        "C0 gas is fiat-ledgered at load and release curves are "
        "uncertified (t-1417); any computed T_exit is a "
        "liquid-law extrapolation with unknown real-engine phase state; "
        f"authority level {authority}."
    )
    if isinstance(forecast_refusal, Mapping):
        exception_class = forecast_refusal.get("exception_class")
        exception_message = forecast_refusal.get("exception_message")
        if exception_class is not None and exception_message is not None:
            message += (
                " Forecast context refusal: "
                f"{exception_class}: {exception_message}"
            )
    record = {
        "outcome": "incomplete",
        "backstop": backstop,
        "kinetics": kinetics,
        "release_curves": "uncertified (t-1417)",
        "ticket": "t-1417",
        "authority": authority,
        "message": message,
        "ramp_C_per_hr": ramp,
        "ramp_authority": "owner_fiat",
        "ramp_model_bounded": False,
        **prediction_payload,
        "evacuation_bound_backstop_fired": bool(
            backstop == "maximum_hold"
            and prediction.get("evacuation_bound_unmet") is True
        ),
        "unreleased_inventory_at_exit": {"targets": unreleased_targets},
        "sulfates_routed_to": "melt_or_C0b",
    }
    if forecast_engine is not None:
        record["forecast_engine"] = forecast_engine
    if forecast_adjustment_notices:
        record["forecast_adjustment_notices"] = [
            dict(notice) for notice in forecast_adjustment_notices
        ]
    if remaining_budget_exit is not None:
        record["remaining_budget_exit"] = dict(remaining_budget_exit)
    return record


def c0_exit_run_notice(sim: object) -> dict[str, object] | None:
    """Return the C0 exit record, or None if C0 did not exit."""
    manager = getattr(sim, "campaign_mgr", None)
    record = getattr(manager, "last_c0_exit", None)
    if not isinstance(record, Mapping):
        return None
    if record.get("backstop") not in {
        "computed_exit",
        "maximum_hold",
        "first_melt",
        "remaining_budget",
    }:
        return None
    if (
        record.get("backstop") == "remaining_budget"
        and not isinstance(record.get("remaining_budget_exit"), Mapping)
    ):
        return None
    return dict(record)


class CampaignManager:
    """
    Manages campaign sequencing and endpoint detection.

    Reads campaign parameters from setpoints.yaml and controls
    the transition between campaigns, including prompting for
    operator decisions (Path A/B, Branch One/Two).
    """

    def __init__(self, setpoints: dict):
        self.setpoints = setpoints
        self.campaigns = setpoints.get('campaigns', {})
        # Hours advanced by one process step. 1.0 keeps integer hour counters.
        self._process_dt_h = 1.0
        # CEILING INHERITS FROM THE PIPE MATERIAL. `furnace_material` names the row
        # in data/furnace_materials.yaml and its max_service_T_C IS the ceiling, so
        # changing the pipe changes the ceiling in exactly one place. An explicit
        # furnace_max_T_C still wins, but only DOWNWARD (min against the material):
        # a setpoint must be able to derate a vessel below its rating, and must not
        # be able to run it hotter than the material it is made of. The old literal
        # 1800.0 default was neither a material limit nor a derived figure -- it sat
        # below dense_alumina_max (1843) and far below zirconia (2200), capping every
        # run under the worst enabled pipe in the catalog.
        try:
            material = setpoints.get('furnace_material')
            material_ceiling = (
                resolve_furnace_max_T_C(str(material))
                if material else None
            )
            # Shared resolver: explicit request, else the pipe material, else the
            # historic fallback. Kept in furnace_materials so the optimizer's
            # thermal-window scheduler answers this question identically (b-329).
            self.furnace_max_T_C = self._float(
                setpoints_furnace_ceiling_C(setpoints),
                FURNACE_CEILING_FALLBACK_C,
            )
        except ValueError as exc:
            raise ValueError('furnace_max_T_C must be numeric') from exc
        # VALIDATE THE REQUESTED VALUE BEFORE ANY CLAMPING. Order is load-bearing:
        # this check used to run on the POST-clamp value, and `min(requested,
        # material_ceiling)` launders any absurd request into a valid-looking
        # number -- min(inf, 2200) is 2200, which is finite and in-envelope, so a
        # setpoint of `furnace_max_T_C: .inf` was silently accepted as 2200 C
        # instead of refused (b-329). A clamp is not a validator: it maps invalid
        # input onto valid output, which is precisely a fail-open. Refuse first,
        # derate second.
        if (
            not math.isfinite(self.furnace_max_T_C)
            or self.furnace_max_T_C < FURNACE_MAX_T_BOUNDS_C[0]
            or self.furnace_max_T_C > FURNACE_MAX_T_BOUNDS_C[1]
        ):
            # Envelope is the imported FURNACE_MAX_T_BOUNDS_C pair from
            # simulator.furnace_materials -- currently (1200 C, catalog max),
            # NOT a literal restated here: it tracks the best enabled material in
            # data/furnace_materials.yaml, so quoting a number in this comment is
            # what let it drift once already. This module does not derive those
            # bounds. The previously cited path
            # docs-private/research/2026-06-18-furnace-max-temp/findings.md is not
            # in this repository; a literature derivation is unestablished here.
            raise ValueError(
                'furnace_max_T_C must be finite and within '
                f'[{FURNACE_MAX_T_BOUNDS_C[0]:.0f}, {FURNACE_MAX_T_BOUNDS_C[1]:.0f}]'
            )
        # Derate to the named pipe: an in-envelope request may still exceed THIS
        # vessel's material, and a setpoint must never run a vessel hotter than
        # what it is made of. Downward only -- a request below the material stands.
        if (
            material_ceiling is not None
            and setpoints.get('furnace_max_T_C') is not None
        ):
            self.furnace_max_T_C = resolve_furnace_max_T_C(
                str(material), self.furnace_max_T_C
            )
        # User-configurable overrides
        self.c4_max_temp_C = 1670.0  # Max T for C4 Mg pyrolysis (default)

        # Runtime overrides from UI (keyed by campaign name)
        # Structure: {'C2A': {'ramp_rate': 10.0, 'pO2_mbar': 1.0,
        #                     'stir_factor': 8.0, 'max_hours': 25}}
        self.overrides: Dict[str, dict] = _CampaignOverrideStore(
            type(self)._refuse_unknown_override_fields)
        self.last_pO2_enforcement: dict[str, object] | None = None
        self.last_c2a_staged_gas_control: dict[str, object] | None = None
        self.last_c2a_staged_max_hold_adjustment: dict[str, object] | None = None
        self.last_c3_na_hold_adjustment: dict[str, object] | None = None
        self.last_c0_exit: dict[str, object] | None = None
        self.c0_exit_prediction: dict[str, object] | None = None
        self.c0_remaining_budget_exit: C0RemainingBudgetExit | None = None
        self.c0_forecast_adjustment_notices: list[
            C0ForecastAdjustmentNotice
        ] = []
        self.c0_first_melt_backstop = False
        self.c5_enabled = False
        self._c2a_staged_stage_idx: int = 0
        self._c2a_staged_stage_start_hour: float = 0.0
        self._c2a_staged_peak_flux_by_species: dict[str, float] = {}
        self._c2a_staged_cumulative_yield_mol_by_species: dict[str, float] = {}
        self._c2a_staged_last_log_slope_by_species: dict[str, float] = {}
        self.last_c2a_staged_termination: dict[str, object] | None = None
        self._pending_c3_na_scoped_overrides: dict | None = None
        self._active_c3_na_scoped_overrides: dict | None = None
        self._pending_post_mg_c2a_overrides: dict | None = None
        self._active_post_mg_c2a_overrides: dict | None = None
        self._materialized_target_T_C_by_phase: dict[CampaignPhase, float] = {}
        self.last_c4_termination: dict[str, object] | None = None
        self.last_campaign_stop: dict[str, object] | None = None

    _CONFIG_KEY_BY_PHASE = {
        CampaignPhase.C0B: 'C0b_p_cleanup',
        CampaignPhase.C2A: 'C2A_continuous',
        CampaignPhase.C2A_STAGED: 'C2A_staged',
        CampaignPhase.C3_K: 'C3',
        CampaignPhase.C3_NA: 'C3',
        CampaignPhase.C7_CA_ALUMINOTHERMIC: 'C7',
        CampaignPhase.MRE_BASELINE: 'mre_baseline',
    }

    _EXTRA_OVERRIDE_KEY_PHASES = {
        'C0b': (CampaignPhase.C0B,),
    }
    # Execution labels that are not a phase name, a setpoint key, or an
    # override key. Bare ``MRE`` is the electrolysis routing campaign
    # (condensation PRODUCT_DESTINATIONS and the extraction metal credit).
    # The hour step that earns it is MRE_BASELINE, which stores anode O2 at
    # terminal.oxygen_mre_anode_stored; the setpoint row is mre_baseline.
    # This is not an override key: accepting ``MRE`` there would validate a
    # store ``_campaign_overrides`` never reads.
    _ROUTE_LABEL_PHASES = {
        'MRE': (CampaignPhase.MRE_BASELINE,),
    }
    @classmethod
    def endpoint_can_end(cls, phase: CampaignPhase) -> bool:
        """True when ``check_endpoint`` owns termination for ``phase``.

        IDLE and COMPLETE are not processing phases. Every other phase
        ends inside ``check_endpoint``. There is no second phase list.
        C4 and C6 are end-criterion phases: they do not take an optimizer
        hour budget.
        """

        return phase not in (CampaignPhase.IDLE, CampaignPhase.COMPLETE)
    _OVERRIDE_CONSUMER_NAMES = frozenset({
        'campaign_overrides',
        'override',
        'overrides',
        'ovr',
        'runtime_override',
    })
    _COMMON_OVERRIDE_FIELDS = frozenset({
        'condenser_geometry',
        'duration_h',
        'freeze_gate',
        'hold_time_h',
        'lab_schedule',
        'lab_schedule_pO2_setpoint_mbar',
        'max_hours',
        'min_hold_hr',
        'o2_bubbler_eta_absorb_default',
        'o2_bubbler_kg_per_hr',
        'o2_bubbler_target_fO2_log',
        'overhead_headspace',
        'overhead_pressure_mbar',
        'pO2_Pa',
        'pO2_mbar',
        'p_total_Pa',
        'p_total_mbar',
        'po2_mbar',
        'pressure_Pa',
        'pressure_mbar',
        'ramp_C_per_h',
        'ramp_rate',
        'ramp_rate_C_per_h',
        'ramp_rate_C_per_hr',
        'setpoints',
        'stage3_route',
        *STAGE3_PURITY_FIELDS,
        'stir_factor',
        'stir_state',
        'temperature_ramp_C_per_h',
        'thermal_window_duration_h',
        'thermal_window_high_C',
        'thermal_window_low_C',
        'thermal_window_preheat_hours',
        'thermal_window_preheat_ramp_C_per_hr',
        'thermal_window_ramp_C_per_hr',
    })
    _PHASE_OVERRIDE_FIELDS = {
        CampaignPhase.C2A: frozenset({
            'carrier_gas',
            'threshold_kg_hr',
        }),
        CampaignPhase.C2A_STAGED: frozenset({
            'carrier_gas',
            'depletion_flux_decay_fraction',
            'hold_temp_C',
            'hold_temperature_C',
            'knudsen_pN2_mbar',
            'pN2_Pa',
            'pN2_mbar',
            'pn2_mbar',
        }),
        CampaignPhase.C2B: frozenset({
            'threshold_kg_hr',
        }),
        CampaignPhase.C3_K: frozenset({
            'alkali_dosing',
            'bakeout_target_C',
            'dosing',
            'inject_target_C',
            'staged_duration_h',
        }),
        CampaignPhase.C3_NA: frozenset({
            'alkali_dosing',
            'bakeout_target_C',
            'dosing',
            'inject_target_C',
            'staged_duration_h',
        }),
        CampaignPhase.C4: frozenset({
            'hold_temp_C',
            'hold_temperature_C',
            'threshold_kg_hr',
        }),
        CampaignPhase.C6: frozenset({
            'hold_temp_C',
            'hold_temperature_C',
        }),
        CampaignPhase.C7_CA_ALUMINOTHERMIC: frozenset({
            'hold_temp_C',
            'hold_temperature_C',
        }),
    }

    @staticmethod
    def _is_noninteractive_test_batch(record: BatchRecord) -> bool:
        return str(getattr(record, 'feedstock_key', '')).startswith('debug_')

    @staticmethod
    def _record_auto_decision(record: BatchRecord,
                              decision_type: DecisionType,
                              choice: str) -> None:
        decision = (decision_type, choice)
        if decision not in record.decisions:
            record.decisions.append(decision)

    def _campaign_config_key(self, campaign: CampaignPhase) -> str:
        return self._CONFIG_KEY_BY_PHASE.get(campaign, campaign.name)

    def _campaign_config(self, campaign: CampaignPhase) -> dict:
        cfg = self.campaigns.get(self._campaign_config_key(campaign), {})
        return cfg if isinstance(cfg, dict) else {}

    def _carrier_gas_for_campaign(
        self,
        campaign: CampaignPhase,
        cfg: Mapping[str, object],
        default: str,
    ) -> str:
        runtime_carrier = self._campaign_overrides(campaign).get('carrier_gas')
        configured_carrier = cfg.get('carrier_gas', default)
        carrier = (
            runtime_carrier
            if runtime_carrier is not None
            else configured_carrier
        )
        return _canonical_carrier_gas_key(carrier)

    @classmethod
    def _campaign_phases_for_override_key(
            cls, campaign_name: str) -> Tuple[CampaignPhase, ...]:
        phases: list[CampaignPhase] = []
        try:
            phases.append(CampaignPhase[str(campaign_name)])
        except KeyError:
            pass
        phases.extend(
            phase
            for phase, key in cls._CONFIG_KEY_BY_PHASE.items()
            if key == str(campaign_name)
        )
        phases.extend(cls._EXTRA_OVERRIDE_KEY_PHASES.get(str(campaign_name), ()))
        unique: list[CampaignPhase] = []
        for phase in phases:
            if phase not in unique:
                unique.append(phase)
        return tuple(unique)

    @classmethod
    def campaign_phases_for_id(cls, campaign_id: str) -> Tuple[CampaignPhase, ...]:
        """Phases whose hour-step route this campaign id executes.

        One resolver for every spelling execution uses: a ``CampaignPhase``
        name, a setpoint config key, an extra override key, and a route
        label in ``_ROUTE_LABEL_PHASES``. Unknown ids return no phases.
        Product claims and the terminal-oxygen predicate both read this
        and do not keep a second alias table.
        """

        token = str(campaign_id).strip()
        if not token:
            return ()
        phases = cls._campaign_phases_for_override_key(token)
        if phases:
            return phases
        return cls._ROUTE_LABEL_PHASES.get(token, ())

    @classmethod
    def setpoint_keys_for_campaign_id(cls, campaign_id: str) -> Tuple[str, ...]:
        """Setpoint rows ``_campaign_config_key`` loads for this id.

        A phase is rewritten through ``_CONFIG_KEY_BY_PHASE`` before the
        products map is read, the same rewrite the hour step uses.
        ``C0B``, ``C0b``, and ``C0b_p_cleanup`` all load
        ``C0b_p_cleanup``. ``MRE``, ``MRE_BASELINE``, and ``mre_baseline``
        all load ``mre_baseline``.
        """

        keys: list[str] = []
        for phase in cls.campaign_phases_for_id(campaign_id):
            key = cls._CONFIG_KEY_BY_PHASE.get(phase, phase.name)
            if key not in keys:
                keys.append(key)
        return tuple(keys)

    @classmethod
    def known_override_fields(cls, campaign_name: str) -> Tuple[str, ...]:
        phases = cls._campaign_phases_for_override_key(str(campaign_name))
        if not phases:
            return ()
        derived = cls._derived_override_field_names()
        known = set(cls._COMMON_OVERRIDE_FIELDS)
        for phase in phases:
            known.update(cls._PHASE_OVERRIDE_FIELDS.get(phase, ()))
        return tuple(sorted(field for field in known if field in derived))

    @classmethod
    @lru_cache(maxsize=1)
    def _derived_override_field_names(cls) -> frozenset[str]:
        root = Path(__file__).resolve().parents[1]
        source_paths = (
            Path(__file__).resolve(),
            Path(__file__).with_name('lab_schedule.py').resolve(),
            root / 'simulator' / 'core.py',
            # t-421: runner.py became the runner package __init__. NOTE:
            # a wrong path here is SILENT (the except OSError below skips
            # the file) — the ledger-purity tests are the loud guard.
            root / 'simulator' / 'runner' / '__init__.py',
            root / 'web' / 'routes.py',
        )
        constants = {
            name: value
            for name, value in globals().items()
            if isinstance(value, str)
        }
        fields: set[str] = set()
        for source_path in source_paths:
            try:
                tree = ast.parse(source_path.read_text(encoding='utf-8'))
            except OSError:
                continue
            fields.update(cls._override_fields_from_ast(tree, constants))
        return frozenset(fields)

    @classmethod
    def _override_fields_from_ast(
            cls,
            tree: ast.AST,
            constants: Mapping[str, str]) -> set[str]:
        fields: set[str] = set()

        def literal_key(node: ast.AST) -> str | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.Name):
                value = constants.get(node.id)
                return value if isinstance(value, str) else None
            return None

        def is_consumer_name(node: ast.AST) -> bool:
            return isinstance(node, ast.Name) and node.id in cls._OVERRIDE_CONSUMER_NAMES

        def is_campaign_override_call(node: ast.AST) -> bool:
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == '_campaign_overrides'
            )

        def is_consumer_node(node: ast.AST) -> bool:
            return is_consumer_name(node) or is_campaign_override_call(node)

        def collect_key(node: ast.AST) -> None:
            key = literal_key(node)
            if key:
                fields.add(key)

        class Visitor(ast.NodeVisitor):
            def visit_Call(self, node: ast.Call) -> None:
                func = node.func
                if (isinstance(func, ast.Attribute)
                        and func.attr in {'get', 'setdefault'}
                        and is_consumer_node(func.value)
                        and node.args):
                    collect_key(node.args[0])
                if (isinstance(func, ast.Name)
                        and func.id == '_first_present'
                        and node.args
                        and is_consumer_node(node.args[0])):
                    for arg in node.args[1:]:
                        collect_key(arg)
                self.generic_visit(node)

            def visit_Subscript(self, node: ast.Subscript) -> None:
                if is_consumer_node(node.value):
                    collect_key(node.slice)
                self.generic_visit(node)

            def visit_Compare(self, node: ast.Compare) -> None:
                for op, comparator in zip(node.ops, node.comparators):
                    if isinstance(op, ast.In):
                        if is_consumer_node(comparator):
                            collect_key(node.left)
                        elif is_consumer_node(node.left):
                            collect_key(comparator)
                self.generic_visit(node)

        Visitor().visit(tree)
        return fields

    @classmethod
    def _canonicalize_runtime_carrier_overrides(
        cls,
        overrides: Mapping[str, Mapping[str, object]],
    ) -> dict[str, dict[str, object]]:
        if not isinstance(overrides, Mapping):
            raise ValueError('runtime_campaign_overrides must be a mapping')
        canonical: dict[str, dict[str, object]] = {}
        for campaign_name, fields in overrides.items():
            if not isinstance(fields, Mapping):
                raise ValueError(
                    f'runtime_campaign_overrides[{campaign_name!r}] '
                    'must be a mapping')
            clean_fields: dict[str, object] = {}
            for field_name, value in fields.items():
                field_key = str(field_name)
                clean_fields[field_key] = (
                    _canonical_carrier_gas_key(value)
                    if field_key == 'carrier_gas'
                    else value
                )
            canonical[str(campaign_name)] = clean_fields
        return canonical

    @classmethod
    def validate_runtime_campaign_overrides(
        cls,
        overrides: Mapping[str, Mapping[str, object]],
    ) -> None:
        canonical = cls._canonicalize_runtime_carrier_overrides(overrides)
        for campaign_name, fields in canonical.items():
            cls._refuse_unknown_override_fields(str(campaign_name), fields)
            cls._validate_runtime_pressure_overrides(campaign_name, fields)

    @classmethod
    def _validate_runtime_pressure_overrides(
        cls,
        campaign_name: str,
        fields: Mapping[str, object],
        *,
        effective_p_total_mbar: object | None = None,
    ) -> None:
        # The 5–15 mbar band belongs to recipe search bounds, not runtime physics.
        for field_name in ('p_total_mbar', 'pO2_mbar'):
            if field_name not in fields:
                continue
            raw_value = fields[field_name]
            path = f'runtime_campaign_overrides.{campaign_name}.{field_name}'
            reason_prefix = f'runtime_campaign_{field_name}'
            if not is_declared_real_scalar(raw_value):
                raise _runtime_pressure_override_refusal(
                    f'{reason_prefix}_not_numeric', path, 'must be numeric'
                )
            value = float(raw_value)
            if not math.isfinite(value):
                raise _runtime_pressure_override_refusal(
                    f'{reason_prefix}_nonfinite', path, 'must be finite'
                )
            if field_name == 'p_total_mbar' and value <= 0.0:
                raise _runtime_pressure_override_refusal(
                    f'{reason_prefix}_nonpositive', path, 'must be > 0'
                )
            if field_name == 'pO2_mbar' and value < 0.0:
                raise _runtime_pressure_override_refusal(
                    f'{reason_prefix}_negative', path, 'must be >= 0'
                )
        if 'pO2_mbar' not in fields:
            return
        pO2_mbar = float(fields['pO2_mbar'])
        if 'p_total_mbar' in fields:
            p_total_mbar = float(fields['p_total_mbar'])
        elif effective_p_total_mbar is None:
            return
        else:
            total_path = (
                f'runtime_campaign_overrides.{campaign_name}.p_total_mbar'
            )
            if not is_declared_real_scalar(effective_p_total_mbar):
                raise _runtime_pressure_override_refusal(
                    'runtime_campaign_p_total_mbar_not_numeric',
                    total_path,
                    'must be numeric',
                )
            p_total_mbar = float(effective_p_total_mbar)
            if not math.isfinite(p_total_mbar):
                raise _runtime_pressure_override_refusal(
                    'runtime_campaign_p_total_mbar_nonfinite',
                    total_path,
                    'must be finite',
                )
        if partial_pressure_exceeds_total(pO2_mbar, p_total_mbar):
            raise _runtime_pressure_override_refusal(
                'runtime_campaign_pO2_mbar_exceeds_total',
                f'runtime_campaign_overrides.{campaign_name}.pO2_mbar',
                (
                    'must be <= p_total_mbar '
                    f'({p_total_mbar:.12g} mbar); '
                    'oxygen partial pressure cannot exceed total pressure'
                ),
            )

    def runtime_po2_ceiling_mbar(
        self,
        campaign_name: str,
        *,
        live_campaign_name: str | None,
        live_p_total_mbar: object,
    ) -> object:
        """Total a stored pO2 override is refused against.

        The live melt total is the ceiling only for the campaign already
        in force. Session adjust stores a p_total override without
        writing the melt, so that stored total is not the live ceiling.
        A future campaign uses its stored p_total override, then the
        configured total.
        """
        if live_campaign_name == campaign_name:
            return live_p_total_mbar
        stored = self.overrides.get(campaign_name, {})
        if isinstance(stored, Mapping) and 'p_total_mbar' in stored:
            return stored['p_total_mbar']
        phases = self._campaign_phases_for_override_key(campaign_name)
        if not phases:
            return None
        return self._pressure_config_float(
            phases[0],
            'p_total_mbar',
            'p_total_mbar_default',
        )

    @classmethod
    def _refuse_unknown_override_fields(
            cls,
            campaign_name: str,
            fields: Mapping[str, object]) -> None:
        known_fields = cls.known_override_fields(campaign_name)
        if not known_fields:
            known_campaigns = sorted({
                phase.name for phase in CampaignPhase
                if phase not in (CampaignPhase.IDLE, CampaignPhase.COMPLETE)
            } | set(cls._CONFIG_KEY_BY_PHASE.values())
              | set(cls._EXTRA_OVERRIDE_KEY_PHASES))
            raise ValueError(
                f'unknown runtime_campaign_overrides campaign '
                f'{campaign_name!r}; known campaigns: '
                f'{", ".join(known_campaigns)}')
        known = set(known_fields)
        unknown = sorted(str(field) for field in fields if str(field) not in known)
        if unknown:
            raise ValueError(
                f'unknown runtime_campaign_overrides[{campaign_name!r}].'
                f'{unknown[0]}; known overridable fields for '
                f'{campaign_name}: {", ".join(known_fields)}')
        if 'carrier_gas' in fields:
            _canonical_carrier_gas_key(fields['carrier_gas'])

    def _campaign_overrides(self, campaign: CampaignPhase) -> dict:
        merged: dict = {}
        if (
            campaign == CampaignPhase.C2A
            and self._active_post_mg_c2a_overrides
        ):
            merged.update(self._active_post_mg_c2a_overrides)
        if (
            campaign == CampaignPhase.C3_NA
            and self._active_c3_na_scoped_overrides
        ):
            merged.update(self._active_c3_na_scoped_overrides)
        for key in (self._campaign_config_key(campaign), campaign.name):
            ovr = self.overrides.get(key, {})
            if isinstance(ovr, dict):
                self._refuse_unknown_override_fields(key, ovr)
                if 'setpoints' in ovr:
                    merged.setdefault('setpoints', ovr['setpoints'])
                merged.update(ovr)
        return merged

    def record_c0_forecast_adjustment(
        self,
        adjusted_field: str,
        campaign_hour: int,
        *,
        loss_budget_re_evaluated: bool,
    ) -> C0ForecastAdjustmentNotice:
        notice: C0ForecastAdjustmentNotice = {
            "type": "c0_forecast_predates_adjustment",
            "adjusted_fields": [adjusted_field],
            "campaign_hour": int(campaign_hour),
            "loss_budget_re_evaluated": loss_budget_re_evaluated,
        }
        self.c0_forecast_adjustment_notices.append(notice)
        return notice

    def record_c0_remaining_budget_exit(
        self,
        prediction: Mapping[str, object],
        *,
        campaign_hour: int,
        remaining_budget_hr: float,
    ) -> C0RemainingBudgetExit:
        reason = prediction.get("remaining_budget_exit_reason")
        if reason == "no_candidate_fits_remaining_hold":
            shortfall = prediction.get("best_candidate_hold_shortfall_hr")
            shortfall_unit = "hold_hr"
        elif reason == "no_candidate_satisfies_alkali_budget":
            shortfall = prediction.get(
                "best_candidate_alkali_shortfall_fraction"
            )
            shortfall_unit = "Na_plus_K_feed_loss_fraction"
        else:
            reason = "forecast_unavailable"
            shortfall = None
            shortfall_unit = None
        event: C0RemainingBudgetExit = {
            "type": "c0_remaining_budget_exit",
            "reason": reason,
            "campaign_hour": int(campaign_hour),
            "remaining_budget_hr": float(remaining_budget_hr),
            "best_candidate_temperature_C": (
                float(value)
                if (value := prediction.get("best_candidate_temperature_C"))
                is not None
                else None
            ),
            "best_candidate_required_hold_hr": (
                float(value)
                if (value := prediction.get("best_candidate_required_hold_hr"))
                is not None
                else None
            ),
            "best_candidate_shortfall": (
                float(shortfall) if shortfall is not None else None
            ),
            "best_candidate_shortfall_unit": shortfall_unit,
        }
        self.c0_remaining_budget_exit = event
        return event

    @staticmethod
    def _float(value, default: float) -> float:
        if value is None:
            return default
        try:
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise TypeError
            return float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'Invalid numeric campaign setpoint: {value!r}') from exc

    def _required_float(self, value, label: str) -> float:
        if value is None:
            raise ValueError(f'Missing numeric campaign setpoint: {label}')
        return self._float(value, 0.0)

    def _required_campaign_config_float(
            self,
            campaign: CampaignPhase,
            key: str,
    ) -> float:
        config = self._campaign_config(campaign)
        label = f'{self._campaign_config_key(campaign)}.{key}'
        value = config.get(key)
        if value is None:
            raise CampaignSetpointMissingRefusal({
                'campaign': campaign.name,
                'setpoint': label,
                'detail': f'Missing required campaign setpoint: {label}',
            })
        return self._required_float(value, label)

    def _campaign_rate_band_midpoint(
        self,
        campaign: CampaignPhase,
        band_key: str,
    ) -> float:
        campaign_key = self._campaign_config_key(campaign)
        label = f'{campaign_key}.dT_dt_C_per_hr.{band_key}'
        rate_bands = self._campaign_config(campaign).get('dT_dt_C_per_hr')
        if not isinstance(rate_bands, Mapping):
            raise ValueError(
                f'Missing campaign rate bands: {campaign_key}.dT_dt_C_per_hr'
            )
        band = rate_bands.get(band_key)
        if (
            not isinstance(band, (list, tuple))
            or len(band) != 2
        ):
            raise MalformedRecipeError(
                f'Malformed campaign rate band {label}: expected [low, high]'
            )
        low = self._required_float(band[0], f'{label}[0]')
        high = self._required_float(band[1], f'{label}[1]')
        if not math.isfinite(low) or not math.isfinite(high):
            raise MalformedRecipeError(
                f'Malformed campaign rate band {label}: non-finite'
            )
        return (low + high) / 2.0

    def _configured_temperature_ramp(
        self,
        campaign: CampaignPhase,
    ) -> tuple[float, float]:
        campaign_key = self._campaign_config_key(campaign)
        cfg = self._campaign_config(campaign)
        temperature_range = cfg.get('temp_range_C')
        if (
            not isinstance(temperature_range, (list, tuple))
            or len(temperature_range) != 2
        ):
            raise MalformedRecipeError(
                f'Malformed campaign temperature range: '
                f'{campaign_key}.temp_range_C'
            )
        low = self._required_float(
            temperature_range[0], f'{campaign_key}.temp_range_C[0]'
        )
        high = self._required_float(
            temperature_range[1], f'{campaign_key}.temp_range_C[1]'
        )
        ramp = self._required_float(
            cfg.get('dT_dt_C_per_hr'),
            f'{campaign_key}.dT_dt_C_per_hr',
        )
        if (
            not math.isfinite(low)
            or not math.isfinite(high)
            or not math.isfinite(ramp)
            or low > high
            or ramp <= 0.0
        ):
            raise ValueError(
                f'Invalid campaign thermal configuration: {campaign_key}'
            )
        return high, ramp

    def _scalar_config_float(self,
                             config: Mapping[str, object],
                             key: str) -> float | None:
        if key not in config:
            return None
        value = config.get(key)
        if value is None or isinstance(value, (list, tuple, Mapping)):
            return None
        return self._float(value, 0.0)

    def o2_bubbler_controls(self, campaign: CampaignPhase) -> dict[str, object]:
        cfg = self._campaign_config(campaign)
        ovr = self._campaign_overrides(campaign)
        return {
            'o2_bubbler_kg_per_hr': ovr.get(
                'o2_bubbler_kg_per_hr',
                cfg.get('o2_bubbler_kg_per_hr'),
            ),
            'o2_bubbler_eta_absorb_default': ovr.get(
                'o2_bubbler_eta_absorb_default',
                self.setpoints.get(
                    'o2_bubbler_eta_absorb_default',
                    cfg.get('o2_bubbler_eta_absorb_default'),
                ),
            ),
            'o2_bubbler_target_fO2_log': ovr.get(
                'o2_bubbler_target_fO2_log',
                self.setpoints.get(
                    'o2_bubbler_target_fO2_log',
                    cfg.get('o2_bubbler_target_fO2_log'),
                ),
            ),
        }

    def _pressure_config_float(
            self,
            campaign: CampaignPhase,
            scalar_key: str,
            default_key: str,
    ) -> float:
        config = self._campaign_config(campaign)
        scalar_value = self._scalar_config_float(config, scalar_key)
        if scalar_value is not None:
            return scalar_value
        return self._required_campaign_config_float(campaign, default_key)

    def _configured_max_hold_hr(self,
                                campaign: CampaignPhase,
                                *path: str) -> float:
        value = self._campaign_config(campaign).get('max_hold_hr')
        label = f"{self._campaign_config_key(campaign)}.max_hold_hr"
        for key in path:
            label = f"{label}.{key}"
            if not isinstance(value, Mapping) or key not in value:
                raise ValueError(f'Missing campaign max_hold_hr setpoint: {label}')
            value = value[key]
        return self._required_float(value, label)

    def _max_hold_hr(self, campaign: CampaignPhase, *path: str) -> float:
        if not path:
            ovr = self._campaign_overrides(campaign)
            if 'max_hours' in ovr:
                max_hours = self._float(ovr.get('max_hours'), 0.0)
                if max_hours <= 0.0:
                    return self._configured_max_hold_hr(campaign, *path)
                return max_hours
            if 'hold_time_h' in ovr:
                return self._float(ovr.get('hold_time_h'), 0.0)
            if 'duration_h' in ovr:
                return self._float(ovr.get('duration_h'), 0.0)
        return self._configured_max_hold_hr(campaign, *path)

    def _c6_target_acquisition_limit(self) -> tuple[float, str]:
        ovr = self._campaign_overrides(CampaignPhase.C6)
        if 'max_hours' in ovr:
            max_hours = self._float(ovr.get('max_hours'), 0.0)
            if not math.isfinite(max_hours):
                raise ValueError('C6.max_hours must be finite')
            if max_hours > 0.0:
                return max_hours, 'operator_override:C6.max_hours'
        value = self._campaign_config(CampaignPhase.C6).get(
            'max_target_acquisition_hr'
        )
        limit = self._required_float(
            value,
            'C6.max_target_acquisition_hr',
        )
        if not math.isfinite(limit) or limit <= 0.0:
            raise ValueError(
                'C6.max_target_acquisition_hr must be finite and positive'
            )
        return limit, 'setpoint:C6.max_target_acquisition_hr'

    def _c4_temperature_window(self) -> tuple[float, float]:
        value = self._campaign_config(CampaignPhase.C4).get('temp_range_C')
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError('C4.temp_range_C must contain exactly two values')
        low_C = self._required_float(value[0], 'C4.temp_range_C[0]')
        high_C = self._required_float(value[1], 'C4.temp_range_C[1]')
        if (
            not math.isfinite(low_C)
            or not math.isfinite(high_C)
            or low_C >= high_C
        ):
            raise ValueError('C4.temp_range_C must be finite and increasing')
        return low_C, high_C

    def _c4_target_acquisition_limit(self) -> tuple[float, str]:
        value = self._campaign_config(CampaignPhase.C4).get(
            'max_target_acquisition_hr'
        )
        limit = self._required_float(value, 'C4.max_target_acquisition_hr')
        if not math.isfinite(limit) or limit <= 0.0:
            raise ValueError(
                'C4.max_target_acquisition_hr must be finite and positive'
            )
        return limit, 'setpoint:C4.max_target_acquisition_hr'

    def _c4_process_wall_clock_limit(self) -> tuple[float, str]:
        value = self._campaign_config(CampaignPhase.C4).get(
            'max_process_wall_clock_hr'
        )
        limit = self._required_float(value, 'C4.max_process_wall_clock_hr')
        if not math.isfinite(limit) or limit <= 0.0:
            raise ValueError(
                'C4.max_process_wall_clock_hr must be finite and positive'
            )
        return limit, 'setpoint:C4.max_process_wall_clock_hr'

    @staticmethod
    def _c4_snapshot_was_transport_hold(snapshot: object) -> bool:
        """True when Loop-3/4 fully zeroed a wanted preheat ramp this hour.

        Premise: ``max_target_acquisition_hr`` budgets reaching
        ``temp_range_C[0]`` at the campaign's nominal ramp (setpoint comment:
        ~42 h from 1160 C at 10 C/h plus margin). Hours where the plant
        wanted to ramp (``nominal_ramp_rate_C_hr > 0``) but transport
        saturation forced ``actual_ramp_rate_C_hr == 0`` with a recorded
        throttle reason are isothermal holdup-drain holds, not preheat
        opportunity.

        Algebra: transport-hold ⇔ nominal>0 ∧ actual≤0 ∧ throttle_reason≠''.
        Unitless rates in C/hr; reason is a non-empty diagnostic string.
        Sanity/limit: snapshots that never set ramp fields (unit tests,
        default 0/0/'') are NOT holds, so opportunity collapses to wall
        campaign hours when throttle telemetry is absent.
        """
        nominal = float(
            getattr(snapshot, 'nominal_ramp_rate_C_hr', 0.0) or 0.0
        )
        actual = float(
            getattr(snapshot, 'actual_ramp_rate_C_hr', 0.0) or 0.0
        )
        reason = str(getattr(snapshot, 'throttle_reason', '') or '')
        return nominal > 0.0 and actual <= 0.0 and bool(reason)

    @staticmethod
    def _c4_current_is_transport_hold(
        transport_state: Mapping[str, object] | None,
    ) -> bool:
        """True when this hour's applied ramp was fully transport-zeroed.

        Uses the live ramp telemetry stamped into ``transport_state`` by
        core._check_campaign_endpoint (nominal/actual/throttle_reason for the
        ramp already applied this hour) — production always stamps all three
        keys (core.py transport_state assembly). Absent telemetry is NOT a
        hold (wall-clock semantics), same predicate as the snapshot form.
        A sat-only fallback was deleted per the 2026-08-07 dual C4 review
        P3a/P3b: it never fired in production, no test pinned it, and it
        classified holds on weaker evidence (no throttle_reason) with a
        fail-slow non-finite branch.
        """
        if transport_state is None:
            return False
        nominal = float(
            transport_state.get('nominal_ramp_rate_C_hr', 0.0) or 0.0
        )
        actual = float(
            transport_state.get('actual_ramp_rate_C_hr', 0.0) or 0.0
        )
        reason = str(transport_state.get('throttle_reason', '') or '')
        return nominal > 0.0 and actual <= 0.0 and bool(reason)

    def _c4_acquisition_opportunity_steps(
        self,
        *,
        completed_campaign_steps: int,
        c4_snapshots: list,
        transport_state: Mapping[str, object] | None,
        current_acquired: bool,
    ) -> int:
        """Count C4 process steps that count against the acquisition budget.

        Derivation (b-147 Mg Pref_GF landing, 2026-08-07):
        - Pref_GF is ~0.54–0.59 dex above demoted TE Pref_GR on the gas
          domain, so C3_NA evaporates more Mg into process.overhead_gas
          (measured CI path: ~19 kg → ~51 kg rate-hour sum; ~17 kg holdup
          remains at C4 entry).
        - C4 controlled-O2 pipe capacity at p_total=0.2 mbar is ~0.35 kg/hr
          with binding controlled_o2_no_equipment; demand≈holdup/dt saturates
          transport at tens of × capacity and zeros ΔT/dt for ~50–75 h.
        - Wall-clock acquisition then refuses at 60 h while T is still the
          C3 carry-in (~1150 C), never giving the 42 h nominal preheat.
        - Opportunity hours exclude fully transport-throttled isothermal
          holds so the 60 h budget is preheat opportunity, not holdup drain.
        Sanity: with no throttle telemetry / no holds, equals
        completed campaign steps. Each eligible interval is one process step;
        callers convert the count to hours only for diagnostics. At dt_h == 1
        this is the original one-hour-per-snapshot budget exactly.
        """
        if not c4_snapshots:
            # No prior telemetry: preserve wall-clock semantics (unit tests
            # and the first C4 tick before any snapshot is recorded).
            if current_acquired or not self._c4_current_is_transport_hold(
                transport_state
            ):
                return int(completed_campaign_steps)
            # Fully throttled first step(s) with empty history: no opportunity
            # yet. completed_campaign_hour still advances wall clock elsewhere.
            return 0

        prior_opportunity_steps = sum(
            1
            for snapshot in c4_snapshots
            if not self._c4_snapshot_was_transport_hold(snapshot)
        )
        current_counts = current_acquired or not self._c4_current_is_transport_hold(
            transport_state
        )
        return prior_opportunity_steps + int(current_counts)

    def _c4_acquisition_opportunity_hr(
        self,
        *,
        completed_campaign_hour: float,
        c4_snapshots: list,
        transport_state: Mapping[str, object] | None,
        current_acquired: bool,
    ) -> float:
        """Expose opportunity time for existing diagnostics and test callers."""

        opportunity_steps = self._c4_acquisition_opportunity_steps(
            completed_campaign_steps=(
                self._process_step_count_at_hour(completed_campaign_hour)
            ),
            c4_snapshots=c4_snapshots,
            transport_state=transport_state,
            current_acquired=current_acquired,
        )
        return self._process_time_at_step(opportunity_steps)

    @staticmethod
    def c6_at_hold_target(
        hold_target_C: object,
        temperature_C: object,
    ) -> bool:
        """Whether a finite C6 hold pair is within 0.1 C.

        ``hold_target_C is None`` returns False (no target to acquire).
        A provided target or temperature that is not convertible to a
        finite real raises ``CampaignHoldTargetRefusal``. Finite pairs
        use ``abs(target - temperature) < 0.1``.
        """
        if hold_target_C is None:
            return False
        try:
            target = float(hold_target_C)
            temperature = float(temperature_C)
        except (TypeError, ValueError) as exc:
            raise CampaignHoldTargetRefusal({
                'hold_target_C': hold_target_C,
                'temperature_C': temperature_C,
                'detail': (
                    'C6 hold target and melt temperature must be '
                    'numeric and finite'
                ),
            }) from exc
        if not math.isfinite(target) or not math.isfinite(temperature):
            raise CampaignHoldTargetRefusal({
                'hold_target_C': target,
                'temperature_C': temperature,
                'detail': 'C6 hold target and melt temperature must be finite',
            })
        return abs(target - temperature) < 0.1

    def _configured_endpoint(self,
                             campaign: CampaignPhase,
                             key: str) -> Mapping:
        value = self._campaign_config(campaign).get(key, {})
        if not isinstance(value, Mapping):
            label = f"{self._campaign_config_key(campaign)}.{key}"
            raise ValueError(f'Invalid campaign endpoint setpoint: {label}')
        return value

    def _endpoint_float(self,
                        campaign: CampaignPhase,
                        endpoint: Mapping,
                        key: str) -> float:
        label = f"{self._campaign_config_key(campaign)}.{key}"
        return self._required_float(endpoint.get(key), label)

    def _process_step_count_at_hour(self, process_hour: float) -> int:
        """Recover the grid step from process time without summing floats.

        Core records campaign time as ``step_index * dt_h``. Dividing by
        ``dt_h`` and rounding removes the representation error from steps
        such as 1200 s (1/3 h); for ``dt_h == 1`` this returns the original
        integer hour count.
        """

        return max(0, int(round(float(process_hour) / self._process_dt_h)))

    def _process_time_at_step(self, step_index: int) -> float:
        """Convert an integer process-step index to elapsed process hours."""

        if self._process_dt_h == 1.0:
            return float(step_index)
        return int(step_index) * self._process_dt_h

    def _completed_process_step_count(self, melt: MeltState) -> int:
        """Count the current interval without adding its dt to a float clock."""

        return self._process_step_count_at_hour(melt.campaign_hour) + 1

    def _process_step_limit(self, duration_h: float) -> int:
        """Return the first step count whose process time reaches a duration.

        The clock counts process steps of dt_h hours, so duration D h first
        qualifies at n = ceil(D / dt_h). At dt_h == 1 this is exactly the old
        hourly comparison n >= D, including limits just above an integer. For
        sub-hour dt, a boundary within 1e-9 h of a grid point is treated as
        that point; otherwise use the first step beyond D. This owns all
        campaign duration-to-step conversions and avoids accumulating dt_h
        floats (notably for 1200 s steps).
        """

        return self._process_step_limit_with_rounding(duration_h)[0]

    def _process_step_limit_with_rounding(
        self,
        duration_h: float,
    ) -> tuple[int, bool]:
        """Convert one duration to steps and report whether it rounds up."""

        duration = float(duration_h)
        if duration <= 0.0:
            return 0, False
        if self._process_dt_h == 1.0:
            steps = max(1, int(math.ceil(duration)))
            return steps, not duration.is_integer()
        step_ratio = duration / float(self._process_dt_h)
        tolerance_in_steps = (
            CAMPAIGN_CLOCK_TOLERANCE_HR / float(self._process_dt_h)
        )
        if math.isclose(
            step_ratio,
            round(step_ratio),
            rel_tol=0.0,
            abs_tol=tolerance_in_steps,
        ):
            return max(1, int(round(step_ratio))), False
        return max(1, int(math.ceil(step_ratio - tolerance_in_steps))), True

    def _c2a_staged_stage_duration_h(self, stage: Mapping) -> int:
        """Apply C2A's legacy max(1, int(duration_h)) policy in one place."""

        return max(1, int(self._float(stage.get('duration_h'), 1.0)))

    def _c2a_staged_stage_plan(
        self,
        stages: list | None = None,
    ) -> list[tuple[dict, int, int, bool]]:
        """Return each enabled C2A stage's hours, steps, and rounding state."""

        selected_stages = (
            self._c2a_staged_enabled_stages() if stages is None else stages
        )
        plan = []
        for idx, stage in enumerate(selected_stages):
            if not isinstance(stage, dict):
                raise ValueError(f'C2A_staged.stages[{idx}] must be a mapping')
            duration_h = self._c2a_staged_stage_duration_h(stage)
            duration_steps, rounded_up = self._process_step_limit_with_rounding(
                float(duration_h)
            )
            plan.append((
                stage,
                duration_h,
                duration_steps,
                rounded_up,
            ))
        return plan

    def _c2a_staged_total_duration_steps(
        self,
        stage_plan: list[tuple[dict, int, int, bool]] | None = None,
    ) -> int:
        if stage_plan is None:
            stage_plan = self._c2a_staged_stage_plan()
        return sum(
            steps
            for _stage, _duration_h, steps, _rounded in stage_plan
        )

    @staticmethod
    def _c2a_staged_total_duration_hours(
        stage_plan: list[tuple[dict, int, int, bool]],
    ) -> int:
        return sum(
            duration_h
            for _stage, duration_h, _steps, _rounded in stage_plan
        )

    def _c2a_staged_winning_cap_steps(
        self,
        stage_plan: list[tuple[dict, int, int, bool]],
        max_hours: float,
        *,
        cap_steps: int | None = None,
    ) -> int | None:
        """Return an operator cap that wins over the staged schedule."""

        configured_hours = self._c2a_staged_total_duration_hours(stage_plan)
        # At hourly dt, an equal max_hours cap keeps its historical stop
        # precedence. On subhour grids, per-stage rounding may extend the
        # derived schedule, which remains authoritative at an equal duration.
        if max_hours < configured_hours or (
            self._process_dt_h == 1.0 and max_hours == configured_hours
        ):
            return (
                cap_steps
                if cap_steps is not None
                else self._process_step_limit(max_hours)
            )
        return None

    def _c2a_staged_rounded_duration_flag(
        self,
        stage_plan: list[tuple[dict, int, int, bool]],
        actual_steps: int,
    ) -> dict[str, object] | None:
        # The configured C2A clock first applies max(1, int(duration_h)) per
        # stage. Its actual limit is the sum of those stage step limits, each
        # counting process time in hours; at dt_h == 1 each duration is an
        # integer number of steps, so configured_h and actual_h are identical.
        configured_h = self._c2a_staged_total_duration_hours(stage_plan)
        # Each completed process step contributes dt_h hours, so use the
        # endpoint's integer step count: steps * (hours / step). This also
        # gives zero for no executed steps and preserves one hour per step.
        actual_h = self._process_time_at_step(actual_steps)
        if not any(
            rounded for _stage, _duration_h, _steps, rounded in stage_plan
        ):
            return None
        return {
            'type': 'campaign_duration_rounded_up_to_step_grid',
            'configured_h': float(configured_h),
            'actual_h': float(actual_h),
        }

    def _c2a_staged_cap_truncation_flag(
        self,
        stage_plan: list[tuple[dict, int, int, bool]],
        cap_steps: int,
        active_stage: Mapping,
    ) -> dict[str, object] | None:
        total_steps = self._c2a_staged_total_duration_steps(stage_plan)
        if cap_steps >= total_steps:
            return None

        # Premise: each omitted step removes dt_h process hours. Algebra:
        # (derived_steps - cap_steps) * dt_h. The step-to-hours helper owns
        # that conversion, so the hourly case remains one hour per lost step.
        hours_lost = self._process_time_at_step(total_steps - cap_steps)
        return {
            'type': 'staged_duration_truncated_by_campaign_cap',
            'stage_name': self._c2a_staged_stage_label(active_stage),
            'hours_lost': float(hours_lost),
        }

    def _configured_staged_max_hold_hr(
        self,
        campaign: CampaignPhase,
        *,
        stage_plan: list[tuple[dict, int, int, bool]] | None = None,
    ) -> float:
        max_hold_hr = self._configured_max_hold_hr(campaign)
        # The clamp is the sum of the legacy stage-duration limits in hours,
        # each at least one hour. At dt_h == 1 each stage still spans the same
        # whole-hour steps; subhour endpoint rounding is applied per stage.
        if stage_plan is None:
            stages = self._c2a_staged_enabled_stages()
            stage_plan = self._c2a_staged_stage_plan(stages)
        total_hours = self._c2a_staged_total_duration_hours(stage_plan)
        if max_hold_hr != total_hours:
            key = self._campaign_config_key(campaign)
            adjustment = {
                'severity': 'info',
                'code': 'c2a_staged_max_hold_recomputed',
                'field': f'{key}.max_hold_hr',
                'requested_max_hold_hr': float(max_hold_hr),
                'applied_max_hold_hr': int(total_hours),
                'derivation': 'sum(max(1, int(stage.duration_h)))',
            }
            self.last_c2a_staged_max_hold_adjustment = adjustment
            if isinstance(self.last_c2a_staged_gas_control, dict):
                self.last_c2a_staged_gas_control['max_hold_adjustment'] = dict(
                    adjustment
                )
            return float(total_hours)
        self.last_c2a_staged_max_hold_adjustment = None
        if isinstance(self.last_c2a_staged_gas_control, dict):
            self.last_c2a_staged_gas_control.pop('max_hold_adjustment', None)
        return max_hold_hr

    def _c2a_staged_depletion_flux_decay_fraction(self) -> float:
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        ovr = self._campaign_overrides(CampaignPhase.C2A_STAGED)
        raw = ovr.get(
            'depletion_flux_decay_fraction',
            cfg.get('depletion_flux_decay_fraction', 0.0),
        )
        if raw is None:
            return 0.0
        try:
            if not is_declared_real_scalar(raw, allow_numeric_str=True):
                raise TypeError
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                'C2A_staged.depletion_flux_decay_fraction must be numeric'
            ) from exc
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                'C2A_staged.depletion_flux_decay_fraction must be finite and non-negative'
            )
        if value <= 0.0:
            return 0.0
        return max(value, C2A_STAGED_DEPLETION_FLUX_DECAY_FRACTION_FLOOR)

    def _c2a_staged_stage_depletion_log_slope_epsilon_per_hr(
        self,
        stage: Mapping,
    ) -> float:
        raw = stage.get(C2A_STAGED_DEPLETION_LOG_SLOPE_FIELD, 0.0)
        if raw is None:
            return 0.0
        try:
            if not is_declared_real_scalar(raw, allow_numeric_str=True):
                raise TypeError
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                'C2A_staged stage depletion_log_slope_epsilon_per_hr must be numeric'
            ) from exc
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                'C2A_staged stage depletion_log_slope_epsilon_per_hr must be finite and non-negative'
            )
        if value <= 0.0:
            return 0.0
        return max(value, C2A_STAGED_DEPLETION_LOG_SLOPE_EPSILON_FLOOR_PER_HR)

    def _c2a_staged_has_log_slope_depletion(self, stages: list[dict]) -> bool:
        return any(
            self._c2a_staged_stage_depletion_log_slope_epsilon_per_hr(stage) > 0.0
            for stage in stages
            if isinstance(stage, Mapping)
        )

    def _c2a_staged_enabled_stages(self) -> list[dict]:
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        stages = cfg.get('stages')
        if not isinstance(stages, list) or not stages:
            raise ValueError('C2A_staged.stages must be a non-empty list')
        declared_stages: list[dict] = []
        stages_by_name: dict[str, dict] = {}
        names: list[str] = []
        for idx, stage in enumerate(stages):
            if not isinstance(stage, dict):
                raise ValueError(f'C2A_staged.stages[{idx}] must be a mapping')
            name = stage.get('name')
            if not isinstance(name, str):
                raise ValueError(f'C2A_staged.stages[{idx}].name must be a string')
            declared_stages.append(stage)
            names.append(name)
            stages_by_name[name] = stage
        order_value = cfg.get('order')
        if order_value is None:
            return declared_stages
        validate_c2a_staged_stage_order(names)
        order = c2a_staged_stage_order(order_value)
        return [stages_by_name[name] for name in order]

    def _c2a_staged_current_stage(self) -> dict | None:
        stages = self._c2a_staged_enabled_stages()
        idx = min(max(0, int(self._c2a_staged_stage_idx)), len(stages) - 1)
        self._c2a_staged_stage_idx = idx
        return stages[idx]

    def _c2a_stage_target_and_ramp(self, stage: Mapping) -> tuple[float, float]:
        stage_name = stage.get('name')
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        if stage_name == 'fe_hot_hold':
            ovr = self._campaign_overrides(CampaignPhase.C2A_STAGED)
            target = self._float(
                ovr.get('hold_temp_C'),
                self._required_float(
                    cfg.get('default_hold_T_C'),
                    'C2A_staged.default_hold_T_C',
                ),
            )
        else:
            target = self._required_float(
                stage.get('target_C'),
                f"C2A_staged.stages.{stage_name}.target_C",
            )
        ramp = self._required_float(
            stage.get('ramp_rate_C_per_hr'),
            f"C2A_staged.stages.{stage_name}.ramp_rate_C_per_hr",
        )
        return (target, ramp)

    def _c2a_staged_c3_na_scoped_overrides(self) -> dict:
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        na_stage = cfg.get('na_shuttle_stage', {})
        if not isinstance(na_stage, dict):
            na_stage = cfg.get('k_shuttle_stage', {})
        if not isinstance(na_stage, dict):
            return {}
        target = self._float(na_stage.get('target_C'), 1150.0)
        return {
            'inject_target_C': target,
            'bakeout_target_C': target,
            'ramp_rate': self._float(na_stage.get('ramp_rate_C_per_hr'), 600.0),
            'staged_duration_h': self._float(na_stage.get('duration_h'), 3.0),
        }

    def _c2a_staged_stage_by_hour(
        self,
        campaign_hour: float,
        stages: list,
        stage_plan: list[tuple[dict, int, int, bool]] | None = None,
    ) -> dict | None:
        if not isinstance(stages, list) or not stages:
            return None
        # Stage durations are process-hour limits. Compare integer step counts
        # so 1/3 h steps do not move a boundary by a floating-point ulp. A
        # one-hour step gives the old integer campaign_hour and identical
        # stage transitions.
        step = self._process_step_count_at_hour(campaign_hour)
        elapsed_steps = 0
        selected = stages[-1]
        if stage_plan is None:
            stage_plan = self._c2a_staged_stage_plan(stages)
        for stage, _duration_h, duration_steps, _rounded in stage_plan:
            if step < elapsed_steps + duration_steps:
                selected = stage
                break
            elapsed_steps += duration_steps
        return selected if isinstance(selected, dict) else None

    def _c2a_staged_active_stage(
        self,
        campaign_hour: float,
        stages: list[dict] | None = None,
        stage_plan: list[tuple[dict, int, int, bool]] | None = None,
        *,
        at_step_end: bool = False,
    ) -> dict | None:
        if stages is None:
            stages = self._c2a_staged_enabled_stages()
        if (
            self._c2a_staged_depletion_flux_decay_fraction() <= 0.0
            and not self._c2a_staged_has_log_slope_depletion(stages)
        ):
            if at_step_end:
                # At cap evaluation, campaign_hour names the last interval's
                # start. Advance its integer step index once to select the
                # stage that first loses time; at hourly dt this is +1 h.
                step = self._process_step_count_at_hour(campaign_hour) + 1
                campaign_hour = self._process_time_at_step(step)
            return self._c2a_staged_stage_by_hour(
                campaign_hour,
                stages,
                stage_plan,
            )
        idx = min(max(0, int(self._c2a_staged_stage_idx)), len(stages) - 1)
        if at_step_end:
            if stage_plan is None:
                stage_plan = self._c2a_staged_stage_plan(stages)
            stage_elapsed_steps = self._c2a_staged_stage_elapsed_steps(
                campaign_hour
            )
            if stage_elapsed_steps >= stage_plan[idx][2]:
                idx = min(idx + 1, len(stages) - 1)
        return stages[idx]

    def _c2a_staged_stage_elapsed_steps(self, campaign_hour: float) -> int:
        """Count this interval within the runtime-active C2A stage."""

        # Completed-in-stage steps are (current start index - stage start
        # index + current interval). Both counts are unitless step indices.
        return (
            self._process_step_count_at_hour(campaign_hour)
            - self._process_step_count_at_hour(
                self._c2a_staged_stage_start_hour
            )
            + 1
        )

    @staticmethod
    def _c2a_staged_stage_label(stage: Mapping) -> str:
        name = stage.get('name')
        return str(name) if isinstance(name, str) and name else '<unnamed>'

    def _c2a_staged_stage_float(
            self,
            stage: Mapping,
            key: str,
            default: float) -> tuple[float, bool]:
        present = key in stage and stage.get(key) is not None
        value = self._float(stage.get(key), default) if present else float(default)
        if not math.isfinite(value):
            label = self._c2a_staged_stage_label(stage)
            raise ValueError(f'C2A_staged.stages.{label}.{key} must be finite')
        return value, present

    def _c2a_staged_stage_gas_control(
            self,
            stage: Mapping,
            *,
            current_total_mbar: float | None = None,
    ) -> tuple[Atmosphere, dict[str, object]]:
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        stage_name = self._c2a_staged_stage_label(stage)
        raw_mode = stage.get('gas_cover_mode', cfg.get(
            'gas_cover_mode',
            C2A_STAGED_GAS_COVER_PN2_SWEEP,
        ))
        mode = str(raw_mode or C2A_STAGED_GAS_COVER_PN2_SWEEP).strip()
        if mode not in C2A_STAGED_GAS_COVER_MODES:
            raise ValueError(
                f'C2A_staged.stages.{stage_name}.gas_cover_mode '
                f'unknown gas cover mode: {raw_mode!r}'
            )

        default_pO2 = self._pressure_config_float(
            CampaignPhase.C2A_STAGED, 'pO2_mbar', 'pO2_mbar_default')
        if current_total_mbar is not None:
            default_total = float(current_total_mbar)
        else:
            override_total = self._campaign_overrides(
                CampaignPhase.C2A_STAGED
            ).get('p_total_mbar')
            default_total = (
                float(override_total)
                if override_total is not None
                else self._pressure_config_float(
                    CampaignPhase.C2A_STAGED,
                    'p_total_mbar',
                    'p_total_mbar_default',
                )
            )
        pO2_mbar, pO2_present = self._c2a_staged_stage_float(
            stage, 'pO2_mbar', default_pO2)
        p_total_mbar, p_total_present = self._c2a_staged_stage_float(
            stage, 'p_total_mbar', default_total)
        if pO2_mbar < 0.0:
            raise ValueError(
                f'C2A_staged.stages.{stage_name}.pO2_mbar '
                'must be finite and non-negative'
            )
        if p_total_mbar < 0.0:
            raise ValueError(
                f'C2A_staged.stages.{stage_name}.p_total_mbar '
                'must be finite and non-negative'
            )
        band_action = ''
        band_notice: dict[str, object] | None = None
        requested_p_total_mbar = p_total_mbar
        if mode == C2A_STAGED_GAS_COVER_PO2_HOLD:
            if (not pO2_present) or pO2_mbar <= 0.0:
                raise ValueError(
                    f'C2A_staged.stages.{stage_name}.pO2_mbar '
                    'must be positive for gas_cover_mode=po2_hold'
                )
            if not p_total_present and p_total_mbar < pO2_mbar:
                p_total_mbar = pO2_mbar
            if p_total_mbar + 1.0e-12 < pO2_mbar:
                raise ValueError(
                    f'C2A_staged.stages.{stage_name}.p_total_mbar '
                    'must be >= pO2_mbar'
                )
            atmosphere = Atmosphere.CONTROLLED_O2
            pN2_mbar = max(0.0, p_total_mbar - pO2_mbar)
        else:
            pN2_mbar = p_total_mbar - pO2_mbar
            if (
                    not math.isfinite(C2A_STAGED_PN2_SWEEP_MIN_MBAR)
                    or not math.isfinite(C2A_STAGED_PN2_SWEEP_MAX_MBAR)
                    or C2A_STAGED_PN2_SWEEP_MIN_MBAR <= 0.0
                    or C2A_STAGED_PN2_SWEEP_MAX_MBAR
                    < C2A_STAGED_PN2_SWEEP_MIN_MBAR
            ):
                # SC-67 boundary: an EMPTY/INVALID feasible band is the one
                # case where refusal (not adjustment) is correct — there is
                # nothing to recompute toward. Typed so the runner failure
                # envelope (run_executor) reports it structurally.
                raise CampaignPressureSetpointRefusal({
                    'status': 'refused',
                    'reason': C2A_STAGED_PN2_BAND_REFUSAL_REASON,
                    'stage_name': stage_name,
                    'gas_cover_mode': mode,
                    'detail': 'pN2 sweep operating band is empty or invalid',
                    'allowed_pN2_mbar': [
                        C2A_STAGED_PN2_SWEEP_MIN_MBAR,
                        C2A_STAGED_PN2_SWEEP_MAX_MBAR,
                    ],
                })
            if pN2_mbar < 0.0:
                raise CampaignStagedPressurePairRefusal({
                    'status': 'refused',
                    'reason': (
                        C2A_STAGED_PRESSURE_PARTIAL_EXCEEDS_TOTAL_REASON
                    ),
                    'stage_name': stage_name,
                    'gas_cover_mode': mode,
                    'detail': (
                        'p_total_mbar must be greater than or equal to '
                        'pO2_mbar for a pN2 sweep'
                    ),
                    'p_total_mbar': float(p_total_mbar),
                    'pO2_mbar': float(pO2_mbar),
                })
            if (
                pN2_mbar < C2A_STAGED_PN2_SWEEP_MIN_MBAR
                or pN2_mbar > C2A_STAGED_PN2_SWEEP_MAX_MBAR
            ):
                band_action = 'honored_outside_band'
                band_notice = {
                    'type': 'c2a_staged_pn2_outside_engineering_band',
                    'reason': 'requested_pN2_outside_engineering_band',
                    'authority_level': 'extrapolated',
                    'requested_p_total_mbar': float(
                        requested_p_total_mbar),
                    'requested_pN2_mbar': float(pN2_mbar),
                    'certified_band': {
                        'pN2_mbar': [
                            float(C2A_STAGED_PN2_SWEEP_MIN_MBAR),
                            float(C2A_STAGED_PN2_SWEEP_MAX_MBAR),
                        ],
                    },
                }
            atmosphere = Atmosphere.PN2_SWEEP

        diagnostic = {
            'stage_name': stage_name,
            'gas_cover_mode': mode,
            'atmosphere': atmosphere.name,
            'pO2_mbar': float(pO2_mbar),
            'p_total_mbar': float(p_total_mbar),
            'pN2_mbar': float(pN2_mbar),
            'requested_p_total_mbar': float(requested_p_total_mbar),
            'pn2_band_action': band_action,
        }
        if band_notice is not None:
            diagnostic['pn2_band_notice'] = band_notice
        adjustment = self.last_c2a_staged_max_hold_adjustment
        if isinstance(adjustment, Mapping):
            diagnostic['max_hold_adjustment'] = dict(adjustment)
        return atmosphere, diagnostic

    def apply_c2a_staged_gas_controls(
            self,
            melt: MeltState,
            campaign: CampaignPhase | None = None) -> None:
        active_campaign = campaign if campaign is not None else melt.campaign
        if active_campaign != CampaignPhase.C2A_STAGED:
            self.last_c2a_staged_gas_control = None
            return
        # A minimal/legacy C2A_staged config may carry no per-stage schedule
        # (e.g. composition-only runs). There is no per-stage gas cover to
        # apply, so no-op and preserve the pre-schedule default gas cover
        # rather than raising during configure_campaign.
        cfg = self._campaign_config(CampaignPhase.C2A_STAGED)
        stages = cfg.get('stages') if isinstance(cfg, Mapping) else None
        if not isinstance(stages, list) or not stages:
            self.last_c2a_staged_gas_control = None
            return
        stage = self._c2a_staged_active_stage(melt.campaign_hour)
        if not isinstance(stage, Mapping):
            raise ValueError('C2A_staged.stages did not select a stage')
        has_lab_schedule = self._lab_schedule(active_campaign) is not None
        atmosphere, diagnostic = self._c2a_staged_stage_gas_control(
            stage,
            current_total_mbar=(
                float(melt.p_total_mbar) if has_lab_schedule else None
            ),
        )
        melt.atmosphere = atmosphere
        melt.pO2_mbar = float(diagnostic['pO2_mbar'])
        melt.p_total_mbar = float(diagnostic['p_total_mbar'])
        pN2_mbar = float(diagnostic['pN2_mbar'])
        if pN2_mbar > 0.0:
            # Kr audit 2026-07-25: hard-coded 'N2' here silently overwrote a
            # configured campaigns.C2A_staged.carrier_gas (e.g. pKr) every
            # hour — accepted at the input gate, discarded downstream. Stamp
            # the CONFIGURED carrier, canonically resolved (raises on an
            # unknown carrier, so a typo fails loudly instead of running
            # mislabelled). Default remains pN2 -> 'N2' (golden-neutral).
            melt.background_gas_species = self._carrier_gas_for_campaign(
                CampaignPhase.C2A_STAGED,
                cfg if isinstance(cfg, Mapping) else {},
                'pN2',
            )
            melt.background_gas_mole_fraction = 1.0
        else:
            melt.background_gas_species = ''
            melt.background_gas_mole_fraction = 0.0
        melt.validate_melt_pressures()
        self.last_c2a_staged_gas_control = diagnostic

    def _c2a_staged_flux_decay_species(self, stage: Mapping) -> tuple[str, ...]:
        endpoint = stage.get('endpoint', {})
        if not isinstance(endpoint, Mapping):
            return ()
        raw = endpoint.get('flux_decay_species', ())
        if raw in (None, ''):
            return ()
        if isinstance(raw, str):
            return (raw,)
        try:
            return tuple(str(species) for species in raw if str(species))
        except TypeError as exc:
            raise ValueError('endpoint.flux_decay_species must be a sequence') from exc

    def _c2a_staged_log_slope_depletion_complete(
            self,
            *,
            species: tuple[str, ...],
            evap_flux: EvaporationFlux,
            epsilon_per_hr: float,
            dt_hr: float = 1.0) -> bool:
        if epsilon_per_hr <= 0.0 or not species:
            self._c2a_staged_last_log_slope_by_species = {}
            return False

        molar_mass_by_species: dict[str, float] = {}
        for species_name in species:
            molar_mass = _species_molar_mass_kg_per_mol(species_name)
            if molar_mass is None or molar_mass <= 0.0:
                raise ValueError(
                    "endpoint.flux_decay_species contains unknown species "
                    f"{species_name!r}"
                )
            molar_mass_by_species[species_name] = molar_mass

        slopes: dict[str, float] = {}
        observed_species: list[str] = []
        for species_name in species:
            current_kg_hr = max(
                0.0,
                self._float(evap_flux.species_kg_hr.get(species_name, 0.0), 0.0),
            )
            molar_mass = molar_mass_by_species[species_name]
            previous = max(
                0.0,
                self._c2a_staged_cumulative_yield_mol_by_species.get(
                    species_name,
                    0.0,
                ),
            )
            delta_mol = current_kg_hr * max(dt_hr, 0.0) / molar_mass
            current = previous + max(0.0, delta_mol)
            self._c2a_staged_cumulative_yield_mol_by_species[species_name] = current
            if current <= C2A_STAGED_DEPLETION_YIELD_FLOOR_MOL:
                continue
            observed_species.append(species_name)
            slopes[species_name] = (
                math.log(
                    (current + C2A_STAGED_DEPLETION_YIELD_FLOOR_MOL)
                    / (previous + C2A_STAGED_DEPLETION_YIELD_FLOOR_MOL)
                )
                / max(dt_hr, 1.0e-12)
            )

        self._c2a_staged_last_log_slope_by_species = slopes
        return bool(observed_species) and all(
            slopes[species_name] <= epsilon_per_hr
            for species_name in observed_species
        )

    # ------------------------------------------------------------------
    # Campaign configuration
    # ------------------------------------------------------------------

    @staticmethod
    def _reset_stage_background_gas(melt: MeltState) -> None:
        if hasattr(melt, 'background_gas_species'):
            melt.background_gas_species = ''
        if hasattr(melt, 'background_gas_mole_fraction'):
            melt.background_gas_mole_fraction = 0.0

    def _materialize_target_from_delta(
        self, campaign: CampaignPhase
    ) -> float | None:
        if campaign not in (CampaignPhase.C2B, CampaignPhase.C5):
            return None
        config = self._campaign_config(campaign)
        if 'target_delta_below_ceiling_C' not in config:
            return None
        delta = self._required_float(
            config.get('target_delta_below_ceiling_C'),
            f'{self._campaign_config_key(campaign)}.target_delta_below_ceiling_C',
        )
        temperature_range = config.get('temp_range_C')
        if not isinstance(temperature_range, (list, tuple)) or len(temperature_range) != 2:
            raise MalformedRecipeError(
                f'Malformed campaign temperature range: '
                f'{self._campaign_config_key(campaign)}.temp_range_C'
            )
        process_high_C = self._required_float(
            temperature_range[1],
            f'{self._campaign_config_key(campaign)}.temp_range_C[1]',
        )
        if not math.isfinite(delta) or delta < 0.0:
            raise ValueError('target_delta_below_ceiling_C must be finite and non-negative')
        return min(self.furnace_max_T_C, process_high_C) - delta

    def apply_collection_route(self, melt: MeltState, train: CondensationTrain) -> None:
        """Apply config < active substage < runtime override before a parcel."""
        campaign = melt.campaign
        if campaign == CampaignPhase.IDLE:
            campaign = CampaignPhase.C0
        cfg = self._campaign_config(campaign)
        command = cfg.get('stage3_route', 'divert')
        substage = ''
        if campaign in (CampaignPhase.C3_NA, CampaignPhase.C3_K):
            substage = 'Na_phase' if campaign == CampaignPhase.C3_NA else 'K_phase'
            command = cfg.get(substage, {}).get('stage3_route', command)
        elif campaign == CampaignPhase.C2A_STAGED and 'stages' in cfg:
            stage = self._c2a_staged_active_stage(melt.campaign_hour)
            if stage:
                substage = self._c2a_staged_stage_label(stage)
                command = stage.get('stage3_route', command)
        ovr = self._campaign_overrides(campaign)
        command = ovr.get('stage3_route', command)
        train_config = self.setpoints.get('condensation_train', {})
        if not isinstance(train_config, Mapping):
            raise MalformedRecipeError('condensation_train must be a mapping')
        if any(field not in train_config for field in STAGE3_PURITY_FIELDS):
            from simulator.config import DEFAULT_DATA_DIR, _load_setpoints_file
            train_config = {
                **_load_setpoints_file(DEFAULT_DATA_DIR / 'setpoints.yaml')['condensation_train'],
                **train_config,
            }
        purity_defaults = {field: cfg.get(field,
            train_config[field]) for field in STAGE3_PURITY_FIELDS}
        # Literal reads keep both consumers visible to the override-field guard.
        purities = {
            'stage3_product_purity': ovr.get('stage3_product_purity',
                purity_defaults['stage3_product_purity']),
            'stage3_instantaneous_purity': ovr.get('stage3_instantaneous_purity',
                purity_defaults['stage3_instantaneous_purity']),
        }
        purities = {field: validate_stage3_purity(value, field)
                    for field, value in purities.items()}
        if command not in STAGE3_ROUTES:
            raise ValueError('stage3_route must be divert or through')
        refused = train.collection_route.get('opening_refused_hour')
        isolation = ({'opening_refused_hour': refused}
                     if refused == melt.hour else {})
        train.collection_route = {
            'stage3_route': 'divert' if isolation else command,
            **isolation,
            **purities,
            'campaign': campaign.name,
            'substage': substage,
        }

    def configure_campaign(self, melt: MeltState, campaign: CampaignPhase):
        """
        Set gas-side atmosphere and process parameters for a campaign.

        This method does not compute or write ``melt.fO2_log``. On the
        paths reachable from here it stamps atmosphere, pO2 / p_total,
        carrier, stir, and campaign-local override state.

        Called when starting a new campaign phase.
        """
        # The previous campaign's summary was captured before this start.
        self.last_campaign_stop = None
        self._reset_stage_background_gas(melt)
        self._materialized_target_T_C_by_phase.pop(campaign, None)
        materialized_target = self._materialize_target_from_delta(campaign)
        if materialized_target is not None:
            self._materialized_target_T_C_by_phase[campaign] = materialized_target

        if campaign == CampaignPhase.C3_NA:
            self._active_c3_na_scoped_overrides = (
                self._pending_c3_na_scoped_overrides
            )
            self._pending_c3_na_scoped_overrides = None
        else:
            self._pending_c3_na_scoped_overrides = None
            self._active_c3_na_scoped_overrides = None

        if campaign == CampaignPhase.C2A:
            self._active_post_mg_c2a_overrides = (
                self._pending_post_mg_c2a_overrides
            )
            self._pending_post_mg_c2a_overrides = None
        else:
            self._pending_post_mg_c2a_overrides = None
            self._active_post_mg_c2a_overrides = None

        if campaign == CampaignPhase.C2A_STAGED:
            self._c2a_staged_stage_idx = 0
            self._c2a_staged_stage_start_hour = 0
            self._c2a_staged_peak_flux_by_species = {}
            self._c2a_staged_cumulative_yield_mol_by_species = {}
            self._c2a_staged_last_log_slope_by_species = {}
            self.last_c2a_staged_termination = None
        elif campaign == CampaignPhase.C4:
            self.last_c4_termination = None

        if campaign == CampaignPhase.C0:
            cfg = self._campaign_config(campaign)
            melt.atmosphere = Atmosphere.ARGON_FLOW
            melt.background_gas_species = _canonical_carrier_gas_key(
                str(cfg.get('carrier_gas', 'Ar') or 'Ar')
            )
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')

        elif campaign == CampaignPhase.C0B:
            melt.atmosphere = Atmosphere.CONTROLLED_O2_FLOW
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign in (CampaignPhase.C2A, CampaignPhase.C2A_STAGED):
            cfg = self._campaign_config(campaign)
            melt.atmosphere = Atmosphere.PN2_SWEEP
            # Kr audit 2026-07-25: overhead's sweep branch keys the buffer
            # partial off melt.background_gas_species; continuous mode left
            # it empty and overhead hard-wrote a phantom 'N2' partial even
            # for a Kr carrier (double-counted buffer). Stamp the configured
            # carrier; the condensation resolver reads the same config, so
            # its answer is unchanged (golden-neutral for the pN2 default).
            melt.background_gas_species = self._carrier_gas_for_campaign(
                campaign,
                cfg,
                'pN2',
            )
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.C2B:
            melt.atmosphere = Atmosphere.CONTROLLED_O2
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign in (CampaignPhase.C3_K, CampaignPhase.C3_NA):
            melt.atmosphere = Atmosphere.CONTROLLED_O2
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.C4:
            melt.atmosphere = Atmosphere.CONTROLLED_O2
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.C5:
            melt.atmosphere = Atmosphere.O2_BACKPRESSURE
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.C6:
            melt.atmosphere = Atmosphere.CONTROLLED_O2
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            melt.atmosphere = Atmosphere.HARD_VACUUM
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        elif campaign == CampaignPhase.MRE_BASELINE:
            melt.atmosphere = Atmosphere.O2_BACKPRESSURE
            melt.pO2_mbar = self._pressure_config_float(
                campaign, 'pO2_mbar', 'pO2_mbar_default')
            melt.p_total_mbar = self._pressure_config_float(
                campaign, 'p_total_mbar', 'p_total_mbar_default')

        # Apply runtime overrides (total pressure, pO₂, stir_factor)
        ovr = self._campaign_overrides(campaign)
        self._validate_runtime_pressure_overrides(campaign.name, ovr)
        if 'p_total_mbar' in ovr:
            melt.p_total_mbar = float(ovr['p_total_mbar'])
        if 'pO2_mbar' in ovr:
            # 0.5.4 W5 milestone-review P1 (codex /challenge
            # 2026-05-28): mirror the active-path atmosphere switch
            # at ``simulator/session.py:276-298`` here too. Pre-fix
            # an operator who set
            # ``session.adjust("campaign_override",
            # campaign="C2A", field="pO2_mbar", value=1.0)`` while
            # C0 was active stored the override correctly (active
            # campaign C0 unaffected), but when C2A later became
            # active via ``configure_campaign()`` the override was
            # applied as a bare ``melt.pO2_mbar`` write — without
            # switching ``melt.atmosphere`` away from the C2A
            # default ``PN2_SWEEP``. Result: commanded-pO2 floor
            # stays disabled because PN2_SWEEP isn't in
            # ``_O2_CONTROLLED_ATMOSPHERES``. Now: a positive
            # override pO2 forces atmosphere to CONTROLLED_O2 at
            # transition time too, restoring the SiO suppression
            # lever's transition-time consistency with the
            # active-path fix.  ``pO2_mbar == 0`` leaves atmosphere
            # alone (operator clearing the setpoint, NOT requesting
            # controlled-O2).
            override_pO2 = float(ovr['pO2_mbar'])
            melt.pO2_mbar = override_pO2
            if override_pO2 > 0.0:
                melt.atmosphere = Atmosphere.CONTROLLED_O2
        self.apply_lab_schedule_controls(melt, campaign, sample_time_h=0.0)
        self.apply_c2a_staged_gas_controls(melt, campaign)
        # 0.5.3 Phase B chunk-review P2 (codex 2026-05-28): per-axis
        # merge precedence. Before this fix, when an operator passed
        # BOTH ``{stir_factor: 6, stir_state: {radial: 8}}``, the whole-
        # ``stir_state`` write erased the explicit axial=6 (because
        # ``clamp_stir_state({radial: 8})`` defaults the missing axial
        # to 1.0 laminar). That's not what the operator meant — they
        # asked for axial=6 (from stir_factor) AND radial=8 (from
        # stir_state.radial). Resolve per-axis instead of whole-dict:
        #
        #   1. ``stir_factor`` (if present) sets the axial axis.
        #   2. ``stir_state`` (if present) sets the radial axis, AND
        #      overrides axial ONLY if it explicitly carries an axial
        #      key. Otherwise axial keeps the stir_factor value from
        #      step 1 (or the prior melt.stir_state.axial if neither
        #      override is supplied).
        has_stir_factor = 'stir_factor' in ovr
        has_stir_state = 'stir_state' in ovr
        if has_stir_factor:
            # 0.5.2 Phase B P1: route through ``clamp_stir_factor`` so
            # campaign YAML overrides honour ``MAX_STIR_FACTOR``.
            # 0.5.3 Phase B: ``stir_factor`` field touches AXIAL only
            # (via the backward-compat property setter on MeltState).
            melt.stir_factor = clamp_stir_factor(ovr['stir_factor'])
        if has_stir_state:
            raw_state = ovr['stir_state']
            new_state = clamp_stir_state(raw_state)
            # Per-axis merge: when both override fields are present and
            # ``stir_state`` does NOT explicitly carry axial, preserve
            # the ``stir_factor``-set axial. The dict-shape check is
            # the only reliable "did the operator mention axial?"
            # signal we have — a StirState or scalar input is
            # whole-dataclass-replaces by design.
            if (has_stir_factor
                    and isinstance(raw_state, Mapping)
                    and 'axial' not in raw_state):
                # Keep the axial value just set by stir_factor; replace
                # only radial from stir_state. Construct a fresh
                # StirState to honour the dataclass invariants.
                melt.stir_state = StirState(
                    axial=melt.stir_state.axial,
                    radial=new_state.radial,
                )
            else:
                # Either no concurrent stir_factor, or stir_state
                # explicitly named axial — whole-dataclass replace.
                melt.stir_state = new_state

        melt.validate_melt_pressures()

    # ------------------------------------------------------------------
    # Temperature ramp
    # ------------------------------------------------------------------

    def get_temp_target(self, campaign: CampaignPhase,
                        campaign_hour: float,
                        melt: MeltState) -> Tuple[Optional[float], float]:
        """
        Get the target temperature and ramp rate for a campaign.

        Returns:
            (target_T_C, ramp_rate_C_per_hr)

        ``target_T is None`` is the fallback of ``_get_base_temp_target``
        when no lab schedule, thermal window, or handled campaign branch
        supplied a target (IDLE returns (None, 0.0) on that path). It is
        not the representation of isothermal holds or MRE: on the default
        setpoint path C0B returns (1250.0, 30.0), C5 a finite hold
        (1575.0 or a materialized target, 5.0), C6 a finite hold and
        ramp, and MRE_BASELINE (1575.0, 20.0).
        """
        result = self._get_base_temp_target(campaign, campaign_hour, melt)
        target_T, ramp_rate = self._apply_ramp_override(campaign, result[0], result[1])
        # A power-driven target is the energy balance, not a schedule
        # setpoint. The furnace clamp and the C0 forecast cap would pin
        # every power level to the same ceiling. Flags record the
        # exceedance; the solved temperature is what the step applies.
        # Only this campaign and hour. A C3, C7, or MRE read in the same
        # step must not adopt or rewrite the coupled record.
        power_step = self._stored_power_step(campaign, campaign_hour)
        if power_step is not None:
            if target_T is None or not math.isfinite(float(target_T)):
                raise ValueError(
                    'campaign temperature target must be finite; '
                    f'got {target_T!r}'
                )
            requested = float(target_T)
            lab_schedule = self._lab_schedule(campaign)
            ceiling = None
            if lab_schedule is not None and "furnace_ceiling_C" in lab_schedule:
                ceiling = float(lab_schedule["furnace_ceiling_C"])
            annotated = dict(power_step)
            annotated["exceeds_furnace_ceiling"] = (
                ceiling is not None and requested > ceiling
            )
            annotated["exceeds_furnace_max"] = (
                requested > float(self.furnace_max_T_C)
            )
            self._power_temperature_for_step = annotated
            return (requested, ramp_rate)
        if campaign == CampaignPhase.C0:
            prediction = self.c0_exit_prediction
            predicted_exit_C = (
                prediction.get("T_exit_C")
                if isinstance(prediction, Mapping)
                else None
            )
            if predicted_exit_C is not None:
                target_T = min(float(target_T), float(predicted_exit_C))
            if self.c0_remaining_budget_exit is not None:
                target_T = float(melt.temperature_C)
        return (self._clamp_to_furnace_max(target_T), ramp_rate)

    def _clamp_to_furnace_max(self, target_T: Optional[float]) -> Optional[float]:
        if target_T is None:
            return None
        # VALIDATE THE RAW TARGET BEFORE ANY DERATE. Order is load-bearing:
        # min(+inf, furnace_max) is the finite ceiling, so core.py's later
        # isfinite check and c6_at_hold_target both accept a laundered
        # number and C6 reports hold acquired at the material limit.
        # NaN is not laundered by min() (it stays NaN); +inf is. Refuse
        # first, derate a finite request second. Same class as the
        # furnace_max_T_C refuse-then-derate at construction (b-329).
        requested = float(target_T)
        if not math.isfinite(requested):
            raise ValueError(
                f'campaign temperature target must be finite; got {target_T!r}'
            )
        return min(requested, self.furnace_max_T_C)

    def _stored_power_step(
        self,
        campaign: CampaignPhase,
        campaign_hour: float,
    ) -> Optional[Mapping]:
        """Coupled balance already solved for this campaign and hour.

        C0 exit and the C6 hold read the temperature again after the
        step has applied it. They return this record, including the ramp
        from before the melt moved, and they do not re-solve. A call for
        another campaign or hour is not this step.
        """
        record = self.__dict__.get("_power_temperature_for_step")
        if not isinstance(record, Mapping):
            return None
        if record.get("campaign_phase") != campaign:
            return None
        if record.get("campaign_hour") != campaign_hour:
            return None
        if "ramp_C_per_hr" not in record:
            return None
        return record

    def _get_base_temp_target(self, campaign: CampaignPhase,
                               campaign_hour: float,
                               melt: MeltState) -> Tuple[Optional[float], float]:
        """Base temperature targets before runtime overrides."""
        coupled = self._stored_power_step(campaign, campaign_hour)
        if coupled is not None:
            return (
                float(coupled["temperature_C"]),
                float(coupled["ramp_C_per_hr"]),
            )
        lab_schedule = self._lab_schedule(campaign)
        if lab_schedule is not None:
            sample_time_h = schedule_sample_time_h(
                lab_schedule,
                campaign_hour,
                dt_h=self._process_dt_h,
            )
            if FURNACE_POWER_DRIVER_KEY in lab_schedule:
                # Present means this driver is the furnace. Do not fall
                # back to the melt_temperature_C series.
                record = melt_temperature_from_furnace_power(
                    lab_schedule[FURNACE_POWER_DRIVER_KEY],
                    time_s=float(sample_time_h) * float(PROCESS_HOUR_S),
                    previous_temperature_C=float(melt.temperature_C),
                    dt_s=float(self._process_dt_h) * float(PROCESS_HOUR_S),
                    live_mass_kg=melt.total_mass_kg,
                    # The simulator installs this for the power-driven step.
                    # It is the evaporation booking at the trial temperature,
                    # closed over the step-start composition. Absent, the
                    # evaporative sink is zero. Campaigns does not own the
                    # flux law.
                    species_rate_kg_hr_at_K=getattr(
                        self, "_species_rate_kg_hr_at_K", None
                    ),
                )
                target = float(record["temperature_C"])
                ramp = abs(target - float(melt.temperature_C))
                # A record for another campaign or hour stays. This call
                # does not replace it. The step clears the record before
                # its own first read.
                held = self.__dict__.get("_power_temperature_for_step")
                if not isinstance(held, Mapping):
                    record["ramp_C_per_hr"] = ramp
                    record["campaign_phase"] = campaign
                    record["campaign_hour"] = campaign_hour
                    self._power_temperature_for_step = record
                return (target, ramp)
            target = interpolate_schedule_points(
                lab_schedule['melt_temperature_C'],
                sample_time_h,
            )
            return (target, abs(float(target) - float(melt.temperature_C)))

        thermal_window = self._thermal_window_temp_target(campaign, melt)
        if thermal_window is not None:
            return thermal_window

        if campaign == CampaignPhase.C0:
            return self._configured_temperature_ramp(campaign)

        elif campaign == CampaignPhase.C0B:
            # Isothermal hold at midpoint of [1180, 1320]
            return (1250.0, 30.0)

        elif campaign == CampaignPhase.C2A:
            # Continuous ramp 1050 C -> furnace_max_T_C
            # Ramp rate varies by YAML band midpoint.
            if melt.temperature_C < 1320:
                ramp = self._campaign_rate_band_midpoint(
                    campaign, 'early_ramp_1050_1320C')
            else:
                ramp = self._campaign_rate_band_midpoint(
                    campaign, 'peak_SiO_window_1400_1600C')
            return (self.furnace_max_T_C, ramp)

        elif campaign == CampaignPhase.C2A_STAGED:
            stages = self._c2a_staged_enabled_stages()
            if (
                    self._c2a_staged_depletion_flux_decay_fraction() <= 0.0
                    and not self._c2a_staged_has_log_slope_depletion(stages)):
                selected = self._c2a_staged_stage_by_hour(campaign_hour, stages)
                if selected is None:
                    raise ValueError('C2A_staged.stages did not select a stage')
                return self._c2a_stage_target_and_ramp(selected)

            selected = self._c2a_staged_current_stage()
            if selected is None:
                raise ValueError('C2A_staged.stages did not select a stage')
            return self._c2a_stage_target_and_ramp(selected)

        elif campaign == CampaignPhase.C2B:
            target = self._materialized_target_T_C_by_phase.get(campaign)
            if target is None:
                return self._configured_temperature_ramp(campaign)
            _, ramp = self._configured_temperature_ramp(campaign)
            return (target, ramp)

        elif campaign in (CampaignPhase.C3_K, CampaignPhase.C3_NA):
            # Legacy C3 alternates injection/bakeout. V1c staged Na cleanup
            # overrides both targets to the cool FeO window near 1150 C.
            # Alternate between injection T and bakeout T
            ovr = self._campaign_overrides(campaign)
            phase_key = 'K_phase' if campaign == CampaignPhase.C3_K else 'Na_phase'
            phase_cfg = self._campaign_config(campaign).get(phase_key, {})
            if not isinstance(phase_cfg, Mapping):
                phase_cfg = {}
            inject_band = phase_cfg.get('T_inject_C', ())
            bakeout_band = phase_cfg.get('T_bakeout_C', ())
            if isinstance(inject_band, (list, tuple)) and inject_band and any(
                not is_declared_real_scalar(value, allow_numeric_str=True)
                for value in inject_band
            ):
                raise ValueError(f"{phase_key}.T_inject_C must be numeric")
            if isinstance(bakeout_band, (list, tuple)) and bakeout_band and any(
                not is_declared_real_scalar(value, allow_numeric_str=True)
                for value in bakeout_band
            ):
                raise ValueError(f"{phase_key}.T_bakeout_C must be numeric")
            default_inject = (
                max(float(value) for value in inject_band)
                if isinstance(inject_band, (list, tuple)) and inject_band
                else (820.0 if campaign == CampaignPhase.C3_K else 1150.0)
            )
            default_bakeout = (
                sum(float(value) for value in bakeout_band) / len(bakeout_band)
                if isinstance(bakeout_band, (list, tuple)) and bakeout_band
                else 1600.0
            )
            inject_target = self._float(ovr.get('inject_target_C'), default_inject)
            bakeout_target = self._float(ovr.get('bakeout_target_C'), default_bakeout)
            ramp_rate = self._float(ovr.get('ramp_rate'), 50.0)
            cycle_period = 6  # hours per inject-bakeout cycle
            if campaign_hour % cycle_period < 3:
                return (inject_target, ramp_rate)  # injection phase
            else:
                return (bakeout_target, ramp_rate)  # bakeout phase

        elif campaign == CampaignPhase.C4:
            # Selects hold_temp_C from the C4 override, else
            # c4_max_temp_C, and returns ramp 10.0 C/hr. This branch
            # does not compute Mg extraction, liquidus, or a freeze
            # risk; those live outside this method. A T-versus-freezing
            # trade through evolving composition is unestablished here.
            ovr = self._campaign_overrides(campaign)
            target = self._float(
                ovr.get('hold_temp_C', ovr.get('hold_temperature_C')),
                self.c4_max_temp_C,
            )
            return (target, 10.0)

        elif campaign == CampaignPhase.C5:
            # MRE: hold at process temperature
            return (
                self._materialized_target_T_C_by_phase.get(campaign, 1575.0),
                5.0,
            )

        elif campaign == CampaignPhase.C6:
            cfg = self._campaign_config(campaign)
            ovr = self._campaign_overrides(campaign)
            default_target = self._required_campaign_config_float(
                campaign, 'default_hold_T_C'
            )
            target = self._float(
                ovr.get('hold_temp_C', ovr.get('hold_temperature_C')),
                default_target,
            )
            ramp_raw = ovr.get('ramp_rate_C_per_hr', cfg.get('dT_dt_C_per_hr'))
            if ramp_raw is None:
                # C6 is a separate static-hold furnace charge, not a carryover
                # 10 C/hr ramp from the preceding campaign temperature.
                ramp = max(10.0, abs(float(target) - float(melt.temperature_C)))
            else:
                ramp = self._float(ramp_raw, 10.0)
            return (target, ramp)

        elif campaign == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            ovr = self._campaign_overrides(campaign)
            default_target = self._required_campaign_config_float(
                campaign, 'default_hold_T_C'
            )
            target = self._float(
                ovr.get('hold_temp_C', ovr.get('hold_temperature_C')),
                default_target,
            )
            return (target, 10.0)

        elif campaign == CampaignPhase.MRE_BASELINE:
            # Standard MRE: heat to melting then hold
            return (1575.0, 20.0)

        return (None, 0.0)

    def _thermal_window_temp_target(
            self,
            campaign: CampaignPhase,
            melt: MeltState) -> Optional[Tuple[Optional[float], float]]:
        ovr = self._campaign_overrides(campaign)
        keys = {
            'thermal_window_low_C',
            'thermal_window_high_C',
            'thermal_window_duration_h',
        }
        present = keys & set(ovr)
        if not present:
            return None
        if present != keys:
            missing = ', '.join(sorted(keys - present))
            raise ValueError(f'thermal window override missing: {missing}')
        low_C = self._float(ovr.get('thermal_window_low_C'), 0.0)
        high_C = self._float(ovr.get('thermal_window_high_C'), 0.0)
        duration_h = self._float(ovr.get('thermal_window_duration_h'), 0.0)
        if duration_h <= 0.0:
            raise ValueError('thermal_window_duration_h must be positive')
        if high_C < low_C:
            raise ValueError('thermal_window_high_C must be >= thermal_window_low_C')
        preheat_hours = self._float(ovr.get('thermal_window_preheat_hours'), 0.0)
        if preheat_hours < 0.0:
            raise ValueError('thermal_window_preheat_hours must be non-negative')
        if melt.temperature_C < low_C - 1e-9:
            return (
                low_C,
                self._float(
                    ovr.get('thermal_window_preheat_ramp_C_per_hr'),
                    600.0,
                ),
            )
        return (
            high_C,
            self._float(
                ovr.get('thermal_window_ramp_C_per_hr'),
                (high_C - low_C) / duration_h,
            ),
        )

    def _lab_schedule(self, campaign: CampaignPhase) -> Optional[Mapping]:
        raw = self._campaign_overrides(campaign).get(LAB_SCHEDULE_OVERRIDE_KEY)
        if raw is None:
            return None
        if isinstance(raw, Mapping):
            return normalize_lab_schedule(raw)
        raise ValueError('lab_schedule_must_be_mapping')

    def apply_lab_schedule_controls(
            self,
            melt: MeltState,
            campaign: CampaignPhase,
            *,
            sample_time_h: float) -> None:
        lab_schedule = self._lab_schedule(campaign)
        if lab_schedule is None:
            self.last_pO2_enforcement = None
            return
        ovr = self._campaign_overrides(campaign)
        total_pressure = interpolate_schedule_points(
            lab_schedule['chamber_pressure_mbar'],
            sample_time_h,
        )
        pO2_setpoint = pO2_setpoint_mbar_from_schedule(
            lab_schedule,
            ovr,
            total_pressure,
        )
        row = pO2_enforcement_row(
            hour=int(melt.hour) + (0 if sample_time_h <= 0.0 else 1),
            schedule=lab_schedule,
            schedule_time_h=float(sample_time_h),
            setpoint_mbar=pO2_setpoint,
            total_pressure_mbar=total_pressure,
        )
        background_gas = lab_schedule.get('gas_boundary', {}).get(
            'background_gas', {})
        default_boundary = lab_schedule.get('gas_boundary', {}).get(
            'default_boundary')
        background_species = ''
        background_fraction = 0.0
        if (
            isinstance(background_gas, Mapping)
            and str(background_gas.get('reported_status', '') or '') != 'not_reported'
        ):
            background_species = str(background_gas.get('species') or '').strip()
            raw_background_fraction = background_gas.get('mole_fraction', 1.0)
            try:
                if not is_declared_real_scalar(
                    raw_background_fraction,
                    allow_numeric_str=True,
                ):
                    raise TypeError
                background_fraction = float(raw_background_fraction)
            except (TypeError, ValueError):
                background_fraction = 0.0
            if background_fraction < 0.0:
                background_fraction = 0.0
            elif background_fraction > 1.0:
                background_fraction = 1.0
        melt.p_total_mbar = float(total_pressure)
        melt.pO2_mbar = float(row['achieved_mbar'])
        melt.background_gas_species = background_species
        melt.background_gas_mole_fraction = background_fraction
        if melt.pO2_mbar > 0.0:
            melt.atmosphere = Atmosphere.CONTROLLED_O2
        elif default_boundary == LAB_SCHEDULE_DEFAULT_GAS_BOUNDARY:
            melt.atmosphere = Atmosphere.HARD_VACUUM
        elif background_species and background_species.upper() not in {'N2', 'O2'}:
            # F-080: a positive-pressure zero-O2 inert schedule is a measured
            # background cover, not a nitrogen sweep. Keep it on the controlled
            # pressure path so overhead composes the declared species instead
            # of synthesizing N2 from total-minus-O2.
            melt.atmosphere = Atmosphere.CONTROLLED_O2
        elif melt.p_total_mbar > 0.0:
            melt.atmosphere = Atmosphere.PN2_SWEEP
        else:
            melt.atmosphere = Atmosphere.HARD_VACUUM
        self.last_pO2_enforcement = dict(row)
        melt.validate_melt_pressures()

    def _apply_ramp_override(self, campaign: CampaignPhase,
                             target_T: Optional[float],
                             ramp_rate: float) -> Tuple[Optional[float], float]:
        """Apply runtime ramp rate override if set."""
        ovr = self._campaign_overrides(campaign)
        if 'ramp_rate' in ovr:
            if not is_declared_real_scalar(
                ovr['ramp_rate'],
                allow_numeric_str=True,
            ):
                raise ValueError("ramp_rate override must be numeric")
            ramp_rate = float(ovr['ramp_rate'])
        elif 'temperature_ramp_C_per_h' in ovr:
            if not is_declared_real_scalar(
                ovr['temperature_ramp_C_per_h'],
                allow_numeric_str=True,
            ):
                raise ValueError("temperature_ramp_C_per_h override must be numeric")
            ramp_rate = float(ovr['temperature_ramp_C_per_h'])
        elif 'ramp_rate_C_per_h' in ovr:
            if not is_declared_real_scalar(
                ovr['ramp_rate_C_per_h'],
                allow_numeric_str=True,
            ):
                raise ValueError("ramp_rate_C_per_h override must be numeric")
            ramp_rate = float(ovr['ramp_rate_C_per_h'])
        return (target_T, ramp_rate)

    # ------------------------------------------------------------------
    # Endpoint detection
    # ------------------------------------------------------------------

    @staticmethod
    def _evap_total_signal_armed(
        record: BatchRecord,
        campaign: CampaignPhase,
        threshold_kg_hr: float,
        *,
        current_rate: float,
    ) -> bool:
        """True when current_rate or a same-campaign snapshot kg/hr exceeds threshold.

        This helper compares magnitude only. It does not read
        ``EvaporationFlux.carrier_authority_by_species`` or any other
        authority field. The current-rate path has no authority argument.
        """
        if float(current_rate) > float(threshold_kg_hr):
            return True
        for snapshot in record.snapshots:
            if snapshot.campaign != campaign:
                continue
            flux = getattr(snapshot, 'evap_flux', None)
            if flux is None:
                continue
            if float(getattr(flux, 'total_kg_hr', 0.0) or 0.0) > float(
                    threshold_kg_hr):
                return True
        return False

    @staticmethod
    def _evap_species_signal_armed(
        record: BatchRecord,
        campaign: CampaignPhase,
        species: str,
        threshold_kg_hr: float,
        *,
        current_rate: float,
    ) -> bool:
        """True when current_rate or a same-campaign species kg/hr exceeds threshold.

        This helper compares magnitude only. It does not read
        ``EvaporationFlux.carrier_authority_by_species`` or any other
        authority field. The current-rate path has no authority argument.
        """
        if float(current_rate) > float(threshold_kg_hr):
            return True
        for snapshot in record.snapshots:
            if snapshot.campaign != campaign:
                continue
            flux = getattr(snapshot, 'evap_flux', None)
            if flux is None:
                continue
            species_rates = getattr(flux, 'species_kg_hr', None) or {}
            if float(species_rates.get(species, 0.0) or 0.0) > float(
                    threshold_kg_hr):
                return True
        return False

    @staticmethod
    def _mre_current_signal_armed(
        record: BatchRecord,
        campaign: CampaignPhase,
        threshold_A: float,
        *,
        declared_rung_V: float | None = None,
        min_voltage_V: float | None = None,
    ) -> bool:
        """True only after high effective current in the active voltage regime."""
        if (declared_rung_V is None) == (min_voltage_V is None):
            raise ValueError(
                'MRE arming requires exactly one voltage-regime selector'
            )
        for snapshot in record.snapshots:
            if snapshot.campaign != campaign:
                continue
            if declared_rung_V is not None and not math.isclose(
                float(getattr(snapshot, 'mre_declared_rung_V', 0.0) or 0.0),
                float(declared_rung_V),
                rel_tol=0.0,
                abs_tol=1e-9,
            ):
                continue
            if min_voltage_V is not None and float(
                getattr(snapshot, 'mre_voltage_V', 0.0) or 0.0
            ) < float(min_voltage_V):
                continue
            if float(getattr(snapshot, 'mre_current_A', 0.0) or 0.0) >= float(
                    threshold_A):
                return True
        return False

    @staticmethod
    def _require_finite_nonnegative_depletion_signal(
        value: object,
        *,
        name: str,
        unit: str,
    ) -> float:
        """Refuse a live depletion signal that is not a finite x >= 0.

        Premise: a depletion/current-decay endpoint is
        ``0 <= x < threshold`` after arming. EvaporationFlux stores
        kg/hr with positive = leaving the melt; MRE current is Faradaic
        amperes. A negative sample is not "more depleted than zero";
        NaN/inf are not comparable rates.

        Algebra: convert with float(value); if that fails, or
        ``not (isfinite(x) and x >= 0)``, raise CampaignEndpointRefusal.
        The caller then evaluates ``x < threshold`` on the surviving x.

        Unit: ``unit`` is kg/hr for evaporation or A for current.

        Sanity: x = 0 is a valid empty-flux / zero-current sample and
        is not refused; x = -1 and ±inf/NaN are refused. Scoped to the
        C2A/C2B/C4/C5 soft-depletion comparisons in check_endpoint that
        read the live signal after arming.
        """
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise CampaignEndpointRefusal({
                'reason_refused': (
                    CAMPAIGN_DEPLETION_SIGNAL_INVALID_REFUSAL_REASON
                ),
                'signal': name,
                'unit': unit,
                'value': value,
                'detail': f'{name} must be a finite {unit} >= 0',
            }) from exc
        if not math.isfinite(number) or number < 0.0:
            raise CampaignEndpointRefusal({
                'reason_refused': (
                    CAMPAIGN_DEPLETION_SIGNAL_INVALID_REFUSAL_REASON
                ),
                'signal': name,
                'unit': unit,
                'value': number,
                'detail': f'{name} must be a finite {unit} >= 0',
            })
        return number

    def _end_at(self, stop_reason: str, *, detail: str | None = None) -> bool:
        """Record why this phase ended and tell the hour step to advance.

        ``endpoint_met`` is the phase's own criterion, including a duration
        that is the only criterion. ``time_cap`` is a cap that cut the phase
        before that criterion. Refusals are not recorded here; they raise.
        """

        if stop_reason not in ("endpoint_met", "time_cap"):
            raise ValueError(
                "campaign stop_reason must be endpoint_met or time_cap, "
                f"not {stop_reason!r}"
            )
        record: dict[str, object] = {"stop_reason": stop_reason}
        if detail:
            record["detail"] = detail
        self.last_campaign_stop = record
        return True

    def check_endpoint(self, melt: MeltState,
                       evap_flux: EvaporationFlux,
                       train: CondensationTrain,
                       record: BatchRecord,
                       *,
                       transport_state: Mapping[str, object] | None = None,
                       atom_ledger: object | None = None,
                       ) -> bool:
        """
        Check if the current campaign has reached its endpoint.

        Runtime completion on the paths in this function (not IR peak
        fractions; numeric thresholds come from setpoints.yaml
        ``soft_endpoint`` / ``endpoint`` / ``composition_endpoint``):
        - C0: computed Na+K budget temperature and evacuation bound,
          incomplete and predict-and-flag (t-1417). Maximum hold and
          first melt stay incomplete backstops.
        - C0B: max_hold only
        - C2A: armed total kg/hr below configured threshold after min
          hold, else max_hold
        - C2A_STAGED: per-stage log-slope or legacy flux-decay, else
          duration / max_hold
        - C2B: armed species kg/hr below configured threshold after min
          hold, else max_hold
        - C3_K / C3_NA: path-dependent duration
        - C4: feed-scaled Na residual threshold, in-window armed Mg rate
          below configured threshold, or a finite time cap
        - C5: ladder complete, or armed current below configured
          threshold_A for consecutive_hours on the final rung, else
          max_hold
        - C6: at hold target and configured refractory wt% below
          threshold_wt_pct, else max hold after acquisition; no liquidus
          input
        - C7_CA_ALUMINOTHERMIC: max_hold
        - MRE_BASELINE: armed current below configured threshold after
          min voltage, else max_hold

        Returns True if the campaign should end. Each True records
        ``endpoint_met`` or ``time_cap`` on ``last_campaign_stop``. A typed
        refusal still raises. A phase this function does not handle raises
        ``CampaignEndCapMissing`` rather than ending or continuing silently.
        """
        campaign = melt.campaign
        completed_campaign_steps = self._completed_process_step_count(melt)
        completed_campaign_hour = self._process_time_at_step(
            completed_campaign_steps
        )
        staged_stages = None
        staged_stage_plan = None
        if campaign == CampaignPhase.C2A_STAGED:
            staged_stages = self._c2a_staged_enabled_stages()
            staged_stage_plan = self._c2a_staged_stage_plan(staged_stages)

        # Check user-specified max_hours override first. C6 handles this as a
        # hold-acquisition refusal below so the wall clock cannot claim a
        # successful reaction without provider dispatch. C0 records the same
        # stop inside its own branch so the incomplete outcome is not skipped.
        ovr = self._campaign_overrides(campaign)
        if campaign not in (
            CampaignPhase.C4,
            CampaignPhase.C6,
            CampaignPhase.C0,
        ) and 'max_hours' in ovr:
            raw_max_hours = ovr['max_hours']
            if not is_declared_real_scalar(
                raw_max_hours,
                allow_numeric_str=True,
            ):
                raise ValueError("max_hours override must be numeric")
            max_h = float(raw_max_hours)
            if max_h > 0.0:
                max_steps = self._process_step_limit(max_h)
                if campaign == CampaignPhase.C2A_STAGED:
                    stage_plan = staged_stage_plan
                    assert stage_plan is not None and staged_stages is not None
                    winning_cap_steps = self._c2a_staged_winning_cap_steps(
                        stage_plan,
                        max_h,
                        cap_steps=max_steps,
                    )
                    if (
                        winning_cap_steps is not None
                        and completed_campaign_steps >= winning_cap_steps
                    ):
                        active_stage = self._c2a_staged_active_stage(
                            melt.campaign_hour,
                            staged_stages,
                            stage_plan,
                            at_step_end=True,
                        )
                        assert active_stage is not None
                        truncation_flag = self._c2a_staged_cap_truncation_flag(
                            stage_plan,
                            winning_cap_steps,
                            active_stage,
                        )
                        self.last_c2a_staged_termination = {
                            'reason': 'max_hours',
                            'campaign_hour': int(melt.campaign_hour),
                        }
                        if truncation_flag is not None:
                            self.last_c2a_staged_termination['flags'] = [
                                truncation_flag
                            ]
                        return self._end_at("time_cap", detail="max_hours")
                else:
                    if completed_campaign_steps >= max_steps:
                        return self._end_at("time_cap", detail="max_hours")

        if campaign == CampaignPhase.C0:
            from simulator.accounting.stage0_inventory import (
                STAGE0_RELEASE_KINETICS,
            )

            prediction = self.c0_exit_prediction
            prediction_payload = (
                dict(prediction) if isinstance(prediction, Mapping) else {}
            )
            raw_unreleased = (
                transport_state.get("target_inventory_diagnostic", {})
                if isinstance(transport_state, Mapping)
                else {}
            )
            unreleased_inventory = (
                raw_unreleased if isinstance(raw_unreleased, Mapping) else {}
            )

            # First melt has priority over the computed exit and maximum hold.
            if self.c0_first_melt_backstop:
                _target_T, ramp_C_per_hr = self.get_temp_target(
                    campaign, melt.campaign_hour, melt)
                self.last_c0_exit = c0_exit_record(
                    STAGE0_RELEASE_KINETICS,
                    backstop="first_melt",
                    ramp_C_per_hr=ramp_C_per_hr,
                    prediction=prediction_payload,
                    unreleased_inventory=unreleased_inventory,
                    forecast_adjustment_notices=(
                        self.c0_forecast_adjustment_notices
                    ),
                )
                return self._end_at("endpoint_met", detail="first_melt")

            if self.c0_remaining_budget_exit is not None:
                _target_T, ramp_C_per_hr = self.get_temp_target(
                    campaign, melt.campaign_hour, melt)
                self.last_c0_exit = c0_exit_record(
                    STAGE0_RELEASE_KINETICS,
                    backstop="remaining_budget",
                    ramp_C_per_hr=ramp_C_per_hr,
                    prediction=prediction_payload,
                    unreleased_inventory=unreleased_inventory,
                    forecast_adjustment_notices=(
                        self.c0_forecast_adjustment_notices
                    ),
                    remaining_budget_exit=self.c0_remaining_budget_exit,
                )
                return self._end_at("endpoint_met", detail="remaining_budget")

            if isinstance(prediction, Mapping):
                exit_temperature_C = prediction.get('T_exit_C')
                exit_window_hr = prediction.get('runtime_exit_window_hr')
                exit_campaign_hour = prediction.get(
                    'runtime_exit_campaign_hour',
                    exit_window_hr,
                )
                runtime_deadline_is_infinite = (
                    exit_campaign_hour is not None
                    and (
                        math.isinf(float(exit_campaign_hour))
                        or (
                            exit_window_hr is not None
                            and math.isinf(float(exit_window_hr))
                        )
                    )
                )
                if (
                    exit_temperature_C is not None
                    and exit_campaign_hour is not None
                    and not runtime_deadline_is_infinite
                    and float(melt.temperature_C) >= float(exit_temperature_C)
                    and completed_campaign_steps
                    >= self._process_step_limit(float(exit_campaign_hour))
                ):
                    _target_T, ramp_C_per_hr = self.get_temp_target(
                        campaign, melt.campaign_hour, melt)
                    self.last_c0_exit = c0_exit_record(
                        STAGE0_RELEASE_KINETICS,
                        backstop="computed_exit",
                        ramp_C_per_hr=ramp_C_per_hr,
                        prediction=prediction_payload,
                        unreleased_inventory=unreleased_inventory,
                        forecast_adjustment_notices=(
                            self.c0_forecast_adjustment_notices
                        ),
                    )
                    return self._end_at("endpoint_met", detail="computed_exit")

            max_hold_hr = self._max_hold_hr(campaign)
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                _target_T, ramp_C_per_hr = self.get_temp_target(
                    campaign, melt.campaign_hour, melt)
                self.last_c0_exit = c0_exit_record(
                    STAGE0_RELEASE_KINETICS,
                    backstop="maximum_hold",
                    ramp_C_per_hr=ramp_C_per_hr,
                    prediction=prediction_payload,
                    unreleased_inventory=unreleased_inventory,
                    forecast_adjustment_notices=(
                        self.c0_forecast_adjustment_notices
                    ),
                )
                return self._end_at("time_cap", detail="maximum_hold")
            return False

        elif campaign == CampaignPhase.C0B:
            max_hold_hr = self._max_hold_hr(campaign)
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("endpoint_met", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C2A:
            soft = self._configured_endpoint(campaign, 'soft_endpoint')
            min_hold_hr = self._float(
                ovr.get('min_hold_hr'),
                self._endpoint_float(campaign, soft, 'min_hold_hr'),
            )
            threshold_kg_hr = self._float(
                ovr.get('threshold_kg_hr'),
                self._endpoint_float(campaign, soft, 'threshold_kg_hr'),
            )
            max_hold_hr = self._max_hold_hr(campaign)
            total_rate = float(evap_flux.total_kg_hr)
            # SC-109: soft depletion requires affirmative high-flux arming
            # (C4 signal_armed pattern). Continuous sub-threshold / never-
            # armed flux must not complete as if depletion occurred.
            signal_armed = self._evap_total_signal_armed(
                record,
                CampaignPhase.C2A,
                threshold_kg_hr,
                current_rate=total_rate,
            )
            if (
                signal_armed
                and self._process_step_count_at_hour(melt.campaign_hour)
                >= self._process_step_limit(min_hold_hr)
            ):
                total_rate = self._require_finite_nonnegative_depletion_signal(
                    total_rate,
                    name='C2A.total_kg_hr',
                    unit='kg/hr',
                )
                if total_rate < threshold_kg_hr:
                    return self._end_at("endpoint_met", detail="signal_depleted")
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("time_cap", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C2A_STAGED:
            stages = staged_stages
            stage_plan = staged_stage_plan
            assert stages is not None and stage_plan is not None
            self._configured_staged_max_hold_hr(
                campaign,
                stage_plan=stage_plan,
            )
            legacy_fraction = self._c2a_staged_depletion_flux_decay_fraction()
            has_log_slope_depletion = (
                self._c2a_staged_has_log_slope_depletion(stages)
            )
            # Keep the campaign ceiling on the same per-stage grid as stage
            # selection and stage timeouts. Summing hours first can produce
            # one fewer step when dt_h does not divide every stage duration
            # (for example, the 4/3/1/1 h stages at dt_h=0.6 need 16 steps).
            max_hold_steps = self._c2a_staged_total_duration_steps(stage_plan)
            if legacy_fraction > 0.0 and has_log_slope_depletion:
                raise ValueError(
                    'C2A_staged.depletion_flux_decay_fraction conflicts with '
                    'per-stage depletion_log_slope_epsilon_per_hr'
                )
            if legacy_fraction <= 0.0 and not has_log_slope_depletion:
                if completed_campaign_steps >= max_hold_steps:
                    rounding_flag = self._c2a_staged_rounded_duration_flag(
                        stage_plan,
                        completed_campaign_steps,
                    )
                    self.last_c2a_staged_termination = {
                        'reason': 'fixed_duration',
                        'campaign_hour': int(melt.campaign_hour),
                    }
                    if rounding_flag is not None:
                        self.last_c2a_staged_termination['flags'] = [
                            rounding_flag
                        ]
                    return self._end_at("endpoint_met", detail="fixed_duration")
                return False

            stage_idx = min(
                max(0, int(self._c2a_staged_stage_idx)),
                len(stages) - 1,
            )
            self._c2a_staged_stage_idx = stage_idx
            stage = stages[stage_idx]
            species = self._c2a_staged_flux_decay_species(stage)
            endpoint = stage.get('endpoint', {})
            if not isinstance(endpoint, Mapping):
                endpoint = {}
            stage_elapsed_steps = self._c2a_staged_stage_elapsed_steps(
                melt.campaign_hour
            )
            stage_elapsed_h = self._process_time_at_step(stage_elapsed_steps)
            duration_steps = stage_plan[stage_idx][2]
            min_hold_h = self._float(
                endpoint.get('min_hold_h', endpoint.get('min_hold_hr')),
                1.0,
            )
            min_hold_steps = self._process_step_limit(min_hold_h)
            log_slope_epsilon = (
                self._c2a_staged_stage_depletion_log_slope_epsilon_per_hr(stage)
            )
            if log_slope_epsilon > 0.0:
                log_slope_complete = self._c2a_staged_log_slope_depletion_complete(
                    species=species,
                    evap_flux=evap_flux,
                    epsilon_per_hr=log_slope_epsilon,
                )
                depletion_complete = (
                    stage_elapsed_steps >= min_hold_steps
                    and log_slope_complete
                )
                depletion_reason = 'depletion_log_slope'
            elif legacy_fraction > 0.0:
                for species_name in species:
                    raw_current = evap_flux.species_kg_hr.get(species_name, 0.0)
                    current = max(0.0, self._float(raw_current, 0.0))
                    previous = self._c2a_staged_peak_flux_by_species.get(
                        species_name,
                        0.0,
                    )
                    if current > previous:
                        self._c2a_staged_peak_flux_by_species[species_name] = current

                # Legacy replay: peak-flux-relative epsilon. New optimizer
                # surfaces use cumulative-yield log slope instead.
                observed_peaks = {
                    species_name: peak
                    for species_name, peak in self._c2a_staged_peak_flux_by_species.items()
                    if species_name in species and peak > 0.0
                }
                depletion_complete = (
                    stage_elapsed_steps >= min_hold_steps
                    and bool(observed_peaks)
                    and all(
                        max(
                            0.0,
                            self._float(
                                evap_flux.species_kg_hr.get(species_name, 0.0),
                                0.0,
                            ),
                        ) <= legacy_fraction * peak
                        for species_name, peak in observed_peaks.items()
                    )
                )
                depletion_reason = 'legacy_flux_decay'
            else:
                depletion_complete = False
                depletion_reason = 'duration_cap_timeout'
            # The cap is D process hours from this stage's start. Counting
            # steps reaches the first end-of-step at or beyond D; at one-hour
            # dt this remains the original duration_h tick.
            stage_timeout = stage_elapsed_steps >= duration_steps
            final_stage = stage_idx >= len(stages) - 1
            if depletion_complete or stage_timeout:
                reason = depletion_reason if depletion_complete else 'duration_cap_timeout'
                self.last_c2a_staged_termination = {
                    'reason': reason,
                    'stage': self._c2a_staged_stage_label(stage),
                    'stage_idx': stage_idx,
                    'campaign_hour': int(melt.campaign_hour),
                    'stage_elapsed_h': (
                        int(stage_elapsed_h)
                        if self._process_dt_h == 1.0
                        else float(stage_elapsed_h)
                    ),
                    'cumulative_yield_mol_by_species': dict(
                        self._c2a_staged_cumulative_yield_mol_by_species
                    ),
                    'log_slope_per_hr_by_species': dict(
                        self._c2a_staged_last_log_slope_by_species
                    ),
                }
                if final_stage and stage_elapsed_steps >= duration_steps:
                    rounding_flag = self._c2a_staged_rounded_duration_flag(
                        stage_plan,
                        completed_campaign_steps,
                    )
                    if rounding_flag is not None:
                        self.last_c2a_staged_termination['flags'] = [
                            rounding_flag
                        ]
                if final_stage:
                    return self._end_at(
                        "endpoint_met" if depletion_complete else "time_cap",
                        detail=reason,
                    )
                self._c2a_staged_stage_idx = stage_idx + 1
                self._c2a_staged_stage_start_hour = self._process_time_at_step(
                    self._completed_process_step_count(melt)
                )
                self._c2a_staged_peak_flux_by_species = {}
                self._c2a_staged_cumulative_yield_mol_by_species = {}
                self._c2a_staged_last_log_slope_by_species = {}
                return False
            if completed_campaign_steps >= max_hold_steps:
                rounding_flag = self._c2a_staged_rounded_duration_flag(
                    stage_plan,
                    completed_campaign_steps,
                )
                self.last_c2a_staged_termination = {
                    'reason': 'max_hold_ceiling',
                    'stage': self._c2a_staged_stage_label(stage),
                    'stage_idx': stage_idx,
                    'campaign_hour': int(melt.campaign_hour),
                }
                if rounding_flag is not None:
                    self.last_c2a_staged_termination['flags'] = [rounding_flag]
                return self._end_at("time_cap", detail="max_hold_ceiling")
            return False

        elif campaign == CampaignPhase.C2B:
            soft = self._configured_endpoint(campaign, 'soft_endpoint')
            min_hold_hr = self._float(
                ovr.get('min_hold_hr'),
                self._endpoint_float(campaign, soft, 'min_hold_hr'),
            )
            threshold_kg_hr = self._float(
                ovr.get('threshold_kg_hr'),
                self._endpoint_float(campaign, soft, 'threshold_kg_hr'),
            )
            max_hold_hr = self._max_hold_hr(campaign)
            species = str(soft.get('species', ''))
            if not species:
                raise ValueError('C2B.soft_endpoint.species is required')
            rate = float(evap_flux.species_kg_hr.get(species, 0.0))
            # SC-109: missing species key / never-above-threshold rate is not
            # depletion. Require a prior authorized high sample before low-rate
            # soft completion (C4 signal_armed pattern).
            signal_armed = self._evap_species_signal_armed(
                record,
                CampaignPhase.C2B,
                species,
                threshold_kg_hr,
                current_rate=rate,
            )
            if (
                signal_armed
                and self._process_step_count_at_hour(melt.campaign_hour)
                >= self._process_step_limit(min_hold_hr)
            ):
                rate = self._require_finite_nonnegative_depletion_signal(
                    rate,
                    name=f'C2B.{species}_kg_hr',
                    unit='kg/hr',
                )
                if rate < threshold_kg_hr:
                    return self._end_at("endpoint_met", detail="signal_depleted")
            if completed_campaign_steps >= self._process_step_limit(
                max_hold_hr
            ):
                return self._end_at("time_cap", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C3_K:
            if record.path == 'A_staged':
                staged_duration_h = self._float(
                    self._campaign_overrides(campaign).get('staged_duration_h'),
                    self._configured_max_hold_hr(campaign, 'C3_K', 'A_staged'),
                )
                # The staged policy historically truncates duration to whole
                # hours at dt_h == 1; subhour paths retain its configured
                # duration, then the shared limit helper owns step rounding.
                staged_duration_h = max(
                    1.0,
                    float(int(staged_duration_h))
                    if self._process_dt_h == 1.0
                    else staged_duration_h,
                )
                staged_duration_steps = self._process_step_limit(
                    staged_duration_h
                )
                if (
                    self._completed_process_step_count(melt)
                    >= staged_duration_steps
                ):
                    return self._end_at("endpoint_met", detail="staged_duration")
            path_key = 'A' if record.path == 'A' else 'default'
            max_hold_hr = self._configured_max_hold_hr(
                campaign, 'C3_K', path_key)
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("endpoint_met", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C3_NA:
            # Autoreview r6 P2 (2026-05-27): the V1c-recipe-retune
            # migration retargeted ``C2A_STAGED -> C3_NA`` (was
            # ``C2A_STAGED -> C3_K`` pre-V1c) and the
            # ``na_shuttle_stage`` override now sets
            # ``staged_duration_h`` as the cool cleanup endpoint.  The
            # C3_K branch above honors the override via the
            # ``record.path == 'A_staged'`` check; this branch did not,
            # so staged runs (``record.path == 'A_staged'``) fell into
            # the ``else`` arm of the ternary and ran C3_NA for the
            # default 35 hours instead of the intended ~3-hour cool
            # cleanup.  Mirror the C3_K handling so the staged endpoint
            # is honored at its configured value.
            if record.path == 'A_staged':
                staged_duration_h = self._float(
                    self._campaign_overrides(campaign).get('staged_duration_h'),
                    self._configured_max_hold_hr(campaign, 'C3_NA', 'A_staged'),
                )
                # The staged policy historically truncates duration to whole
                # hours at dt_h == 1; subhour paths retain its configured
                # duration, then the shared limit helper owns step rounding.
                staged_duration_h = max(
                    1.0,
                    float(int(staged_duration_h))
                    if self._process_dt_h == 1.0
                    else staged_duration_h,
                )
                staged_duration_steps = self._process_step_limit(
                    staged_duration_h
                )
                if (
                    self._completed_process_step_count(melt)
                    >= staged_duration_steps
                ):
                    return self._end_at("endpoint_met", detail="staged_duration")
            path_key = 'A' if record.path == 'A' else 'default'
            max_hold_hr = self._configured_max_hold_hr(
                campaign, 'C3_NA', path_key)
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("endpoint_met", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C4:
            soft = self._configured_endpoint(campaign, 'soft_endpoint')
            min_hold_hr = self._float(
                ovr.get('min_hold_hr'),
                self._endpoint_float(campaign, soft, 'min_hold_hr'),
            )
            threshold_kg_hr = self._endpoint_float(
                campaign, soft, 'threshold_kg_hr')
            max_hold_hr = self._max_hold_hr(campaign)
            species = str(soft.get('species', ''))
            if not species:
                raise ValueError('C4.soft_endpoint.species is required')
            rate = evap_flux.species_kg_hr.get(species, 0.0)
            raw_na_limit = self.setpoints.get(
                'outdoor_alkali_loss_limit_fraction_of_feed'
            )
            if not is_declared_real_scalar(raw_na_limit):
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_outdoor_alkali_limit_missing',
                    'detail': (
                        'outdoor_alkali_loss_limit_fraction_of_feed is required'
                    ),
                })
            na_limit_fraction = float(raw_na_limit)
            if (
                not math.isfinite(na_limit_fraction)
                or not 0.0 <= na_limit_fraction <= 1.0
            ):
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_outdoor_alkali_limit_invalid',
                    'value': na_limit_fraction,
                    'detail': (
                        'outdoor_alkali_loss_limit_fraction_of_feed must be '
                        'finite and between 0 and 1'
                    ),
                })
            if atom_ledger is None:
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_feed_na_ledger_missing',
                    'required_accounts': [
                        'process.cleaned_melt',
                        'process.raw_feedstock',
                        'reservoir.reagent.*',
                    ],
                })
            try:
                feed_na_atom_mol = sum(
                    float(load.origin_atom_moles.get(origin, {}).get('Na', 0.0))
                    for load in atom_ledger.external_loads
                    for origin in ('feedstock', 'reagent')
                )
                melt_atoms = atom_ledger.atom_moles_by_account(
                    'process.cleaned_melt'
                )
                residual_na_atom_mol = float(melt_atoms.get('Na', 0.0))
                residual_mg_atom_mol = float(melt_atoms.get('Mg', 0.0))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_feed_na_ledger_invalid',
                    'detail': str(exc),
                }) from exc
            if any(
                not math.isfinite(amount) or amount < 0.0
                for amount in (
                    feed_na_atom_mol,
                    residual_na_atom_mol,
                    residual_mg_atom_mol,
                )
            ):
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_feed_na_ledger_invalid',
                    'feed_Na_atom_mol': feed_na_atom_mol,
                    'residual_Na_atom_mol': residual_na_atom_mol,
                    'residual_Mg_atom_mol': residual_mg_atom_mol,
                })
            if feed_na_atom_mol == 0.0 and residual_na_atom_mol > 0.0:
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_feed_na_inventory_missing',
                    'account': 'process.cleaned_melt',
                    'residual_Na_atom_mol': residual_na_atom_mol,
                })
            na_molar_mass = _species_molar_mass_kg_per_mol('Na')
            mg_molar_mass = _species_molar_mass_kg_per_mol('Mg')
            if na_molar_mass is None or mg_molar_mass is None:
                raise CampaignC4EndpointRefusal({
                    'reason_refused': 'c4_residual_molar_mass_missing',
                    'species': [
                        name
                        for name, value in (
                            ('Na', na_molar_mass), ('Mg', mg_molar_mass)
                        )
                        if value is None
                    ],
                })

            # Feed Na is all Na from external lots with feedstock or reagent
            # origin, including the batch charge loaded to
            # `process.raw_feedstock` and additives loaded to
            # `reservoir.reagent.*`. Recycled transfers are not counted again.
            # The numerator is Na atoms in `process.cleaned_melt`; both terms
            # are mol-atoms, so the threshold is fraction × feed Na
            # [mol-atoms]. At a zero fraction only zero residual qualifies.
            na_limit_atom_mol = na_limit_fraction * feed_na_atom_mol

            def residual_fields(flag: str) -> dict[str, object]:
                return {
                    'feed_na_atom_mol': feed_na_atom_mol,
                    'na_endpoint_threshold_atom_mol': na_limit_atom_mol,
                    'residual_melt': {
                        'Na_kg': residual_na_atom_mol * na_molar_mass,
                        'Mg_kg': residual_mg_atom_mol * mg_molar_mass,
                        'flag': flag,
                    },
                }

            if residual_na_atom_mol <= na_limit_atom_mol:
                window_low_C, window_high_C = self._c4_temperature_window()
                completed_window_steps = sum(
                    snapshot.campaign == CampaignPhase.C4
                    and window_low_C <= float(snapshot.temperature_C) <= window_high_C
                    for snapshot in record.snapshots
                ) + int(
                    window_low_C <= float(melt.temperature_C) <= window_high_C
                )
                # This is elapsed in-window process time. Each historical or
                # current step contributes dt_h; at one-hour dt the step count
                # remains the exact hourly snapshot count.
                completed_window_hr = self._process_time_at_step(
                    completed_window_steps
                )
                self.last_c4_termination = {
                    'outcome': 'endpoint_met',
                    'stop_reason': 'endpoint_met',
                    'species': 'Na',
                    'threshold_fraction_of_feed': na_limit_fraction,
                    'completed_window_hr': completed_window_hr,
                    **residual_fields('endpoint_met'),
                }
                return self._end_at("endpoint_met", detail="na_residual")
            window_low_C, window_high_C = self._c4_temperature_window()
            requested_window_C = [window_low_C, window_high_C]
            acquisition_limit_hr, acquisition_limit_source = (
                self._c4_target_acquisition_limit()
            )
            process_limit_hr, process_limit_source = (
                self._c4_process_wall_clock_limit()
            )
            c4_snapshots = [
                snapshot
                for snapshot in record.snapshots
                if snapshot.campaign == CampaignPhase.C4
            ]
            prior_acquisition_indexes = [
                index
                for index, snapshot in enumerate(c4_snapshots)
                if float(snapshot.temperature_C) >= window_low_C
            ]
            current_acquired = float(melt.temperature_C) >= window_low_C
            if not prior_acquisition_indexes and not current_acquired:
                # max_target_acquisition_hr budgets preheat *opportunity* in
                # process steps, not wall-clock time.
                # while Loop-3 zeros the ramp for overhead-holdup drain
                # (see _c4_acquisition_opportunity_steps). Wall campaign hours
                # remain in the diagnostic for operator forensics.
                # Empty history returns completed process steps. For recorded
                # history, every non-held snapshot contributes one step; at
                # dt_h == 1 this is the original snapshot count.
                acquisition_opportunity_steps = (
                    self._c4_acquisition_opportunity_steps(
                        completed_campaign_steps=(
                            self._completed_process_step_count(melt)
                        ),
                        c4_snapshots=c4_snapshots,
                        transport_state=transport_state,
                        current_acquired=current_acquired,
                    )
                )
                # Held-hours bound (b-147 dual C4-review P1, 2026-08-07): the
                # opportunity clock excludes transport-hold hours, so a
                # PERMANENT transport hold (zero-capacity or regenerating
                # holdup) would freeze opportunity and spin C4 forever — the
                # inverse of the liveness hole the clock fixed.
                # Premise: held hours = wall hours − opportunity hours; a
                # finite holdup drain contributes finitely, a permanent hold
                # grows without bound. Algebra: end C4 as a time cap when held ≥
                # acquisition_limit + process_limit (both setpoint-sourced;
                # a flat wall-hours cap would trip the honest CI Pref_GF path
                # before its acquisition window).
                # Unit: hours. Sanity: CI path holds ~50-90 h (17 kg holdup
                # at ~0.35 kg/hr) < 100 h budget, unaffected; a plant held
                # 100+ hours with no ramp ends C4 as a flagged time cap.
                held_process_steps = (
                    self._completed_process_step_count(melt)
                    - acquisition_opportunity_steps
                )
                held_process_limit_steps = self._process_step_limit(
                    acquisition_limit_hr + process_limit_hr
                )
                if held_process_steps >= held_process_limit_steps:
                    diagnostic = {
                        'outcome': C4_PREHEAT_WALL_CLOCK_EXHAUSTED_REFUSAL_REASON,
                        'stop_reason': 'time_cap',
                        'requested_window_C': requested_window_C,
                        'temperature_C': float(melt.temperature_C),
                        'elapsed_hours': completed_campaign_hour,
                        'completed_campaign_hour': completed_campaign_hour,
                        'acquisition_opportunity_hr': self._process_time_at_step(
                            acquisition_opportunity_steps
                        ),
                        'completed_window_hr': 0.0,
                        'acquisition_limit_hr': acquisition_limit_hr,
                        'acquisition_limit_source': acquisition_limit_source,
                        'process_wall_clock_limit_hr': process_limit_hr,
                        'process_wall_clock_limit_source': (
                            process_limit_source
                        ),
                    }
                    if transport_state is not None:
                        diagnostic['binding_transport_state'] = dict(
                            transport_state
                        )
                    diagnostic.update(residual_fields('time_cap'))
                    self.last_c4_termination = diagnostic
                    return self._end_at(
                        "time_cap", detail=C4_PREHEAT_WALL_CLOCK_EXHAUSTED_REFUSAL_REASON,
                    )
                if acquisition_opportunity_steps >= self._process_step_limit(
                    acquisition_limit_hr
                ):
                    diagnostic = {
                        'outcome': C4_TARGET_WINDOW_ACQUISITION_REFUSAL_REASON,
                        'stop_reason': 'time_cap',
                        'requested_window_C': requested_window_C,
                        'temperature_C': float(melt.temperature_C),
                        'elapsed_hours': self._process_time_at_step(
                            acquisition_opportunity_steps
                        ),
                        'completed_campaign_hour': completed_campaign_hour,
                        'acquisition_opportunity_hr': self._process_time_at_step(
                            acquisition_opportunity_steps
                        ),
                        'completed_window_hr': 0.0,
                        'acquisition_limit_hr': acquisition_limit_hr,
                        'acquisition_limit_source': acquisition_limit_source,
                    }
                    if transport_state is not None:
                        diagnostic['binding_transport_state'] = dict(
                            transport_state
                        )
                    diagnostic.update(residual_fields('time_cap'))
                    self.last_c4_termination = diagnostic
                    return self._end_at(
                        "time_cap", detail=C4_TARGET_WINDOW_ACQUISITION_REFUSAL_REASON,
                    )
                return False

            current_in_window = (
                window_low_C
                <= float(melt.temperature_C)
                <= window_high_C
            )
            prior_in_window = [
                snapshot
                for snapshot in c4_snapshots
                if window_low_C
                <= float(snapshot.temperature_C)
                <= window_high_C
            ]
            # C4's min/max hold limits are process hours. Multiplying the
            # in-window step count by dt_h avoids float-sum drift; at dt_h == 1
            # this is the same one-hour-per-snapshot window as before.
            completed_window_steps = len(prior_in_window) + int(current_in_window)
            completed_window_hr = self._process_time_at_step(
                completed_window_steps
            )
            if prior_acquisition_indexes:
                # Wall-clock time includes the first acquired interval and
                # every C4 interval through the current step. At dt_h == 1,
                # this matches the prior completed-hour/index expression.
                process_elapsed_steps = (
                    len(c4_snapshots) - prior_acquisition_indexes[0] + 1
                )
            else:
                process_elapsed_steps = 1
            process_elapsed_hr = self._process_time_at_step(
                process_elapsed_steps
            )
            signal_armed = any(
                window_low_C
                <= float(snapshot.temperature_C)
                <= window_high_C
                and float(
                    getattr(snapshot, 'evap_flux', EvaporationFlux())
                    .species_kg_hr.get(species, 0.0)
                ) > threshold_kg_hr
                for snapshot in c4_snapshots
            ) or (current_in_window and rate > threshold_kg_hr)
            if (
                current_in_window
                and signal_armed
                and completed_window_steps >= self._process_step_limit(
                    min_hold_hr
                )
            ):
                rate = self._require_finite_nonnegative_depletion_signal(
                    rate,
                    name=f'C4.{species}_kg_hr',
                    unit='kg/hr',
                )
                if rate < threshold_kg_hr:
                    self.last_c4_termination = {
                        'outcome': 'mg_signal_depleted',
                        'stop_reason': 'mg_signal_depleted',
                        'species': species,
                        'rate_kg_hr': float(rate),
                        'threshold_kg_hr': threshold_kg_hr,
                        'completed_window_hr': completed_window_hr,
                        'process_elapsed_hr': process_elapsed_hr,
                        **residual_fields('mg_signal_depleted'),
                    }
                    return self._end_at("endpoint_met", detail="mg_signal_depleted")
            if (
                current_in_window
                and completed_window_steps >= self._process_step_limit(
                    max_hold_hr
                )
            ):
                outcome = (
                    'max_hold_signal_not_depleted'
                    if signal_armed
                    else 'max_hold_no_signal'
                )
                self.last_c4_termination = {
                    'outcome': outcome,
                    'stop_reason': 'time_cap',
                    'species': species,
                    'rate_kg_hr': float(rate),
                    'threshold_kg_hr': threshold_kg_hr,
                    'completed_window_hr': completed_window_hr,
                    'process_elapsed_hr': process_elapsed_hr,
                    **residual_fields('time_cap'),
                }
                return self._end_at("time_cap", detail=outcome)

            if process_elapsed_steps >= self._process_step_limit(
                process_limit_hr
            ):
                # Preserve the specific wall-clock outcome:
                # - still in-window at the process ceiling → wall-clock
                #   exhaustion (operator max_hold can exceed this ceiling via
                #   max_hours override; the process wall is the hard cap)
                # - acquired then left the window → process window lost
                cap_outcome = (
                    C4_PROCESS_WALL_CLOCK_EXHAUSTED_REFUSAL_REASON
                    if current_in_window
                    else C4_PROCESS_WINDOW_LOST_REFUSAL_REASON
                )
                self.last_c4_termination = {
                    'outcome': cap_outcome,
                    'stop_reason': 'time_cap',
                    'requested_window_C': requested_window_C,
                    'temperature_C': float(melt.temperature_C),
                    'elapsed_hours': process_elapsed_hr,
                    'completed_window_hr': completed_window_hr,
                    'process_wall_clock_limit_hr': process_limit_hr,
                    'process_wall_clock_limit_source': process_limit_source,
                    'operator_max_hold_hr': float(max_hold_hr),
                    'current_in_window': bool(current_in_window),
                    **residual_fields('time_cap'),
                }
                if transport_state is not None:
                    self.last_c4_termination['binding_transport_state'] = dict(
                        transport_state
                    )
                return self._end_at("time_cap", detail=cap_outcome)
            return False

        elif campaign == CampaignPhase.C5:
            endpoint = self._configured_endpoint(campaign, 'endpoint')
            if record.branch == 'two':
                branch_cfg = self._campaign_config(campaign).get('branch_two', {})
                default_cap_V = self._float(branch_cfg.get('max_voltage_V'), 1.6)
                max_hold_hr = self._configured_max_hold_hr(
                    campaign, 'branch_two')
            else:
                branch_cfg = self._campaign_config(campaign).get('branch_one', {})
                default_cap_V = self._float(branch_cfg.get('max_voltage_V'), 2.5)
                max_hold_hr = self._configured_max_hold_hr(
                    campaign, 'branch_one')
            configured_cap_V = (
                mre_ladder.coerce_mre_decomposition_voltage(
                    getattr(melt, 'mre_max_voltage_V', 0.0)
                )
                or 0.0
            )
            voltage_cap_V = (
                configured_cap_V if configured_cap_V > 0.0 else default_cap_V
            )
            at_cap_margin_V = self._float(
                endpoint.get('at_voltage_margin_V'),
                mre_ladder.C5_DEPLETION_AT_CAP_MARGIN_V,
            )
            threshold_A = self._float(
                endpoint.get('threshold_A'),
                mre_ladder.C5_DEPLETION_LOW_CURRENT_A,
            )
            consecutive_hours = int(
                self._float(
                    endpoint.get('consecutive_hours'),
                    mre_ladder.C5_DEPLETION_CONSECUTIVE_HOURS,
                )
            )
            if getattr(melt, 'mre_c5_ladder_complete', False):
                return self._end_at("endpoint_met", detail="ladder_complete")
            # The cell dispatches at the stage cap for every ladder hold, so
            # at-cap alone no longer discriminates; low-current only counts
            # as an endpoint signal on the FINAL declared rung (earlier
            # rungs' depletion is the ladder-advance logic's job).
            at_cap = (
                melt.mre_voltage_V >= (voltage_cap_V - at_cap_margin_V)
                and getattr(melt, 'mre_c5_on_final_rung', None) is not False
            )
            # SC-109: consecutive low current is decay only after a prior
            # high-current sample; continuous-zero must not soft-complete.
            signal_armed = self._mre_current_signal_armed(
                record,
                CampaignPhase.C5,
                threshold_A,
                declared_rung_V=float(
                    getattr(melt, 'mre_declared_rung_V', 0.0) or 0.0
                ),
            )
            if at_cap and signal_armed:
                current_A = self._require_finite_nonnegative_depletion_signal(
                    melt.mre_current_A,
                    name='C5.mre_current_A',
                    unit='A',
                )
                if current_A < threshold_A:
                    low_current_steps = (
                        self._process_step_count_at_hour(
                            melt.mre_low_current_hours
                        )
                        + 1
                    )
                    melt.mre_low_current_hours = (
                        low_current_steps
                        if self._process_dt_h == 1.0
                        else self._process_time_at_step(low_current_steps)
                    )
                else:
                    low_current_steps = 0
                    melt.mre_low_current_hours = 0
            else:
                low_current_steps = 0
                melt.mre_low_current_hours = 0
            if low_current_steps >= self._process_step_limit(consecutive_hours):
                return self._end_at("endpoint_met", detail="low_current")
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("time_cap", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C6:
            hold_target_C, _ = self.get_temp_target(
                campaign, melt.campaign_hour, melt)
            at_hold_target = self.c6_at_hold_target(
                hold_target_C,
                melt.temperature_C,
            )
            acquisition_limit_hr, limit_source = (
                self._c6_target_acquisition_limit()
            )
            if completed_campaign_steps >= self._process_step_limit(
                acquisition_limit_hr
            ):
                if not at_hold_target:
                    diagnostic = {
                        'reason_refused': C6_HOLD_ACQUISITION_REFUSAL_REASON,
                        'unacquired_hold_target_C': hold_target_C,
                        'temperature_C': float(melt.temperature_C),
                        'completed_campaign_hour': completed_campaign_hour,
                        'acquisition_limit_hr': acquisition_limit_hr,
                        'acquisition_limit_source': limit_source,
                    }
                    if transport_state is not None:
                        diagnostic['binding_transport_state'] = dict(
                            transport_state
                        )
                    raise CampaignHoldAcquisitionRefusal(diagnostic)
                if limit_source == 'operator_override:C6.max_hours':
                    # The current at-target tick dispatched the provider before
                    # endpoint evaluation, so the operator wall clock can end
                    # C6 without misclassifying preheat as reaction hold.
                    return self._end_at("time_cap", detail="operator_wall")
            if not at_hold_target:
                return False
            # Count at-target process intervals. At dt_h == 1 this current
            # interval plus prior at-target snapshots is the former hourly
            # hold count; below one hour, duration limits are step counts.
            completed_hold_steps = 1 + sum(
                1
                for snapshot in record.snapshots
                if snapshot.campaign == CampaignPhase.C6
                and snapshot.c6_at_hold_target
            )
            composition_endpoint = self._configured_endpoint(
                campaign, 'composition_endpoint')
            min_hold_hr = self._float(ovr.get('min_hold_hr'), 0.0)
            species = composition_endpoint.get('species', [])
            if not isinstance(species, list) or not species:
                raise ValueError(
                    'C6.composition_endpoint.species must be a list')
            threshold_wt_pct = self._endpoint_float(
                campaign, composition_endpoint, 'threshold_wt_pct')
            max_hold_hr = self._configured_max_hold_hr(campaign)
            comp = melt.composition_wt_pct()
            refractory_pct = sum(comp.get(str(name), 0.0) for name in species)
            if (
                completed_hold_steps >= self._process_step_limit(min_hold_hr)
                and refractory_pct < threshold_wt_pct
            ):
                return self._end_at("endpoint_met", detail="composition_endpoint")
            if (
                completed_hold_steps >= self._process_step_limit(max_hold_hr)
            ):
                return self._end_at("time_cap", detail="max_hold")
            return False

        elif campaign == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            max_hold_hr = self._max_hold_hr(campaign)
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("endpoint_met", detail="max_hold")
            return False

        elif campaign == CampaignPhase.MRE_BASELINE:
            soft = self._configured_endpoint(campaign, 'soft_endpoint')
            min_voltage_V = self._endpoint_float(
                campaign, soft, 'min_voltage_V')
            threshold_A = self._endpoint_float(campaign, soft, 'threshold_A')
            consecutive_hours = int(self._endpoint_float(
                campaign, soft, 'consecutive_hours'))
            max_hold_hr = self._configured_max_hold_hr(campaign)
            # SC-109: low-current consecutive hours require prior peak arming.
            signal_armed = self._mre_current_signal_armed(
                record,
                CampaignPhase.MRE_BASELINE,
                threshold_A,
                min_voltage_V=min_voltage_V,
            )
            if (
                melt.mre_voltage_V >= min_voltage_V
                and melt.mre_current_A < threshold_A
                and signal_armed
            ):
                low_current_steps = (
                    self._process_step_count_at_hour(
                        melt.mre_low_current_hours
                    )
                    + 1
                )
                melt.mre_low_current_hours = (
                    low_current_steps
                    if self._process_dt_h == 1.0
                    else self._process_time_at_step(low_current_steps)
                )
            else:
                low_current_steps = 0
                melt.mre_low_current_hours = 0
            if low_current_steps >= self._process_step_limit(consecutive_hours):
                return self._end_at("endpoint_met", detail="low_current")
            if completed_campaign_steps >= self._process_step_limit(max_hold_hr):
                return self._end_at("time_cap", detail="max_hold")
            return False

        if campaign in (CampaignPhase.IDLE, CampaignPhase.COMPLETE):
            return False
        raise CampaignEndCapMissing(
            getattr(campaign, "name", None) or str(campaign)
        )

    # ------------------------------------------------------------------
    # Campaign transitions
    # ------------------------------------------------------------------

    def _get_next_after_c5(
        self,
        record: BatchRecord,
    ) -> Optional[CampaignPhase]:
        if record.branch == 'two':
            if self._is_noninteractive_test_batch(record):
                self._record_auto_decision(
                    record, DecisionType.C6_PROCEED, 'yes')
                return CampaignPhase.C6
            return None
        return CampaignPhase.COMPLETE

    @staticmethod
    def _truthy_config(value) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {'1', 'true', 'yes', 'on'}
        return bool(value)

    def _c7_enabled(self, record: BatchRecord) -> bool:
        if getattr(record, 'branch', '') != 'two':
            return False
        cfg = self._campaign_config(CampaignPhase.C7_CA_ALUMINOTHERMIC)
        ovr = self._campaign_overrides(CampaignPhase.C7_CA_ALUMINOTHERMIC)
        enabled = self._truthy_config(ovr.get('enabled', cfg.get('enabled', False)))
        if not enabled:
            return False
        c4_cfg = self._campaign_config(CampaignPhase.C4)
        ca_harvest = c4_cfg.get('optional_Ca_harvest', {})
        if isinstance(ca_harvest, Mapping) and self._truthy_config(
            ca_harvest.get('enabled', False)
        ):
            raise ValueError('c4_ca_harvest_conflicts_with_c7')
        return True

    def get_next_campaign(self, current: CampaignPhase,
                          record: BatchRecord) -> Optional[CampaignPhase]:
        """
        Determine the next campaign after the current one ends.

        Returns:
            CampaignPhase for the next campaign,
            CampaignPhase.COMPLETE if the batch is done,
            or None if a decision is needed first.
        """
        # --- MRE-only track: skip pyrolysis campaigns entirely ---
        # After C0 (degas), go straight to MRE_BASELINE. No C0b, no decisions.
        if record.track == 'mre_baseline':
            if current in (CampaignPhase.C0, CampaignPhase.C0B):
                return CampaignPhase.MRE_BASELINE
            elif current == CampaignPhase.MRE_BASELINE:
                return CampaignPhase.COMPLETE
            else:
                return CampaignPhase.COMPLETE

        # --- Pyrolysis track ---
        if current == CampaignPhase.C0:
            # Check if P-cleanup is needed
            # For simplicity, always do C0b for lunar feedstocks
            return CampaignPhase.C0B

        elif current == CampaignPhase.C0B:
            # Seal volatiles train gate valve
            # Decision needed: Path A or B
            if self._is_noninteractive_test_batch(record):
                record.path = 'A_staged'
                self._record_auto_decision(record, DecisionType.PATH_AB, 'A_staged')
                return CampaignPhase.C2A_STAGED
            return None  # Triggers PATH_AB decision

        elif current == CampaignPhase.C2A:
            if record.path in ('A_post_mg_boiloff', 'B'):
                # Final no-MRE C2A bake-out complete (path B only ever
                # reaches C2A as this final pass; its first extraction leg
                # is C2B). The pass is NOT the batch terminal: C6 (Al via
                # Mg thermite) needs no electrolysis, so skipping C5 must
                # not skip C6 (Mandate section 2; C6 reachability is a B1
                # regen gate criterion). Route through the after-C5 logic:
                # branch 'two' offers/auto-decides C6_PROCEED, everything
                # else completes as before.
                return self._get_next_after_c5(record)
            # After Path A C2A → C3 (K phase)
            return CampaignPhase.C3_K

        elif current == CampaignPhase.C2A_STAGED:
            # Staged Path A cools before handing residual FeO to the V1c
            # Na-only cleanup window. K/FeO is refused at this temperature.
            scoped = self._c2a_staged_c3_na_scoped_overrides()
            self._pending_c3_na_scoped_overrides = scoped or None
            record.path = 'A_staged'
            return CampaignPhase.C3_NA

        elif current == CampaignPhase.C2B:
            # After Path B C2B → C3 (K phase)
            return CampaignPhase.C3_K

        elif current == CampaignPhase.C3_K:
            if record.path == 'A_staged':
                return CampaignPhase.COMPLETE
            # K phase → Na phase
            return CampaignPhase.C3_NA

        elif current == CampaignPhase.C3_NA:
            # After C3 → Branch decision needed
            if self._is_noninteractive_test_batch(record):
                record.branch = 'two'
                self._record_auto_decision(
                    record, DecisionType.BRANCH_ONE_TWO, 'two')
                return CampaignPhase.C4
            return None  # Triggers BRANCH_ONE_TWO decision

        elif current == CampaignPhase.C4:
            if self.c5_enabled:
                return CampaignPhase.C5
            # Canonical no-MRE path: Mg is selectively recovered before the
            # final high-temperature pyrolysis ramp.  Reuse C2A physics with a
            # scoped, derived schedule.  The configured band midpoints need
            # 12 h for the catalogued 1150->1320 C post-shuttle floor at
            # 15 C/h and 70 h for 1320->1843 C at 7.5 C/h.  The 160 h hard
            # cap is the conservative slow-band schedule (132 h) plus the
            # existing 28 h extraction window.  The path marker prevents a C3
            # loop.
            self._pending_post_mg_c2a_overrides = {
                'min_hold_hr': 82.0,
                'max_hours': 160.0,
            }
            # Mark A-family paths for the final-pass C2A successor above;
            # path 'B' keeps its operator-chosen record (the marker used to
            # clobber it, corrupting the reported path).
            if record.path != 'B':
                record.path = 'A_post_mg_boiloff'
            return CampaignPhase.C2A

        elif current == CampaignPhase.C5:
            return self._get_next_after_c5(record)

        elif current == CampaignPhase.C6:
            if self._c7_enabled(record):
                self._record_auto_decision(record, DecisionType.C7_PROCEED, 'yes')
                return CampaignPhase.C7_CA_ALUMINOTHERMIC
            return CampaignPhase.COMPLETE

        elif current == CampaignPhase.C7_CA_ALUMINOTHERMIC:
            return CampaignPhase.COMPLETE

        elif current == CampaignPhase.MRE_BASELINE:
            return CampaignPhase.COMPLETE

        return CampaignPhase.COMPLETE

    def get_decision(self, current: CampaignPhase,
                     record: BatchRecord) -> DecisionPoint:
        """
        Build a DecisionPoint for the operator when a decision is needed.
        """
        if current == CampaignPhase.C0B:
            return DecisionPoint(
                decision_type=DecisionType.PATH_AB,
                options=['A', 'A_staged', 'B'],
                recommendation='A_staged',
                context=(
                    'Path A: Continuous pN₂ ramp extracts Na/K/Fe/SiO₂. '
                    'Path A_staged: staged pN₂ ramp separates alkali, '
                    'SiO, hot Fe hold, then cool Na cleanup. '
                    'Path B: pO₂-managed Fe-only pyrolysis preserving '
                    'CMAS glass for tapping as Material 1.'
                ),
            )

        elif current == CampaignPhase.C3_NA:
            branch_two_context = (
                'Branch Two (preferred): C4 Mg pyrolysis + final C2A boiloff.'
            )
            if self.c5_enabled:
                branch_two_context = (
                    'Branch Two (preferred): C4 Mg pyrolysis + C5 limited MRE '
                    '+ C6 Mg thermite. MRE ≤1.6 V, ~1200-2000 kWh/t, '
                    'electrode life 5-10x.'
                )
            branch_one_context = (
                'Branch One (fallback): skip C4 and complete pyrolysis-only '
                'when optional C5/MRE is disabled.'
            )
            if self.c5_enabled:
                branch_one_context = (
                    'Branch One (fallback): skip C4, full MRE to 2.5 V, '
                    '~2650-4050 kWh/t, electrode life 2-3x.'
                )
            return DecisionPoint(
                decision_type=DecisionType.BRANCH_ONE_TWO,
                options=['two', 'one'],
                recommendation='two',
                context=(
                    f'{branch_two_context} {branch_one_context}'
                ),
            )

        elif current == CampaignPhase.C5 or (
            current == CampaignPhase.C2A
            and record.path in ('A_post_mg_boiloff', 'B')
            and record.branch == 'two'
        ):
            # The final no-MRE C2A bake-out pauses here on branch two (the
            # C6-continue routing, 2026-07-22): without this case the
            # decision surface fell through to ROOT_BRANCH mid-run and web/
            # interactive sessions parked forever (web-terminal-triage).
            return DecisionPoint(
                decision_type=DecisionType.C6_PROCEED,
                options=['yes', 'no'],
                recommendation='yes',
                context=(
                    'Proceed with C6 Mg thermite reduction? '
                    'Requires ~50-60 kg Mg from inventory. '
                    'Produces Al (+ Ti alloy if TiO₂ retained).'
                ),
            )

        elif current == CampaignPhase.C6 and self._c7_enabled(record):
            return DecisionPoint(
                decision_type=DecisionType.C7_PROCEED,
                options=['yes', 'no'],
                recommendation='yes',
                context=(
                    'Proceed with default-off C7 aluminothermic Ca recovery? '
                    'Requires Al budget, hard vacuum, and the shared CF-7 '
                    'multi-metal condenser Ca shell.'
                ),
            )

        # Fallback
        return DecisionPoint(
            decision_type=DecisionType.ROOT_BRANCH,
            options=['pyrolysis', 'mre_baseline'],
            recommendation='pyrolysis',
            context='Select processing track.',
        )

    def auto_apply_sequence(
        self,
        start: CampaignPhase,
        record: BatchRecord,
    ) -> tuple[CampaignPhase, ...]:
        """Phases AUTO_APPLY will enter, using this manager's transitions.

        The walk calls ``get_next_campaign``, ``get_decision``, and
        ``decision_successor``. It does not copy caps or end criteria.
        A real evaluation drives ``check_endpoint`` through the session.
        """

        phases: list[CampaignPhase] = []
        current: Optional[CampaignPhase] = start
        seen: set[CampaignPhase] = set()
        for _ in range(len(CampaignPhase) + 1):
            if current is None or current == CampaignPhase.COMPLETE:
                break
            if current in seen:
                break
            seen.add(current)
            phases.append(current)
            nxt = self.get_next_campaign(current, record)
            if nxt is None:
                decision = self.get_decision(current, record)
                choice = decision.recommendation or (
                    decision.options[0] if decision.options else ''
                )
                nxt, updates, complete = decision_successor(
                    decision.decision_type,
                    choice,
                    c5_enabled=bool(self.c5_enabled),
                )
                for field_name, field_value in updates.items():
                    setattr(record, field_name, field_value)
                if complete or nxt is None or nxt == CampaignPhase.COMPLETE:
                    break
            elif nxt == CampaignPhase.COMPLETE:
                break
            current = nxt
        return tuple(phases)
