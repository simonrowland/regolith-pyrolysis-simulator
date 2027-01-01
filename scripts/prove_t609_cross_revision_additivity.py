#!/usr/bin/env python3
"""Prove t-609 additivity against the actual cf4a499 compiler and catalog.

The baseline and the t-609 landing revision are compiled in isolated Python
processes from immutable Git archives (or a verified clean detached checkout
for the baseline). The candidate is c4a22134, not HEAD, so later lawful
catalog additions cannot change the historic t-609 subject.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
import hashlib
import inspect
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from typing import Any


BASE_REVISION = "cf4a499dff2beee6741f1b4da6fa43b61b6ecaa2"
CANDIDATE_REVISION = "c4a2213422eb30b6f2f38b68281d9662fc35926d"
EVIDENCE_REVISION = "997aba7aa9a5fa80fb3812f09ccf654e80f4e32a"
EXPECTED_ADDITIONS = ("FeO_association_gas", "NiO_gas")
PO2_GRID_BAR = (1.0e-30, 1.0e-9, 1.0, 100.0)
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EVIDENCE = (
    ROOT / "validation-data" / "pin-evidence" / "t609_additivity_2026-08-11.yaml"
)


NASA_CLASSES = ("NasaCeaError", "NasaCeaSegmentError", "NasaCeaConventionError", "NasaCeaDomainError",
                "ThermoState", "Nasa7Segment", "Nasa9Segment", "NasaCeaPolynomial")
SHOMATE_CLASSES = ("ShomateError", "ShomateSegmentError", "ShomateConventionError", "ShomateDomainError",
                   "ShomateSegment", "ShomatePolynomial")
CHANNEL_CLASSES = ("ChannelRegistryEntry", "ReactionTermRole", "CompiledReactionTerm",
                   "ChannelVerdictKind", "ChannelConstructionError", "ChannelEvaluationError",
                   "_OwnerGrant", "GasChannelPotential", "ReactionThermoInputs")
CATALOG_CLASSES = ("CatalogCompileError", "PressureObservable", "ValidationStatus",
                   "PressureModelAvailability", "PressureEvaluation", "_ReferencePressureModel")
THERMO_CLASS_RELOCATIONS = (
    *(("simulator.vapour_rail.catalog", "openvapour.catalog", name) for name in CATALOG_CLASSES),
    *(("simulator.chemistry.openvapour", "openvapour.gas_row", name)
      for name in ("GasRowEvaluation", "GasRowReferencePressureRefusal")),
    *(("simulator.vapour_rail.nasa_cea", "openvapour.nasa_cea", name) for name in NASA_CLASSES),
    *(("simulator.vapour_rail.shomate", "openvapour.shomate", name) for name in SHOMATE_CLASSES),
    *(("simulator.vapour_rail.channels", "openvapour.channels", name) for name in CHANNEL_CLASSES),
)


THERMO_RELOCATIONS = (
    *THERMO_CLASS_RELOCATIONS,
    *(("simulator.vapour_rail.catalog", "openvapour.catalog",
       f"_compile_thermo_reference_model.<locals>._log10_from_{kind}")
      for kind in ("composite", "reaction", "psat")),
)


def _evidence_type(cls: type | Callable) -> str:
    # Historical snapshots run against isolated compilers, including pre-package ones.
    for old, new, name in THERMO_RELOCATIONS:
        if (cls.__module__, cls.__qualname__) == (new, name):
            return f"{old}.{name}"
    return f"{cls.__module__}.{cls.__qualname__}"


class ProofFailure(RuntimeError):
    """Raised when candidate output is not a strict additive extension."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical(value: Any) -> Any:
    """Return an exact, JSON-safe representation of compiled values."""

    if isinstance(value, Enum):
        cls = type(value)
        return {
            "__enum__": _evidence_type(cls),
            "value": _canonical(value.value),
        }
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return {"__float_hex__": value.hex()}
    if is_dataclass(value) and not isinstance(value, type):
        cls = type(value)
        return {
            "__dataclass__": _evidence_type(cls),
            "fields": {
                field.name: _canonical(getattr(value, field.name))
                for field in fields(value)
            },
        }
    if isinstance(value, Mapping):
        return {
            "__mapping__": [
                [
                    _canonical(key),
                    _canonical(item),
                ]
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            ]
        }
    if isinstance(value, tuple):
        return {"__tuple__": [_canonical(item) for item in value]}
    if isinstance(value, list):
        return {"__list__": [_canonical(item) for item in value]}
    if isinstance(value, (set, frozenset)):
        items = [_canonical(item) for item in value]
        items.sort(key=_canonical_json)
        return {"__set__": items, "frozen": isinstance(value, frozenset)}
    if isinstance(value, bytes):
        return {"__bytes__": value.hex()}
    if isinstance(value, Path):
        return {"__path__": str(value)}
    if inspect.isfunction(value):
        closure = []
        for cell in value.__closure__ or ():
            try:
                closure.append(_canonical(cell.cell_contents))
            except ValueError:
                closure.append({"__empty_cell__": True})
        return {
            "__function__": _evidence_type(value),
            "defaults": _canonical(value.__defaults__),
            "kwdefaults": _canonical(value.__kwdefaults__),
            "closure": closure,
        }
    raise TypeError(
        f"unsupported compiled value {type(value).__module__}."
        f"{type(value).__qualname__}"
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(value: Any) -> str:
    return _sha256_bytes(_canonical_json(value).encode("utf-8"))


def _canonical_to_evidence(value: Any) -> Any:
    if isinstance(value, Mapping):
        if set(value) == {"__float_hex__"}:
            return value["__float_hex__"]
        if set(value) == {"__mapping__"}:
            return {
                _canonical_to_evidence(key): _canonical_to_evidence(item)
                for key, item in value["__mapping__"]
            }
        if set(value) == {"__tuple__"}:
            return [_canonical_to_evidence(item) for item in value["__tuple__"]]
        if set(value) == {"__list__"}:
            return [_canonical_to_evidence(item) for item in value["__list__"]]
        return {key: _canonical_to_evidence(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical_to_evidence(item) for item in value]
    return value


def _continuation_evidence(
    evaluator: Any,
    temperature_K: float,
    pO2_bar: float,
    result: Any,
) -> dict[str, Any] | None:
    if not getattr(result, "out_of_range", False):
        return None
    notices = _extrapolation_notice_mappings(result)
    notice = next(
        (
            item
            for item in notices
            if item.get("continuation") == "reciprocal_T_tangent"
        ),
        None,
    )
    if not isinstance(notice, Mapping) or notice.get("continuation") != "reciprocal_T_tangent":
        return None

    low, high = evaluator.valid_temperature_K
    boundary = low if temperature_K < low else high
    reference = evaluator.reference_model
    if reference.physical_composite_ood:
        from simulator.vapour_rail.nasa_cea import NasaCeaDomainError
        from simulator.vapour_rail.shomate import ShomateDomainError

        rejected = temperature_K
        while True:
            probe = boundary + (rejected - boundary) * 0.5
            if probe == boundary or probe == rejected:
                break
            try:
                reference.log10_pressure(probe)
            except (NasaCeaDomainError, ShomateDomainError):
                rejected = probe
            else:
                boundary = probe

    span = max(high - low, 1.0)
    step = min(max(span * 1.0e-4, 1.0e-3), 1.0)
    inside = boundary + step if temperature_K < low else boundary - step
    if inside <= 0.0:
        inside = boundary + step
    edge_log10 = float(reference.log10_pressure(boundary))
    inside_log10 = float(reference.log10_pressure(inside))

    if reference.evaluator_family == "tabulated_equilibrium":
        # These compiled points are the two edge cells from the catalog.
        # Reconstruct their independent 1/T chord rather than probing the
        # production continuation helper with a finite-difference tangent.
        points = reference.points
        if len(points) < 2:
            raise ProofFailure(
                f"{evaluator.species_id}: tabulated continuation has fewer "
                "than two catalog points"
            )
        low_edge = temperature_K < low
        left, right = points[:2] if low_edge else points[-2:]
        t0, p0 = map(float, left)
        t1, p1 = map(float, right)
        if min(t0, t1, p0, p1) <= 0.0:
            raise ProofFailure(
                f"{evaluator.species_id}: tabulated continuation has "
                "non-positive catalog point"
            )
        inverse_t0 = 1.0 / t0
        inverse_t1 = 1.0 / t1
        if inverse_t1 == inverse_t0:
            raise ProofFailure(
                f"{evaluator.species_id}: tabulated catalog points share 1/T"
            )
        log_p0 = math.log10(p0)
        log_p1 = math.log10(p1)
        slope = (log_p1 - log_p0) / (inverse_t1 - inverse_t0)
        # Anchor the chord at the edge being continued: first point below the
        # table, last point above it.
        boundary, edge_log10 = (
            (t0, log_p0) if low_edge else (t1, log_p1)
        )
    else:
        dlog10_dT = (edge_log10 - inside_log10) / (boundary - inside)
        slope = dlog10_dT * (-(boundary * boundary))
    inverse_temperature_delta = 1.0 / temperature_K - 1.0 / boundary
    reconstructed_reference_log10 = edge_log10 + slope * inverse_temperature_delta
    continuation_reference_log10 = evaluator._out_of_domain_log10_continuation(
        temperature_K
    )
    if not math.isclose(
        reconstructed_reference_log10,
        continuation_reference_log10,
        rel_tol=0.0,
        abs_tol=1e-12,
    ):
        raise ProofFailure(
            f"{evaluator.species_id}: reciprocal-T reconstruction differs at "
            f"T={temperature_K.hex()}"
        )

    from simulator.vapour_rail.channels import (
        LEGACY_FO2_PLANE,
        REACTION_PLANE_TRANSPORT_HEADSPACE,
        channel_log10_contribution,
        compile_o2_channel_term,
        o2_potential_from_pO2_bar,
    )
    from simulator.vapour_rail.catalog import realize_log10_pressure_pa

    oxygen_used = pO2_bar
    activity_term = evaluator.activity_exponent * math.log10(1.0)
    log10_pressure = continuation_reference_log10 + activity_term
    oxygen_term = 0.0
    if abs(evaluator.pO2_exponent) > 0.0 or evaluator.o2_channel_term is not None:
        reaction_plane = (
            LEGACY_FO2_PLANE.get(evaluator.oxygen_fugacity_channel or "")
            or REACTION_PLANE_TRANSPORT_HEADSPACE
        )
        oxygen_potential = o2_potential_from_pO2_bar(
            pO2_bar=pO2_bar,
            temperature_K=temperature_K,
            reaction_plane=reaction_plane,
            pO2_reference_bar=evaluator.pO2_reference_bar,
        )
        oxygen_used = float(oxygen_potential.legacy_pO2_bar)
        oxygen_reaction = evaluator.o2_channel_term
        if oxygen_reaction is None:
            oxygen_reaction = compile_o2_channel_term(
                signed_nu_o2=-float(evaluator.pO2_exponent),
                target_nu=1.0,
                reaction_plane=reaction_plane,
                pO2_reference_bar=evaluator.pO2_reference_bar,
            )
        oxygen_term = channel_log10_contribution(
            oxygen_reaction,
            oxygen_potential,
            legacy_pO2_reference_bar=evaluator.pO2_reference_bar,
        )
        log10_pressure += oxygen_term
    expected_pressure, _ = realize_log10_pressure_pa(
        log10_pressure
    )
    actual_pressure = float(result.pressure_pa)
    if not math.isclose(actual_pressure, expected_pressure, rel_tol=2e-13, abs_tol=0.0):
        raise ProofFailure(
            f"{evaluator.species_id}: pressure does not follow reciprocal-T "
            f"continuation at T={temperature_K.hex()}, pO2={pO2_bar.hex()}: "
            f"actual={actual_pressure.hex()}, expected={expected_pressure.hex()}, "
            f"reference_log10={continuation_reference_log10.hex()}, "
            f"activity_term={activity_term.hex()}, "
            f"pO2_used={oxygen_used.hex()}, oxygen_term_log10={oxygen_term.hex()}, "
            f"expected_log10_pressure={log10_pressure.hex()}"
        )

    delta = continuation_reference_log10 - edge_log10
    return {
        "rule": "reciprocal_T_tangent",
        "boundary_temperature_K": boundary.hex(),
        "boundary_reference_log10_pressure_Pa": edge_log10.hex(),
        "inside_probe_temperature_K": inside.hex(),
        "inside_reference_log10_pressure_Pa": inside_log10.hex(),
        "slope_dlog10P_d_inverse_T": slope.hex(),
        "inverse_temperature_delta_K_inv": inverse_temperature_delta.hex(),
        "continued_reference_log10_pressure_Pa": continuation_reference_log10.hex(),
        "continued_pressure_direction_from_boundary": (
            "higher_pressure" if delta > 0 else "lower_pressure" if delta < 0 else "same_pressure"
        ),
        "pO2_bar_used": oxygen_used.hex(),
        "activity_exponent": float(evaluator.activity_exponent).hex(),
        "activity_log10_term": activity_term.hex(),
        "pO2_exponent": float(evaluator.pO2_exponent).hex(),
        "pO2_reference_bar": float(evaluator.pO2_reference_bar).hex(),
        "expected_log10_pressure_Pa": log10_pressure.hex(),
        "expected_pressure_pa": expected_pressure.hex(),
        "candidate_pressure_pa": actual_pressure.hex(),
    }


def _extrapolation_notice_mappings(result: Any) -> list[Mapping[str, Any]]:
    notices: list[Mapping[str, Any]] = []
    for field in ("extrapolation_notice", "extrapolation_notices"):
        value = getattr(result, field, None)
        if isinstance(value, Mapping):
            candidates = (value,)
        elif isinstance(value, (list, tuple)):
            candidates = tuple(item for item in value if isinstance(item, Mapping))
        else:
            candidates = ()
        for item in candidates:
            if not any(item == previous for previous in notices):
                notices.append(item)
    return notices


def _evaluation_or_exception(
    evaluator: Any,
    temperature_K: float,
    pO2_bar: float,
    *,
    notice_sink: list[Any] | None = None,
    continuation_sink: list[Any] | None = None,
) -> dict[str, Any]:
    try:
        result = evaluator.evaluate(
            temperature_K,
            source_activity=1.0,
            pO2_bar=pO2_bar,
        )
    except Exception as exc:  # Exact exception type and args are proof payload.
        if notice_sink is not None:
            notice_sink.append(None)
        if continuation_sink is not None:
            continuation_sink.append(None)
        cls = type(exc)
        return {
            "kind": "exception",
            "type": _evidence_type(cls),
            "args": _canonical(exc.args),
        }
    if notice_sink is not None:
        notices = _extrapolation_notice_mappings(result)
        notice_value = (
            notices[0]
            if len(notices) == 1
            else notices or None
        )
        notice_sink.append(_canonical(notice_value))
    if continuation_sink is not None:
        continuation_sink.append(
            _continuation_evidence(evaluator, temperature_K, pO2_bar, result)
        )
    return {"kind": "evaluation", "value": _canonical(result)}


def _evaluator_interval_ranges(evaluator: Any) -> tuple[tuple[float, float], ...]:
    """Find intervals encoded by thermo segments or tabulated point knots."""

    ranges: set[tuple[float, float]] = set()
    pending = [evaluator]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if value is None or isinstance(
            value, (str, bytes, bool, int, float, Enum, Path)
        ):
            continue
        identity = id(value)
        if identity in seen:
            continue
        seen.add(identity)

        if inspect.isfunction(value):
            pending.extend(value.__defaults__ or ())
            pending.extend((value.__kwdefaults__ or {}).values())
            for cell in value.__closure__ or ():
                try:
                    pending.append(cell.cell_contents)
                except ValueError:
                    pass
        elif is_dataclass(value) and not isinstance(value, type):
            segments = getattr(value, "segments", None)
            if segments is not None:
                ranges.update(
                    (float(segment.T_min_K), float(segment.T_max_K))
                    for segment in segments
                )
            points = getattr(value, "points", None)
            if points is not None:
                knot_temperatures = tuple(float(point[0]) for point in points)
                ranges.update(zip(knot_temperatures, knot_temperatures[1:]))
            pending.extend(getattr(value, field.name) for field in fields(value))
        elif isinstance(value, Mapping):
            pending.extend(value.values())
        elif isinstance(value, (tuple, list, set, frozenset)):
            pending.extend(value)
    return tuple(sorted(ranges))


def _evaluation_temperatures(evaluator: Any) -> tuple[tuple[str, float], ...]:
    """Build a per-species grid from every evaluator interval and its bounds.

    The catalog's ``nasa_cea_7``, ``nasa_cea_9``, and ``shomate`` families
    store interval bounds on captured thermo-polynomial ``segments``.
    ``tabulated_equilibrium`` stores its knots in ``reference_model.points``;
    every adjacent knot pair is an interval. ``standard_reaction_term`` gets
    breakpoints from its reference model: Antoine references have none, while
    tabulated references expose knots in ``points``. ``antoine`` has no
    breakpoints, so it uses the valid-range edges and midpoint. Any other
    family with no discovered breakpoints uses that same fallback. Shared
    endpoints are sampled once. For intervals [200,
    1000] and [1000, 2000] K, the grid is 200, 600, 1000, 1500, and 2000 K.
    For tabulated H2O knots at 100, 180, and 273.16 K, it is 100, 140, 180,
    226.58, and 273.16 K. Thermo polynomials are captured by the compiled
    evaluator's pressure callable, so their dataclass and closure values are
    inspected.
    """
    ranges = _evaluator_interval_ranges(evaluator)
    if not ranges:
        low, high = evaluator.valid_temperature_K
        return (("low", low), ("mid", 0.5 * (low + high)), ("high", high))

    valid_low, valid_high = evaluator.valid_temperature_K
    edges = sorted(
        {valid_low, valid_high}
        | {edge for low, high in ranges for edge in (low, high)}
    )
    points = [(edge, f"edge-{index}") for index, edge in enumerate(edges)]
    points.extend(
        (0.5 * (low + high), f"interval-{index}-mid")
        for index, (low, high) in enumerate(ranges)
    )
    by_temperature: dict[float, str] = {}
    for temperature_K, label in points:
        by_temperature.setdefault(temperature_K, label)
    return tuple(
        (label, temperature_K)
        for temperature_K, label in sorted(by_temperature.items())
    )


def _t583_receipt(payload: Mapping[str, Any], catalog: Any) -> dict[str, Any]:
    status_species: list[str] = []
    status_ledger_pairs = 0
    for family in payload["families"].values():
        metadata = family.get("code_metadata", {})
        if metadata.get("t583_status_only_composed") is not True:
            continue
        for species_id, row in family["physical_properties"]["species"].items():
            status_species.append(str(species_id))
            coverage = row.get("t583_composition", row)
            status_ledger_pairs += int(coverage["coverage_ledger_pair_count"])

    existing_species: list[str] = []
    existing_ledger_pairs = 0
    for species_id, species in catalog.species.items():
        receipt = species.code_metadata.raw.get("t583_existing_executable_composed")
        if not isinstance(receipt, Mapping):
            continue
        existing_species.append(str(species_id))
        existing_ledger_pairs += int(receipt["coverage_ledger_pair_count"])

    return {
        "status_only_species": sorted(status_species),
        "status_only_ledger_pair_compositions": status_ledger_pairs,
        "existing_executable_species": sorted(existing_species),
        "existing_executable_ledger_pair_compositions": existing_ledger_pairs,
        "total_compositions": status_ledger_pairs + existing_ledger_pairs,
    }


def _build_snapshot(
    import_root: Path,
    catalog_path: Path | None = None,
    fit_evidence_path: Path | None = None,
) -> dict[str, Any]:
    import yaml

    root_text = str(import_root.resolve())
    sys.path.insert(0, root_text)

    from simulator.vapour_rail import catalog as catalog_module

    imported_catalog = Path(catalog_module.__file__).resolve()
    expected_catalog = (
        import_root.resolve() / "simulator" / "vapour_rail" / "catalog.py"
    )
    if imported_catalog != expected_catalog:
        raise ProofFailure(
            "compiler import escaped requested root: "
            f"{imported_catalog} != {expected_catalog}"
        )

    payload_path = catalog_path or import_root / "data" / "vapor_pressures.yaml"
    payload = yaml.safe_load(payload_path.read_text(encoding="utf-8"))
    compile_kwargs: dict[str, Any] = {"emit_u0_request_rules": False}
    # A catalog blob is the pinned historical input. Effective-fit evidence
    # has its own pinned source because it was added after that catalog.
    # An archived compiler has no such parameter and is left unchanged.
    accepts_bound_fits = "bound_effective_fits" in inspect.signature(
        catalog_module.compile_vapour_rail_catalog
    ).parameters
    if catalog_path is not None and accepts_bound_fits:
        if fit_evidence_path is None or not fit_evidence_path.is_file():
            raise ProofFailure("catalog-blob compile requires pinned fit evidence")
        fit_evidence_payload = yaml.safe_load(
            fit_evidence_path.read_text(encoding="utf-8")
        )
        compile_kwargs["bound_effective_fits"] = (
            catalog_module.bound_effective_fit_evidence(fit_evidence_payload)
        )
    catalog = catalog_module.compile_vapour_rail_catalog(payload, **compile_kwargs)

    compiled: dict[str, Any] = {}
    evaluations: dict[str, Any] = {}
    evaluation_notices: dict[str, list[Any]] = {}
    evaluation_continuations: dict[str, list[Any]] = {}
    evaluation_count = 0
    exception_count = 0
    for species_id in sorted(catalog.species):
        species = catalog.species[species_id]
        compiled[species_id] = _canonical(species)
        # b-189-exempt: offline additivity proof
        evaluator = species.evaluator
        if evaluator is None:
            evaluations[species_id] = []
            evaluation_notices[species_id] = []
            evaluation_continuations[species_id] = []
            continue
        cases = []
        notices = []
        continuations = []
        for temperature_label, temperature_K in _evaluation_temperatures(evaluator):
            for pO2_bar in PO2_GRID_BAR:
                outcome = _evaluation_or_exception(
                    evaluator,
                    temperature_K,
                    pO2_bar,
                    notice_sink=notices,
                    continuation_sink=continuations,
                )
                cases.append(
                    {
                        "temperature_position": temperature_label,
                        "temperature_K": _canonical(temperature_K),
                        "pO2_bar": _canonical(pO2_bar),
                        "outcome": outcome,
                    }
                )
                evaluation_count += 1
                exception_count += outcome["kind"] == "exception"
        evaluations[species_id] = cases
        evaluation_notices[species_id] = notices
        evaluation_continuations[species_id] = continuations

    return {
        "catalog_sha256": _sha256_file(payload_path),
        "compiler_sha256": _sha256_file(imported_catalog),
        "compiled_species": compiled,
        "evaluations": evaluations,
        "evaluation_notices": evaluation_notices,
        "evaluation_continuations": evaluation_continuations,
        "counts": {
            "compiled_species": len(compiled),
            "evaluator_species": sum(bool(cases) for cases in evaluations.values()),
            "evaluation_cases": evaluation_count,
            "exceptions": exception_count,
        },
        "t583": _t583_receipt(payload, catalog),
    }


def _evaluation_case_key(species_id: str, case: Mapping[str, Any]) -> tuple[str, ...]:
    return (
        species_id,
        str(case["temperature_position"]),
        str(case["temperature_K"]["__float_hex__"]),
        str(case["pO2_bar"]["__float_hex__"]),
    )


def _without_allowed_evaluation_cases(
    evaluations: Mapping[str, list[Mapping[str, Any]]],
    allowed_keys: set[tuple[str, ...]],
) -> dict[str, list[Mapping[str, Any]]]:
    return {
        species_id: [
            case
            for case in cases
            if _evaluation_case_key(species_id, case) not in allowed_keys
        ]
        for species_id, cases in evaluations.items()
    }


def _domain_notice_for_case(value: Any) -> Mapping[str, Any] | None:
    notice = _canonical_to_evidence(value)
    if isinstance(notice, Mapping):
        notices = [notice]
    elif isinstance(notice, list):
        notices = [item for item in notice if isinstance(item, Mapping)]
    else:
        notices = []
    return next(
        (
            item
            for item in notices
            if item.get("continuation") == "reciprocal_T_tangent"
        ),
        None,
    )


def _run(command: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _run_worker(
    import_root: Path,
    snapshot_path: Path,
    *,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--worker-root",
        str(import_root),
        "--worker-output",
        str(snapshot_path),
    ]
    if catalog_path is not None:
        command.extend(("--worker-catalog", str(catalog_path)))
        fit_evidence_path = catalog_path.with_name("fit-evidence-vapor_pressures.yaml")
        if fit_evidence_path.is_file():
            command.extend(("--worker-fit-evidence", str(fit_evidence_path)))
    _run(command, cwd=import_root)
    return json.loads(snapshot_path.read_text(encoding="utf-8"))


def _assert_equal(label: str, baseline: Any, candidate: Any) -> None:
    if baseline != candidate:
        raise ProofFailure(
            f"{label} differs: baseline {_digest(baseline)}, "
            f"candidate {_digest(candidate)}"
        )


def _archive_revision(repo_root: Path, revision: str, dest_root: Path) -> None:
    dest_root.mkdir(parents=True, exist_ok=True)
    archive_path = dest_root.parent / f"{dest_root.name}.tar"
    _run(
        [
            "git",
            "archive",
            "--format=tar",
            "--output",
            str(archive_path),
            revision,
        ],
        cwd=repo_root,
    )
    with tarfile.open(archive_path, mode="r") as archive:
        archive.extractall(dest_root, filter="data")


def _generate_evidence(
    candidate_root: Path,
    baseline_root: Path | None = None,
    *,
    candidate_revision: str | None = None,
    candidate_materialization: str = "revision_archive",
    evidence_revision: str = EVIDENCE_REVISION,
    expected_class_a_keys: tuple[tuple[str, str, str, str], ...] | None = None,
) -> dict[str, Any]:
    candidate_root = candidate_root.resolve()
    if not candidate_revision:
        raise ProofFailure(
            "refusing unpinned live-catalog comparison; pass the historic "
            f"candidate_revision being proved (t-609: {CANDIDATE_REVISION})"
        )
    if candidate_materialization not in {"revision_archive", "catalog_blob"}:
        raise ProofFailure(
            f"unknown candidate materialization {candidate_materialization!r}; "
            "expected 'revision_archive' or 'catalog_blob'"
        )

    base_commit = _run(
        ["git", "rev-parse", f"{BASE_REVISION}^{{commit}}"], cwd=candidate_root
    ).stdout.strip()
    candidate_commit = _run(
        ["git", "rev-parse", f"{candidate_revision}^{{commit}}"],
        cwd=candidate_root,
    ).stdout.strip()

    with tempfile.TemporaryDirectory(prefix="t609-additivity-") as temp_text:
        temp_root = Path(temp_text)
        if baseline_root is not None:
            baseline_root = baseline_root.resolve()
            baseline_commit = _run(
                ["git", "rev-parse", "HEAD"], cwd=baseline_root
            ).stdout.strip()
            baseline_branch = _run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=baseline_root
            ).stdout.strip()
            baseline_status = _run(
                ["git", "status", "--porcelain"], cwd=baseline_root
            ).stdout.strip()
            if baseline_commit != base_commit:
                raise ProofFailure(
                    f"baseline root is {baseline_commit}, expected {base_commit}"
                )
            if baseline_branch != "HEAD" or baseline_status:
                raise ProofFailure(
                    "baseline root must be a clean detached checkout"
                )
            baseline = _run_worker(baseline_root, temp_root / "baseline.json")
        else:
            temporary_baseline_root = temp_root / "baseline"
            _archive_revision(candidate_root, base_commit, temporary_baseline_root)
            baseline = _run_worker(
                temporary_baseline_root, temp_root / "baseline.json"
            )
        if candidate_materialization == "revision_archive":
            temporary_candidate_root = temp_root / "candidate"
            _archive_revision(
                candidate_root, candidate_commit, temporary_candidate_root
            )
            candidate = _run_worker(
                temporary_candidate_root, temp_root / "candidate.json"
            )
        else:
            candidate_catalog_path = temp_root / "candidate-vapor_pressures.yaml"
            fit_evidence_path = temp_root / "fit-evidence-vapor_pressures.yaml"
            candidate_catalog_path.write_text(
                _run(
                    [
                        "git",
                        "show",
                        f"{candidate_commit}:data/vapor_pressures.yaml",
                    ],
                    cwd=candidate_root,
                ).stdout,
                encoding="utf-8",
            )
            fit_evidence_path.write_text(
                _run(
                    [
                        "git",
                        "show",
                        f"{evidence_revision}:data/vapor_pressures.yaml",
                    ],
                    cwd=candidate_root,
                ).stdout,
                encoding="utf-8",
            )
            candidate = _run_worker(
                candidate_root,
                temp_root / "candidate.json",
                catalog_path=candidate_catalog_path,
            )

    baseline_ids = set(baseline["compiled_species"])
    candidate_ids = set(candidate["compiled_species"])
    additions = sorted(candidate_ids - baseline_ids)
    removals = sorted(baseline_ids - candidate_ids)
    if additions != list(EXPECTED_ADDITIONS) or removals:
        raise ProofFailure(
            f"species delta is additions={additions}, removals={removals}; expected "
            f"additions={list(EXPECTED_ADDITIONS)}, removals=[]"
        )

    class_a_cases: list[dict[str, Any]] = []
    class_b_cases: list[tuple[str, ...]] = []
    expected_class_a_set = (
        set(expected_class_a_keys) if expected_class_a_keys is not None else set()
    )
    for species_id in sorted(baseline_ids):
        _assert_equal(
            f"compiled dataclass for {species_id}",
            baseline["compiled_species"][species_id],
            candidate["compiled_species"][species_id],
        )
        baseline_cases = baseline["evaluations"][species_id]
        candidate_cases = candidate["evaluations"][species_id]
        if expected_class_a_keys is None:
            _assert_equal(
                f"evaluation grid for {species_id}", baseline_cases, candidate_cases
            )
            continue
        baseline_keys = [
            _evaluation_case_key(species_id, case) for case in baseline_cases
        ]
        candidate_keys = [
            _evaluation_case_key(species_id, case) for case in candidate_cases
        ]
        if baseline_keys != candidate_keys:
            raise ProofFailure(
                f"evaluation grid coordinates differ for {species_id}"
            )
        for index, (baseline_case, candidate_case) in enumerate(
            zip(baseline_cases, candidate_cases, strict=True)
        ):
            if baseline_case == candidate_case:
                continue
            case_key = baseline_keys[index]
            baseline_outcome = baseline_case["outcome"]
            candidate_outcome = candidate_case["outcome"]
            baseline_args = _canonical_to_evidence(baseline_outcome.get("args"))
            domain_error_types = {
                "simulator.vapour_rail.nasa_cea.NasaCeaDomainError",
                "simulator.vapour_rail.shomate.ShomateDomainError",
            }
            baseline_reason = (
                baseline_args[0]
                if isinstance(baseline_args, list) and baseline_args
                else None
            )
            band_match = (
                re.search(
                    r"outside domain \[([^,]+), ([^\]]+)\] K", baseline_reason
                )
                if isinstance(baseline_reason, str)
                else None
            )
            # The baseline exception reports the runtime polynomial's support.
            # The published notice certifies the compiled evaluator's declared
            # range, which can be narrower than that implementation limit.
            candidate_evaluator = (
                candidate["compiled_species"][species_id]["fields"]["evaluator"]
            )
            candidate_evaluator_fields = (
                candidate_evaluator.get("fields")
                if isinstance(candidate_evaluator, Mapping)
                else None
            )
            expected_band = (
                _canonical_to_evidence(
                    candidate_evaluator_fields["valid_temperature_K"]
                )
                if band_match is not None
                and isinstance(candidate_evaluator_fields, Mapping)
                and "valid_temperature_K" in candidate_evaluator_fields
                else None
            )
            domain_notice = _domain_notice_for_case(
                candidate["evaluation_notices"][species_id][index]
            )
            continuation = candidate["evaluation_continuations"][species_id][index]
            is_class_a = (
                baseline_outcome.get("kind") == "exception"
                and baseline_outcome.get("type") in domain_error_types
                and candidate_outcome.get("kind") == "evaluation"
                and band_match is not None
                and domain_notice is not None
                and domain_notice.get("reason") == baseline_reason
                and domain_notice.get("authority_level") == "extrapolated"
                and domain_notice.get("certified_band", {}).get("temperature_K")
                == expected_band
                and domain_notice.get("continuation") == "reciprocal_T_tangent"
                and continuation is not None
                and continuation.get("rule") == "reciprocal_T_tangent"
            )
            if not is_class_a:
                class_b_cases.append(case_key)
                continue

            fields = candidate_outcome["value"]["fields"]
            pressure_hex = fields["pressure_pa"]["__float_hex__"]
            pressure = float.fromhex(pressure_hex)
            if not math.isfinite(pressure) or pressure <= 0.0:
                class_b_cases.append(case_key)
                continue
            if continuation.get("candidate_pressure_pa") != pressure_hex:
                raise ProofFailure(
                    f"continuation pressure receipt differs at {case_key}"
                )
            class_a_cases.append(
                {
                    "key": list(case_key),
                    "baseline_error_type": baseline_outcome["type"],
                    "baseline_error_args": baseline_args,
                    "candidate_evaluation": candidate_outcome["value"],
                    "candidate_domain_notice": dict(domain_notice),
                    "continuation": continuation,
                }
            )

    found_class_a_keys = sorted(
        tuple(case["key"]) for case in class_a_cases
    )
    expected_class_a_keys_sorted = sorted(expected_class_a_set)
    if expected_class_a_keys is not None and found_class_a_keys != expected_class_a_keys_sorted:
        missing = sorted(set(expected_class_a_keys_sorted) - set(found_class_a_keys))
        unexpected = sorted(set(found_class_a_keys) - set(expected_class_a_keys_sorted))
        raise ProofFailure(
            "class-A key set differs from the closed list: "
            f"found={len(found_class_a_keys)}, expected={len(expected_class_a_keys_sorted)}, "
            f"missing={missing[:3]}, unexpected={unexpected[:3]}"
        )
    if class_b_cases:
        raise ProofFailure(
            f"class-B evaluation differences remain: {class_b_cases[:3]}"
        )

    allowed_class_a_keys = set(found_class_a_keys)
    baseline_evaluations_without_class_a = _without_allowed_evaluation_cases(
        {
            species_id: baseline["evaluations"][species_id]
            for species_id in sorted(baseline_ids)
        },
        allowed_class_a_keys,
    )
    candidate_evaluations_without_class_a = _without_allowed_evaluation_cases(
        {
            species_id: candidate["evaluations"][species_id]
            for species_id in sorted(baseline_ids)
        },
        allowed_class_a_keys,
    )
    _assert_equal(
        "evaluation grids outside class A",
        baseline_evaluations_without_class_a,
        candidate_evaluations_without_class_a,
    )

    _assert_equal("t-583 composition receipt", baseline["t583"], candidate["t583"])
    t583 = baseline["t583"]
    if (
        len(t583["status_only_species"]) != 151
        or t583["status_only_ledger_pair_compositions"] != 250
        or t583["existing_executable_species"] != ["H2S"]
        or t583["existing_executable_ledger_pair_compositions"] != 1
        or t583["total_compositions"] != 251
    ):
        raise ProofFailure(f"unexpected t-583 receipt: {t583}")

    baseline_compiled = baseline["compiled_species"]
    candidate_preexisting_compiled = {
        species_id: candidate["compiled_species"][species_id]
        for species_id in sorted(baseline_ids)
    }
    baseline_evaluations = baseline["evaluations"]
    candidate_preexisting_evaluations = {
        species_id: candidate["evaluations"][species_id]
        for species_id in sorted(baseline_ids)
    }
    added_digests = {
        species_id: {
            "compiled_dataclass_sha256": _digest(
                candidate["compiled_species"][species_id]
            ),
            "evaluation_grid_sha256": _digest(candidate["evaluations"][species_id]),
        }
        for species_id in EXPECTED_ADDITIONS
    }

    evidence = {
        "schema_version": 1,
        "proof_id": "t609_cross_revision_additivity_2026-08-11",
        "generated_by": "scripts/prove_t609_cross_revision_additivity.py",
        "result": "pass",
        "method": {
            "baseline_revision": base_commit,
            "bound_fit_evidence_revision": evidence_revision,
            **(
                {"candidate_revision": candidate_commit}
                if candidate_materialization == "revision_archive"
                else {}
            ),
            "baseline_materialization": (
                "immutable_git_export_or_verified_clean_detached_checkout"
            ),
            "isolated_python_imports": True,
            "compiler_common_mode": False,
            "source_activity": 1.0,
            "temperature_positions": [
                "all evaluator interval endpoints (thermo segments or table knots)",
                "each evaluator interval midpoint",
                "valid-range low/mid/high when the family has no breakpoints",
            ],
            "pO2_grid_bar": list(PO2_GRID_BAR),
            "comparison": (
                "exact canonical dataclass values and exception/result values"
            ),
            "float_encoding": "IEEE-754 float.hex",
        },
        "source_digests": {
            "baseline_catalog_sha256": baseline["catalog_sha256"],
            "baseline_compiler_sha256": baseline["compiler_sha256"],
            "candidate_catalog_sha256": candidate["catalog_sha256"],
            "candidate_compiler_sha256": candidate["compiler_sha256"],
        },
        "species_delta": {
            "baseline_compiled_species": baseline["counts"]["compiled_species"],
            "candidate_compiled_species": candidate["counts"]["compiled_species"],
            "additions": additions,
            "removals": removals,
        },
        "preexisting_equivalence": {
            "compiled_species_compared": len(baseline_ids),
            "evaluator_species_compared": baseline["counts"]["evaluator_species"],
            "evaluation_cases_compared": baseline["counts"]["evaluation_cases"],
            "baseline_exceptions": baseline["counts"]["exceptions"],
            "candidate_exceptions": sum(
                case["outcome"]["kind"] == "exception"
                for cases in candidate_preexisting_evaluations.values()
                for case in cases
            ),
            "compiled_dataclasses_exact": True,
            "evaluation_results_and_exceptions_exact": not class_a_cases,
            "baseline_compiled_dataclasses_sha256": _digest(baseline_compiled),
            "candidate_compiled_dataclasses_sha256": _digest(
                candidate_preexisting_compiled
            ),
            "baseline_evaluation_grid_sha256": _digest(baseline_evaluations),
            "candidate_evaluation_grid_sha256": _digest(
                candidate_preexisting_evaluations
            ),
        },
        "t583_coverage": {
            "status_only_distinct_species": len(t583["status_only_species"]),
            "status_only_ledger_pair_compositions": t583[
                "status_only_ledger_pair_compositions"
            ],
            "existing_executable_species": t583["existing_executable_species"],
            "existing_executable_ledger_pair_compositions": t583[
                "existing_executable_ledger_pair_compositions"
            ],
            "total_t583_compositions_covered": t583["total_compositions"],
        },
        "added_species_digests": added_digests,
    }
    if expected_class_a_keys is not None:
        equivalence = evidence["preexisting_equivalence"]
        equivalence.update(
            {
                "evaluation_results_and_exceptions_exact_except_class_a": True,
                "class_a_evaluation_difference_count": len(class_a_cases),
                "class_b_evaluation_difference_count": len(class_b_cases),
                "baseline_evaluation_grid_without_class_a_sha256": _digest(
                    baseline_evaluations_without_class_a
                ),
                "candidate_evaluation_grid_without_class_a_sha256": _digest(
                    candidate_evaluations_without_class_a
                ),
            }
        )
        class_a_cases.sort(key=lambda case: tuple(case["key"]))
        evidence["class_a_evaluation_exceptions"] = {
            "count": len(class_a_cases),
            "keys": [case["key"] for case in class_a_cases],
            "by_species": {
                species_id: sum(case["key"][0] == species_id for case in class_a_cases)
                for species_id in sorted({case["key"][0] for case in class_a_cases})
            },
            "conservative_direction": (
                "Continue the signed local reciprocal-1/T slope from the nearest "
                "supported boundary. Cases may rise or fall; preserving that local "
                "slope avoids imposing an unsupported zero-pressure cliff."
            ),
            "cases": class_a_cases,
        }
    return evidence


def _render_evidence(evidence: Mapping[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(
        dict(evidence),
        sort_keys=False,
        allow_unicode=False,
        default_flow_style=False,
    )


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-root", type=Path, default=ROOT)
    parser.add_argument(
        "--baseline-root",
        type=Path,
        help="optional clean detached checkout of the pinned baseline revision",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--worker-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-catalog", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--worker-fit-evidence", type=Path, help=argparse.SUPPRESS
    )
    args = parser.parse_args()

    if args.worker_root is not None:
        if args.worker_output is None:
            parser.error("--worker-root requires --worker-output")
        snapshot = _build_snapshot(
            args.worker_root, args.worker_catalog, args.worker_fit_evidence
        )
        args.worker_output.write_text(
            _canonical_json(snapshot) + "\n", encoding="utf-8"
        )
        return 0

    evidence = _generate_evidence(
        args.candidate_root,
        args.baseline_root,
        candidate_revision=CANDIDATE_REVISION,
        candidate_materialization="revision_archive",
        evidence_revision=EVIDENCE_REVISION,
    )
    rendered = _render_evidence(evidence)
    if args.check:
        if (
            not args.output.is_file()
            or args.output.read_text(encoding="utf-8") != rendered
        ):
            raise ProofFailure(f"evidence is stale: regenerate {args.output}")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")

    equivalence = evidence["preexisting_equivalence"]
    print(
        "PASS: "
        f"{equivalence['compiled_species_compared']} pre-existing species, "
        f"{equivalence['evaluation_cases_compared']} exact grid cases, "
        f"{evidence['t583_coverage']['total_t583_compositions_covered']} "
        "t-583 compositions covered"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except (ProofFailure, subprocess.CalledProcessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
