"""Standalone ThermoEngine MELTS backend."""

from __future__ import annotations

from typing import List, Mapping, Optional
import math
import warnings

from engines.alphamelts.domain import (
    MELTS_CASIO3_FUSION_CAVEAT_PHRASE,
    MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
    MELTS_CAO_EXCHANGE_MU_FIELD,
)
from engines.alphamelts.thermoengine import (
    THERMOENGINE_HEALTH_TIMEOUT_S,
    THERMOENGINE_WARM_CALL_TIMEOUT_S,
    ThermoEngineFO2OmittedError,
    ThermoEngineFO2UndefinedError,
    ThermoEngineIsolationError,
    ThermoEngineNonFiniteField,
    ThermoEngineNotConvergedError,
    ThermoEngineOutOfDomainError,
    ThermoEngineRefusalCause,
    ThermoEngineTimeoutCause,
    ThermoEngineTimeoutError,
    ThermoEngineTransport,
    reconstruct_thermoengine_out_of_domain_error,
    thermoengine_failure_disposition_from_exception,
    thermoengine_refusal_cause_from_exception,
    thermoengine_timeout_cause_from_exception,
)
from simulator.engine_pool import (
    EngineWorkerDied,
    EngineWorkerTimeout,
    EngineWorkerUnavailable,
)
from simulator.config import resolve_grid_engine_model
from simulator.melt_backend.alphamelts import (
    VaporPressureActivityRefusal,
    _MELTSBackendSupport,
    _h2_melt_envelope_diagnostics,
    activity_from_chem_potential,
)
from simulator.melt_backend.base import (
    EquilibriumResult,
    FO2_GAS_ONLY_NOTICE,
    RealBackendAuthority,
    RealBackendFamily,
    fo2_gas_only_diagnostic,
)
from simulator.melt_backend.pure_phase import (
    PurePhaseAccessError,
    PurePhaseProperties,
    PurePhaseUnknownSymbolError,
)
from simulator.melt_backend.pure_phase_janaf_score import (
    CASIO3_FUSION_LIQUID_RANGE_K,
    CASIO3_FUSION_SOLID_RANGE_K,
    casio3_fusion_delta_g_dcp_zero_kJ_mol,
    casio3_fusion_model_systematic_dex,
    casio3_fusion_delta_g_uncertainty_kJ_mol,
    casio3_fusion_phase_extrapolation_distances_K,
    casio3_fusion_source_summary,
)
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET, GAS_CONSTANT
from simulator.melt_backend.vaporock import VapoRockBackend
from simulator.scalar_boundary import is_declared_real_scalar

_COMMISSIONING_NOTICE_KEYS = (
    'commissioning_notice',
    'authority',
    'certified_band',
)
CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S = 5.0


def _commissioning_notice_fields(
    diagnostics: Optional[Mapping[str, object]],
) -> dict[str, object]:
    payload = dict(diagnostics or {})
    return {
        key: payload[key]
        for key in _COMMISSIONING_NOTICE_KEYS
        if key in payload
    }


THERMOENGINE_MIN_PRESSURE_BAR = 1.0e-6


def thermoengine_effective_pressure_policy(
    physical_pressure_bar: float,
) -> tuple[float, str]:
    """Return the pressure sent to ThermoEngine and its policy label."""

    pressure_bar = float(physical_pressure_bar)
    minimum_pressure = format(
        THERMOENGINE_MIN_PRESSURE_BAR,
        "g",
    ).replace("e-0", "e-")
    return (
        max(pressure_bar, THERMOENGINE_MIN_PRESSURE_BAR),
        f"ThermoEngine floor {minimum_pressure} bar",
    )


class ThermoEngineBackend(_MELTSBackendSupport, RealBackendAuthority):
    """First-class MeltBackend using ENKI ThermoEngine's spawned worker."""

    backend_name = 'thermoengine'
    real_backend_family = RealBackendFamily.THERMOENGINE
    supports_intrinsic_fO2 = True

    def __init__(self) -> None:
        super().__init__()
        self._thermoengine_transport: Optional[ThermoEngineTransport] = None
        self._thermoengine_import_error: tuple[str, str] | None = None
        self._unavailable_reason: Optional[str] = None
        self._transport_close_count = 0
        self._health_timeout_s = THERMOENGINE_HEALTH_TIMEOUT_S

    @property
    def transport(self) -> Optional[ThermoEngineTransport]:
        return self._thermoengine_transport

    @property
    def _post_equilibrium_timeout_budget_s(self) -> float:
        """Bound one optional pWo lookup across worker start, call and stop."""

        transport = self._thermoengine_transport
        if transport is None:
            return 0.0
        worker = transport._worker
        return worker._caller_future_timeout_s(
            CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S,
            worker.startup_timeout_s,
            worker.watchdog_grace_s,
        )

    def initialize(self, config: dict) -> bool:
        config = self._thermoengine_config(config)
        requested_mode = str(config.get('mode') or 'thermoengine').strip().lower()
        if requested_mode not in {'auto', 'thermoengine'}:
            raise ValueError(
                f'unsupported ThermoEngine mode: {config.get("mode")}'
            )

        self.close()
        self._mode = None
        self._engine_version = None
        self._thermoengine_transport = None
        self._thermoengine_import_error = None
        self._unavailable_reason = None
        self._model = str(config.get('model', self._model))
        self._redox_buffer = self._normalize_redox_buffer(
            config.get('fO2_buffer', config.get('redox_buffer'))
        )
        self._fo2_offset = self._optional_float(config.get('fO2_offset'))
        self._fe3fet_ratio = self._normalize_fe3fet_ratio(
            config.get('Fe3Fet_Liq', config.get('fe3fet_ratio'))
        )
        self._initialize_vapor_transport(config)
        raw_health_timeout_s = config.get(
            'thermoengine_health_timeout_s',
            THERMOENGINE_HEALTH_TIMEOUT_S,
        )
        raw_equilibrate_timeout_s = config.get(
            'thermoengine_equilibrate_timeout_s',
            THERMOENGINE_WARM_CALL_TIMEOUT_S,
        )
        for field_name, value in (
            ('thermoengine_health_timeout_s', raw_health_timeout_s),
            ('thermoengine_equilibrate_timeout_s', raw_equilibrate_timeout_s),
        ):
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise ValueError(f'{field_name} must be numeric')
        self._health_timeout_s = float(raw_health_timeout_s)
        self._initialize_vaporock_delegate()

        transport = ThermoEngineTransport(
            model_name=resolve_grid_engine_model(self._model, 'thermoengine'),
            activity_converter=activity_from_chem_potential,
            equilibrate_timeout_s=float(raw_equilibrate_timeout_s),
            health_timeout_s=self._health_timeout_s,
        )
        self._thermoengine_transport = transport
        try:
            transport.initialize()
        except Exception as exc:  # noqa: BLE001 - optional engine boundary
            self._handle_transport_initialization_failure(exc)

        health_check = getattr(transport, 'health_check', None)
        if callable(health_check):
            try:
                ok, reason = health_check(timeout_s=self._health_timeout_s)
            except Exception as exc:  # noqa: BLE001 - optional engine boundary
                self._handle_transport_initialization_failure(exc)
            if not ok:
                timeout_cause = thermoengine_timeout_cause_from_exception(
                    RuntimeError(reason)
                )
                if timeout_cause is not None:
                    self._handle_transport_initialization_failure(
                        ThermoEngineTimeoutError(
                            timeout_cause,
                            timeout_s=self._health_timeout_s,
                        )
                    )
                refusal_cause = thermoengine_refusal_cause_from_exception(
                    RuntimeError(reason)
                )
                if refusal_cause is not None:
                    self._handle_transport_initialization_failure(
                        reconstruct_thermoengine_out_of_domain_error(reason)
                    )
                self._handle_transport_initialization_failure(
                    RuntimeError(reason)
                )
        self._engine_version = transport.engine_version
        self._mode = 'thermoengine'
        self._unavailable_reason = None
        return True

    def _handle_transport_initialization_failure(
        self, exc: Exception
    ) -> None:
        disposition = thermoengine_failure_disposition_from_exception(exc)
        classified = disposition.exception
        if disposition.status != 'unavailable':
            try:
                self.close()
            except Exception as cleanup_error:  # noqa: BLE001 - preserve typed
                classified.add_note(
                    f'ThermoEngine cleanup also failed: {cleanup_error}'
                )
            if classified is exc:
                raise classified
            raise classified from exc
        self._thermoengine_import_error = (type(exc).__name__, str(exc))
        self._close_after_failure(exc)
        raise ImportError(
            f'ThermoEngine transport unavailable: {type(exc).__name__}: {exc}'
        ) from exc

    @staticmethod
    def _thermoengine_config(config: dict) -> dict:
        if not isinstance(config, Mapping):
            return {}
        merged = dict(config)
        for key in ('alphamelts', 'thermoengine'):
            nested = config.get(key)
            if isinstance(nested, Mapping):
                merged.update(nested)
        return merged

    def _initialize_vaporock_delegate(self) -> None:
        if self._vaporock_helper is None:
            self._vaporock_helper = VapoRockBackend()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            self._vaporock_helper.initialize({})
        self._vaporock_available = self._vaporock_helper.is_available()
        if not self._vaporock_available:
            from simulator.engine_local_config import warn_once_with_summary

            warn_once_with_summary(
                'simulator.melt_backend.thermoengine.vaporock_unavailable',
                'VapoRock vapor-melt library unavailable; ThermoEngine vapor '
                'pressures fall back to activity x Antoine rows; '
                'vapor_pressures_source distinguishes pure-component '
                'first-principles rows from backsolved VapoRock curve-fit rows.',
                stacklevel=2,
            )

    def close(self) -> None:
        transport = self._thermoengine_transport
        self._thermoengine_transport = None
        self._mode = None
        if transport is not None:
            transport.close()

    def _close_after_failure(self, primary_error: BaseException) -> None:
        # Count only a live adapter torn down after it had answered (or
        # was ready to). Init failures close a transport that never
        # reached mode='thermoengine' and must not look like a mid-run
        # latch: no consumer-side ok+unavailable contradiction can see
        # a death that happens before the first ok, so this counter is
        # the producer-side signal for that case.
        had_live_transport = (
            self._thermoengine_transport is not None
            and self._mode == 'thermoengine'
        )
        # ImportError is adapter death even when its text quotes a
        # refusal mark. The no-close guard is only for a live mid-run
        # physics refusal / unfinished compute — not init, and not a
        # genuine adapter-death ImportError.
        if had_live_transport and not isinstance(primary_error, ImportError):
            ood = thermoengine_refusal_cause_from_exception(primary_error)
            if ood is not None:
                raise RuntimeError(
                    'out-of-domain ThermoEngine refusal must not close the '
                    f'transport (cause={ood.value})'
                )
            timeout = thermoengine_timeout_cause_from_exception(primary_error)
            if timeout is not None:
                raise RuntimeError(
                    'unfinished ThermoEngine computation must not close the '
                    f'transport (cause={timeout.value})'
                )
        self._unavailable_reason = (
            f'ThermoEngine transport closed after '
            f'{type(primary_error).__name__}: {primary_error}'
        )
        try:
            self.close()
        except Exception as cleanup_error:  # noqa: BLE001 - preserve primary
            primary_error.add_note(
                f'ThermoEngine cleanup also failed: {cleanup_error}'
            )
        if had_live_transport:
            self._transport_close_count += 1

    def transport_close_count(self) -> int:
        """How many times a live transport was torn down mid-run."""
        return self._transport_close_count

    def transport_closed_mid_run(self) -> bool:
        return self._transport_close_count > 0

    def pure_phase_properties(
        self,
        symbol: str,
        *,
        temperature_K: float,
        pressure_bar: float,
    ) -> PurePhaseProperties:
        """Berman-database pure-phase G/S/Cp/H via the warm worker.

        Diagnostic accessor only: no equilibration, no ledger interaction.
        ``symbol`` is a ThermoEngine database phase symbol (e.g. ``'Fo'``,
        ``'Per'``, ``'Qz'``, ``'Crs'``, ``'Trd'``, ``'En'``/``'cEn'``).
        """
        if self._thermoengine_transport is None:
            raise ImportError('ThermoEngine transport not initialized')
        return self._thermoengine_transport.pure_phase_properties(
            symbol,
            temperature_K=temperature_K,
            pressure_bar=pressure_bar,
        )

    def _pure_phase_properties_with_timeout(
        self,
        symbol: str,
        *,
        temperature_K: float,
        pressure_bar: float,
        timeout_s: float,
    ) -> PurePhaseProperties:
        if self._thermoengine_transport is None:
            raise ImportError('ThermoEngine transport not initialized')
        return self._thermoengine_transport._pure_phase_properties_with_timeout(
            symbol,
            temperature_K=temperature_K,
            pressure_bar=pressure_bar,
            timeout_s=timeout_s,
        )

    def is_available(self) -> bool:
        return self._thermoengine_transport is not None and self._mode == 'thermoengine'

    def unavailable_reason(self) -> str:
        """Operative cause when the adapter is genuinely not usable."""
        if self.is_available():
            return ''
        if self._unavailable_reason:
            return self._unavailable_reason
        if self._thermoengine_import_error is not None:
            error_type, error_message = self._thermoengine_import_error
            return (
                'ThermoEngine transport unavailable: '
                f'{error_type}: {error_message}'
            )
        if self._thermoengine_transport is None:
            return 'ThermoEngine transport not initialized'
        return f'ThermoEngine adapter unavailable (mode={self._mode!r})'

    def get_engine_version(self) -> str:
        if self._thermoengine_transport is not None:
            self._engine_version = getattr(
                self._thermoengine_transport,
                'engine_version',
                self._engine_version,
            )
        return self._engine_version or 'unavailable'

    def health_check(self, timeout_s: float | None = None) -> tuple[bool, str]:
        if self._thermoengine_transport is None:
            return False, 'ThermoEngine transport not initialized'
        return self._thermoengine_transport.health_check(
            timeout_s=self._health_timeout_s if timeout_s is None else float(timeout_s)
        )

    def equilibrate(
        self,
        temperature_C: float,
        composition_kg: Optional[dict[str, float]] = None,
        fO2_log: Optional[float] = None,
        pressure_bar: float = 1.0e-6,
        *,
        composition_mol: Optional[dict[str, float]] = None,
        composition_mol_by_account: Optional[
            Mapping[str, Mapping[str, float]]
        ] = None,
        species_formula_registry: Optional[Mapping[str, object]] = None,
        redox_mode: Optional[str] = None,
        call_timeout_s: Optional[float] = None,
        vapor_transport_pO2_bar: Optional[float] = None,
        vapor_transport_floor_bar: Optional[float] = None,
        vapor_transport_pO2_admission: str = 'environment',
    ) -> EquilibriumResult:
        return super().equilibrate(
            temperature_C=temperature_C,
            composition_kg=composition_kg,
            fO2_log=fO2_log,
            pressure_bar=pressure_bar,
            composition_mol=composition_mol,
            composition_mol_by_account=composition_mol_by_account,
            species_formula_registry=species_formula_registry,
            redox_mode=redox_mode,
            call_timeout_s=call_timeout_s,
            vapor_transport_pO2_bar=vapor_transport_pO2_bar,
            vapor_transport_floor_bar=vapor_transport_floor_bar,
            vapor_transport_pO2_admission=vapor_transport_pO2_admission,
        )

    def _equilibrate_prepared(
        self,
        *,
        temperature_C: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float],
        pressure_bar: float,
        warnings: List[str],
        crash_diagnostics: Optional[Mapping[str, object]] = None,
        call_timeout_s: Optional[float] = None,
        gas_only_fo2_log: Optional[float] = None,
        **_unused: object,
    ) -> EquilibriumResult:
        # t-894: certified SiO2/T band is notice+run via the shared
        # _MELTSBackendSupport commissioning gate
        # (data/engine_commissioning.yaml, engine=thermoengine). There
        # is no ThermoEngine pre-run crash floor.
        return self._equilibrate_thermoengine(
            temperature_C,
            comp_wt,
            fO2_log,
            pressure_bar,
            warnings,
            call_timeout_s=call_timeout_s,
            commissioning_diagnostics=_commissioning_notice_fields(
                crash_diagnostics
            ),
            gas_only_fo2_log=gas_only_fo2_log,
        )

    def _equilibrate_thermoengine(
        self,
        temperature_C: float,
        comp_wt: Mapping[str, float],
        fO2_log: Optional[float],
        pressure_bar: float,
        warnings: Optional[List[str]] = None,
        call_timeout_s: Optional[float] = None,
        commissioning_diagnostics: Optional[Mapping[str, object]] = None,
        gas_only_fo2_log: Optional[float] = None,
    ) -> EquilibriumResult:
        """Use ENKI ThermoEngine MELTS for equilibrium + first-class mu."""
        if self._thermoengine_transport is None:
            self._mode = None
            raise ImportError('ThermoEngine transport not initialized')
        try:
            solved_pressure_bar, _pressure_policy = (
                thermoengine_effective_pressure_policy(pressure_bar)
            )
            clamp_diagnostics, result_warnings = (
                self._clamped_operating_point_context(
                    requested_temperature_C=temperature_C,
                    requested_pressure_bar=pressure_bar,
                    solved_temperature_C=temperature_C,
                    solved_pressure_bar=solved_pressure_bar,
                    transport='thermoengine',
                    warnings=warnings,
                )
            )
            gas_only = (
                gas_only_fo2_log is not None
                and math.isfinite(float(gas_only_fo2_log))
            )
            melt_fO2_log = None if gas_only else fO2_log
            equilibrate_kwargs = {
                'temperature_C': temperature_C,
                'pressure_bar': solved_pressure_bar,
                'comp_wt': comp_wt,
                'fO2_log': melt_fO2_log,
                'warnings': tuple(result_warnings),
            }
            if call_timeout_s is not None:
                equilibrate_kwargs['call_timeout_s'] = call_timeout_s
            payload = self._thermoengine_transport.equilibrate(
                **equilibrate_kwargs,
            )
            solved_fO2_log = (
                None
                if payload.solved_fO2_log is None
                else float(payload.solved_fO2_log)
            )
            # Gas-only never asks the solver for fO2. A finished assemblage
            # with no intrinsic echo is that path, not an omitted echo: the
            # printed value is the gas coordinate. An empty assemblage is
            # still a refusal. Fe-bearing calls do not set gas_only, so this
            # guard stays the omission refusal there. The transport
            # FO2_REQUIRES_IRON refusal is unchanged.
            completed_gas_only = gas_only and bool(payload.phases_present)
            if (
                solved_fO2_log is None
                and payload.solved_fO2_reason
                != 'undefined_zero_ferric_liquid'
                and not completed_gas_only
            ):
                # Row-local: the child already returned a payload. A
                # failed MELTS search (empty assemblage) and an
                # unexplained missing echo are both refusals of this
                # row, not evidence the adapter is gone.
                detail = (
                    'ThermoEngine equilibrium omitted solved fO2 without a '
                    'typed proven-undefined reason'
                )
                if payload.warnings:
                    detail = f'{detail}: {"; ".join(payload.warnings)}'
                raise ThermoEngineFO2OmittedError(detail)
            if melt_fO2_log is not None:
                if solved_fO2_log is None:
                    raise ThermoEngineFO2UndefinedError(
                        'ThermoEngine equilibrium did not report the requested '
                        'solved fO2'
                    )
                echo_delta = abs(solved_fO2_log - float(melt_fO2_log))
                if echo_delta >= 1.0e-3:
                    raise ThermoEngineOutOfDomainError(
                        ThermoEngineRefusalCause.FO2_ECHO_OUTSIDE_TOLERANCE,
                        requested=float(melt_fO2_log),
                        solved=solved_fO2_log,
                    )
                fO2_transport = 'thermoengine_oxygen_root'
                clamp_diagnostics['requested_fO2_log'] = float(melt_fO2_log)
                clamp_diagnostics['fO2_echo_abs_delta'] = echo_delta
            elif gas_only:
                fO2_transport = 'external_on_gas_only'
                clamp_diagnostics['intrinsic_fO2_log'] = solved_fO2_log
            elif solved_fO2_log is None:
                fO2_transport = 'thermoengine_intrinsic_undefined'
            else:
                fO2_transport = 'thermoengine_intrinsic_closed'
            clamp_diagnostics.update({
                'solved_fO2_log': solved_fO2_log,
                'solved_fO2_reason': payload.solved_fO2_reason,
                'fO2_transport': fO2_transport,
                'thermoengine_default_phase_universe_size': (
                    payload.phase_universe_size
                ),
                'thermoengine_fO2_solve_count': payload.fO2_solve_count,
                'thermoengine_solver_status': payload.solver_status,
                'thermoengine_solver_converged': payload.solver_converged,
                'thermoengine_solver_iterations': payload.solver_iterations,
                'thermoengine_solver_iterations_available': False,
                'thermoengine_system_dVdP_m3_bar': payload.system_dVdP_m3_bar,
                'thermoengine_system_dVdT_m3_K': payload.system_dVdT_m3_K,
                'authoritative_for_requested_conditions': not bool(
                    clamp_diagnostics.get('operating_point_clamped')
                ),
                'authoritative_for_solved_conditions': True,
            })
            status = 'ok' if payload.phases_present else 'not_converged'
            gas_coordinate = solved_fO2_log
            reported_fO2_log = solved_fO2_log
            requested_fO2_log = None
            emit_warnings = list(payload.warnings)
            if gas_only and payload.phases_present:
                gas_coordinate = float(gas_only_fo2_log)
                reported_fO2_log = None
                requested_fO2_log = gas_coordinate
                clamp_diagnostics.update(fo2_gas_only_diagnostic(gas_coordinate))
                if FO2_GAS_ONLY_NOTICE not in emit_warnings:
                    emit_warnings.append(FO2_GAS_ONLY_NOTICE)
            elif gas_only:
                gas_coordinate = None
                reported_fO2_log = None
            vaporock_envelope_diagnostics = {}
            if gas_coordinate is None:
                vapor_pressures = {}
                vapor_pressure_source = VaporPressureActivityRefusal(
                    missing_precursor_species=(),
                    context=(
                        'ThermoEngine vapor projection requires a finite fO2; '
                        f'{payload.solved_fO2_reason or "intrinsic fO2 unavailable"}'
                    ),
                    reason='undefined_fO2',
                )
            elif self._vaporock_available:
                vapor_pressures, vapor_pressure_source = (
                    self._vapor_pressures_via_vaporock_or_antoine(
                        T_C=temperature_C,
                        solved_melt_wt_pct=payload.liquid_composition_wt_pct,
                        liquid_fraction=payload.liquid_fraction,
                        fO2_log=gas_coordinate,
                        pressure_bar=solved_pressure_bar,
                        activities=payload.activity_coefficients,
                    )
                )
                vaporock_envelope_diagnostics = (
                    _h2_melt_envelope_diagnostics(temperature_C)
                )
            else:
                projection = self._activities_times_antoine_or_fail(
                    temperature_C,
                    payload.activity_coefficients,
                    comp_wt,
                    pO2_bar=10.0 ** gas_coordinate,
                    context='ThermoEngine VapoRock fallback unavailable',
                )
                vapor_pressures, vapor_pressure_source = (
                    self._finalize_antoine_projection(
                        projection,
                        base_source='thermoengine',
                    )
                )
            cao_model_systematic_notices = []
            cao_exchange_mu = (
                payload.mu_CaO_J_per_mol_melts_berman_apparent
            )
            liquid = payload.chem_potentials.get('Liquid') or {}
            components = liquid.get('components') or {}
            if (
                cao_exchange_mu is not None
                and 'CaSiO3' in components
            ):
                # Keep this dynamic fusion disclosure at the ThermoEngine
                # cell boundary: it requires the live Berman G0(CaSiO3,l) and
                # G0(pWo) query below. The existing diagnostics path reads
                # imcc_notices into EquilibrateCell in
                # binary_pot_battery.py:1708-1742, and score.py:8334-8352
                # scopes the resulting notice to CaO. AlphaMELTS cells expose
                # neither pure-phase value, so sharing this calculation with
                # AlphaMELTS would require another worker/cache field.
                # Premise: μ(CaSiO3)=G0(CaSiO3,l)+RT ln(a), and both queried
                # values use the same apparent Berman basis. Remove the
                # activity term, then compare G0(l)−G0(pWo) with calorimetric
                # fusion. The signed residual is a model caveat, never a
                # correction to μ_CaO.
                try:
                    mu_casio3 = float(components['CaSiO3'])
                    activity_casio3_value = (
                        payload.activity_coefficients.get('CaSiO3')
                    )
                    if activity_casio3_value is None:
                        raise ValueError(
                            'ThermoEngine CaSiO3 liquid activity is unavailable'
                        )
                    activity_casio3 = float(activity_casio3_value)
                    temperature_K = (
                        float(temperature_C) + CELSIUS_TO_KELVIN_OFFSET
                    )
                    if (
                        not math.isfinite(activity_casio3)
                        or activity_casio3 <= 0.0
                    ):
                        raise ValueError('CaSiO3 activity is not positive')
                    uncertainty_kJ_mol = (
                        casio3_fusion_delta_g_uncertainty_kJ_mol(temperature_K)
                    )
                    dcp_zero_kJ_mol = casio3_fusion_delta_g_dcp_zero_kJ_mol(
                        temperature_K
                    )
                    phase_distances_K = (
                        casio3_fusion_phase_extrapolation_distances_K(
                            temperature_K
                        )
                    )
                    solid_distance_K = phase_distances_K[
                        'pseudowollastonite_solid'
                    ]
                    liquid_distance_K = phase_distances_K['liquid']
                    solid_range = CASIO3_FUSION_SOLID_RANGE_K
                    liquid_range = CASIO3_FUSION_LIQUID_RANGE_K
                    extrapolation_reason = (
                        f'T={temperature_K:g} K; pseudowollastonite solid fit '
                        f'range=[{solid_range[0]:g}, {solid_range[1]:g}] K '
                        f'distance={solid_distance_K:+g} K '
                        f'({"within" if solid_distance_K == 0.0 else "outside"}); '
                        f'liquid fit range=[{liquid_range[0]:g}, '
                        f'{liquid_range[1]:g}] K distance='
                        f'{liquid_distance_K:+g} K '
                        f'({"within" if liquid_distance_K == 0.0 else "outside"}); '
                        f'{casio3_fusion_source_summary()} '
                        f'dCp=0 sensitivity ΔG={dcp_zero_kJ_mol:+.6f} kJ/mol; '
                        f'propagated ΔH uncertainty at fixed Tfus is '
                        f'±{uncertainty_kJ_mol:.6f} kJ/mol.'
                    )
                    cao_model_systematic_notices.append(
                        {
                            'kind': 'out_of_certified_band',
                            'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
                            'authority': 'extrapolated',
                            'reason': (
                                f'ThermoEngine {MELTS_CASIO3_FUSION_CAVEAT_PHRASE}: '
                                + extrapolation_reason
                            ),
                            'band': extrapolation_reason,
                        }
                    )
                    pwo = self._pure_phase_properties_with_timeout(
                        'pWo',
                        temperature_K=temperature_K,
                        pressure_bar=solved_pressure_bar,
                        timeout_s=CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S,
                    )
                    if pwo.G_J_mol is None:
                        raise ValueError('ThermoEngine pWo G is absent')
                    g0_casio3_liquid = (
                        mu_casio3
                        - GAS_CONSTANT * temperature_K
                        * math.log(activity_casio3)
                    )
                    fusion_residual_dex = casio3_fusion_model_systematic_dex(
                        g0_casio3_liquid - float(pwo.G_J_mol),
                        temperature_K,
                    )
                    fusion_notice = {
                        'kind': 'engine_model_caveat',
                        'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
                        'reason': (
                            f'ThermoEngine {MELTS_CASIO3_FUSION_CAVEAT_PHRASE} '
                            'against Adamkovičová et al. (1980), Eqs. (4), (7), '
                            '(8); '
                            + extrapolation_reason
                        ),
                        'band': (
                            f'{fusion_residual_dex:+.8g} dex at '
                            f'{temperature_K:g} K; source ΔG uncertainty '
                            f'±{uncertainty_kJ_mol:.6f} kJ/mol'
                        ),
                    }
                    cao_model_systematic_notices.append(fusion_notice)
                # The pure-phase API raises the isolation and validation
                # errors directly, retypes remote unknown-symbol/access errors
                # as PurePhaseUnknownSymbolError/PurePhaseAccessError, and
                # propagates worker death, unavailability, and timeouts as
                # EngineWorkerDied, EngineWorkerUnavailable,
                # EngineWorkerTimeout, or TimeoutError. Because this query
                # follows a successful equilibrium, those mean only the
                # disclosure is unavailable. A missing CaSiO3 liquid
                # component was skipped above. Programming and import errors
                # must propagate instead of looking like a model caveat.
                except (
                    ThermoEngineIsolationError,
                    ValueError,
                    PurePhaseUnknownSymbolError,
                    PurePhaseAccessError,
                    EngineWorkerDied,
                    EngineWorkerUnavailable,
                    EngineWorkerTimeout,
                    TimeoutError,
                ) as exc:
                    # Report failed disclosure work; keep the raw exchange
                    # potential scoreable and let score.py scope this CaSiO3
                    # caveat to CaO activity, away from redox and other rows.
                    cao_model_systematic_notices.append(
                        {
                            'kind': 'engine_model_caveat',
                            'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
                            'reason': (
                                f'ThermoEngine {MELTS_CASIO3_FUSION_CAVEAT_PHRASE} '
                                'band could not be computed; '
                                f'{type(exc).__name__}: {exc}'
                            ),
                        }
                    )
            emitted_imcc_notices = []
            emitted_imcc_notices.extend(cao_model_systematic_notices)
            eq = self._emit_equilibrium_result(
                temperature_C=temperature_C,
                pressure_bar=solved_pressure_bar,
                fO2_log=reported_fO2_log,
                requested_fO2_log=requested_fO2_log,
                phases_present=list(payload.phases_present),
                phase_masses_kg=payload.phase_masses_kg,
                liquid_fraction=payload.liquid_fraction,
                liquid_composition_wt_pct=payload.liquid_composition_wt_pct,
                liquid_density_kg_m3=payload.liquid_density_kg_m3,
                system_enthalpy=payload.system_enthalpy,
                system_entropy=payload.system_entropy,
                system_volume=payload.system_volume,
                system_heat_capacity_Cp=payload.system_heat_capacity_Cp,
                phase_compositions=payload.phase_compositions,
                phase_thermo=payload.phase_thermo,
                chem_potentials=payload.chem_potentials,
                phase_affinities=payload.phase_affinities,
                activity_coefficients=payload.activity_coefficients,
                vapor_pressures_Pa=vapor_pressures,
                vapor_pressures_source=self._vapor_pressure_source_map(
                    vapor_pressures, vapor_pressure_source
                ),
                warnings=emit_warnings,
                status=status,
                diagnostics=self._vapor_pressure_diagnostics(
                    {
                        **dict(commissioning_diagnostics or {}),
                        **clamp_diagnostics,
                        **vaporock_envelope_diagnostics,
                        **(
                            {
                                MELTS_CAO_EXCHANGE_MU_FIELD:
                                    cao_exchange_mu
                            }
                            if cao_exchange_mu is not None
                            else {}
                        ),
                        **(
                            {'imcc_notices': emitted_imcc_notices}
                            if emitted_imcc_notices
                            else {}
                        ),
                        'thermodynamic_basis': dict(
                            payload.thermodynamic_basis
                        ),
                    },
                    vapor_pressures,
                    vapor_pressure_source,
                ),
            )
            eq.fe_redox_split = dict(payload.fe_redox_split)
            return self._fail_closed_on_clamped_operating_point(eq)
        except EngineWorkerTimeout as exc:
            # Warm-call wall: unfinished computation, not absence and
            # not a policy refusal. Retype onto the closed timeout set
            # so consumers can classify by token.
            raise ThermoEngineTimeoutError(
                ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT,
                timeout_s=exc.timeout_s,
            ) from exc
        except (
            ThermoEngineTimeoutError,
            ThermoEngineNonFiniteField,
            ThermoEngineFO2UndefinedError,
            ThermoEngineFO2OmittedError,
            ThermoEngineOutOfDomainError,
            ThermoEngineNotConvergedError,
        ):
            # TYPED keep-handle. Complete set:
            #   ThermoEngineTimeoutError      — smoke or warm-call wall
            #   ThermoEngineNonFiniteField    — row-local NaN/Inf field
            #   ThermoEngineFO2UndefinedError — zero-ferric Kress91 echo
            #   ThermoEngineFO2OmittedError   — payload omitted fO2 with
            #                                   no typed proven-undefined
            #                                   reason (failed assemblage
            #                                   or unexplained missing echo)
            #   ThermoEngineOutOfDomainError  — unattainable fO2 / echo
            #   ThermoEngineNotConvergedError — row-local solve failure
            # NonFinite, FO2Undefined, FO2Omitted, and OutOfDomain are
            # ValueError subclasses: do not add `except ValueError` on
            # this path. NotConverged is a RuntimeError, not a ValueError.
            # The child may already be dead; the parent transport handle
            # stays. A bare RuntimeError still closes below.
            raise
        except ImportError as exc:
            # Genuine adapter death. Close is correct.
            self._close_after_failure(exc)
            raise
        except ThermoEngineIsolationError as exc:
            # The adapter was never valid for in-process native execution.
            # Close it, but preserve the policy-refusal type and status fields.
            self._close_after_failure(exc)
            raise
        except Exception as exc:
            # Legacy wire / remapped ValueError may still carry an
            # out-of-domain mark. Retype it; never close on OOD.
            cause = thermoengine_refusal_cause_from_exception(exc)
            if cause is not None:
                raise reconstruct_thermoengine_out_of_domain_error(
                    str(exc)
                ) from exc
            # UNTYPED close. Sequential mode may still latch here
            # (builtin TimeoutError remap, unknown child exc_name →
            # RuntimeError, parent-side RuntimeError other than the
            # typed keep-handles).
            # Isolated retry remains required. Isolated-mode ceilings
            # (e.g. 12→32) are not a sequential result of the typed
            # keep-handle.
            self._close_after_failure(exc)
            raise RuntimeError(
                f'ThermoEngine equilibrium failed: {exc}'
            ) from exc


__all__ = [
    'ThermoEngineBackend',
    'ThermoEngineFO2OmittedError',
    'ThermoEngineFO2UndefinedError',
    'ThermoEngineIsolationError',
    'ThermoEngineNonFiniteField',
    'ThermoEngineOutOfDomainError',
    'ThermoEngineTimeoutError',
]
