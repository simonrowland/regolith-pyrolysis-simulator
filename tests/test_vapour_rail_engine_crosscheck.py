from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.vapour_rail_engine_crosscheck import write_reports
from simulator.silent_zero import ZeroBecause
from simulator.vapour_rail.engine_crosscheck import (
    CrosscheckComposition,
    DEFAULT_PRESSURE_BAR,
    EngineCrosscheckError,
    _observation,
    _run_rail_cell,
    build_crosscheck_report,
    divergence_label,
    load_crosscheck_composition,
    load_rail_provider,
    render_crosscheck_markdown,
    run_engine_crosscheck,
    validate_fo2_grid,
    validate_temperature_grid,
)


COMPOSITION = CrosscheckComposition(
    composition_id="test_melt",
    composition_wt_pct={"SiO2": 90.0, "Na2O": 10.0},
    composition_mol={"SiO2": 9.0, "Na2O": 1.0},
)


def test_formula_to_mole_crosscheck_preserves_measured_ferric_split(tmp_path):
    feedstocks = {
        "synthetic_split": {
            "composition_wt_pct": {"SiO2": 97.0, "FeO": 2.0, "Fe2O3": 1.0},
            "composition_basis": {
                "FeO": {"method": "wet chemistry", "source": "synthetic assay"},
                "Fe2O3": {"method": "Mössbauer", "source": "synthetic assay"},
            },
        }
    }
    path = tmp_path / "feedstocks.yaml"
    path.write_text(json.dumps(feedstocks))

    resolved = load_crosscheck_composition(
        "synthetic_split", feedstock_path=path
    )
    from simulator.core import MOLAR_MASS

    assert resolved.composition_wt_pct["FeO"] == 2.0
    assert resolved.composition_wt_pct["Fe2O3"] == 1.0
    assert resolved.composition_mol["FeO"] == pytest.approx(
        2.0 / float(MOLAR_MASS["FeO"]) * 1000.0
    )
    assert resolved.composition_mol["Fe2O3"] == pytest.approx(
        1.0 / float(MOLAR_MASS["Fe2O3"]) * 1000.0
    )


class _FakeRailProvider:
    def __init__(self) -> None:
        self.requests = []

    def dispatch(self, request):
        self.requests.append(request)
        log_fo2 = float(request.fO2_log)
        temperature_K = float(request.temperature_C) + 273.15
        temperature_factor = 10.0 ** ((temperature_K - 1350.0) / 1000.0)
        return SimpleNamespace(
            status="ok",
            diagnostic={
                "vapor_pressures_Pa": {
                    "SiO": temperature_factor * 10.0 ** (-0.5 * log_fo2),
                    "Na": 4.0 * temperature_factor,
                    "RailOnly": 2.0,
                },
                "vapor_pressures_source": {
                    "SiO": "fake_rail",
                    "Na": "fake_rail",
                    "RailOnly": "fake_rail",
                },
            },
        )


class _FakeWarmVapoRock:
    def __init__(self, *, warm: bool = True) -> None:
        self.uses_warm_pool = warm
        self.calls = []

    def is_available(self) -> bool:
        return True

    def get_vapor_species(self):
        return ["SiO", "Na", "VROnly"]

    def equilibrate(self, **kwargs):
        self.calls.append(kwargs)
        log_fo2 = float(kwargs["fO2_log"])
        temperature_K = float(kwargs["temperature_C"]) + 273.15
        temperature_factor = 10.0 ** ((temperature_K - 1350.0) / 1000.0)
        rail_sio = temperature_factor * 10.0 ** (-0.5 * log_fo2)
        return SimpleNamespace(
            status="non_authoritative",
            warnings=["pressure control is diagnostic-only"],
            vaporock_full_speciation_Pa={
                "SiO": rail_sio / 1000.0,
                "Na": temperature_factor * 10.0 ** (-0.25 * log_fo2),
                "VROnly": 3.0,
            },
            vapor_pressures_Pa={},
        )

    def close(self) -> None:
        raise AssertionError("injected backend must not be closed by the runner")


def test_domain_grid_refuses_before_any_engine_call():
    with pytest.raises(EngineCrosscheckError, match="validated"):
        validate_temperature_grid([1349.999, 1500.0])
    with pytest.raises(EngineCrosscheckError, match="validated"):
        validate_temperature_grid([1500.0, 1950.001])
    assert validate_temperature_grid([1950.0, 1350.0]) == (1350.0, 1950.0)

    rail = _FakeRailProvider()
    vaporock = _FakeWarmVapoRock()
    with pytest.raises(EngineCrosscheckError, match="validated"):
        run_engine_crosscheck(
            composition=COMPOSITION,
            temperatures_K=[1349.0],
            rail_provider=rail,
            rail_declared_species=["SiO"],
            vaporock_backend=vaporock,
            vaporock_declared_species=["SiO"],
        )
    assert rail.requests == []
    assert vaporock.calls == []


def test_fo2_grid_admits_observations_without_floor_substitution():
    assert validate_fo2_grid([-10.0, -9.0]) == (-10.0, -9.0)
    assert validate_fo2_grid([-7.0, -9.0, -8.0]) == (-9.0, -8.0, -7.0)


@pytest.mark.parametrize('invalid', [float('nan'), float('inf'), -400., 400.])
def test_fo2_grid_refuses_invalid_observation_oxygen(invalid):
    with pytest.raises(EngineCrosscheckError):
        validate_fo2_grid([invalid, -9.0])


def test_fo2_grid_admitted_numeric_pin():
    # Pre-consolidation pin: the shared owner must preserve admitted coordinates
    # bit-for-bit, including the inclusive historical transport-floor boundary.
    grid = validate_fo2_grid([-6.431798275933005, -9.0])
    assert tuple(value.hex() for value in grid) == (
        '-0x1.2000000000000p+3', '-0x1.9ba2953c667e0p+2',
    )


def test_rail_observation_oxygen_reaches_transport_unchanged():
    import math
    from simulator.vapour_rail.engine_crosscheck import _rail_request, load_rail_provider

    oxygen = 1.3e-12
    grid = validate_fo2_grid([math.log10(oxygen), -9.0])
    provider, _ = load_rail_provider()
    request = _rail_request(composition_mol={'MgO': 100.0}, temperature_K=1873.15,
                            fo2_log10_bar=grid[0], pressure_bar=1.0)
    result = provider.dispatch(request)
    assert result.status == 'ok'
    assert request.control_inputs['pO2_bar'] == result.diagnostic['pO2_bar']
    # The grid is log10(bar), so only its logarithm round-trip can change bits.
    assert math.log10(result.diagnostic['pO2_bar']) == grid[0]


def test_runner_hard_requires_vr5_warm_pool():
    with pytest.raises(Exception, match="warm pool"):
        run_engine_crosscheck(
            composition=COMPOSITION,
            temperatures_K=[1350.0],
            rail_provider=_FakeRailProvider(),
            rail_declared_species=["SiO"],
            vaporock_backend=_FakeWarmVapoRock(warm=False),
            vaporock_declared_species=["SiO"],
        )


def test_runner_reports_magnitude_slopes_and_asymmetries_without_verdict():
    rail = _FakeRailProvider()
    vaporock = _FakeWarmVapoRock()
    report = run_engine_crosscheck(
        composition=COMPOSITION,
        temperatures_K=[1350.0, 1450.0],
        fo2_log10_bar=[-9.0, -8.0, -7.0],
        rail_provider=rail,
        rail_declared_species=["SiO", "Na", "RailOnly"],
        vaporock_backend=vaporock,
        vaporock_declared_species=["SiO", "Na", "VROnly"],
        generated_at="2026-08-03T00:00:00+00:00",
    )

    assert report["verdict"] is None
    assert report["certifies"] is False
    assert report["calibrates"] is False
    summaries = {row["species"]: row for row in report["species_summaries"]}
    assert summaries["SiO"]["matched_point_count"] == 6
    assert summaries["SiO"]["median_delta_dex"] == pytest.approx(3.0)
    assert summaries["SiO"]["divergence_label"] == "wild_ge_2_dex"
    assert summaries["SiO"]["fo2_dependence"]["median_rail_slope"] == pytest.approx(
        -0.5
    )
    assert summaries["SiO"]["fo2_dependence"][
        "median_vaporock_slope"
    ] == pytest.approx(-0.5)
    assert summaries["Na"]["fo2_dependence"][
        "median_slope_difference"
    ] == pytest.approx(0.25)
    assert summaries["RailOnly"]["rail_answered_vaporock_not_count"] == 6
    assert summaries["VROnly"]["vaporock_answered_rail_not_count"] == 6

    assert len(rail.requests) == 6
    assert len(vaporock.calls) == 6
    assert all(
        cell["vaporock_h2_melt_envelope"]["melt_extrap_status"]
        == "in_calibration"
        for cell in report["cell_runs"]
    )
    assert report["schema_version"] == 3
    assert report["engines"]["builtin"]["queried"] is True
    for request, call in zip(rail.requests, vaporock.calls, strict=True):
        assert request.fO2_log == call["fO2_log"]
        assert request.control_inputs["intrinsic_fO2_log"] == call["fO2_log"]
        assert request.control_inputs["pO2_bar"] == pytest.approx(
            10.0 ** call["fO2_log"]
        )
        assert request.account_view.accounts["process.cleaned_melt"] == dict(
            call["composition_mol"]
        )
        assert "liquid_fraction" not in call


def test_builtin_fe_notice_reaches_its_matched_report_observation(tmp_path):
    feedstocks = {
        "synthetic_fe_probe": {
            "composition_wt_pct": {"FeO": 20.0, "Na2O": 20.0, "SiO2": 60.0},
            "composition_basis": {
                "FeO": {"method": "synthetic assay", "source": "test"},
            },
        }
    }
    feedstock_path = tmp_path / "feedstocks.yaml"
    feedstock_path.write_text(json.dumps(feedstocks), encoding="utf-8")
    composition = load_crosscheck_composition(
        "synthetic_fe_probe", feedstock_path=feedstock_path
    )
    provider, _payload = load_rail_provider()
    temperature_K = 1878.15
    fo2_log10_bar = -8.0
    builtin = _run_rail_cell(
        provider,
        composition_mol=composition.composition_mol,
        temperature_K=temperature_K,
        fo2_log10_bar=fo2_log10_bar,
        pressure_bar=DEFAULT_PRESSURE_BAR,
    )

    assert builtin["status"] in {"ok", "non_authoritative"}
    assert builtin["pressures_Pa"]["Fe"] > 0.0
    fe_notice = builtin["notices_by_species"]["Fe"][0]
    assert fe_notice["kind"] == "out_of_certified_band"
    assert fe_notice["authority_level"] == "extrapolated"
    assert fe_notice["affected_species"] == ["Fe"]
    assert fe_notice["affected_quantities"] == ["p_partial"]

    report = build_crosscheck_report(
        composition=composition,
        temperatures_K=[temperature_K],
        fo2_log10_bar=[fo2_log10_bar],
        raw_cells=[
            {
                "temperature_K": temperature_K,
                "fo2_log10_bar": fo2_log10_bar,
                "rail": builtin,
                "vaporock": {
                    "status": "non_authoritative",
                    "reason": None,
                    "pressures_Pa": {
                        "Fe": builtin["pressures_Pa"]["Fe"],
                        "SiO": builtin["pressures_Pa"]["SiO"],
                    },
                    "warnings": [],
                },
            }
        ],
        rail_declared_species=["Fe", "SiO"],
        vaporock_declared_species=["Fe", "SiO"],
        p_floor_Pa=1.0e-30,
        generated_at="fixed",
    )

    assert report["schema_version"] == 3
    fe_row = next(row for row in report["rows"] if row["species"] == "Fe")
    sio_row = next(row for row in report["rows"] if row["species"] == "SiO")
    assert fe_row["coverage"] == "matched_point"
    for row in report["rows"]:
        species = row["species"]
        if species in builtin["pressures_Pa"]:
            assert row["rail"]["pressure_Pa"] == builtin["pressures_Pa"][species]
    assert fe_row["rail"]["notices_by_species"] == {"Fe": [fe_notice]}
    assert sio_row["rail"]["notices_by_species"] == {}
    assert "notices_by_species" not in fe_row["vaporock"]


def test_rail_cell_uses_shared_provider_notice_reader_and_indexes_by_species(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery

    notice = {
        "kind": "out_of_certified_band",
        "authority_level": "extrapolated",
        "reason": "injected Fe pressure extension",
    }
    diagnostic = {
        "vapor_pressures_Pa": {"Fe": 3.0, "SiO": 4.0},
        "vapor_pressure_numerator_provenance": {
            "Fe": {
                "affected_species": ["Fe"],
                "affected_quantities": ["p_partial"],
                "notice": notice,
            },
            "SiO": {
                "affected_species": ["SiO"],
                "affected_quantities": ["p_partial"],
            },
        },
    }
    calls: list[object] = []
    read_provider_notices = binary_pot_battery._provider_notice_flags_from_result

    def observe_reader(result: object) -> list[dict[str, object]]:
        calls.append(result)
        return read_provider_notices(result)

    monkeypatch.setattr(
        binary_pot_battery,
        "_provider_notice_flags_from_result",
        observe_reader,
    )

    class Provider:
        def dispatch(self, _request: object) -> SimpleNamespace:
            return SimpleNamespace(status="ok", diagnostic=diagnostic)

    cell = _run_rail_cell(
        Provider(),
        composition_mol=COMPOSITION.composition_mol,
        temperature_K=1800.0,
        fo2_log10_bar=-8.0,
        pressure_bar=DEFAULT_PRESSURE_BAR,
    )

    assert len(calls) == 1
    assert calls[0] == {
        "diagnostics": {"vapor_pressure_diagnostic": diagnostic}
    }
    fe_notice = cell["notices_by_species"]["Fe"][0]
    assert fe_notice["authority"] == "extrapolated"
    assert fe_notice["affected_species"] == ["Fe"]
    assert fe_notice["affected_quantities"] == ["p_partial"]
    assert cell["notices_by_species"] == {"Fe": [fe_notice]}


def test_crosscheck_serializes_extrapolated_h2_envelope_with_existing_status():
    report = run_engine_crosscheck(
        composition=COMPOSITION,
        temperatures_K=[1950.0],
        fo2_log10_bar=[-9.0, -8.0],
        rail_provider=_FakeRailProvider(),
        rail_declared_species=["SiO", "Na"],
        vaporock_backend=_FakeWarmVapoRock(),
        vaporock_declared_species=["SiO", "Na"],
        generated_at="2026-08-11T00:00:00+00:00",
    )

    replayed = json.loads(json.dumps(report, sort_keys=True))
    cell = replayed["cell_runs"][0]
    envelope = cell["vaporock_h2_melt_envelope"]
    assert cell["vaporock_instrument_status"] == (
        "status_bearing_non_authoritative"
    )
    assert envelope == {
        "T_calib_max_K": 1700.0,
        "constants_version": "2026-08-10.ht-c3.1",
        "melt_extrap_sigma_log10_P": pytest.approx(
            envelope["melt_extrap_sigma_log10_P"]
        ),
        "melt_extrap_sigma_mu_J_mol": 1250.0,
        "melt_extrap_status": "extrapolated",
        "melt_model_extrapolation_K": 250.0,
        "melt_model_id": "MELTS-v1.0",
    }
    assert envelope["melt_extrap_sigma_log10_P"] > 0.0


@pytest.mark.parametrize(
    "partial_envelope",
    (
        {"melt_model_id": "MELTS-v1.0"},
        {"instrument_status": "status_bearing_non_authoritative"},
    ),
)
def test_crosscheck_rejects_partial_h2_envelope(partial_envelope):
    raw_cells = [
        {
            "temperature_K": 1500.0,
            "fo2_log10_bar": -9.0,
            "rail": {
                "status": "ok",
                "reason": None,
                "pressures_Pa": {"SiO": 1.0},
            },
            "vaporock": {
                "status": "non_authoritative",
                "reason": None,
                "pressures_Pa": {"SiO": 1.0},
                **partial_envelope,
            },
        }
    ]

    with pytest.raises(ValueError, match="partial H2 melt envelope"):
        build_crosscheck_report(
            composition=COMPOSITION,
            temperatures_K=[1500.0],
            fo2_log10_bar=[-9.0],
            raw_cells=raw_cells,
            rail_declared_species=["SiO"],
            vaporock_declared_species=["SiO"],
            p_floor_Pa=1.0e-30,
            generated_at="fixed",
        )


def test_censored_pressures_remain_intervals_and_do_not_enter_slopes():
    raw_cells = [
        {
            "temperature_K": 1500.0,
            "fo2_log10_bar": -9.0,
            "rail": {
                "status": "ok",
                "reason": None,
                "pressures_Pa": {"SiO": 1.0e-31},
            },
            "vaporock": {
                "status": "non_authoritative",
                "reason": None,
                "pressures_Pa": {"SiO": 1.0},
            },
        },
        {
            "temperature_K": 1500.0,
            "fo2_log10_bar": -8.0,
            "rail": {"status": "ok", "reason": None, "pressures_Pa": {"SiO": 2.0}},
            "vaporock": {
                "status": "non_authoritative",
                "reason": None,
                "pressures_Pa": {"SiO": 1.0},
            },
        },
    ]
    report = build_crosscheck_report(
        composition=COMPOSITION,
        temperatures_K=[1500.0],
        fo2_log10_bar=[-9.0, -8.0],
        raw_cells=raw_cells,
        rail_declared_species=["SiO"],
        vaporock_declared_species=["SiO"],
        p_floor_Pa=1.0e-30,
        generated_at="fixed",
    )
    summary = report["species_summaries"][0]
    assert summary["matched_point_count"] == 1
    assert summary["fo2_dependence"]["per_temperature"] == []
    censored = next(row for row in report["rows"] if row["fo2_log10_bar"] == -9.0)
    assert censored["rail"]["kind"] == "censored_sub_floor"
    assert censored["delta_log10_rail_minus_vaporock_dex"] is None


def test_wild_disagreement_is_plainly_rendered_and_reports_are_deterministic(
    tmp_path: Path,
):
    assert divergence_label(2.0) == "wild_ge_2_dex"
    report = run_engine_crosscheck(
        composition=COMPOSITION,
        temperatures_K=[1350.0],
        rail_provider=_FakeRailProvider(),
        rail_declared_species=["SiO", "Na", "RailOnly"],
        vaporock_backend=_FakeWarmVapoRock(),
        vaporock_declared_species=["SiO", "Na", "VROnly"],
        generated_at="fixed",
    )
    markdown = render_crosscheck_markdown(report)
    assert "**SiO**" in markdown
    assert "3.000 dex" in markdown
    assert "cannot pass or fail" in markdown

    json_path, markdown_path = write_reports(report, tmp_path)
    assert json.loads(json_path.read_text()) == report
    assert markdown_path.read_text() == markdown


def test_proven_zero_is_not_classified_refused():
    """A 0 Pa inventory mask is proven empty, not a numerical refusal.

    Red-by-revert: the old classifier treated pressure <= 0.0 as
    refused with reason "non-finite or non-positive pressure".
    """
    obs = _observation(
        {"Cr": 0.0, "Na": 4.0},
        "Cr",
        cell_status="ok",
        cell_reason=None,
        p_floor_Pa=1.0e-30,
    )
    assert obs["kind"] == ZeroBecause.PROVEN_EMPTY_INVENTORY.value
    assert obs["kind"] != "refused"
    assert obs["pressure_Pa"] == 0.0
    reason = obs["reason"] or ""
    assert "non-finite" not in reason.lower()
    assert "Cr2O3" in reason


def test_proven_zero_uses_producer_note_detail_when_present():
    producer_detail = (
        "VapoRock set log10(P/bar)=-inf because melt Cr2O3 was "
        "exactly 0 wt% in the input; this is the a=0 limit, not a T/fO2 "
        "result and not missing JANAF data"
    )
    obs = _observation(
        {"Cr": 0.0},
        "Cr",
        cell_status="non_authoritative",
        cell_reason=None,
        p_floor_Pa=1.0e-30,
        silent_zero_notes=[
            {
                "zero_because": ZeroBecause.PROVEN_EMPTY_INVENTORY.value,
                "species": "Cr",
                "detail": producer_detail,
            }
        ],
    )
    assert obs["kind"] == ZeroBecause.PROVEN_EMPTY_INVENTORY.value
    assert obs["pressure_Pa"] == 0.0
    assert obs["reason"] == producer_detail
    assert "non-finite" not in obs["reason"].lower()


def test_nonfinite_pressure_still_refuses_with_true_reason():
    obs = _observation(
        {"Na": float("nan")},
        "Na",
        cell_status="ok",
        cell_reason=None,
        p_floor_Pa=1.0e-30,
    )
    assert obs["kind"] == "refused"
    assert obs["pressure_Pa"] is None
    assert obs["reason"] == "non-finite or non-positive pressure"


def test_proven_zero_row_is_not_refused_in_crosscheck_report():
    report = build_crosscheck_report(
        composition=COMPOSITION,
        temperatures_K=[1500.0],
        fo2_log10_bar=[-9.0],
        raw_cells=[
            {
                "temperature_K": 1500.0,
                "fo2_log10_bar": -9.0,
                "rail": {
                    "status": "ok",
                    "reason": None,
                    "pressures_Pa": {"SiO": 1.0, "Cr": 2.0},
                },
                "vaporock": {
                    "status": "non_authoritative",
                    "reason": None,
                    "pressures_Pa": {"SiO": 1.0, "Cr": 0.0},
                },
            }
        ],
        rail_declared_species=["SiO", "Cr"],
        vaporock_declared_species=["SiO", "Cr"],
        p_floor_Pa=1.0e-30,
        generated_at="fixed",
    )
    cr = next(row for row in report["rows"] if row["species"] == "Cr")
    assert cr["vaporock"]["kind"] == ZeroBecause.PROVEN_EMPTY_INVENTORY.value
    assert cr["vaporock"]["kind"] != "refused"
    assert cr["vaporock"]["pressure_Pa"] == 0.0
    reason = cr["vaporock"]["reason"] or ""
    assert "non-finite" not in reason.lower()
    assert "Cr2O3" in reason
    sio = next(row for row in report["rows"] if row["species"] == "SiO")
    assert sio["vaporock"]["kind"] == "point"
    assert sio["vaporock"]["pressure_Pa"] == 1.0
