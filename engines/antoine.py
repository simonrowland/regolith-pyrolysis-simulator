"""Compatibility imports for the shared Antoine arithmetic."""

from openvapour.antoine import (
    _AntoineCoefficientRefusal,
    _antoine_log10_pressure,
    _antoine_skip_notices_for_omitted_species,
    _antoine_skip_reason_for_refusal,
    _append_antoine_skip_notice,
    _is_missing_antoine_intercept,
    _read_antoine_coefficients,
    antoine_ab_from_enthalpy_entropy,
    clausius_clapeyron_pressure,
)
