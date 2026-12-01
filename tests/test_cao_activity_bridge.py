from __future__ import annotations

import json
import math
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulator.diagnostic_helpers.binary_pot_battery import (
    EquilibrateCell,
    Po2Request,
)
from simulator.engine_pool import EngineWorkerDied
from simulator.melt_backend.pure_phase import PurePhaseAccessError
from simulator.melt_backend.pure_phase_janaf_score import (
    ELEMENT_REFERENCE_TABLES,
    casio3_fusion_delta_g_kJ_mol,
    casio3_fusion_delta_g_dcp_zero_kJ_mol,
    casio3_fusion_delta_g_uncertainty_kJ_mol,
    casio3_fusion_model_systematic_dex,
    casio3_fusion_phase_extrapolation_distances_K,
    casio3_element_basis_mixed_kJ_mol,
    cao_activity_from_melts_exchange_mu,
    element_reference_g_kJ_mol,
    formation_g_from_apparent_kJ_mol,
    janaf_values_at,
    load_janaf_table,
    melts_reference_g0_cao_kJ_mol,
    _janaf_column_at,
)
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET, GAS_CONSTANT
from tests.engine_availability import thermoengine_package_available


def test_cao_activity_conversion_uses_requested_janaf_reference() -> None:
    assert ELEMENT_REFERENCE_TABLES['Ca'] == 'Ca-001'
    reference_temperature_K = 1900.0
    cao_row = janaf_values_at(
        load_janaf_table('Ca-027'), reference_temperature_K,
    )
    assert cao_row is not None and cao_row.formation_gibbs_kJ_mol is not None
    element_g: dict[str, float] = {}
    for element in ('Ca', 'O2'):
        values = janaf_values_at(
            load_janaf_table(ELEMENT_REFERENCE_TABLES[element]),
            reference_temperature_K,
        )
        assert values is not None
        assert values.enthalpy_increment_kJ_mol is not None
        assert values.S_J_K_mol is not None
        element_g[element] = element_reference_g_kJ_mol(
            values.enthalpy_increment_kJ_mol,
            values.S_J_K_mol,
            reference_temperature_K,
        )
    cao_g0_kJ_mol, _ = melts_reference_g0_cao_kJ_mol(
        reference_temperature_K, 'cr',
    )
    assert formation_g_from_apparent_kJ_mol(
        cao_g0_kJ_mol,
        {'Ca': 1.0, 'O2': 0.5},
        element_g,
    ) == pytest.approx(cao_row.formation_gibbs_kJ_mol, abs=1e-9)

    temperature_K = 1933.0
    g0_solid_kJ_mol, solid_extrapolated = melts_reference_g0_cao_kJ_mol(
        temperature_K, 'cr',
    )
    activity, extrapolated = cao_activity_from_melts_exchange_mu(
        g0_solid_kJ_mol * 1000.0,
        temperature_K,
        phase='cr',
    )
    assert activity == pytest.approx(1.0, abs=1e-12)
    assert not solid_extrapolated
    assert not extrapolated

    g0_liquid_kJ_mol, liquid_extrapolated = melts_reference_g0_cao_kJ_mol(
        temperature_K, 'l',
    )
    liquid_activity, extrapolated = cao_activity_from_melts_exchange_mu(
        g0_liquid_kJ_mol * 1000.0,
        temperature_K,
        phase='l',
    )
    assert liquid_activity == pytest.approx(1.0, abs=1e-12)
    assert liquid_extrapolated
    assert extrapolated


@pytest.mark.parametrize('temperature_K', [0.0, -1.0, math.nan, math.inf])
def test_casio3_gibbs_helpers_reject_temperature_outside_function_domain(
    temperature_K: float,
) -> None:
    with pytest.raises(
        ValueError, match='temperature_K must be finite and positive',
    ):
        casio3_fusion_delta_g_kJ_mol(temperature_K)
    with pytest.raises(
        ValueError, match='temperature_K must be finite and positive',
    ):
        cao_activity_from_melts_exchange_mu(
            0.0, temperature_K, phase='cr',
        )


def test_cao_activity_rejects_underflow_to_zero() -> None:
    with pytest.raises(
        ValueError, match='CaO activity is not positive and finite',
    ):
        cao_activity_from_melts_exchange_mu(-1e100, 1000.0, phase='cr')


def test_cao_exchange_mu_survives_the_compact_cell_cache() -> None:
    cell = EquilibrateCell(
        pot_id='cao-peer',
        engine='thermoengine',
        temperature_K=1933.0,
        po2=Po2Request(mode='engine_default', po2_bar=None),
        status='ok',
        refusal_reason=None,
        engine_status='ok',
        engine_reason=None,
        melt_activities={'CaSiO3': 0.4, 'SiO2': 0.2},
        gas_partial_pressures_Pa={},
        liquid_fraction=1.0,
        wall_s=0.0,
        cpu_s=0.0,
        hostname='test',
        mu_CaO_J_per_mol_melts_berman_apparent=12345.0,
    )

    restored = EquilibrateCell.from_engine_cache_value(
        cell.to_engine_cache_value()
    )
    assert restored.mu_CaO_J_per_mol_melts_berman_apparent == 12345.0
    payload = EquilibrateCell.from_cache_payload(cell.to_cache_payload())
    assert payload.mu_CaO_J_per_mol_melts_berman_apparent == 12345.0


def test_alphamelts_exchange_mu_requires_positive_component_activities() -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    backend = AlphaMELTSBackend()
    provider = {
        'mu': {'CaSiO3': -100000.0, 'SiO2': -120000.0},
        'mu0': {'CaSiO3': -101000.0, 'SiO2': -121000.0},
    }
    exchange_mu = backend._cao_exchange_mu_from_chemical_potentials(
        provider,
        temperature_C=1700.0,
    )
    assert exchange_mu == 20000.0
    assert backend._cao_exchange_mu_from_chemical_potentials(
        {'activities': {'CaSiO3': 1.0, 'SiO2': 1.0}},
        temperature_C=1700.0,
    ) is None

    nonpositive = {
        'mu': {'CaSiO3': -1.0e12, 'SiO2': -120000.0},
        'mu0': {'CaSiO3': 0.0, 'SiO2': -121000.0},
    }
    assert backend._cao_exchange_mu_from_chemical_potentials(
        nonpositive,
        temperature_C=1700.0,
    ) is None


def _apparent_element_g_kJ_mol(temperature_K: float) -> dict[str, float]:
    terms: dict[str, float] = {}
    for element in ('Ca', 'Si', 'O2'):
        table_id = ELEMENT_REFERENCE_TABLES[element]
        enthalpy = _janaf_column_at(
            table_id, 'enthalpy_increment', temperature_K,
        )
        entropy = _janaf_column_at(table_id, 'entropy', temperature_K)
        terms[element] = element_reference_g_kJ_mol(
            enthalpy,
            entropy,
            temperature_K,
        )
    return terms


def _hhr_casio3_source() -> dict:
    path = (
        Path(__file__).resolve().parents[1]
        / 'data/literature/compilations/hemingway-haas-robinson-1982-usgs-b1544'
        / 'records/usgs-b1544-casio3-reference.json'
    )
    return json.loads(path.read_text(encoding='utf-8'))


def _hhr_casio3_row(source: dict, temperature_K: float) -> dict:
    return next(
        row for row in source['rows']
        if row['temperature']['value'] is not None
        and float(row['temperature']['value']) == temperature_K
        and row['formation']['from_the_elements']['gibbs_energy']['value']
        is not None
    )


def _thermoengine_casio3_binary(temperature_K: float):
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    backend = ThermoEngineBackend()
    if not backend.initialize({}):
        pytest.skip(backend.unavailable_reason())
    result = backend.equilibrate(
        temperature_C=temperature_K - CELSIUS_TO_KELVIN_OFFSET,
        composition_kg={'CaO': 56.077, 'SiO2': 60.0843},
        fO2_log=-10.0,
        pressure_bar=1.0,
    )
    assert result.status == 'ok', result.warnings
    return backend, result


def _hang_thermoengine_pwo_worker_request(transport, request, errlog):
    if (
        isinstance(request, dict)
        and request.get('request_kind') == 'pure_phase'
        and request.get('symbol') == 'pWo'
    ):
        threading.Event().wait()
    from engines.alphamelts.thermoengine import (
        _handle_thermoengine_worker_request,
    )

    return _handle_thermoengine_worker_request(transport, request, errlog)


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_sio2_liquid_g0_uses_janaf_o038_element_basis() -> None:
    temperature_K = 1933.0
    backend, result = _thermoengine_casio3_binary(temperature_K)
    try:
        components = result.chem_potentials['Liquid']['components']
        activity = float(result.activity_coefficients['SiO2'])
        assert activity > 0.0
        # Premise: μ(SiO2)=G0(SiO2,l)+RT ln(a). Algebra removes RT ln(a),
        # then JANAF ΔfG(O-038) gains Si-001 + one O2-029 molecule. Units are
        # kJ/mol after the element terms; the J/mol residual converts to dex
        # by RT ln(10). Sanity: the same activity is positive and finite.
        melts_g0_kJ_mol = (
            float(components['SiO2'])
            - GAS_CONSTANT * temperature_K * math.log(activity)
        ) / 1000.0
        silica_delta_f_g_kJ_mol = _janaf_column_at(
            'O-038', 'formation_gibbs_energy', temperature_K,
        )
        element_g = _apparent_element_g_kJ_mol(temperature_K)
        janaf_g0_kJ_mol = (
            silica_delta_f_g_kJ_mol + element_g['Si'] + element_g['O2']
        )
        residual_kJ_mol = melts_g0_kJ_mol - janaf_g0_kJ_mol
        residual_dex = residual_kJ_mol * 1000.0 / (
            GAS_CONSTANT * temperature_K * math.log(10.0)
        )
        # O-038 and each element table print these Gibbs/enthalpy tokens to
        # 0.001 kJ and entropy to 0.001 J/K. A conservative worst-case sum of
        # token rounding contributes <0.004 kJ/mol here; no formal uncertainty
        # is published. Pin the measured residual within that source precision.
        assert residual_kJ_mol == pytest.approx(-0.084, abs=0.004)
        assert math.isfinite(residual_dex)
    finally:
        backend.close()


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_casio3_hhr_contrasts_are_separate_and_disclosed() -> None:
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    source = _hhr_casio3_source()
    assert source['compilation_role']['engine_reference_input'] is True
    assert source['compilation_role']['scoring_eligible'] is False
    assert 'Wollastonite crystals 298.15 to 1398 K' in source['phase_as_published']
    assert 'Cyclowollastonite is the stable phase above 1398 K' in source[
        'phase_as_published'
    ]
    source_uncertainty_kJ_mol = float(
        source['uncertainty']['from_the_elements']['formation_gibbs_energy']['value']
    )
    backend = ThermoEngineBackend()
    if not backend.initialize({}):
        pytest.skip(backend.unavailable_reason())
    try:
        # HHR changes from wollastonite to cyclowollastonite above 1398 K.
        # Convert each phase-labelled ΔfG to the JANAF apparent basis at
        # image-checked, 1 bar (pressure term zero). The cited Berman species
        # names identify each comparison; the Wollastonite polytype is
        # unstated at 1000 K. These are separate numerical contrasts, never a
        # trend, average, or validation. HHR is
        # engine_reference_input/scoring_eligible:false and Berman used
        # Haas/Hemingway data.
        row_1400 = _hhr_casio3_row(source, 1400.0)
        terms_1400 = _apparent_element_g_kJ_mol(1400.0)
        janaf_1400 = (
            float(row_1400['formation']['from_the_elements']['gibbs_energy']['value'])
            + terms_1400['Ca'] + terms_1400['Si'] + 1.5 * terms_1400['O2']
        )
        berman_pwo = backend.pure_phase_properties(
            'pWo', temperature_K=1400.0, pressure_bar=1.0,
        )
        assert berman_pwo.G_J_mol is not None
        residual_1400_kJ_mol = berman_pwo.G_J_mol / 1000.0 - janaf_1400
        assert residual_1400_kJ_mol == pytest.approx(
            3.151, abs=source_uncertainty_kJ_mol,
        ), 'HHR (1982), pp. 49–50: ΔfG uncertainty is ±0.608 kJ/mol'

        basis_shift_1000, basis_rounding_1000 = (
            casio3_element_basis_mixed_kJ_mol(1000.0)
        )
        basis_shift_1400, basis_rounding_1400 = (
            casio3_element_basis_mixed_kJ_mol(1400.0)
        )
        assert basis_shift_1000 == pytest.approx(0.2725, abs=0.0001)
        assert Decimal(str(basis_rounding_1000)) == Decimal('0.0175')
        assert basis_shift_1400 == pytest.approx(0.6471, abs=0.0001)
        assert Decimal(str(basis_rounding_1400)) == Decimal('0.0245')
        assert basis_shift_1400 > source_uncertainty_kJ_mol

        row_1000 = _hhr_casio3_row(source, 1000.0)
        terms_1000 = _apparent_element_g_kJ_mol(1000.0)
        janaf_1000 = (
            float(row_1000['formation']['from_the_elements']['gibbs_energy']['value'])
            + terms_1000['Ca'] + terms_1000['Si'] + 1.5 * terms_1000['O2']
        )
        berman_wo = backend.pure_phase_properties(
            'Wo', temperature_K=1000.0, pressure_bar=1.0,
        )
        assert berman_wo.G_J_mol is not None
        residual_1000_kJ_mol = berman_wo.G_J_mol / 1000.0 - janaf_1000
        assert residual_1000_kJ_mol == pytest.approx(
            2.947, abs=source_uncertainty_kJ_mol,
        ), (
            'HHR (1982), pp. 49–50: ΔfG uncertainty is ±0.608 kJ/mol'
        )
    finally:
        backend.close()


def test_casio3_phase_identity_citations_and_polytype_scope() -> None:
    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.score import _casio3_phase_identity_notices

    at_1000_k = _casio3_phase_identity_notices(1000.0)
    at_1400_k = _casio3_phase_identity_notices(1400.0)
    identity = next(
        notice for notice in at_1000_k
        if notice.kind is NoticeKind.PHASE_IDENTITY_BY_SPECIES_NAME
    )
    assert identity.affected_quantities == (Quantity.ACTIVITY,)
    for citation in (
        'thermoengine/data/databases/BermanPurePhases.csv',
        'df7a5f4609116a83bf40a5a352a19e3826a822d9',
        'lines 69-70',
        'c8f4071575670cbe1f4d5852f99c6cb5c32689935635926092b2f4693b86e56f',
        '"Wo,Wollastonite,"',
        '"pWo,Pseudowollastonite,"',
        'Berman (1988)',
        'Journal of Petrology 29(2), 445-522: Table 1, pp. 457-458',
        'formula CaSiO3',
        'Table 2, p. 459',
        '(63, Wollastonite, CaSiO3)',
        '(64, Pseudowollastonite, CaSiO3)',
        'USGS Open-File 80-908, printed p. 99',
        'Cyclowollastonite (=Pseudowollastonite, triclinic, dimorphous with Wollastonite)',
        'Yang & Prewitt (1999)',
        '(Si3O9) tetrahedral rings',
        'Prewitt & Buerger (1963)',
        'triclinic cells',
        'repeat units of three tetrahedra',
    ):
        assert citation in identity.reason
    assert 'same species at 1000 K' in identity.reason
    assert 'same species at 1400 K' in identity.reason

    polytype = next(
        notice for notice in at_1000_k
        if notice.kind is NoticeKind.WOLLASTONITE_POLYTYPE_UNSTATED
    )
    assert '1000 K' in polytype.reason
    assert 'triclinic 1T' in polytype.reason
    assert 'monoclinic 2M (parawollastonite)' in polytype.reason
    assert 'close but not identical' in polytype.reason
    assert not any(
        notice.kind is NoticeKind.WOLLASTONITE_POLYTYPE_UNSTATED
        for notice in at_1400_k
    )
    assert any(
        notice.kind is NoticeKind.PHASE_IDENTITY_BY_SPECIES_NAME
        for notice in at_1400_k
    )
    assert not any('polytype' in notice.reason.lower() for notice in at_1400_k)


def test_casio3_phase_identity_output_is_pinned_before_owner_move() -> None:
    from simulator.battery.score import _casio3_phase_identity_notices

    expected_identity_reason = (
        'phase_identity_by_species_name: at ThermoEngine pin '
        'df7a5f4609116a83bf40a5a352a19e3826a822d9, '
        'thermoengine/data/databases/BermanPurePhases.csv '
        '(SHA-256 '
        'c8f4071575670cbe1f4d5852f99c6cb5c32689935635926092b2f4693b86e56f) '
        'lines 69-70 read "Wo,Wollastonite," and '
        '"pWo,Pseudowollastonite,". The cited source for both phase '
        'records is Berman (1988), "Thermodynamic data for minerals," '
        'Journal of Petrology 29(2), 445-522: Table 1, pp. 457-458, '
        'lists Wollastonite/Wo and Pseudowollastonite/pWo with formula '
        'CaSiO3; Table 2, p. 459, gives their standard-state data. '
        'ThermoEngine Berman enumeration returns (63, Wollastonite, '
        'CaSiO3) and (64, Pseudowollastonite, CaSiO3). '
        'USGS Open-File 80-908, printed p. 99 identifies '
        '"Cyclowollastonite (=Pseudowollastonite, triclinic, '
        'dimorphous with Wollastonite)". '
        'Yang & Prewitt (1999), American Mineralogist 84, p. 1902, '
        'describes "alternate stacking of layers of ternary '
        '(Si3O9) tetrahedral rings" for pseudowollastonite. '
        'Prewitt & Buerger (1963), MSA Special Paper 1, p. 293, '
        'confirms wollastonite triclinic cells and states that '
        '"the silicate chains have repeat units of three tetrahedra". '
        'Thus HHR wollastonite and MELTS Wo are the same species at '
        '1000 K, and HHR cyclowollastonite and MELTS pWo '
        '(pseudowollastonite) are the same species at 1400 K.'
    )
    expected_polytype_reason = (
        'wollastonite_polytype_unstated: the 1000 K HHR '
        'Wollastonite and MELTS Wo comparison is same-species, '
        'but neither dataset states whether its Gibbs energy is '
        'for triclinic 1T or monoclinic 2M (parawollastonite). '
        'Their Gibbs energies are close but not identical; this '
        'polytype disclosure applies only to the 1000 K '
        'Wollastonite comparison.'
    )
    at_1000_k = _casio3_phase_identity_notices(1000.0)
    at_1400_k = _casio3_phase_identity_notices(1400.0)

    assert tuple(
        (notice.kind.value, notice.reason, notice.origin, notice.band)
        for notice in at_1000_k
    ) == (
        (
            'phase_identity_by_species_name',
            expected_identity_reason,
            'simulator.battery.score._casio3_phase_identity_notices',
            None,
        ),
        (
            'wollastonite_polytype_unstated',
            expected_polytype_reason,
            'simulator.battery.score._casio3_phase_identity_notices',
            None,
        ),
    )
    assert tuple(
        (notice.kind.value, notice.reason, notice.origin, notice.band)
        for notice in at_1400_k
    ) == (
        (
            'phase_identity_by_species_name',
            expected_identity_reason,
            'simulator.battery.score._casio3_phase_identity_notices',
            None,
        ),
    )


def test_casio3_fusion_uncertainty_sensitivity_and_source_ranges() -> None:
    expected = {
        1400.0: (13.640998, 13.150303, 0.665548, -106.0, -429.0),
        1817.0: (0.0, 0.0, 0.0, 37.0, -12.0),
        1933.0: (-3.585859, -3.658118, 0.185140, 153.0, 0.0),
    }
    for temperature_K, values in expected.items():
        model_g, dcp_zero_g, dh_uncertainty, solid_distance, liquid_distance = values
        assert casio3_fusion_delta_g_kJ_mol(temperature_K) == pytest.approx(
            model_g, abs=0.000001,
        )
        assert casio3_fusion_delta_g_dcp_zero_kJ_mol(
            temperature_K,
        ) == pytest.approx(dcp_zero_g, abs=0.000001)
        assert casio3_fusion_delta_g_uncertainty_kJ_mol(
            temperature_K,
        ) == pytest.approx(dh_uncertainty, abs=0.000001)
        assert casio3_fusion_phase_extrapolation_distances_K(temperature_K) == {
            'pseudowollastonite_solid': solid_distance,
            'liquid': liquid_distance,
        }


def test_casio3_fusion_fit_and_notice_read_one_source(monkeypatch) -> None:
    from simulator.melt_backend import pure_phase_janaf_score as fusion_source

    central_before = fusion_source.casio3_fusion_delta_g_kJ_mol(2100.0)
    monkeypatch.setattr(fusion_source, 'CASIO3_FUSION_TEMPERATURE_K', 2000.0)
    monkeypatch.setattr(fusion_source, 'CASIO3_FUSION_ENTHALPY_KJ_MOL', 61.0)
    monkeypatch.setattr(
        fusion_source, 'CASIO3_FUSION_ENTHALPY_UNCERTAINTY_KJ_MOL', 3.4,
    )
    monkeypatch.setattr(fusion_source, 'CASIO3_FUSION_LIQUID_CP_KJ_MOL_K', 0.2)
    monkeypatch.setattr(
        fusion_source, 'CASIO3_FUSION_SOLID_CP_INTERCEPT_KJ_MOL_K', 0.07,
    )
    monkeypatch.setattr(
        fusion_source, 'CASIO3_FUSION_SOLID_CP_SLOPE_KJ_MOL_K2', 0.0001,
    )

    assert fusion_source.casio3_fusion_delta_g_kJ_mol(2000.0) == 0.0
    assert fusion_source.casio3_fusion_delta_g_kJ_mol(2100.0) != central_before
    assert fusion_source.casio3_fusion_delta_g_dcp_zero_kJ_mol(4000.0) == -61.0
    assert fusion_source.casio3_fusion_delta_g_uncertainty_kJ_mol(4000.0) == 3.4
    summary = fusion_source.casio3_fusion_source_summary()
    assert 'ΔH_fus=61 ± 3.4 kJ/mol at 2000 K' in summary
    assert 'ΔCp(T)=0.2−(0.07+0.0001*T)' in summary


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_casio3_liquid_fusion_residual_is_a_dex_systematic() -> None:
    import yaml
    from engines.alphamelts.domain import MELTS_CASIO3_FUSION_NOTICE_ORIGIN
    from simulator.melt_backend.pure_phase_janaf_score import (
        casio3_fusion_source_summary,
    )

    temperature_K = 1933.0
    source_path = (
        Path(__file__).resolve().parents[1]
        / 'data/literature/extracts/adamkovicova-1980-casio3-heat-of-fusion.yaml'
    )
    source = yaml.safe_load(source_path.read_text(encoding='utf-8'))
    assert source['source_id'] == 'adamkovicova-1980-casio3-heat-of-fusion'
    fusion = next(
        row for row in source['species']['CaSiO3']['observations']
        if row['observation_id'] == 'adamkovicova_1980_heat_of_fusion_at_1817K'
    )
    assert fusion['locator']['published_page'] == 197
    assert fusion['locator']['equation'] == '8'
    solid_cp = next(
        row for row in source['species']['CaSiO3']['observations']
        if row['observation_id'] == 'adamkovicova_1980_solid_heat_capacity_eq4'
    )
    assert solid_cp['locator']['published_page'] == 196
    assert solid_cp['locator']['equation'] == '4'
    liquid_hrel = next(
        row for row in source['species']['CaSiO3']['observations']
        if row['observation_id'] == 'adamkovicova_1980_melt_relative_enthalpy_fit_eq7'
    )
    assert liquid_hrel['locator']['published_page'] == 197
    assert liquid_hrel['locator']['equation'] == '7'
    assert fusion['values']['delta_H_fus_kJ_mol-1'] == 57.3
    assert fusion['values']['uncertainty_kJ_mol-1'] == 2.9
    assert fusion['values']['T_fus_K'] == 1817
    backend, result = _thermoengine_casio3_binary(temperature_K)
    try:
        components = result.chem_potentials['Liquid']['components']
        activity = float(result.activity_coefficients['CaSiO3'])
        assert activity > 0.0
        # The source reports “ΔH_fus(1817 K) = 57.3 ± 2.9 kJ mol−1”
        # (Adamkovičová et al., 1980, p. 197, Eq. 8); Eq. (4), p. 196, gives
        # Cp(s), while the slope of the liquid Hrel fit Eq. (7), p. 197, gives
        # Cp(l). Premise: both
        # G0 values are Berman apparent energies for one mol CaSiO3. The
        # element terms cancel in the liquid-solid difference. Algebra removes
        # RT ln(a) from μ(CaSiO3), then compares G0(liquid)−G0(pWo) with
        # ΔH_fus(1−T/Tfus)+∫ΔCp dT−T∫ΔCp/T dT.
        # Units are J/mol before conversion to dex by RT ln(10). Sanity: the
        # signed residual remains a model systematic; this check never applies
        # it to the CaO chemical potential.
        g0_liquid_J_mol = (
            float(components['CaSiO3'])
            - GAS_CONSTANT * temperature_K * math.log(activity)
        )
        pWo = backend.pure_phase_properties(
            'pWo', temperature_K=temperature_K, pressure_bar=1.0,
        )
        assert pWo.G_J_mol is not None
        melts_delta_g_J_mol = g0_liquid_J_mol - pWo.G_J_mol
        source_delta_g_kJ_mol = casio3_fusion_delta_g_kJ_mol(temperature_K)
        residual_kJ_mol = melts_delta_g_J_mol / 1000.0 - source_delta_g_kJ_mol
        residual_dex = casio3_fusion_model_systematic_dex(
            melts_delta_g_J_mol, temperature_K,
        )
        # Exact live values pinned before the adapter-to-owner move.
        assert residual_dex == -0.006294480373885237
        assert residual_kJ_mol == -0.232938680769895
        source_tolerance_kJ_mol = (
            casio3_fusion_delta_g_uncertainty_kJ_mol(temperature_K) + 0.001
        )
        assert residual_kJ_mol == pytest.approx(
            -0.233, abs=source_tolerance_kJ_mol,
        ), (
            '±2.9 kJ/mol ΔH_fus propagated at fixed Tfus; confidence level '
            'not stated, plus Cp token rounding'
        )
        assert math.isfinite(residual_dex)
        caveat = next(
            notice
            for notice in result.diagnostics['imcc_notices']
            if notice['kind'] == 'engine_model_caveat'
        )
        assert caveat['kind'] == 'engine_model_caveat'
        assert 'CaSiO3(l)-pWo fusion residual' in caveat['reason']
        assert caveat['origin'] == MELTS_CASIO3_FUSION_NOTICE_ORIGIN
        assert 'pWo structure' not in caveat['reason']
        assert casio3_fusion_source_summary() in caveat['reason']
        assert caveat['band'] == (
            f'{residual_dex:+.8g} dex at {temperature_K:g} K; source ΔG '
            'uncertainty ±0.185140 kJ/mol'
        )
        assert 'confidence level not stated by source' in caveat['reason']
        assert 'Cp and Tfus uncertainties are unquantified' in caveat['reason']
        assert 'pseudowollastonite solid fit range=[1506, 1780] K' in caveat['reason']
        assert 'distance=+153 K (outside)' in caveat['reason']
        assert 'liquid fit range=[1829, 1961] K distance=+0 K (within)' in (
            caveat['reason']
        )
        assert 'dCp=0 sensitivity ΔG=-3.658118 kJ/mol' in caveat['reason']
        extrapolated = next(
            notice for notice in result.diagnostics['imcc_notices']
            if notice['kind'] == 'out_of_certified_band'
            and notice.get('authority') == 'extrapolated'
        )
        assert 'T=1933 K' in extrapolated['reason']
        assert 'distance=+153 K' in extrapolated['reason']
    finally:
        backend.close()


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_pwo_timeout_uses_worker_budget_and_restarts(
    monkeypatch,
) -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        BinaryPot,
        EngineHandle,
        PO2_ENGINE_DEFAULT,
        _equilibrate_cell_uncached,
    )
    from simulator.melt_backend import thermoengine as thermoengine_module
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    backend = ThermoEngineBackend()
    if not backend.initialize({}):
        pytest.skip(backend.unavailable_reason())
    try:
        worker = backend.transport._worker
        query_timeout_s = (
            thermoengine_module.CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S
        )
        assert backend._post_equilibrium_timeout_budget_s == (
            worker._caller_future_timeout_s(
                query_timeout_s,
                worker.startup_timeout_s,
                worker.watchdog_grace_s,
            )
        )

        lookup_timeout_s = 0.05
        monkeypatch.setattr(
            thermoengine_module,
            'CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S',
            lookup_timeout_s,
        )
        production_handler = worker._handler
        original_lookup = backend._pure_phase_properties_with_timeout
        starts_before_lookup = worker.start_count

        def cold_start_hung_pwo_lookup(
            symbol, *, temperature_K, pressure_bar, timeout_s,
        ):
            if symbol == 'pWo':
                worker.close()
                worker._handler = _hang_thermoengine_pwo_worker_request
            return original_lookup(
                symbol,
                temperature_K=temperature_K,
                pressure_bar=pressure_bar,
                timeout_s=timeout_s,
            )

        monkeypatch.setattr(
            backend,
            '_pure_phase_properties_with_timeout',
            cold_start_hung_pwo_lookup,
        )
        handle = EngineHandle(
            name='thermoengine',
            backend=backend,
            available=True,
            unavailable_reason=None,
            takes_fo2=True,
            supports_intrinsic_fo2=True,
        )
        pot = BinaryPot(
            pot_id='test-casio3-pwo-timeout',
            kato_1993_table4_system=None,
            why='CaO-SiO2 bridge worker lifecycle',
            composition_wt_pct={'CaO': 48.27, 'SiO2': 51.73},
        )
        cell = _equilibrate_cell_uncached(
            handle,
            pot,
            temperature_K=1933.0,
            po2=Po2Request(mode=PO2_ENGINE_DEFAULT, po2_bar=None),
            timeout_s=60.0,
            qualification=False,
            isolated=False,
            _cache_engine_call=False,
        )
        assert cell.status == 'ok', cell.refusal_reason
        assert worker.start_count == starts_before_lookup + 1
        assert worker.process is None
        gap = next(
            notice for notice in cell.notices
            if 'CaSiO3(l)-pWo fusion residual band could not be computed'
            in notice.get('reason', '')
        )
        assert gap['kind'] == 'engine_model_caveat'
        assert 'EngineWorkerTimeout' in gap['reason']

        worker._handler = production_handler
        recovered = original_lookup(
            'pWo',
            temperature_K=1933.0,
            pressure_bar=1.0,
            timeout_s=query_timeout_s,
        )
        assert recovered.G_J_mol is not None
        assert worker.start_count == starts_before_lookup + 2
    finally:
        backend.close()


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_cao_activity_uses_the_printed_solid_reference(
    tmp_path,
    monkeypatch,
) -> None:
    from engines.alphamelts.domain import (
        THERMOENGINE_COMMISSIONING_NOTICE_ORIGIN,
    )
    from scripts.source_battery_report import ROOT, _isolated_source_root
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.battery.identity import quantity_token
    from simulator.battery.migrate import migrate
    from simulator.battery.records import StandardState
    from simulator.battery.score import (
        ScoreContext,
        score_store,
        temperature_of,
    )
    from simulator.diagnostic_helpers import binary_pot_battery

    monkeypatch.setenv('REGOLITH_ENGINE_CACHE', str(tmp_path / 'cache.sqlite'))
    monkeypatch.setenv('REGOLITH_ENGINE_CACHE_MODE', '')
    monkeypatch.setenv('REGOLITH_ENGINE_CACHE_BOX', 'rpp')
    source_id = 'stolyarova-1996-cao-alumina-silica-kems'
    migrated_root = tmp_path / 'migrated'
    _isolated_source_root(source_id, ROOT, migrated_root)
    migration = migrate(migrated_root, write=False)
    engine = Engine.THERMOENGINE
    observations = [
        row
        for row in migration.observations.values()
        if row.source_id == source_id
        and quantity_token(row.identity) is Quantity.ACTIVITY
        and row.identity.species is not None
        and row.identity.species.formula == 'CaO'
        and temperature_of(row.identity) == Decimal('1933')
        and row.identity.reference_state is not None
        and row.identity.reference_state.is_value
    ]
    assert observations
    for observation in observations:
        assert observation.identity.reference_state is not None
        assert observation.identity.reference_state.is_value
        printed_standard = observation.identity.reference_state.value
        assert isinstance(printed_standard, StandardState)
        assert printed_standard.endmember.phase.value.value == 'cr'

    context = ScoreContext(
        works=migration.works,
        experiments=migration.experiments,
        observations={row.observation_id: row for row in observations},
        benches=migration.benches,
        root=Path(migrated_root),
    )
    raw_cell_mu_by_pot: dict[str, float] = {}
    equilibrate_cell = binary_pot_battery.equilibrate_cell

    def capture_raw_cell_mu(handle, pot, **kwargs):
        cell = equilibrate_cell(handle, pot, **kwargs)
        if cell.mu_CaO_J_per_mol_melts_berman_apparent is not None:
            raw_cell_mu_by_pot[pot.pot_id] = (
                cell.mu_CaO_J_per_mol_melts_berman_apparent
            )
        return cell

    monkeypatch.setattr(
        binary_pot_battery, 'equilibrate_cell', capture_raw_cell_mu,
    )
    residuals, predictions = score_store(
        context,
        engines=(engine,),
        work_id=source_id,
    )
    numeric = [row for row in residuals if row.numeric is not None]
    assert numeric, [
        row.refusal.detail for row in residuals if row.refusal is not None
    ]
    residual = numeric[0]
    candidate = predictions.get(residual.candidate)
    assert candidate is not None and candidate.value.point is not None
    assert candidate.authority.value == 'bridge'
    assert not any(
        notice.origin == THERMOENGINE_COMMISSIONING_NOTICE_ORIGIN
        for notice in candidate.notices
    )
    commissioning_domain_notices = [
        notice for notice in candidate.notices
        if notice.kind in {
            NoticeKind.OUT_OF_CERTIFIED_BAND,
            NoticeKind.OUT_OF_GAMMA_DOMAIN,
        }
        and notice.origin in {
            f'engine:{engine.value}',
            THERMOENGINE_COMMISSIONING_NOTICE_ORIGIN,
        }
    ]
    assert len(commissioning_domain_notices) == 1
    raw_mu = raw_cell_mu_by_pot[f'obs:{residual.reference}']
    expected_activity, _ = cao_activity_from_melts_exchange_mu(
        raw_mu, 1933.0, phase='cr',
    )
    assert candidate.value.point == Decimal(str(expected_activity))
    model_flags = [
        notice for notice in candidate.notices
        if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        and (
            'CaSiO3(l)-pWo fusion residual' in notice.reason
            or 'Berman-vs-HHR CaSiO3(cr) reassessment' in notice.reason
        )
    ]
    assert len(model_flags) == (
        2 if engine is Engine.THERMOENGINE else 1
    )
    hhr_flag = next(
        notice for notice in model_flags
        if 'Berman-vs-HHR CaSiO3(cr) reassessment' in notice.reason
    )
    assert hhr_flag.affected_quantities == (Quantity.ACTIVITY,)
    assert hhr_flag.band is None
    assert 'cyclowollastonite' in hhr_flag.reason
    assert 'wollastonite' in hhr_flag.reason
    assert '+2.947 kJ/mol at 1000 K (wollastonite)' in hhr_flag.reason
    assert '+3.151 kJ/mol at 1400 K (cyclowollastonite)' in hhr_flag.reason
    assert 'No residual is inferred at other row temperatures' in hhr_flag.reason
    assert 'image-checked, 1 bar' in hhr_flag.reason

    hhr_data_root = (
        Path(__file__).resolve().parents[1]
        / 'data/literature/compilations/'
        / 'hemingway-haas-robinson-1982-usgs-b1544/records'
    )
    source_values = {}
    for record_name in (
        'usgs-b1544-casio3-reference',
        'usgs-b1544-wollastonite',
        'usgs-b1544-cyclowollastonite-pseudowollastonite',
    ):
        record = json.loads(
            (hhr_data_root / f'{record_name}.json').read_text(encoding='utf-8')
        )
        row = next(
            row for row in record['rows']
            if row['temperature']['value'] == '1400'
        )
        source_values[record_name] = float(
            row['formation']['from_the_elements']['gibbs_energy']['value']
        )
    source_spread = max(source_values.values()) - min(source_values.values())
    assert f'{source_values["usgs-b1544-casio3-reference"]:.3f} kJ/mol' in (
        hhr_flag.reason
    )
    assert f'their spread is {source_spread:.3f} kJ/mol' in hhr_flag.reason
    for value in source_values.values():
        assert f'{value:.3f}' in hhr_flag.reason

    hhr_reference_record = json.loads(
        (hhr_data_root / 'usgs-b1544-casio3-reference.json').read_text(
            encoding='utf-8',
        )
    )
    hhr_transitions = ' '.join(
        hhr_reference_record['reference_state_notes_as_published']
    )
    b1452_calcium_record = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / 'data/literature/compilations/'
            / 'robie-hemingway-fisher-1978-usgs-b1452/records/'
            / 'robie-hemingway-fisher-1978-usgs-b1452-0016.json'
        ).read_text(encoding='utf-8')
    )
    b1452_transitions = ' '.join(
        b1452_calcium_record['reference_state_notes_as_published']
    )
    assert all(token in hhr_transitions for token in ('737', '1123', '1755', '1685'))
    assert all(token in b1452_transitions for token in ('720', '1112', '1755'))

    basis_flag = next(
        notice for notice in candidate.notices
        if notice.kind is NoticeKind.ELEMENT_BASIS_MIXED
    )
    assert basis_flag.affected_quantities == (Quantity.ACTIVITY,)
    assert basis_flag.band is not None
    assert '1000 K: +0.2725 ±0.018 kJ/mol' in basis_flag.band
    assert '1400 K: +0.6471 ±0.025 kJ/mol' in basis_flag.band
    assert 'HHR Ca transitions 737/1123/1755 K' in basis_flag.reason
    assert 'JANAF Ca transitions 716/1115/1773.658 K' in basis_flag.reason
    assert 'B1452 corrected reprint 720/1112/1755 K' in basis_flag.reason
    assert 'Si transition 1685 K agrees' in basis_flag.reason
    identity_flag = next(
        notice for notice in candidate.notices
        if notice.kind is NoticeKind.PHASE_IDENTITY_BY_SPECIES_NAME
    )
    assert 'BermanPurePhases.csv' in identity_flag.reason
    assert 'Cyclowollastonite (=Pseudowollastonite' in identity_flag.reason
    polytype_flag = next(
        notice for notice in candidate.notices
        if notice.kind is NoticeKind.WOLLASTONITE_POLYTYPE_UNSTATED
    )
    assert '1000 K' in polytype_flag.reason
    assert 'only to the 1000 K Wollastonite comparison' in polytype_flag.reason
    fusion_flag = next(
        notice for notice in model_flags
        if 'CaSiO3(l)-pWo fusion residual' in notice.reason
    )
    assert fusion_flag.affected_quantities == (Quantity.ACTIVITY,)
    assert fusion_flag.band is not None and 'dex at 1933 K' in fusion_flag.band
    extrapolated_flag = next(
        notice for notice in candidate.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.authority.value == 'extrapolated'
        and 'CaSiO3(l)-pWo fusion residual' in notice.reason
    )
    assert 'pseudowollastonite solid fit range=[1506, 1780] K' in (
        extrapolated_flag.reason
    )
    assert 'liquid fit range=[1829, 1961] K' in extrapolated_flag.reason


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
def test_thermoengine_ca_free_liquid_omits_fusion_disclosure() -> None:
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    backend = ThermoEngineBackend()
    if not backend.initialize({}):
        pytest.skip(backend.unavailable_reason())
    try:
        result = backend.equilibrate(
            temperature_C=1700.0 - CELSIUS_TO_KELVIN_OFFSET,
            composition_kg={'FeO': 40.0, 'SiO2': 60.0},
            fO2_log=-8.0,
            pressure_bar=1.0,
        )
        assert result.status == 'ok', result.warnings
        components = result.chem_potentials['Liquid']['components']
        assert 'CaSiO3' not in components
        raw_mu = result.diagnostics.get(
            'mu_CaO_J_per_mol_melts_berman_apparent'
        )
        assert isinstance(raw_mu, (int, float)) and math.isfinite(raw_mu)
        notices = result.diagnostics.get('imcc_notices') or ()
        assert not any(
            'CaSiO3(l)-pWo fusion residual' in notice.get('reason', '')
            for notice in notices
        )
    finally:
        backend.close()


@pytest.mark.skipif(
    not thermoengine_package_available(),
    reason='ThermoEngine runtime is not installed',
)
@pytest.mark.parametrize(
    'fusion_failure',
    [
        pytest.param(
            PurePhaseAccessError('forced pWo fusion query failure'),
            id='pure-phase-access',
        ),
        pytest.param(
            EngineWorkerDied('call', 'forced pWo worker death'),
            id='worker-died',
        ),
    ],
)
def test_thermoengine_fusion_failure_is_disclosed_on_cao_activity(
    monkeypatch, fusion_failure,
) -> None:
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.battery.score import _cell_notices_scoped_to_cao_activity
    from simulator.melt_backend.thermoengine import ThermoEngineBackend
    from simulator.melt_backend.thermoengine import (
        CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S,
    )

    temperature_K = 1933.0
    backend = ThermoEngineBackend()
    if not backend.initialize({}):
        pytest.skip(backend.unavailable_reason())
    try:
        transport_equilibrate = backend.transport.equilibrate
        cached_payload = []

        def equilibrate_once(**kwargs):
            if not cached_payload:
                cached_payload.append(transport_equilibrate(**kwargs))
            return cached_payload[0]

        monkeypatch.setattr(
            backend.transport, 'equilibrate', equilibrate_once,
        )

        query_timeouts = []

        def fail_pwo_fusion_query(
            symbol, *, temperature_K, pressure_bar, timeout_s,
        ):
            query_timeouts.append(timeout_s)
            if symbol == 'pWo':
                raise fusion_failure
            return backend.transport.pure_phase_properties(
                symbol,
                temperature_K=temperature_K,
                pressure_bar=pressure_bar,
            )

        monkeypatch.setattr(
            backend, '_pure_phase_properties_with_timeout',
            fail_pwo_fusion_query,
        )
        result = backend.equilibrate(
            temperature_C=temperature_K - CELSIUS_TO_KELVIN_OFFSET,
            composition_kg={'CaO': 56.077, 'SiO2': 60.0843},
            fO2_log=-10.0,
            pressure_bar=1.0,
        )
        assert result.status == 'ok', result.warnings
        assert query_timeouts == [CASIO3_FUSION_PURE_PHASE_QUERY_TIMEOUT_S]
        assert 'CaSiO3' in result.chem_potentials['Liquid']['components']
        raw_mu = result.diagnostics['mu_CaO_J_per_mol_melts_berman_apparent']
        activity, _ = cao_activity_from_melts_exchange_mu(
            float(raw_mu), temperature_K, phase='cr',
        )
        assert math.isfinite(activity) and activity > 0.0

        cell = SimpleNamespace(notices=result.diagnostics['imcc_notices'])
        activity_notices = _cell_notices_scoped_to_cao_activity(
            Quantity.ACTIVITY, Engine.THERMOENGINE, cell, 'CaO',
        )
        gap = next(
            notice for notice in activity_notices
            if 'CaSiO3(l)-pWo fusion residual band could not be computed'
            in notice.reason
        )
        assert gap.affected_quantities == (Quantity.ACTIVITY,)
        assert gap.band is None
        extrapolated = next(
            notice for notice in activity_notices
            if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        )
        assert extrapolated.authority.value == 'extrapolated'
        assert 'T=1933 K' in extrapolated.reason
        assert 'distance=+153 K' in extrapolated.reason
        assert 'dCp=0 sensitivity ΔG=-3.658118 kJ/mol' in (
            extrapolated.reason
        )
        assert (
            f'{type(fusion_failure).__name__}: {fusion_failure}'
            in gap.reason
        )

        def fail_with_name_error(
            symbol, *, temperature_K, pressure_bar, timeout_s,
        ):
            raise NameError('forced fusion implementation error')

        monkeypatch.setattr(
            backend, '_pure_phase_properties_with_timeout',
            fail_with_name_error,
        )
        with pytest.raises(
            RuntimeError,
            # The outer equilibrium handler re-raises as RuntimeError with
            # 'ThermoEngine equilibrium failed: {exc}' (no class prefix); the
            # original NameError is asserted via __cause__ below.
            match='ThermoEngine equilibrium failed: forced fusion implementation error',
        ) as error:
            backend.equilibrate(
                temperature_C=temperature_K - CELSIUS_TO_KELVIN_OFFSET,
                composition_kg={'CaO': 56.077, 'SiO2': 60.0843},
                fO2_log=-10.0,
                pressure_bar=1.0,
            )
        assert isinstance(error.value.__cause__, NameError)
    finally:
        backend.close()


def test_alphamelts_cao_scoring_uses_raw_cell_exchange_and_scopes_hhr(
    tmp_path,
    monkeypatch,
) -> None:
    from scripts.source_battery_report import ROOT, _isolated_source_root
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.battery.identity import quantity_token
    from simulator.battery.migrate import migrate
    from simulator.battery.score import ScoreContext, score_store, temperature_of
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EquilibrateCell,
        Po2Request,
    )

    source_id = 'stolyarova-1996-cao-alumina-silica-kems'
    migrated_root = tmp_path / 'migrated'
    _isolated_source_root(source_id, ROOT, migrated_root)
    migration = migrate(migrated_root, write=False)
    activity_rows = [
        row
        for row in migration.observations.values()
        if row.source_id == source_id
        and quantity_token(row.identity) is Quantity.ACTIVITY
        and row.identity.species is not None
        and temperature_of(row.identity) == Decimal('1933')
    ]
    cao = next(row for row in activity_rows if row.identity.species.formula == 'CaO')
    silica = next(
        row for row in activity_rows
        if row.identity.species.formula == 'SiO2'
    )
    temperature_K = 1933.0
    g0_solid_kJ_mol, _ = melts_reference_g0_cao_kJ_mol(
        temperature_K, 'cr',
    )
    raw_mu = (
        g0_solid_kJ_mol * 1000.0
        + GAS_CONSTANT * temperature_K * math.log(0.4)
    )
    cell = EquilibrateCell(
        pot_id='same-cell',
        engine=Engine.ALPHAMELTS.value,
        temperature_K=temperature_K,
        po2=Po2Request(mode='engine_default', po2_bar=None),
        status='ok',
        refusal_reason=None,
        engine_status='ok',
        engine_reason=None,
        melt_activities={'CaSiO3': 0.5, 'SiO2': 0.25},
        gas_partial_pressures_Pa={},
        liquid_fraction=1.0,
        wall_s=0.0,
        cpu_s=0.0,
        hostname='test',
        mu_CaO_J_per_mol_melts_berman_apparent=raw_mu,
    )
    handle = SimpleNamespace(
        name=Engine.ALPHAMELTS.value,
        available=True,
        unavailable_reason='',
        backend=None,
    )
    from simulator.battery import score as score_module

    monkeypatch.setattr(
        score_module, '_open_cached_battery_handle',
        lambda *_args, **_kwargs: (handle, False),
    )
    monkeypatch.setattr(
        binary_pot_battery, 'equilibrate_cell',
        lambda *_args, **_kwargs: cell,
    )
    context = ScoreContext(
        works=migration.works,
        experiments=migration.experiments,
        observations={cao.observation_id: cao, silica.observation_id: silica},
        benches=migration.benches,
        root=Path(migrated_root),
    )
    _residuals, predictions = score_store(
        context,
        engines=(Engine.ALPHAMELTS,),
        work_id=source_id,
    )
    cao_candidate = next(
        candidate for candidate in predictions.values()
        if candidate.identity.species.formula == 'CaO'
    )
    non_cao_candidate = next(
        candidate for candidate in predictions.values()
        if candidate.identity.species.formula == 'SiO2'
    )
    expected, _ = cao_activity_from_melts_exchange_mu(
        raw_mu, temperature_K, phase='cr',
    )
    assert cao_candidate.value.point == Decimal(str(expected))
    hhr_flag = next(
        notice for notice in cao_candidate.notices
        if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        and 'Berman-vs-HHR CaSiO3(cr) reassessment' in notice.reason
    )
    assert hhr_flag.affected_quantities == (Quantity.ACTIVITY,)
    assert hhr_flag.band is None
    assert '+2.947 kJ/mol at 1000 K (wollastonite)' in hhr_flag.reason
    assert '+3.151 kJ/mol at 1400 K (cyclowollastonite)' in hhr_flag.reason
    assert any(
        notice.kind is NoticeKind.ELEMENT_BASIS_MIXED
        and notice.band is not None
        and '1400 K: +0.6471 ±0.025 kJ/mol' in notice.band
        for notice in cao_candidate.notices
    )
    assert any(
        notice.kind is NoticeKind.PHASE_IDENTITY_BY_SPECIES_NAME
        for notice in cao_candidate.notices
    )
    polytype_flag = next(
        notice for notice in cao_candidate.notices
        if notice.kind is NoticeKind.WOLLASTONITE_POLYTYPE_UNSTATED
    )
    assert '1000 K' in polytype_flag.reason
    fusion_gap = next(
        notice for notice in cao_candidate.notices
        if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        and 'AlphaMELTS CaSiO3 fusion residual band is not computed'
        in notice.reason
    )
    assert fusion_gap.affected_quantities == (Quantity.ACTIVITY,)
    assert fusion_gap.band is None
    assert 'liquid/pWo pure-phase G0' in fusion_gap.reason
    assert 'shared MELTS database' in fusion_gap.reason
    assert 'ThermoEngine CaO fusion band at the same T is the reference' in (
        fusion_gap.reason
    )
    assert not any(
        notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        and (
            'AlphaMELTS CaSiO3 fusion residual band is not computed'
            in notice.reason
            or 'Berman-vs-HHR CaSiO3(cr) reassessment' in notice.reason
        )
        for notice in non_cao_candidate.notices
    )


def test_melts_cao_cell_model_caveats_do_not_leak_to_other_activity_species() -> None:
    from engines.alphamelts.domain import MELTS_CASIO3_FUSION_NOTICE_ORIGIN
    from simulator.battery.enums import Engine, NoticeKind, Quantity
    from simulator.battery.score import _cell_notices_scoped_to_cao_activity

    cell = SimpleNamespace(notices=[
        {
            'kind': 'engine_model_caveat',
            'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
            'reason': 'ThermoEngine CaSiO3(l)-pWo fusion residual',
            'band': '-0.006 dex at 1933 K',
        },
        {
            'kind': 'out_of_certified_band',
            'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
            'authority': 'extrapolated',
            'reason': 'ThermoEngine CaSiO3(l)-pWo fusion residual: T=1817 K',
            'band': 'solid +37 K; liquid -12 K',
        },
    ])
    cao_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.ACTIVITY, Engine.THERMOENGINE, cell, 'CaO',
    )
    silica_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.ACTIVITY, Engine.THERMOENGINE, cell, 'SiO2',
    )
    non_activity_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.P_SAT, Engine.THERMOENGINE, cell, 'CaO',
    )
    assert len(cao_notices) == 2
    assert all(
        notice.affected_quantities == (Quantity.ACTIVITY,)
        and notice.kind in {
            NoticeKind.ENGINE_MODEL_CAVEAT,
            NoticeKind.OUT_OF_CERTIFIED_BAND,
        }
        for notice in cao_notices
    )
    extrapolated = next(
        notice for notice in cao_notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    )
    assert extrapolated.authority.value == 'extrapolated'
    assert silica_notices == ()
    assert non_activity_notices == ()


def test_casio3_fusion_extrapolation_stays_quantity_scoped() -> None:
    from engines.alphamelts.domain import MELTS_CASIO3_FUSION_NOTICE_ORIGIN
    from simulator.battery.enums import Authority, Engine, NoticeKind, Quantity
    from simulator.battery.score import (
        _cell_notices_scoped_to_cao_activity,
        _flags_from_scored_cell,
    )
    from simulator.diagnostic_helpers.binary_pot_battery import (
        cell_score_authority,
        engine_flags_from_result,
    )

    fusion_notice = {
        'kind': NoticeKind.OUT_OF_CERTIFIED_BAND.value,
        'origin': MELTS_CASIO3_FUSION_NOTICE_ORIGIN,
        'authority': 'extrapolated',
        'reason': 'T=1933 K; source fit is out of range',
    }
    result = SimpleNamespace(
        diagnostics={'imcc_notices': [fusion_notice]},
    )
    notices, authority, certified_band = engine_flags_from_result(result)
    assert authority is None
    assert notices == [fusion_notice]
    cell = SimpleNamespace(
        authority=authority,
        certified_band=certified_band,
        notices=notices,
    )
    assert cell_score_authority(cell, refused=False) == 'bridge'
    scored_authority, _ = _flags_from_scored_cell(cell, Authority.BRIDGE, None)
    assert scored_authority is Authority.BRIDGE

    cao_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.ACTIVITY, Engine.THERMOENGINE, cell, 'CaO',
    )
    fe_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.FE3_FE2_RATIO, Engine.THERMOENGINE, cell, 'FeO',
    )
    silica_notices = _cell_notices_scoped_to_cao_activity(
        Quantity.ACTIVITY, Engine.THERMOENGINE, cell, 'SiO2',
    )
    assert len(cao_notices) == 1
    assert cao_notices[0].authority is Authority.EXTRAPOLATED
    assert fe_notices == ()
    assert silica_notices == ()
