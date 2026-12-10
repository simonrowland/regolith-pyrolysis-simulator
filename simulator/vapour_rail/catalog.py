"""Typed compiler for the schema-v2 hot-vapour catalog.

The checked-in YAML is owner-facing and grouped into four readable strata.
This module is the sole place that validates those strata, compiles pressure
evaluators, and projects the temporary schema-v1 view used by legacy consumers
during the U1--U5 shadow period.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import hashlib
import json
import marshal
import math
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import Any

import yaml

from simulator.yaml_cache import load_cached_safe_yaml
from simulator.scalar_boundary import is_declared_real_scalar

from simulator.alpha_kinetics import AlphaSpecError, parse_alpha_contract
from simulator.vapour_rail.activity import (
    ActivityInputDeclaration,
    ActivityVerdictKind,
    BoundDirection,
    CondensedPhaseActivityProvider,
    SourceReactionActivity,
    StandardStateIdentity,
)
from simulator.vapour_rail.batch import FluxActivationContext
from simulator.vapour_rail.channels import (
    CHANNEL_O2,
    LEGACY_FO2_PLANE,
    REACTION_PLANE_TRANSPORT_HEADSPACE,
    CompiledReactionTerm,
    ReactionTermRole,
    ReactionThermoInputs,
    _log_oxygen_ratio,
    channel_log10_contribution,
    validate_physical_pO2_bar,
    compile_o2_channel_term,
    is_dioxygen_formula,
    o2_potential_from_pO2_bar,
)
from engines.antoine import (
    _AntoineCoefficientRefusal,
    _antoine_log10_pressure,
    _read_antoine_coefficients,
)
from simulator.vapour_rail.nasa_cea import (
    Nasa7Segment,
    Nasa9Segment,
    NasaCeaDomainError,
    NasaCeaPolynomial,
    reaction_equilibrium_constant,
)
from simulator.vapour_rail.shomate import (
    ShomateDomainError,
    ShomatePolynomial,
    ShomateSegment,
    coefficients_from_mapping,
)
from simulator.physical_constants import PA_PER_BAR


SCHEMA_VERSION = 2
FOUR_STRATA = (
    "physical_properties",
    "fiat_routing",
    "vaporisation_coefficients",
    "code_metadata",
)
DEFAULT_EXTRAPOLATION_POLICY = "conservative_slope_continuation"
OUT_OF_RANGE_STATUS = "out_of_range_conservative_continuation"
# Runtime thermo evaluator families (VR-4b). Short aliases accepted in YAML.
_THERMO_FAMILY_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "nasa7": "nasa_cea_7",
        "nasa9": "nasa_cea_9",
        "nasa_cea_7": "nasa_cea_7",
        "nasa_cea_9": "nasa_cea_9",
        "shomate": "shomate",
    }
)
RUNTIME_THERMO_EVALUATOR_FAMILIES = frozenset(
    {"nasa_cea_7", "nasa_cea_9", "shomate"}
)
# CEA / JANAF standard-state pressure P° (Pa).
_THERMO_REFERENCE_PRESSURE_PA = PA_PER_BAR
_THERMO_EXTRACT_DIR = (
    Path(__file__).resolve().parents[2] / "data" / "literature" / "extracts"
)
_THERMO_EXTRACT_PARSE_CACHE: dict[
    str, tuple[tuple[int, int, int, int, int], str, Mapping[str, Any]]
] = {}
_THERMO_OBSERVATION_CACHE: dict[
    tuple[str, str], tuple[Mapping[str, Any], Mapping[str, Any]]
] = {}


def _thermo_extract_stat_signature(
    source_id: str, *, field: str
) -> tuple[int, int, int, int, int]:
    extract_path = _THERMO_EXTRACT_DIR / f"{source_id}.yaml"
    try:
        stat = extract_path.stat()
    except OSError as exc:
        raise CatalogCompileError(
            f"{field}: cannot load thermo extract {source_id!r}"
        ) from exc
    return (
        int(stat.st_dev),
        int(stat.st_ino),
        int(stat.st_size),
        int(stat.st_mtime_ns),
        int(stat.st_ctime_ns),
    )


def _load_thermo_extract(source_id: str, *, field: str) -> Mapping[str, Any]:
    """Load one extract with content-digest-checked parse reuse."""

    extract_path = _THERMO_EXTRACT_DIR / f"{source_id}.yaml"
    signature = _thermo_extract_stat_signature(source_id, field=field)
    # A warm catalog compile resolves the same small set of external rows many
    # times. Premise: unchanged inode/size/mtime/ctime means the cached bytes and
    # their SHA-256 still identify the selected evidence. The stat tuple is only
    # a fast invalidation guard; a changed signature re-reads and re-hashes the
    # complete file before reuse. Unit check: metadata values are integer file
    # attributes, never chemistry inputs. Sanity: an atomic replace changes the
    # inode; an in-place edit changes mtime/ctime, so either invalidates reuse.
    cached = _THERMO_EXTRACT_PARSE_CACHE.get(source_id)
    if cached is not None and cached[0] == signature:
        return cached[2]
    try:
        raw = extract_path.read_bytes()
    except OSError as exc:
        raise CatalogCompileError(
            f"{field}: cannot load thermo extract {source_id!r}"
        ) from exc
    digest = hashlib.sha256(raw).hexdigest()
    if cached is not None and cached[1] == digest:
        _THERMO_EXTRACT_PARSE_CACHE[source_id] = (signature, digest, cached[2])
        return cached[2]
    try:
        parsed = load_cached_safe_yaml(
            raw,
            content_sha256=digest,
        )
    except yaml.YAMLError as exc:
        raise CatalogCompileError(
            f"{field}: cannot parse thermo extract {source_id!r}"
        ) from exc
    extract = _mapping(parsed, f"thermo extract {source_id}")
    _THERMO_EXTRACT_PARSE_CACHE[source_id] = (signature, digest, extract)
    return extract


def _thermo_extract_observation(
    ref: Mapping[str, Any], *, field: str
) -> Mapping[str, Any]:
    """Resolve one immutable thermo observation by source and observation id.

    Extract references are deliberately content-addressed by two catalog-native
    identifiers, never by an arbitrary path.  This keeps runtime thermo traceable
    to the evidence store while preventing path traversal or accidental selection
    of a different observation for the same formula.
    """

    if set(ref) != {"source_id", "observation_id"}:
        raise CatalogCompileError(
            f"{field} must contain exactly source_id and observation_id"
        )
    source_id = _required_string(ref.get("source_id"), f"{field}.source_id")
    observation_id = _required_string(
        ref.get("observation_id"), f"{field}.observation_id"
    )
    if re.fullmatch(r"[a-z0-9][a-z0-9-]*", source_id) is None:
        raise CatalogCompileError(f"{field}.source_id is not a safe extract id")
    extract = _load_thermo_extract(source_id, field=field)
    if extract.get("source_id") != source_id:
        raise CatalogCompileError(
            f"{field}: extract source_id mismatch for {source_id!r}"
        )
    observation_cache_key = (source_id, observation_id)
    cached_observation = _THERMO_OBSERVATION_CACHE.get(observation_cache_key)
    if cached_observation is not None and cached_observation[0] is extract:
        return deepcopy(dict(cached_observation[1]))
    species = _mapping(extract.get("species"), f"thermo extract {source_id}.species")
    matches: list[Mapping[str, Any]] = []
    for species_row in species.values():
        if not isinstance(species_row, Mapping):
            continue
        observations = species_row.get("observations")
        if not isinstance(observations, list):
            continue
        matches.extend(
            observation
            for observation in observations
            if isinstance(observation, Mapping)
            and observation.get("observation_id") == observation_id
        )
    if len(matches) != 1:
        raise CatalogCompileError(
            f"{field}: observation {observation_id!r} must resolve exactly once "
            f"in extract {source_id!r}; found {len(matches)}"
        )
    observation = matches[0]
    if observation.get("type") != "gibbs_table":
        raise CatalogCompileError(
            f"{field}: observation {observation_id!r} is not a gibbs_table"
        )
    values = deepcopy(
        dict(_mapping(observation.get("values"), f"{field}.observation.values"))
    )
    phase = _required_string(observation.get("phase"), f"{field}.observation.phase")
    values["standard_state"] = "gas" if phase == "gas" else phase
    _THERMO_OBSERVATION_CACHE[observation_cache_key] = (extract, values)
    return deepcopy(values)


def _resolve_thermo_record(
    record: Mapping[str, Any], *, field: str
) -> Mapping[str, Any]:
    ref = record.get("extract_ref")
    if ref is None:
        return record
    if set(record) != {"extract_ref"}:
        raise CatalogCompileError(f"{field}: extract_ref may not be mixed with inline thermo")
    return _thermo_extract_observation(_mapping(ref, f"{field}.extract_ref"), field=field)


def _thermo_extract_dependencies(payload: Mapping[str, Any]) -> dict[str, Any]:
    """External extract identities that are part of the compiler input."""

    refs_by_source: dict[str, set[str]] = {}
    # Extract-backed records are executable only in this compiler-owned schema
    # path. Walk that path directly instead of recursively visiting the catalog's
    # large prose/acquisition archive on every warm lookup. Premise: the runtime
    # resolver consumes only pressure_models[].species_thermo[*]; therefore this
    # is the complete dependency surface. Unit check: navigation changes no
    # chemistry values. Sanity: every discovered record is still resolved by the
    # same exact source_id+observation_id guard below.
    families = payload.get("families")
    if not isinstance(families, Mapping):
        return {}
    for family_id, family in families.items():
        if not isinstance(family, Mapping):
            continue
        physical = family.get("physical_properties")
        if not isinstance(physical, Mapping):
            continue
        species_rows = physical.get("species")
        if not isinstance(species_rows, Mapping):
            continue
        for species_id, row in species_rows.items():
            if not isinstance(row, Mapping):
                continue
            pressure_models = row.get("pressure_models")
            if not isinstance(pressure_models, list):
                continue
            for model_index, model in enumerate(pressure_models):
                if not isinstance(model, Mapping):
                    continue
                species_thermo = model.get("species_thermo")
                if not isinstance(species_thermo, Mapping):
                    continue
                for formula, record in species_thermo.items():
                    if not isinstance(record, Mapping) or "extract_ref" not in record:
                        continue
                    field = (
                        f"families.{family_id}.physical_properties.species."
                        f"{species_id}.pressure_models[{model_index}]."
                        f"species_thermo[{formula}]"
                    )
                    ref = _mapping(record["extract_ref"], f"{field}.extract_ref")
                    if set(ref) != {"source_id", "observation_id"}:
                        raise CatalogCompileError(
                            f"{field}.extract_ref must contain exactly "
                            "source_id and observation_id"
                        )
                    source_id = _required_string(
                        ref.get("source_id"), f"{field}.extract_ref.source_id"
                    )
                    observation_id = _required_string(
                        ref.get("observation_id"),
                        f"{field}.extract_ref.observation_id",
                    )
                    if re.fullmatch(r"[a-z0-9][a-z0-9-]*", source_id) is None:
                        raise CatalogCompileError(
                            f"{field}.extract_ref.source_id is not a safe extract id"
                        )
                    refs_by_source.setdefault(source_id, set()).add(observation_id)

    dependencies: dict[str, Any] = {}
    for source_id, observation_ids in sorted(refs_by_source.items()):
        _load_thermo_extract(source_id, field=f"thermo dependency {source_id}")
        cached = _THERMO_EXTRACT_PARSE_CACHE.get(source_id)
        if cached is None:
            raise CatalogCompileError(
                f"thermo dependency {source_id!r} did not enter parse cache"
            )
        dependencies[source_id] = {
            "extract_sha256": cached[1],
            "observation_ids": sorted(observation_ids),
        }
    return dependencies


def _strip_phase_suffix(formula: str) -> str:
    """``M(g)`` / ``O2(cr)`` → ``M`` / ``O2``; bare formulas unchanged."""
    return re.sub(r"\([^)]*\)$", "", str(formula).strip())


def _source_reaction_components(
    reaction: object,
) -> tuple[tuple[int, str, Fraction], ...] | None:
    if not isinstance(reaction, Mapping):
        return None
    components: list[tuple[int, str, Fraction]] = []
    for sign, side in ((-1, "reactants"), (1, "products")):
        members = reaction.get(side)
        if members is None:
            members = []
        if not isinstance(members, list):
            return None
        for member in members:
            if not isinstance(member, Mapping):
                return None
            formula = member.get("formula")
            try:
                amount = Fraction(str(member.get("stoichiometry")))
            except (TypeError, ValueError, ZeroDivisionError):
                return None
            if not formula or amount <= 0:
                return None
            components.append((sign, str(formula), amount))
    return tuple(components) or None


def source_reaction_terms(reaction: object) -> dict[str, Fraction] | None:
    """Return the signed bare-formula map for one declared source reaction."""

    components = _source_reaction_components(reaction)
    if components is None:
        return None
    signed: dict[str, Fraction] = {}
    for sign, formula, amount in components:
        key = _strip_phase_suffix(formula)
        signed[key] = signed.get(key, Fraction(0)) + sign * amount
    return {key: value for key, value in signed.items() if value != 0} or None


def _domain_temperature_bounds(
    domain: Mapping[str, Any], *, field: str
) -> tuple[float, float]:
    """Read ``temperature_K: [lo, hi]`` or CEA-ingest ``T_min_K``/``T_max_K``."""
    bounds = domain.get("temperature_K")
    if (
        isinstance(bounds, Sequence)
        and not isinstance(bounds, (str, bytes))
        and len(bounds) == 2
    ):
        low = _finite_positive(bounds[0], f"{field}.temperature_K[0]")
        high = _finite_positive(bounds[1], f"{field}.temperature_K[1]")
    elif "T_min_K" in domain and "T_max_K" in domain:
        low = _finite_positive(domain.get("T_min_K"), f"{field}.T_min_K")
        high = _finite_positive(domain.get("T_max_K"), f"{field}.T_max_K")
    else:
        raise CatalogCompileError(
            f"{field} must provide temperature_K [low, high] or T_min_K/T_max_K"
        )
    if low >= high:
        raise CatalogCompileError(f"{field}: invalid temperature domain")
    return low, high


def _require_poly_covers_domain(
    *,
    species_id: str,
    label: str,
    poly: Any,
    domain_low: float,
    domain_high: float,
) -> None:
    """Compile-time: model domain must sit inside every polynomial segment cover."""
    t_min = float(getattr(poly, "T_min_K"))
    t_max = float(getattr(poly, "T_max_K"))
    if t_min > domain_low + 1.0e-12 or t_max < domain_high - 1.0e-12:
        raise CatalogCompileError(
            f"{species_id}: thermo polynomial {label!r} covers "
            f"[{t_min}, {t_max}] K but model valid_domain is "
            f"[{domain_low}, {domain_high}] K — polynomial must cover the "
            "full declared model domain"
        )
# Two distinct memo layers — do not collapse into one (different consumers):
# 1. _COMPILE_CACHE (VR-6 / cache-identity hygiene): content-digest memo of the
#    compile-input vector → compiled catalog. Capability probes and full
#    request-rule compiles share this.
# 2. _legacy_view_cache (VR-7 / P1-1): content-digest memo of the schema-v1
#    projection dict. Condensation must receive an already-projected view at
#    the owner boundary; re-digesting the full production payload per species
#    reintroduces the ~151 ms warm-loop class.
#
# Explicit identity key choice (AGENTS.md cache doctrine — minimal vector-in /
# vector-out, NO accreted key dimensions):
#   Key = SHA-256 of the injective canonical encoding of the full input vector
#   that determines the catalog:
#     - payload content (always)
#     - emit_u0_request_rules (always)
#     - effective u0_manifest content ONLY when emit_u0_request_rules is true
#       (resolved via load_u0_manifest() when the caller passed None — the
#       default-manifest surface that rule emission actually reads)
#     - bound_effective_fits when the caller passed that sequence (evidenced
#       laws this request may reuse). Never a digest of a catalog file the
#       request did not carry.
#   When emission is disabled, manifest is excluded (not an output determinant).
#   When bound_effective_fits is omitted, it is excluded.
# Why content digest rather than object-id / strong-ref pins alone:
#   - Object id is incidental, not an identity contract (Codex P3-2 / NV-1 class:
#     recycled id(u0_manifest) or id(payload) can silently hit a stale entry).
#   - Digesting content both *names* the input and *detects mutation* (Kimi P3-1):
#     in-place edits change the digest → miss → recompile / raise; a mutated
#     input cannot silently serve a prior catalog. No caller-trust convention.
# Forbidden in this key (doctrine): code_version, engine fingerprints, provider
# identities, policy/bounds digests, schema epochs as separate dimensions — if a
# dimension changes the output it must already be inside the payload/manifest
# vector, not bolted on beside it.
#
# Perf (warm path): content digest is the identity contract. Serializing the
# full production payload to canonical JSON on every lookup is the rejected
# ~3 ms/hit class. Default compile calls first compare a type-faithful binary
# snapshot and reuse the canonical key only when it is unchanged. A precomputed
# ``content_key`` seeds that verified hint but never bypasses the snapshot
# check. Per-species consumers project schema-v2 → legacy once at model init so
# the hot loop never re-enters digest+lookup. Already-projected schema-v1 views
# return without deepcopy (shared read-only contract — same as the v2 memo's
# shared dict).
_COMPILE_CACHE_MAX = 8
# key: content-digest identity of the compile-input vector; value: catalog
_COMPILE_CACHE: dict[str, "VapourRailCatalog"] = {}
_COMPILE_CACHE_ORDER: list[str] = []
# Same-owner warm-path accelerator. The semantic cache key remains the
# canonical SHA-256 below; this bounded hint only avoids recomputing it when a
# type-faithful serialization of the current input vector is byte-identical to
# the last validated vector for that payload object. Retaining the owner object
# prevents id reuse, and a changed fingerprint always falls back to the digest.
_COMPILE_IDENTITY_HINTS: OrderedDict[
    tuple[int, bool], tuple[Mapping[str, Any], bytes, str]
] = OrderedDict()
# Same-owner fast hit after both the owner tree and external extract stat
# signatures match. This avoids rebuilding the external dependency vector on
# every warm lookup while preserving in-place mutation and file-change misses.
_COMPILE_FAST_HINTS: OrderedDict[
    tuple[int, bool],
    tuple[
        Mapping[str, Any],
        bytes,
        tuple[str, ...],
        tuple[tuple[str, tuple[int, int, int, int, int]], ...],
        str,
    ],
] = OrderedDict()
# key: content-digest of payload; value: schema-v1 projection dict
_legacy_view_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
_CATALOG_COMPILE_CACHE_MAX = _COMPILE_CACHE_MAX  # shared LRU bound for legacy helpers


def _canonical_jsonable(value: Any) -> Any:
    """Type-faithful JSON-ready form for content digests (sorted, nested).

    Mapping keys must be strings. Only JSON-scalar leaves are accepted
    (str / int / float / bool / None). Non-string keys and unsupported
    leaves raise — never collapse types via ``str()`` (that admitted
    ``\"1\"`` vs ``1`` and ``date`` vs ISO-string collisions). Every accepted
    value carries a category tag, including list versus tuple, so inputs that
    validation distinguishes cannot share a canonical form.
    """

    if isinstance(value, Mapping):
        items: dict[str, Any] = {}
        for key in value:
            if not isinstance(key, str):
                raise CatalogCompileError(
                    "compile-input digest requires string mapping keys "
                    f"(got {type(key).__name__}: {key!r})"
                )
            items[key] = _canonical_jsonable(value[key])
        return ["mapping", {k: items[k] for k in sorted(items)}]
    if isinstance(value, list):
        return ["list", [_canonical_jsonable(item) for item in value]]
    if isinstance(value, tuple):
        return ["tuple", [_canonical_jsonable(item) for item in value]]
    # bool is a subclass of int — must precede the int branch.
    if isinstance(value, bool):
        return ["bool", value]
    if value is None:
        return ["none", None]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, int) and not isinstance(value, bool):
        return ["int", value]
    if isinstance(value, float):
        # Reject NaN/Inf so digests stay deterministic and JSON-safe.
        if not math.isfinite(value):
            raise CatalogCompileError(
                "compile-input digest requires finite floats "
                f"(got {value!r})"
            )
        return ["float", value]
    raise CatalogCompileError(
        "compile-input digest rejects non-JSON leaf "
        f"{type(value).__name__}: {value!r}"
    )


def _content_digest(value: Any) -> str:
    """SHA-256 of injective canonical JSON — content identity for memos."""

    blob = json.dumps(
        _canonical_jsonable(value),
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _resolve_effective_u0_manifest(
    u0_manifest: Mapping[str, Any] | None,
    *,
    emit_u0_request_rules: bool,
) -> Mapping[str, Any] | None:
    """Manifest content that rule emission will actually read.

    When emission is disabled the manifest is not an output determinant —
    return None so it is excluded from the identity vector (minimal key).
    When emission is enabled and the caller passed None, resolve the default
    fixture via ``load_u0_manifest()`` so the digest covers the effective
    input (not the absent ``None`` token).
    """

    if not emit_u0_request_rules:
        return None
    if u0_manifest is not None:
        if not isinstance(u0_manifest, Mapping):
            raise CatalogCompileError(
                "u0_manifest must be a mapping when provided"
            )
        return u0_manifest
    from simulator.vapour_rail.u0_manifest import load_u0_manifest

    return load_u0_manifest()


def _compile_input_identity(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    u0_manifest: Mapping[str, Any] | None,
    bound_effective_fits: tuple[tuple[object, ...], ...] | None = None,
) -> str:
    """Explicit identity of one compile-input vector (content digest).

    Digests the *effective* input: payload + emit flag + manifest content
    actually used by rule emission (default fixture when emit and
    ``u0_manifest is None``) + ``bound_effective_fits`` when the caller
    supplied that sequence. Manifest is omitted when emission is disabled.
    The fit sequence is omitted when the caller did not pass it.
    Always walks current content (oracle for mutation / equal-content tests).
    """

    effective_manifest = _resolve_effective_u0_manifest(
        u0_manifest, emit_u0_request_rules=emit_u0_request_rules
    )
    input_vector = _compile_input_vector(
        payload,
        emit_u0_request_rules=emit_u0_request_rules,
        effective_u0_manifest=effective_manifest,
        bound_effective_fits=bound_effective_fits,
    )
    content_key = _content_digest(input_vector)
    fingerprint = _compile_input_fingerprint(input_vector)
    if fingerprint is not None:
        _remember_compile_identity_hint(
            payload,
            emit_u0_request_rules=emit_u0_request_rules,
            fingerprint=fingerprint,
            content_key=content_key,
        )
    return content_key


def _compile_input_vector(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    effective_u0_manifest: Mapping[str, Any] | None,
    bound_effective_fits: tuple[tuple[object, ...], ...] | None = None,
) -> dict[str, Any]:
    """Minimal vector that determines compiled catalog output."""

    vector: dict[str, Any] = {
        "payload": payload,
        "emit_u0_request_rules": bool(emit_u0_request_rules),
    }
    if bound_effective_fits:
        vector["bound_effective_fits"] = bound_effective_fits
    # Extract-backed thermo changes compiled pressure output even when the owner
    # catalog payload is unchanged. Include selected observation ids plus the
    # containing extract digest: premise output=f(payload, selected rows), and a
    # whole-file digest is the cheap fail-closed identity for those rows. Sanity:
    # editing a referenced NASA segment invalidates the compile cache; editing an
    # unrelated row in that same source may conservatively invalidate too, but can
    # never serve stale chemistry.
    thermo_dependencies = _thermo_extract_dependencies(payload)
    if thermo_dependencies:
        vector["thermo_extract_observations"] = thermo_dependencies
    if bool(emit_u0_request_rules):
        vector["u0_manifest"] = effective_u0_manifest
    return vector


def _compile_identity_with_hint(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    input_vector: Mapping[str, Any],
) -> str:
    """Return canonical identity, reusing it only after an exact warm check.

    ``marshal`` is used only as an in-process, type-tagged equality snapshot;
    it never becomes cache identity or persisted data. Unsupported containers
    skip the hint. Any changed bytes recompute the canonical content digest,
    preserving equal-content sharing and mutation misses.
    """

    fingerprint = _compile_input_fingerprint(input_vector)

    locator = (id(payload), bool(emit_u0_request_rules))
    hint = _COMPILE_IDENTITY_HINTS.get(locator)
    if (
        fingerprint is not None
        and hint is not None
        and hint[0] is payload
        and hint[1] == fingerprint
    ):
        _COMPILE_IDENTITY_HINTS.move_to_end(locator)
        return hint[2]

    content_key = _content_digest(input_vector)
    if fingerprint is not None:
        _remember_compile_identity_hint(
            payload,
            emit_u0_request_rules=emit_u0_request_rules,
            fingerprint=fingerprint,
            content_key=content_key,
        )
    return content_key


def _compile_input_fingerprint(input_vector: Mapping[str, Any]) -> bytes | None:
    try:
        # Version 2 encodes the supported value tree with concrete container
        # and scalar tags but without the reference/interning optimizations in
        # newer marshal formats. That keeps equal snapshots stable when compile
        # validation interns strings as an implementation detail.
        return marshal.dumps(input_vector, 2)
    except (TypeError, ValueError, OverflowError):
        return None


def _remember_compile_identity_hint(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    fingerprint: bytes,
    content_key: str,
) -> None:
    locator = (id(payload), bool(emit_u0_request_rules))
    _COMPILE_IDENTITY_HINTS[locator] = (payload, fingerprint, content_key)
    _COMPILE_IDENTITY_HINTS.move_to_end(locator)
    while len(_COMPILE_IDENTITY_HINTS) > _COMPILE_CACHE_MAX:
        _COMPILE_IDENTITY_HINTS.popitem(last=False)


def _cache_put(
    cache: OrderedDict[str, Any],
    payload: Any,
    value: Any,
    *,
    content_key: str | None = None,
    maxsize: int = _CATALOG_COMPILE_CACHE_MAX,
) -> None:
    key = content_key if content_key is not None else _content_digest(payload)
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def _cache_get(
    cache: OrderedDict[str, Any],
    payload: Any,
    *,
    content_key: str | None = None,
) -> Any | None:
    # Prefer a precomputed content_key from the owner boundary (no re-walk).
    # Otherwise digest current content so in-place mutation misses.
    key = content_key if content_key is not None else _content_digest(payload)
    if key not in cache:
        return None
    cache.move_to_end(key)
    return cache[key]


def clear_vapor_pressure_view_caches() -> None:
    """Drop compile + legacy-view memos (tests that mutate payloads in place)."""

    clear_vapour_rail_compile_cache()
    _legacy_view_cache.clear()


# Charge / state aliases that must fold before ledger or cache payloads (VR-7 / REV5).
# Keys are accepted input spellings; values are canonical species catalog IDs.
# Only attested spellings with existing catalog targets are mapped — unmapped
# inputs pass through via canonicalize_charge_alias (P2-1).
CHARGE_ALIAS_CANONICAL: Mapping[str, str] = MappingProxyType(
    {
        "ClO4": "ClO4",
        "ClO4-": "ClO4",
        "ClO4_minus": "ClO4",
        "ClO4_anion": "ClO4",
        "perchlorate": "ClO4",
        # Attested trace-table / feedstock spellings for ClO4 only (NO3/SO4/CO3
        # catalog rows do not exist yet; do not invent canonical keys).
    }
)


def canonicalize_charge_alias(species_id: str) -> str:
    """Fold charge/state spellings to the canonical catalog species id.

    Bare chemical IDs pass through unchanged. Unknown aliases also pass through
    so callers can layer collision-gas canonicalization separately.
    """
    raw = str(species_id).strip()
    if not raw:
        raise ValueError("species_id is required")
    return CHARGE_ALIAS_CANONICAL.get(raw, raw)


_LEGACY_CONDENSATION_REFERENCE_ORDER = (
    "Fe", "SiO", "Mg", "Na", "K", "Ca", "Mn", "Cr", "CrO2", "NaCl", "KCl"
)
_LEGACY_FIELD_ORDER: Mapping[str, tuple[str, ...]] = {
    "Na": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "residual_dex", "confidence_tier",
        "gamma_domain_K", "gamma_authority", "coherent_pair", "shadow_bracket",
        "pseudo_antoine_status", "backsolve", "reaction",
        "pure_component_saturation", "oxide_activity_exponent", "pO2_exponent",
        "pO2_reference_bar", "evaporation_alpha", "antoine",
        "valid_range_K", "boiling_point_C", "condensation_T_C_at_1mbar", "notes",
    ),
    "K": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "residual_dex", "confidence_tier", "gamma_domain_K",
        "gamma_authority", "reaction", "pure_component_antoine",
        "evaporation_alpha", "oxide_activity_exponent", "pO2_exponent",
        "pO2_reference_bar", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes",
    ),
    "Mg": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "extrapolation_policy",
        "total_source_certified_range_K", "source", "pure_component_antoine",
        "reconstructed_vapor_pressure_segment", "evaporation_alpha",
        "boiling_point_C", "condensation_T_C_at_1mbar", "notes",
        "gas_rail_standard_reaction",
    ),
    "Fe": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "pseudo_antoine_status", "residual_dex",
        "confidence_tier", "backsolve", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes",
    ),
    "Ca": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes", "gas_rail_standard_reaction",
    ),
    "Al": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes", "liquid_oxide_standard_reaction",
    ),
    "Si": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "consumer_status", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes",
    ),
    "Ti": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes", "liquid_oxide_standard_reaction",
    ),
    "Cr": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes", "liquid_oxide_standard_reaction",
    ),
    "Mn": (
        "formula", "molar_mass_g_mol", "electrons_per_atom", "parent_oxide",
        "fit_target", "authority_class", "source", "pure_component_antoine",
        "evaporation_alpha", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "notes", "liquid_oxide_standard_reaction",
    ),
    "SiO": (
        "formula", "molar_mass_g_mol", "parent_oxide", "fit_target",
        "authority_class", "confidence_tier", "reaction", "stoich_oxide_per_vapor",
        "stoich_O2_per_vapor", "evaporation_alpha", "antoine", "valid_range_K",
        "condensation_T_C", "condensation_product",
        "condensation_products_mol_per_mol_vapor", "suppression_equation",
        "pO2_reference_bar", "suppression_factor_at_1mbar_O2", "notes",
    ),
    "CrO2": (
        "formula", "molar_mass_g_mol", "parent_oxide", "fit_target",
        "authority_class", "reaction", "stoich_oxide_per_vapor",
        "stoich_O2_per_vapor", "evaporation_alpha_policy", "antoine",
        "oxide_activity_exponent", "pO2_exponent", "pO2_reference_bar",
        "residual_dex", "valid_range_K", "vaporock_janaf0_shomate", "source",
        "condensation_T_C", "condensation_setpoint_C", "condensation_product",
        "condensation_products_mol_per_mol_vapor", "condensation_product_accounts",
        "notes",
    ),
    "NaCl": (
        "formula", "molar_mass_g_mol", "fit_target", "carrier_is_own_vapor",
        "pure_component_antoine", "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "evaporation_alpha", "notes",
    ),
    "KCl": (
        "formula", "molar_mass_g_mol", "fit_target", "carrier_is_own_vapor",
        "source_drift_dex", "source_drift_note", "pure_component_antoine",
        "antoine", "valid_range_K", "boiling_point_C",
        "condensation_T_C_at_1mbar", "evaporation_alpha", "notes",
    ),
    "NaF": (
        "formula", "molar_mass_g_mol", "fit_target", "carrier_is_own_vapor",
        "confidence", "interval_required", "certified_point", "valid_range_K",
        "boiling_point_C", "condensation_T_C_at_1mbar", "notes",
    ),
}


class CatalogCompileError(ValueError):
    """Typed refusal raised by this module's compile and evaluate paths.

    Compile paths in this file raise it when schema-v2 data is malformed or
    would require inference. ``CompiledPressureEvaluator.evaluate()`` also
    raises it for inputs that path already intercepts (non-finite/non-positive
    temperature, missing or non-positive activity, and pO2 values this
    method wraps). Other vapour-rail modules may still raise their own types
    on paths this file does not wrap; catching only ``CatalogCompileError``
    is not a complete boundary around every helper this module calls.
    """


class HotTrainInapplicable(CatalogCompileError):
    """A sound compiled row that declares itself off the hot-train surface."""

    def __init__(self, species_id: str, detail: str) -> None:
        from simulator.vapour_rail.request import REFUSAL_INAPPLICABLE_PREDICATE

        self.species_id = str(species_id)
        self.refusal_code = REFUSAL_INAPPLICABLE_PREDICATE
        self.refusal_detail = str(detail)
        super().__init__(f"{species_id}: {self.refusal_code} ({detail})")


class PressureObservable(str, Enum):
    EQUILIBRIUM_PARTIAL_PRESSURE = "equilibrium_partial_pressure"
    PURE_COMPONENT_SATURATION_PRESSURE = "pure_component_saturation_pressure"
    TOTAL_MIXTURE_PRESSURE = "total_mixture_pressure"
    ASSOCIATION_PARTIAL_PRESSURE = "association_partial_pressure"


class ValidationStatus(str, Enum):
    PENDING = "pending_validation"
    VALIDATED = "validated"


class PressureModelAvailability(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE_PENDING_ACQUISITION = "unavailable_pending_acquisition"


@dataclass(frozen=True)
class PressureEvaluation:
    pressure_pa: float
    pressure_observable: PressureObservable
    validation_status: ValidationStatus
    out_of_range: bool = False
    status: str | None = None
    acquisition_flag: str | None = None


@dataclass(frozen=True)
class _ReferencePressureModel:
    evaluator_family: str
    coefficients: Mapping[str, Any]
    points: tuple[tuple[float, float], ...]
    # Thermo-backed pressure (VR-4b nasa7/nasa9/shomate). Optional callables
    # avoid freezing large polynomial trees into every Antoine row.
    thermo_log10_pressure: Any | None = None
    # Composite carriers (base reaction × gas-exchange) evaluate the physical
    # composite at the actual T when OOR (b-145). Non-composite families take
    # the family-keyed physical continuation in CompiledPressureEvaluator
    # (t-538): direct van 't Hoff when C=0 / thermo-in-domain, else 1/T
    # tangent from the domain edge. No species-name branches (ADR-001).
    physical_composite_ood: bool = False

    def log10_pressure(self, temperature_K: float) -> float:
        if self.evaluator_family == "antoine":
            try:
                A = float(self.coefficients["A"])
                B = float(self.coefficients["B"])
                C = float(self.coefficients["C"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise CatalogCompileError(
                    "Antoine reference model requires numeric A, B, and C"
                ) from exc
            if temperature_K + C <= 0.0:
                raise CatalogCompileError(
                    "Antoine reference model has non-positive denominator"
                )
            return _antoine_log10_pressure(A, B, C, temperature_K)

        if self.evaluator_family == "tabulated_equilibrium":
            return _interpolate_log_pressure(self.points, temperature_K)

        if self.evaluator_family in RUNTIME_THERMO_EVALUATOR_FAMILIES:
            if self.thermo_log10_pressure is None:
                raise CatalogCompileError(
                    f"thermo family {self.evaluator_family!r} missing compiled "
                    "pressure dispatch"
                )
            return float(self.thermo_log10_pressure(temperature_K))

        raise CatalogCompileError(
            f"unsupported reference pressure evaluator {self.evaluator_family!r}"
        )


def realize_log10_pressure_pa(log10_pressure: float) -> tuple[float, str | None]:
    """Map ``log10(P/Pa)`` onto a finite positive pressure.

    Representable powers are bit-for-bit ``10**log10_pressure``. A log
    below ``log10`` of the minimum positive float returns that minimum
    and ``numerical_underflow_floor``: activity depletion can drive a
    trace carrier under the IEEE range, and substituting 0 would be a
    silent zero (d-367). A log above ``log10`` of the largest finite
    float, and the endpoint equal to that logarithm, return that
    ceiling and ``numerical_overflow_ceiling``. ``10**`` of the endpoint
    raises ``OverflowError``: ``log10`` rounds the ceiling above every
    finite power of ten, and the strict ``>`` comparison is false for
    the logarithm of itself. That overflow is the ceiling, not an abort
    (d-367). The adjacent float toward zero is the power
    1.7976931348620926e+308 Pa with no flag. A non-finite power that is
    neither clamp is returned unchanged; the caller refuses it. Units
    remain Pa. The Langmuir surface laws call this same function. Their
    overflow disposition is a typed refusal rather than the ceiling.
    """

    minimum_positive_pa = math.nextafter(0.0, math.inf)
    maximum_finite_pa = math.nextafter(sys.float_info.max, 0.0)
    # Premise: P = 10**log10(P) Pa. Compare the log to the endpoint logs
    # so a representable power is never replaced. Sanity: log10 = -302.5
    # is 3.162277660168379e-303 Pa, above the ~5e-324 Pa minimum, and is
    # returned unchanged. log10 = -330 is the minimum, flagged.
    # log10(maximum_finite_pa) is not strictly above itself, but 10** of
    # that rounded log overflows. The adjacent log toward zero does not:
    # 10**nextafter(endpoint, 0) = 1.7976931348620926e+308 Pa.
    if log10_pressure < math.log10(minimum_positive_pa):
        return minimum_positive_pa, "numerical_underflow_floor"
    if log10_pressure > math.log10(maximum_finite_pa):
        return maximum_finite_pa, "numerical_overflow_ceiling"
    try:
        pressure = 10.0**log10_pressure
    except OverflowError:
        return maximum_finite_pa, "numerical_overflow_ceiling"
    return pressure, None


def _thermo_domain_extension_notice(
    error: Exception, evaluator_band: tuple[float, float]
) -> dict[str, Any]:
    reason = str(error)
    return {
        "reason": reason,
        "authority_level": "extrapolated",
        "certified_band": {
            "temperature_K": [float(evaluator_band[0]), float(evaluator_band[1])]
        },
        "continuation": "reciprocal_T_tangent",
    }


def _is_continuation_only_notice(notice: Mapping[str, Any]) -> bool:
    return bool(notice) and set(notice) == {"continuation"}


def _primary_temperature_notice(
    notice: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    """Select a real continuation notice, excluding its method-only marker."""

    if not notice or _is_continuation_only_notice(notice):
        return None
    return dict(notice)


def _complete_temperature_notice(
    notice: dict[str, Any],
    *,
    temperature_K: float,
    valid_range_K: Sequence[float],
    reason: str,
) -> None:
    notice.setdefault("temperature_K", float(temperature_K))
    notice.setdefault("valid_range_K", [
        float(valid_range_K[0]),
        float(valid_range_K[1]),
    ])
    notice.setdefault("authority_level", "extrapolated")
    notice.setdefault(
        "certified_band",
        {
            "temperature_K": [
                float(valid_range_K[0]),
                float(valid_range_K[1]),
            ]
        },
    )
    notice.setdefault("reason", reason)


@dataclass(frozen=True)
class CompiledPressureEvaluator:
    """One immutable pressure path shared by evaporation and condensation.

    t-571 Phase 1: the O2 chemical-potential channel is first citizen.  Scalar
    ``pO2_exponent`` / ``pO2_reference_bar`` remain as the compatibility view
    of the compiled O2 :class:`CompiledReactionTerm`; evaluation through
    either the legacy kwargs or :class:`ReactionThermoInputs` is bit-identical
    for every existing catalog row.
    """

    species_id: str
    evaluator_family: str
    pressure_observable: PressureObservable
    species_basis: str
    valid_temperature_K: tuple[float, float]
    validation_status: ValidationStatus
    reference_model: _ReferencePressureModel
    extrapolation_policy: str
    out_of_range_status: str
    acquisition_flag: str
    activity_exponent: float = 0.0
    pO2_exponent: float = 0.0
    pO2_reference_bar: float = 1.0
    oxygen_fugacity_channel: str | None = None
    reaction_terms: tuple[CompiledReactionTerm, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "reaction_terms", tuple(self.reaction_terms))

    @property
    def o2_channel_term(self) -> CompiledReactionTerm | None:
        for term in self.reaction_terms:
            if (
                term.role is ReactionTermRole.EXCHANGE_CHANNEL
                and term.input_id == CHANNEL_O2
            ):
                return term
        return None

    def evaluate(
        self,
        temperature_K: float,
        *,
        source_activity: float | None = None,
        pO2_bar: float | None = None,
        reaction_inputs: ReactionThermoInputs | None = None,
    ) -> PressureEvaluation:
        temperature_K = _finite_positive(temperature_K, "temperature_K")
        low, high = self.valid_temperature_K
        out_of_range = temperature_K < low or temperature_K > high

        temperature_notice: dict[str, Any] = {}
        if out_of_range:
            if self.extrapolation_policy != DEFAULT_EXTRAPOLATION_POLICY:
                raise CatalogCompileError(
                    f"{self.species_id}: unsupported extrapolation policy "
                    f"{self.extrapolation_policy!r}"
                )
            # Anti-cliff: continuous non-zero at the domain edge (no silent
            # zero). Consumers may compute with this continuation but must
            # preserve its extrapolated, non-certifying status. Continuation
            # value is physical (family-keyed van 't Hoff / 1/T tangent /
            # composite thermo) — never attenuated linear-T slope invention
            # (b-145 composites; t-538 all non-composite families).
            log10_reference = self._out_of_domain_log10_continuation(
                temperature_K, temperature_notice=temperature_notice,
            )
            primary_temperature_notice = _primary_temperature_notice(
                temperature_notice
            )
            _complete_temperature_notice(
                temperature_notice,
                temperature_K=temperature_K,
                valid_range_K=self.valid_temperature_K,
                reason=self.out_of_range_status,
            )
        else:
            log10_reference = self.reference_model.log10_pressure(temperature_K)
            primary_temperature_notice = None

        log10_pressure = log10_reference
        if self.activity_exponent:
            if reaction_inputs is not None and reaction_inputs.activities:
                # First coercible mapping value in insertion order. This method
                # does not match keys to a compiled activity component, and it
                # does not read reaction_inputs.reaction_id or state_fingerprint.
                activity_value = None
                for _component_id, activity_obj in reaction_inputs.activities.items():
                    if hasattr(activity_obj, "as_pressure_activity"):
                        activity_value = activity_obj.as_pressure_activity()
                    elif is_declared_real_scalar(activity_obj) and isinstance(
                        activity_obj,
                        (int, float),
                    ):
                        activity_value = float(activity_obj)
                    if activity_value is not None:
                        break
                if activity_value is None and source_activity is not None:
                    activity_value = source_activity
                if activity_value is None:
                    raise CatalogCompileError(
                        f"{self.species_id}: activity-dependent evaluator requires "
                        "explicit source_activity; implicit a=1 is forbidden"
                    )
                activity = _finite_positive(activity_value, "source_activity")
            else:
                if source_activity is None:
                    raise CatalogCompileError(
                        f"{self.species_id}: activity-dependent evaluator requires "
                        "explicit source_activity; implicit a=1 is forbidden"
                    )
                activity = _finite_positive(source_activity, "source_activity")
            log10_pressure += self.activity_exponent * math.log10(activity)

        # O2 / exchange-channel terms (t-571). Within the stated evaluator band,
        # bit-identical with the pre-t-571 scalar path for every row. Both the
        # legacy pO2_bar kwargs and the typed ReactionThermoInputs path reduce
        # to e · log10(p / p_ref) via channel_log10_contribution +
        # the legacy_scalar_adapter.
        o2_term = self.o2_channel_term
        needs_o2 = abs(self.pO2_exponent) > 0.0 or o2_term is not None
        o2_potential = None
        pO2_bar_raw = pO2_bar
        if needs_o2:
            plane = (
                LEGACY_FO2_PLANE.get(self.oxygen_fugacity_channel or "")
                or REACTION_PLANE_TRANSPORT_HEADSPACE
            )
            o2_potential = None
            if reaction_inputs is not None and CHANNEL_O2 in reaction_inputs.channels:
                o2_potential = reaction_inputs.channels[CHANNEL_O2]
            elif pO2_bar is not None:
                try:
                    o2_potential = o2_potential_from_pO2_bar(
                        pO2_bar=pO2_bar,
                        temperature_K=temperature_K,
                        reaction_plane=plane,
                        pO2_reference_bar=self.pO2_reference_bar,
                    )
                except (TypeError, ValueError) as exc:
                    if isinstance(exc, CatalogCompileError):
                        raise
                    raise CatalogCompileError(
                        f"{self.species_id}: {exc}"
                    ) from exc
            else:
                raise CatalogCompileError(
                    f"{self.species_id}: oxygen-dependent evaluator requires "
                    f"explicit {self.oxygen_fugacity_channel or 'pO2'} input"
                )

            term = o2_term
            if term is None:
                # Invert e = -nu_O2 / nu_g with nu_g = 1 → nu_O2 = -e.
                term = compile_o2_channel_term(
                    signed_nu_o2=-float(self.pO2_exponent),
                    target_nu=1.0,
                    reaction_plane=plane,
                    pO2_reference_bar=self.pO2_reference_bar,
                )
            try:
                log10_pressure += channel_log10_contribution(
                    term,
                    o2_potential,
                    legacy_pO2_reference_bar=self.pO2_reference_bar,
                )
            except ValueError as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: O2 channel evaluation failed: {exc}"
                ) from exc

            for extra in self.reaction_terms:
                if extra.role is not ReactionTermRole.EXCHANGE_CHANNEL:
                    continue
                if extra.input_id == CHANNEL_O2:
                    continue
                if (
                    reaction_inputs is None
                    or extra.input_id not in reaction_inputs.channels
                ):
                    raise CatalogCompileError(
                        f"{self.species_id}: missing channel input "
                        f"{extra.input_id} (Phase 1: only O2 is owned)"
                    )
                pot = reaction_inputs.channels[extra.input_id]
                try:
                    log10_pressure += channel_log10_contribution(extra, pot)
                except ValueError as exc:
                    raise CatalogCompileError(
                        f"{self.species_id}: channel {extra.input_id} "
                        f"evaluation failed: {exc}"
                    ) from exc

        # Endpoint policy lives in realize_log10_pressure_pa. Out-of-range
        # thermo status still wins over the numerical continuation flag.
        pressure_pa, numerical_status = realize_log10_pressure_pa(log10_pressure)
        numerical_underflow = numerical_status == "numerical_underflow_floor"
        numerical_overflow = numerical_status == "numerical_overflow_ceiling"
        if not math.isfinite(pressure_pa) or pressure_pa <= 0.0:
            raise CatalogCompileError(
                f"{self.species_id}: evaluator produced invalid pressure"
            )
        evaluation = PressureEvaluation(
            pressure_pa=pressure_pa,
            pressure_observable=self.pressure_observable,
            validation_status=self.validation_status,
            out_of_range=out_of_range,
            status=(
                self.out_of_range_status
                if out_of_range
                else "numerical_underflow_floor"
                if numerical_underflow
                else "numerical_overflow_ceiling"
                if numerical_overflow
                else None
            ),
            acquisition_flag=(
                self.acquisition_flag
                if out_of_range
                else (
                    f"pressure_below_float_range:{self.species_id}"
                    if numerical_underflow
                    else f"pressure_above_float_range:{self.species_id}"
                    if numerical_overflow
                    else None
                )
            ),
        )
        # Non-field attributes so t-622 dataclass canonicalization is unchanged.
        # Keep the established primary extrapolation notice and expose every
        # distinct notice in the plural attribute for downstream publication.
        from simulator.vapour_rail.instrumentation import (
            explicit_singular_notice,
            notice_attribute,
            public_carrier_notices,
        )
        from simulator.vapour_rail.run_disclosure import register_executed_law

        receipt = (
            o2_potential.observation_or_setpoint_receipt
            if o2_potential is not None
            else None
        )
        receipt_notices = (
            public_carrier_notices(receipt)
            if isinstance(receipt, Mapping)
            else {}
        )
        o2_notice = explicit_singular_notice(
            receipt,
            "extrapolation_notice",
        )
        floor_notice = None
        if not o2_notice and not primary_temperature_notice:
            floor_notice = _pO2_floor_inversion_notice(
                species_id=self.species_id,
                pressure_pa=pressure_pa,
                pO2_exponent=self.pO2_exponent,
                pO2_bar_used=_evaluation_pO2_bar_used(
                    o2_potential=o2_potential,
                    pO2_bar=pO2_bar_raw,
                ),
                was_clamped=False,
            )
        primary_notice = (
            o2_notice or primary_temperature_notice or floor_notice
        )

        # Preserve the evaluator's green scalar precedence while the plural
        # collection carries every distinct source and evaluator notice.
        extrapolation_items: list[Mapping[str, Any]] = []
        if primary_notice:
            extrapolation_items.append(primary_notice)
        if temperature_notice:
            # Keep the internal continuation method marker on the evaluator
            # for the numeric proof; public carrier selection filters a
            # marker-only mapping as non-notice metadata.
            extrapolation_items.append(temperature_notice)
        extrapolation_items.extend(
            receipt_notices.get("extrapolation_notice") or ()
        )
        self_notices = public_carrier_notices(self)
        extrapolation_items.extend(
            self_notices.get("extrapolation_notice") or ()
        )
        if floor_notice:
            extrapolation_items.append(floor_notice)
        distinct_extrapolation = notice_attribute(extrapolation_items)
        if isinstance(distinct_extrapolation, Mapping):
            extrapolation_items = [dict(distinct_extrapolation)]
        elif isinstance(distinct_extrapolation, list):
            extrapolation_items = distinct_extrapolation
        else:
            extrapolation_items = []
        object.__setattr__(
            evaluation,
            "extrapolation_notice",
            primary_notice,
        )
        object.__setattr__(evaluation, "extrapolation_notices", extrapolation_items)
        # Receipt notices and evaluator notices share a key. Assigning the
        # evaluator last used to drop a distinct notice on the oxygen receipt.
        # Merge every other notice key from both carriers as well.
        merged_notices: dict[str, list[Mapping[str, Any]]] = {}
        for notice_source in (receipt_notices, self_notices):
            for notice_key, items in notice_source.items():
                if notice_key == "extrapolation_notice":
                    continue
                merged_notices.setdefault(notice_key, []).extend(items)
        for notice_key, items in merged_notices.items():
            object.__setattr__(evaluation, notice_key, notice_attribute(items))
        # Single registration site. A diagnostic admission registers from the
        # evaluator notice. An out-of-band continuation with no diagnostic
        # notice registers from this evaluation's out_of_range state, with
        # authority extrapolated and the certified band. One call, so one
        # execution is not counted twice.
        register_executed_law(self, evaluation)
        return evaluation

    def evaluate_typed_shadow(
        self,
        temperature_K: float,
        *,
        activity: SourceReactionActivity,
        pO2_bar: float | None,
        expected_component_id: str,
        expected_standard_state: StandardStateIdentity,
        expected_state_fingerprint: str,
    ) -> Mapping[str, Any]:
        """Evaluate the t-568 typed activity term in ln space, diagnostics only."""

        if activity.component_id != expected_component_id:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "component_mismatch",
                    "detail": "typed shadow component does not match declaration",
                }
            )
        if activity.standard_state != expected_standard_state:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "standard_state_mismatch",
                    "detail": "typed shadow standard state does not match declaration",
                }
            )
        if activity.target_standard_state != expected_standard_state:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "target_standard_state_mismatch",
                    "detail": (
                        "typed shadow target standard state does not match "
                        "declaration"
                    ),
                }
            )
        if activity.authority:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "shadow_authority_violation",
                    "detail": "diagnostic typed shadow cannot claim behavior authority",
                }
            )
        if activity.state_fingerprint != expected_state_fingerprint:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "state_fingerprint_mismatch",
                    "detail": "typed shadow state fingerprint does not match batch",
                }
            )
        if activity.verdict is ActivityVerdictKind.REFUSAL:
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": (
                        activity.refusal_code.value
                        if activity.refusal_code is not None
                        else "activity_refusal"
                    ),
                    "detail": activity.detail,
                }
            )
        if activity.zero_because is not None:
            return MappingProxyType(
                {
                    "status": "proven_zero",
                    "ln_pressure_ratio": None,
                    "zero_because": activity.zero_because,
                    "flux_disposition": "shadow_zero_no_behavior_authority",
                }
            )
        if activity.ln_value is None or not math.isfinite(activity.ln_value):
            return MappingProxyType(
                {
                    "status": "refused",
                    "refusal_code": "missing_ln_activity",
                    "detail": "typed finite activity requires canonical ln_value",
                }
            )

        temperature = _finite_positive(temperature_K, "temperature_K")
        low, high = self.valid_temperature_K
        out_of_range = temperature < low or temperature > high
        temperature_notice: dict[str, Any] = {}
        reference_log10 = (
            self._out_of_domain_log10_continuation(
                temperature, temperature_notice=temperature_notice,
            )
            if out_of_range
            else self.reference_model.log10_pressure(temperature)
        )
        primary_temperature_notice = (
            _primary_temperature_notice(temperature_notice)
            if out_of_range
            else None
        )
        if out_of_range:
            _complete_temperature_notice(
                temperature_notice,
                temperature_K=temperature,
                valid_range_K=self.valid_temperature_K,
                reason=self.out_of_range_status,
            )
        reference_ln = float(reference_log10) * math.log(10.0)
        activity_term_ln = self.activity_exponent * float(activity.ln_value)
        oxygen_term_ln = 0.0
        oxygen_raw: float | None = None
        oxygen: float | None = None
        if self.pO2_exponent:
            if pO2_bar is None:
                return MappingProxyType(
                    {
                        "status": "refused",
                        "refusal_code": "missing_oxygen_fugacity",
                        "detail": "typed pressure shadow requires explicit pO2",
                    }
                )
            oxygen_raw = _finite_positive(pO2_bar, "pO2_bar")
            o2_potential = o2_potential_from_pO2_bar(
                pO2_bar=oxygen_raw,
                temperature_K=temperature,
                reaction_plane=(
                    LEGACY_FO2_PLANE.get(self.oxygen_fugacity_channel or "")
                    or REACTION_PLANE_TRANSPORT_HEADSPACE
                ),
                pO2_reference_bar=self.pO2_reference_bar,
            )
            oxygen = o2_potential.legacy_pO2_bar
            oxygen_term_ln = self.pO2_exponent * _log_oxygen_ratio(
                oxygen, self.pO2_reference_bar
            )
        ln_pressure = reference_ln + activity_term_ln + oxygen_term_ln

        band = activity.ln_band
        if band is None:
            pressure_band = None
        elif band[0] is None or band[1] is None:
            pressure_band = (None, None)
        else:
            scaled = (
                self.activity_exponent * float(band[0]),
                self.activity_exponent * float(band[1]),
            )
            pressure_band = (min(scaled), max(scaled))
        payload: dict[str, Any] = {
            "status": "shadow_only_no_behavior_authority",
            "ln_pressure_Pa": ln_pressure,
            "ln_pressure_band_offsets": pressure_band,
            "reference_term_ln": reference_ln,
            "activity_term_ln": activity_term_ln,
            "oxygen_term_ln": oxygen_term_ln,
            "out_of_range": out_of_range,
            "activity_random_variable_key": activity.random_variable_key,
            "activity_model_row_id": activity.model_row_id,
            "activity_verdict": activity.verdict.value,
            "flux_disposition": "instrumented_not_selected",
        }
        from simulator.vapour_rail.instrumentation import (
            apply_public_carrier_notices,
            public_carrier_notices,
        )

        # Shadow has no behavior authority and is not a second registration
        # site. Keep green's selected notice and typed list shape.
        receipt_notices = {}
        receipt_extrapolation_notice = None
        has_oxygen_evaluation = bool(
            self.pO2_exponent and math.isfinite(ln_pressure)
        )
        if has_oxygen_evaluation:
            pressure_pa = math.exp(float(ln_pressure))
            receipt = o2_potential.observation_or_setpoint_receipt
            receipt_notices = (
                public_carrier_notices(receipt)
                if isinstance(receipt, Mapping)
                else {}
            )
            receipt_extrapolation_notice = (
                receipt.get("extrapolation_notice")
                if isinstance(receipt, Mapping)
                else None
            )
        floor_notice = None
        if has_oxygen_evaluation:
            floor_notice = _pO2_floor_inversion_notice(
                species_id=self.species_id,
                pressure_pa=pressure_pa,
                pO2_exponent=self.pO2_exponent,
                pO2_bar_used=oxygen,
                was_clamped=False,
            )
        if out_of_range:
            # Preserve the completed continuation disclosure separately;
            # the shadow's extrapolation_notice remains green's one selected
            # primary below.
            payload["temperature_notice"] = dict(temperature_notice)
        # The reciprocal-tangent marker describes the continuation method;
        # by itself it is not a temperature notice in green's shadow path.
        primary_notice = receipt_extrapolation_notice
        if not primary_notice:
            primary_notice = primary_temperature_notice or floor_notice
        self_notices = public_carrier_notices(self)
        if isinstance(primary_notice, Mapping):
            payload["extrapolation_notice"] = [dict(primary_notice)]
        elif primary_notice:
            payload["extrapolation_notice"] = [
                dict(item) for item in primary_notice
            ]

        for carrier_notices in (receipt_notices, self_notices):
            other_notices = {
                key: list(items)
                for key, items in carrier_notices.items()
                if key != "extrapolation_notice"
            }
            if other_notices:
                apply_public_carrier_notices(payload, other_notices)
        return MappingProxyType(payload)

    def _out_of_domain_log10_continuation(
        self, temperature_K: float, *, temperature_notice: dict[str, Any] | None = None,
    ) -> float:
        """Continuous out-of-domain estimate (anti-cliff; not claim authority).

        Owner-ratified anti-cliff policy: never drop to silent zero at the
        fit-domain edge (that would invent a volatility cliff). The returned
        number is the best available *physical* continuation, not certifying
        evidence. Status remains OOR/status-bearing regardless of branch.

        Family-keyed physical mechanism (ADR-001 — no species-name branches;
        b-145 composites + t-538 non-composites):

        1. **Physical composite** (``physical_composite_ood``): evaluate the
           compiled composite at the requested T. Constituent polynomial
           families and domains are row-specific (not a single CEA window).

        2. **Direct van 't Hoff** (Antoine / standard_reaction_term ref with
           C = 0; pure thermo families while polys are in-domain): the
           reference model *is* Clausius–Clapeyron linear-in-1/T (or the
           thermo surface itself). Evaluate at the actual T — no invented
           slope change.

        3. **1/T continuation from the domain edge** (Antoine C ≠ 0 uses the
           analytic tangent of A−B/(T+C); tabulated_equilibrium uses a 1/T
           chord through the two edge cells; thermo when polys themselves
           are OOR uses a finite-difference 1/T slope). Replaces the prior
           attenuated linear-T slope that invented multi-dex low-T pressure.
        """
        if self.reference_model.physical_composite_ood:
            # Compose the landed exchange and base-pressure models while their
            # constituents accept T. Both scalar and typed consumers share the
            # fallback and its original constituent-domain reason here.
            try:
                return float(self.reference_model.log10_pressure(temperature_K))
            except (NasaCeaDomainError, ShomateDomainError) as exc:
                if temperature_notice is not None:
                    temperature_notice.update(
                        _thermo_domain_extension_notice(
                            exc, self.valid_temperature_K
                        )
                    )
                return self._reciprocal_T_tangent_log10(temperature_K)

        mode = self._physical_oor_continuation_mode()
        if mode == "direct":
            return float(self.reference_model.log10_pressure(temperature_K))

        if mode == "direct_with_tangent_fallback":
            # Pure thermo rows (nasa_cea_*/shomate, non-composite): the
            # polynomial surface is the physical pressure. Prefer it when the
            # polys themselves accept T; fall back to 1/T tangent when the
            # thermo domain is also exceeded (e.g. CEA P-family floor 699 K).
            try:
                return float(self.reference_model.log10_pressure(temperature_K))
            except (NasaCeaDomainError, ShomateDomainError, CatalogCompileError) as exc:
                if temperature_notice is not None and isinstance(
                    exc, (NasaCeaDomainError, ShomateDomainError)
                ):
                    temperature_notice.update(
                        _thermo_domain_extension_notice(
                            exc, self.valid_temperature_K
                        )
                    )
                return self._reciprocal_T_tangent_log10(temperature_K)

        # mode == "reciprocal_T_tangent"
        if temperature_notice is not None:
            temperature_notice["continuation"] = "reciprocal_T_tangent"
        return self._reciprocal_T_tangent_log10(temperature_K)

    def _physical_oor_continuation_mode(self) -> str:
        """Pick the physical OOR mode from evaluator / reference family only.

        Returns one of ``\"direct\"``, ``\"direct_with_tangent_fallback\"``,
        ``\"reciprocal_T_tangent\"``. Keyed by family structure (ADR-001) —
        never by species id.
        """
        fam = self.evaluator_family
        ref = self.reference_model

        if fam in RUNTIME_THERMO_EVALUATOR_FAMILIES:
            return "direct_with_tangent_fallback"

        # Antoine pressure rows, and standard_reaction_term rows whose
        # reference_pressure_model is Antoine: C=0 is exact van 't Hoff
        # (Ellingham ΔG linear-in-T ⇒ log10 P = A − B/T). C ≠ 0 is an
        # empirical in-domain fit — continue with the 1/T tangent of that
        # fit rather than evaluating the C-curved form outside its window.
        if ref.evaluator_family == "antoine":
            try:
                C = float(ref.coefficients["C"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine OOR continuation requires "
                    "numeric C"
                ) from exc
            if abs(C) <= 1.0e-12:
                return "direct"
            return "reciprocal_T_tangent"

        if (
            fam == "tabulated_equilibrium"
            or ref.evaluator_family == "tabulated_equilibrium"
        ):
            return "reciprocal_T_tangent"

        # Unknown / future families: still physical 1/T, never attenuated
        # linear-T slope invention.
        return "reciprocal_T_tangent"

    def _reciprocal_T_tangent_log10(self, temperature_K: float) -> float:
        """Continue log10 P as linear in 1/T from the supported domain edge.

        Premise (Clausius–Clapeyron / van 't Hoff): near a local temperature
        where reaction ΔH is slowly varying,
            d(ln P) / d(1/T) = −ΔH/R ≈ const,
        so log10 P is locally linear in 1/T. Algebra: let L(T)=log10 P(T),
        Tb the nearer domain edge, and
            s = dL/d(1/T)|_Tb = (dL/dT)|_Tb · (−Tb²).
        Then
            L(T) = L(Tb) + s · (1/T − 1/Tb).
        For Antoine A−B/(T+C) the analytic derivative of that form is used:
            dL/dT = B/(T+C)² ⇒ s = −B · Tb² / (Tb+C)².
        For tabulated_equilibrium the two edge cells are refit as a chord
        linear in 1/T (constant-ΔH through those two points). That chord is
        not the tangent of the in-domain interpolant: in-domain
        ``_interpolate_log_pressure`` is linear in T, so the value is
        continuous at Tb while dL/dT generally is not. Derivation of the
        high-boundary slope ratio: in-domain
            dL/dT = (L1−L0)/(T1−T0);
        OOR chord
            L(T)=L0+(L1−L0)·(1/T−1/T0)/(1/T1−1/T0)
        has
            dL/dT|_T1 = (L1−L0)·(T0/T1)/(T1−T0),
        so (dL/dT)_OOR / (dL/dT)_in = T0/T1. At a low boundary the ratio is
        T1/T0. Units: L is log10(Pa); s has units log10(Pa)·K; 1/T is K⁻¹;
        T0/T1 is dimensionless. Sanity: T0=1000 K, T1=2000 K → ratio 1/2;
        at T=Tb, L matches the in-domain edge (no cliff); for pure van 't
        Hoff (C=0) L=A−B/T the Antoine tangent *is* that function.
        """
        low, high = self.valid_temperature_K
        boundary = low if temperature_K < low else high
        if not (math.isfinite(temperature_K) and temperature_K > 0.0):
            raise CatalogCompileError(
                f"{self.species_id}: OOR 1/T continuation requires T > 0 K"
            )
        if not (math.isfinite(boundary) and boundary > 0.0):
            raise CatalogCompileError(
                f"{self.species_id}: OOR 1/T continuation requires boundary > 0 K"
            )

        ref = self.reference_model

        if ref.physical_composite_ood:
            # The fit edge is inside every constituent's contiguous cover
            # (checked at compile time). Bracket the actual support edge
            # between that accepted T and the rejected request. Stop at
            # adjacent floats so the join is the last supported temperature,
            # not an arbitrary tolerance or the unrelated catalog fit edge.
            rejected = temperature_K
            while True:
                probe = boundary + (rejected - boundary) * 0.5
                if probe == boundary or probe == rejected:
                    break
                try:
                    ref.log10_pressure(probe)
                except (NasaCeaDomainError, ShomateDomainError):
                    rejected = probe
                else:
                    boundary = probe

        if ref.evaluator_family == "antoine":
            try:
                A = float(ref.coefficients["A"])
                B = float(ref.coefficients["B"])
                C = float(ref.coefficients["C"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine 1/T continuation requires "
                    "numeric A, B, C"
                ) from exc
            denom = boundary + C
            if denom <= 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: Antoine 1/T continuation has "
                    "non-positive denominator at boundary"
                )
            boundary_log = _antoine_log10_pressure(A, B, C, boundary)
            # s = dL/d(1/T) = −B · Tb² / (Tb+C)²
            s = -B * (boundary * boundary) / (denom * denom)
            return boundary_log + s * (1.0 / temperature_K - 1.0 / boundary)

        if ref.evaluator_family == "tabulated_equilibrium":
            points = ref.points
            if len(points) < 2:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated 1/T continuation needs "
                    "≥2 points"
                )
            if temperature_K < low:
                left, right = points[0], points[1]
            else:
                left, right = points[-2], points[-1]
            t0, p0 = float(left[0]), float(left[1])
            t1, p1 = float(right[0]), float(right[1])
            if min(t0, t1, p0, p1) <= 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated edge cells must be positive"
                )
            inv0 = 1.0 / t0
            inv1 = 1.0 / t1
            d_inv = inv1 - inv0
            if d_inv == 0.0:
                raise CatalogCompileError(
                    f"{self.species_id}: tabulated edge cells share 1/T"
                )
            log0 = math.log10(p0)
            log1 = math.log10(p1)
            # Linear-in-1/T through the two edge cells; evaluate at T.
            # This is a 1/T chord, not the tangent of the in-domain linear-T
            # interpolant (see _reciprocal_T_tangent_log10).
            return log0 + (log1 - log0) * ((1.0 / temperature_K) - inv0) / d_inv

        # General / thermo fallback: finite-difference dL/dT just inside the
        # domain, convert to dL/d(1/T), continue. Prefer analytic when the
        # reference surface is smooth.
        span = max(high - low, 1.0)
        step = min(max(span * 1.0e-4, 1.0e-3), 1.0)
        inside = boundary + step if temperature_K < low else boundary - step
        if inside <= 0.0:
            inside = boundary + step  # force positive probe
        boundary_log = float(ref.log10_pressure(boundary))
        inside_log = float(ref.log10_pressure(inside))
        dL_dT = (boundary_log - inside_log) / (boundary - inside)
        # s = dL/d(1/T) = dL/dT · dT/d(1/T) = dL/dT · (−T²)
        s = dL_dT * (-(boundary * boundary))
        return boundary_log + s * (1.0 / temperature_K - 1.0 / boundary)

    # Compat alias — older tests/callers may still import the private name.
    _conservative_log10_continuation = _out_of_domain_log10_continuation


@dataclass(frozen=True)
class CompiledFiatRouting:
    process_or_terminal_destination: str
    engineering_capture_policy: str
    plant_bin: str | None
    products_and_coproducts: tuple[Any, ...]
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class CompiledVaporisationCoefficients:
    extrapolation_policy: str
    out_of_range_status: str
    acquisition_flag: str
    evaporation_alpha: Mapping[str, Any]
    alpha_domain_and_uncertainty: Mapping[str, Any]


@dataclass(frozen=True)
class CompiledCodeMetadata:
    formula_id: str
    source_account: str
    request_rule: str
    solve_group_id: str
    canonical_aliases: tuple[str, ...]
    compatibility_projection: str
    hot_train_applicability: str
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class CompiledSpecies:
    species_id: str
    family_id: str
    formula: str
    validation_status: ValidationStatus
    evaluator: CompiledPressureEvaluator | None
    pressure_observable: PressureObservable
    valid_temperature_K: tuple[float, float]
    fiat_routing: CompiledFiatRouting
    vaporisation_coefficients: CompiledVaporisationCoefficients
    code_metadata: CompiledCodeMetadata
    validation_anchor_refs: tuple[str, ...] = ()
    source_reaction_id: str | None = None
    source_reaction_activity: ActivityInputDeclaration | None = None


class VapourRailCatalog:
    """Compiled schema-v2 catalog plus its temporary legacy projection."""

    def __init__(
        self,
        *,
        species: Mapping[str, CompiledSpecies],
        legacy_projection: Mapping[str, Any],
        request_rules: tuple[Any, ...] = (),
        catalog_payload: Mapping[str, Any] | None = None,
    ) -> None:
        self._species = MappingProxyType(dict(species))
        self._legacy_projection = deepcopy(dict(legacy_projection))
        self._request_rules = tuple(request_rules)
        self._catalog_payload = (
            deepcopy(dict(catalog_payload)) if catalog_payload is not None else None
        )

    @property
    def species(self) -> Mapping[str, CompiledSpecies]:
        return self._species

    @property
    def request_rules(self) -> tuple[Any, ...]:
        """Compiler-emitted request rules (U0 V + eligible C edges + catalog)."""

        return self._request_rules

    def evaluator_for(self, species_id: str) -> CompiledPressureEvaluator:
        """Return consumer-agnostic pressure math for a compiled row.

        Hot-train production code must use ``evaluator_for_hot_train`` or
        ``assert_hot_train_applicable``; the artifact guard enforces this.
        """

        try:
            evaluator = self._species[species_id].evaluator
        except KeyError as exc:
            raise CatalogCompileError(f"unknown vapour species {species_id!r}") from exc
        if evaluator is None:
            raise CatalogCompileError(
                f"{species_id}: pressure evaluator unavailable pending acquisition"
            )
        return evaluator

    def assert_hot_train_applicable(
        self,
        species_id: str,
        *,
        process_phase: str | None = None,
        stage: str | None = None,
    ) -> None:
        """Raise when a compiled row declares itself off the hot train.

        Applicability is a relation between a row and this consumer. An absent
        row has made no declaration, so its existing evaluator refusal remains
        authoritative.
        """

        from simulator.vapour_rail.request import applicability_verdict

        compiled = self._species.get(species_id)
        if compiled is None:
            return
        active, detail = applicability_verdict(
            compiled.code_metadata.hot_train_applicability,
            process_phase=process_phase,
            stage=stage,
        )
        if not active:
            raise HotTrainInapplicable(species_id, detail)

    def evaluator_for_hot_train(
        self,
        species_id: str,
        *,
        process_phase: str | None = None,
        stage: str | None = None,
    ) -> CompiledPressureEvaluator:
        """Return pressure math after enforcing declared hot-train intent."""

        evaluator = self.evaluator_for(species_id)
        self.assert_hot_train_applicable(
            species_id,
            process_phase=process_phase,
            stage=stage,
        )
        return evaluator

    def legacy_view(self) -> dict[str, Any]:
        return deepcopy(self._legacy_projection)

    def resolve_source_reaction_activity(self, *args: Any, **kwargs: Any):
        """Delegate to :class:`CondensedPhaseActivityProvider` (DESIGN-REV5 §9.1).

        Kept on the catalog so runtime callers have one named seam. Diagnostic
        only: does not write the catalog, ledger, or promote authority.
        """

        from simulator.vapour_rail.activity import CondensedPhaseActivityProvider

        provider = kwargs.pop("provider", None) or CondensedPhaseActivityProvider(
            kwargs.pop("phase_endmember_map", None)
        )
        return provider.resolve_source_reaction_activity(*args, **kwargs)

    def validation_may_certify(self, species_id: str) -> bool:
        """Pending-validation rows never certify (progressive ladder ceiling)."""

        from simulator.vapour_rail.activity import validation_row_may_certify

        try:
            status = self._species[species_id].validation_status.value
        except KeyError as exc:
            raise CatalogCompileError(f"unknown vapour species {species_id!r}") from exc
        return validation_row_may_certify(validation_status=status)

    def build_request(
        self,
        ledger_snapshot: Mapping[str, Any] | Any,
        state: Any | None = None,
        *,
        caller_species_filter: Sequence[str] | None = None,
    ) -> frozenset[str]:
        """Manifest + inventory request set only (DESIGN-REV5 §1.2).

        ``state`` is accepted for API symmetry with resolve_batch but is not
        an input to the request projection.
        """

        del state  # request keys derive only from manifest + ledger inventory
        from simulator.vapour_rail.request import build_request

        return build_request(
            self._request_rules,
            ledger_snapshot,
            caller_species_filter=caller_species_filter,
        )

    def resolve_batch(
        self,
        ledger_snapshot: Mapping[str, Any] | Any,
        state: Any | None = None,
        *,
        provider_candidates_by_species: Mapping[str, Sequence[Any]] | None = None,
        activity_provider: CondensedPhaseActivityProvider | None = None,
        caller_species_filter: Sequence[str] | None = None,
        flux_activation_context: FluxActivationContext,
    ) -> Any:
        """Request → refusal closure → solve bundles → exact-key VapourBatch."""

        from simulator.vapour_rail.request import (
            VapourResolveState,
            resolve_vapour_batch,
        )

        resolve_state: VapourResolveState | None
        if state is None:
            resolve_state = None
        elif isinstance(state, VapourResolveState):
            resolve_state = state
        elif isinstance(state, Mapping):
            if "selected_runtime_pressures_Pa" in state:
                raise ValueError(
                    "selected_runtime_pressures_Pa is not catalog resolve state; "
                    "pre-RG values cross only the typed flux seam"
                )
            resolve_state = VapourResolveState(
                temperature_K=state.get("temperature_K"),
                process_phase=state.get("process_phase"),
                stage=state.get("stage"),
                total_pressure_Pa=state.get("total_pressure_Pa"),
                fO2_bar=state.get("fO2_bar"),
                source_reaction_activities=(
                    state.get("source_reaction_activities") or {}
                ),
                source_reaction_activity_provider=state.get(
                    "source_reaction_activity_provider"
                ),
                source_reaction_activity_evidence_refs=(
                    state.get("source_reaction_activity_evidence_refs") or {}
                ),
                source_reaction_activity_standard_states=(
                    state.get("source_reaction_activity_standard_states") or {}
                ),
                source_reaction_activity_provenance=(
                    state.get("source_reaction_activity_provenance") or {}
                ),
                source_reaction_activity_results=(
                    state.get("source_reaction_activity_results") or {}
                ),
                source_reaction_fO2_bar=state.get("source_reaction_fO2_bar"),
                source_reaction_fO2_log10=state.get(
                    "source_reaction_fO2_log10"
                ),
                source_reaction_activity_pressure_bar=state.get(
                    "source_reaction_activity_pressure_bar"
                ),
                source_reaction_redox_model_id=state.get(
                    "source_reaction_redox_model_id"
                ),
                source_reaction_composition_wt_pct=(
                    state.get("source_reaction_composition_wt_pct") or {}
                ),
                melt_activity_shadow_state_fingerprint=state.get(
                    "melt_activity_shadow_state_fingerprint"
                ),
                melt_activity_shadow_inventory_digest=state.get(
                    "melt_activity_shadow_inventory_digest"
                ),
                melt_activity_shadow_enabled=state.get(
                    "melt_activity_shadow_enabled", False
                ),
                imcc_activity_shadow_enabled=state.get(
                    "imcc_activity_shadow_enabled", False
                ),
                melt_activity_engine_inputs=(
                    state.get("melt_activity_engine_inputs") or {}
                ),
                liquid_feo_domain=state.get("liquid_feo_domain"),
                extras={
                    key: value
                    for key, value in state.items()
                    if key
                    not in {
                        "temperature_K",
                        "process_phase",
                        "stage",
                        "total_pressure_Pa",
                        "fO2_bar",
                        "source_reaction_activities",
                        "source_reaction_activity_provider",
                        "source_reaction_activity_evidence_refs",
                        "source_reaction_activity_standard_states",
                        "source_reaction_activity_provenance",
                        "source_reaction_activity_results",
                        "source_reaction_fO2_bar",
                        "source_reaction_fO2_log10",
                        "source_reaction_activity_pressure_bar",
                        "source_reaction_redox_model_id",
                        "source_reaction_composition_wt_pct",
                        "melt_activity_shadow_state_fingerprint",
                        "melt_activity_shadow_inventory_digest",
                        "melt_activity_shadow_enabled",
                        "imcc_activity_shadow_enabled",
                        "melt_activity_engine_inputs",
                        "liquid_feo_domain",
                    }
                },
            )
        else:
            resolve_state = VapourResolveState(
                temperature_K=getattr(state, "temperature_K", None),
                process_phase=getattr(state, "process_phase", None),
                stage=getattr(state, "stage", None),
            )

        return resolve_vapour_batch(
            rules=self._request_rules,
            ledger_snapshot=ledger_snapshot,
            state=resolve_state,
            provider_candidates_by_species=provider_candidates_by_species,
            activity_provider=activity_provider,
            catalog_species=self._species,
            caller_species_filter=caller_species_filter,
            flux_activation_context=flux_activation_context,
        )


class VaporPressureCompatibilityView(dict[str, Any]):
    """Legacy mapping facade retaining its authoritative schema-v2 payload."""

    def __init__(
        self,
        legacy_projection: Mapping[str, Any],
        catalog_payload: Mapping[str, Any],
    ) -> None:
        super().__init__(deepcopy(dict(legacy_projection)))
        self.catalog_payload = deepcopy(dict(catalog_payload))


def clear_vapour_rail_compile_cache() -> None:
    """Drop the process-wide catalog compile memo (tests / hot-reload)."""

    _COMPILE_CACHE.clear()
    _COMPILE_CACHE_ORDER.clear()
    _COMPILE_IDENTITY_HINTS.clear()
    _COMPILE_FAST_HINTS.clear()


def _compile_owner_fingerprint(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    effective_u0_manifest: Mapping[str, Any] | None,
    bound_effective_fits: tuple[tuple[object, ...], ...] | None = None,
) -> bytes | None:
    vector: dict[str, Any] = {
        "payload": payload,
        "emit_u0_request_rules": bool(emit_u0_request_rules),
    }
    if emit_u0_request_rules:
        vector["u0_manifest"] = effective_u0_manifest
    if bound_effective_fits:
        vector["bound_effective_fits"] = bound_effective_fits
    return _compile_input_fingerprint(vector)


def _thermo_source_signatures(
    source_ids: tuple[str, ...],
) -> tuple[tuple[str, tuple[int, int, int, int, int]], ...]:
    return tuple(
        (
            source_id,
            _thermo_extract_stat_signature(
                source_id, field=f"thermo dependency {source_id}"
            ),
        )
        for source_id in source_ids
    )


def _remember_compile_fast_hint(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool,
    owner_fingerprint: bytes | None,
    input_vector: Mapping[str, Any],
    content_key: str,
) -> None:
    if owner_fingerprint is None:
        return
    raw_dependencies = input_vector.get("thermo_extract_observations")
    source_ids = tuple(sorted(raw_dependencies)) if isinstance(raw_dependencies, Mapping) else ()
    signatures = _thermo_source_signatures(source_ids)
    locator = (id(payload), bool(emit_u0_request_rules))
    _COMPILE_FAST_HINTS[locator] = (
        payload,
        owner_fingerprint,
        source_ids,
        signatures,
        content_key,
    )
    _COMPILE_FAST_HINTS.move_to_end(locator)
    while len(_COMPILE_FAST_HINTS) > _COMPILE_CACHE_MAX:
        _COMPILE_FAST_HINTS.popitem(last=False)


def compiled_catalog_for(
    payload: Mapping[str, Any],
    *,
    emit_u0_request_rules: bool = False,
    u0_manifest: Mapping[str, Any] | None = None,
    content_key: str | None = None,
    bound_effective_fits: Sequence[tuple[object, ...]] | None = None,
) -> "VapourRailCatalog":
    """Return a cached compile of ``payload`` (hot capability-probe entrypoint).

    Defaults ``emit_u0_request_rules=False`` because Antoine / Psat probes only
    need evaluators. Full request-rule emission stays default-on at
    :func:`compile_vapour_rail_catalog` for core / VR-6 surfaces; that path is
    also cached and the U0 manifest parse is process-memoized, so default-on
    remains cheap after first warm.

    ``content_key``, when provided, is the precomputed
    :func:`_compile_input_identity` (or equivalent) from the owner boundary.
    It seeds the verified identity hint; current input still must match before
    the key can hit, so stale keys fail closed after mutation.
    """

    return compile_vapour_rail_catalog(
        payload,
        u0_manifest=u0_manifest,
        emit_u0_request_rules=emit_u0_request_rules,
        content_key=content_key,
        bound_effective_fits=bound_effective_fits,
    )


def compile_vapour_rail_catalog(
    payload: Mapping[str, Any],
    *,
    u0_manifest: Mapping[str, Any] | None = None,
    emit_u0_request_rules: bool = True,
    content_key: str | None = None,
    bound_effective_fits: Sequence[tuple[object, ...]] | None = None,
) -> VapourRailCatalog:
    """Validate and compile one schema-v2 YAML payload.

    When ``emit_u0_request_rules`` is true (default), the compiler also emits
    one request rule per executable U0 ``V`` row and eligible ``C`` edge so a
    physically eligible manifest species cannot be unrequested by construction.

    ``bound_effective_fits`` is the only way a row without its own provenance
    can reuse an evidenced Antoine law. Pass the tuple from
    :func:`bound_effective_fit_evidence`. Compile does not open a catalog
    file. Omitting the argument refuses that reuse on both cold and warm
    lookups, because the fit sequence is part of the cache identity.

    Results are memoized by an explicit content-digest identity of the full
    *effective* compile-input vector (payload + emit flag + effective
    u0_manifest content when emission is on + bound fits when passed) — not
    by object ``id()``. Same content reuses the catalog; in-place mutation
    changes the verified snapshot and canonical digest, forcing recompile
    (or raise), so a mutated input cannot silently serve a stale entry. Pass
    ``content_key`` from the owner boundary to seed the verified snapshot
    hint and skip canonical re-digesting on repeated lookups. The U0 manifest
    YAML load is separately memoized in ``load_u0_manifest``.
    """

    if not isinstance(payload, Mapping):
        raise CatalogCompileError("vapour catalog root must be a mapping")
    if u0_manifest is not None and not isinstance(u0_manifest, Mapping):
        raise CatalogCompileError("u0_manifest must be a mapping when provided")
    fit_records = _normalize_bound_effective_fits(bound_effective_fits)

    # Resolve effective manifest before keying so default-on emission digests
    # the fixture content rule emission will read (not a bare None token).
    effective_manifest = _resolve_effective_u0_manifest(
        u0_manifest, emit_u0_request_rules=emit_u0_request_rules
    )
    owner_fingerprint = _compile_owner_fingerprint(
        payload,
        emit_u0_request_rules=emit_u0_request_rules,
        effective_u0_manifest=effective_manifest,
        bound_effective_fits=fit_records,
    )
    locator = (id(payload), bool(emit_u0_request_rules))
    fast_hint = _COMPILE_FAST_HINTS.get(locator)
    if (
        owner_fingerprint is not None
        and fast_hint is not None
        and fast_hint[0] is payload
        and fast_hint[1] == owner_fingerprint
        and fast_hint[3] == _thermo_source_signatures(fast_hint[2])
    ):
        fast_key = fast_hint[4]
        if content_key is not None and content_key != fast_key:
            raise CatalogCompileError(
                "content_key does not match the current compile-input identity"
            )
        cached = _COMPILE_CACHE.get(fast_key)
        if cached is not None:
            _COMPILE_FAST_HINTS.move_to_end(locator)
            return cached
    # Build identity from the exact manifest object emission will consume.
    # The same-owner hint is only a verified accelerator; object id never enters
    # the semantic cache key and changed content always re-digests.
    input_vector = _compile_input_vector(
        payload,
        emit_u0_request_rules=emit_u0_request_rules,
        effective_u0_manifest=effective_manifest,
        bound_effective_fits=fit_records,
    )
    # Digest refuses non-finite floats generically. Defer that refusal so
    # schema/field validation can name the bad field first; after a successful
    # compile we still re-raise the digest error so non-finite input is never
    # digested or cached (fail-closed on both paths).
    deferred_digest_error: CatalogCompileError | None = None
    cache_key: str | None = None
    try:
        cache_key = _compile_identity_with_hint(
            payload,
            emit_u0_request_rules=emit_u0_request_rules,
            input_vector=input_vector,
        )
    except CatalogCompileError as exc:
        if "compile-input digest requires finite floats" not in str(exc):
            raise
        deferred_digest_error = exc
    else:
        if content_key is not None and content_key != cache_key:
            raise CatalogCompileError(
                "content_key does not match the current compile-input identity"
            )
        cached = _COMPILE_CACHE.get(cache_key)
        if cached is not None:
            _remember_compile_fast_hint(
                payload,
                emit_u0_request_rules=emit_u0_request_rules,
                owner_fingerprint=owner_fingerprint,
                input_vector=input_vector,
                content_key=cache_key,
            )
            return cached
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise CatalogCompileError("vapour catalog schema_version must be 2")
    families = _mapping(payload.get("families"), "families")
    if not families:
        raise CatalogCompileError("vapour catalog must declare at least one family")

    species_rows_by_id: dict[str, Mapping[str, Any]] = {}
    species_source_account_by_id: dict[str, str] = {}
    for source_family_id, source_family_value in families.items():
        source_family = _mapping(source_family_value, f"families.{source_family_id}")
        source_physical = _mapping(
            source_family.get("physical_properties"),
            f"{source_family_id}.physical_properties",
        )
        source_rows = _mapping(
            source_physical.get("species"),
            f"{source_family_id}.physical_properties.species",
        )
        source_code = source_family.get("code_metadata")
        source_account = ""
        if isinstance(source_code, Mapping) and isinstance(
            source_code.get("source_account"), str
        ):
            source_account = source_code["source_account"].strip()
        for source_species_id, source_row in source_rows.items():
            source_species_key = str(source_species_id)
            species_rows_by_id[source_species_key] = _mapping(
                source_row, f"{source_family_id}.{source_species_id}"
            )
            species_source_account_by_id[source_species_key] = source_account

    compiled: dict[str, CompiledSpecies] = {}
    legacy: dict[str, Any] = {}
    condensation_reference: dict[str, Any] = {}
    # Membership set for this request only. It is the same sequence digested
    # into the cache key, so a warm hit cannot outlive a change to it.
    bound_fit_set = frozenset(fit_records) if fit_records else frozenset()
    for family_id, family_value in families.items():
        family = _mapping(family_value, f"families.{family_id}")
        if set(family) != set(FOUR_STRATA):
            missing = sorted(set(FOUR_STRATA) - set(family))
            extra = sorted(set(family) - set(FOUR_STRATA))
            raise CatalogCompileError(
                f"{family_id}: family must contain exactly the four strata; "
                f"missing={missing}, extra={extra}"
            )
        physical = _mapping(
            family["physical_properties"],
            f"{family_id}.physical_properties",
        )
        species_rows = _mapping(
            physical.get("species"),
            f"{family_id}.physical_properties.species",
        )
        routing = _mapping(family["fiat_routing"], f"{family_id}.fiat_routing")
        kinetics = _mapping(
            family["vaporisation_coefficients"],
            f"{family_id}.vaporisation_coefficients",
        )
        code = _mapping(family["code_metadata"], f"{family_id}.code_metadata")
        compiled_routing = _compile_fiat_routing(family_id, routing)
        compiled_kinetics = _compile_vaporisation_coefficients(family_id, kinetics)
        compiled_code = _compile_code_metadata(family_id, code)
        compatibility_group = compiled_code.compatibility_projection
        legacy_group = legacy.setdefault(compatibility_group, {})
        if not isinstance(legacy_group, dict):
            raise CatalogCompileError(
                f"{family_id}: compatibility projection collides with non-family data"
            )

        for species_id, row_value in species_rows.items():
            row = _mapping(row_value, f"{family_id}.{species_id}")
            if species_id in compiled:
                raise CatalogCompileError(f"duplicate vapour species {species_id!r}")
            formula = _required_string(row.get("formula"), f"{species_id}.formula")
            if compiled_code.formula_id != species_id:
                raise CatalogCompileError(
                    f"{family_id}.code_metadata.formula_id must match {species_id!r}"
                )
            validation = _mapping(row.get("validation"), f"{species_id}.validation")
            status = _validation_status(validation, species_id)
            anchor_refs = _anchor_refs_from_validation(validation, species_id)
            pressure_models = row.get("pressure_models")
            if not isinstance(pressure_models, Sequence) or isinstance(
                pressure_models, (str, bytes)
            ):
                raise CatalogCompileError(
                    f"{species_id}.pressure_models must be a non-empty list"
                )
            if len(pressure_models) != 1:
                raise CatalogCompileError(
                    f"{species_id}: VR-3 compiler requires one selected pressure model"
                )
            model = _mapping(pressure_models[0], f"{species_id}.pressure_models[0]")
            # Invariant: a provenance entry that is not a mapping refuses the
            # whole model. This is the chokepoint every species passes.
            # Association admission does not read its own provenance as
            # evidence, and an activity-dependent model may not read
            # provenance at all. Neither path may skip a malformed entry.
            _normalised_provenance(str(species_id), model)
            observable, valid_temperature_K = _model_surface(species_id, model)
            evaluator = None
            availability = _pressure_model_availability(model, str(species_id))
            if availability is PressureModelAvailability.AVAILABLE:
                evaluator = _compile_evaluator(
                    family_id=family_id,
                    species_id=str(species_id),
                    row=row,
                    model=model,
                    validation_status=status,
                    kinetics=kinetics,
                )
            source_reaction_id, source_reaction_activity = (
                _compile_source_reaction_activity(
                    species_id=str(species_id),
                    row=row,
                    model=model,
                    evaluator=evaluator,
                    source_account=compiled_code.source_account,
                    validation_anchor_refs=anchor_refs,
                    species_rows_by_id=species_rows_by_id,
                    species_source_account_by_id=species_source_account_by_id,
                    bound_effective_fits=bound_fit_set,
                )
            )
            if evaluator is not None and hasattr(
                evaluator.reference_model, "_association_base"
            ):
                # Admission compared this captured base. It is not part of
                # the published evaluator.
                object.__delattr__(evaluator.reference_model, "_association_base")
            compiled[str(species_id)] = CompiledSpecies(
                species_id=str(species_id),
                family_id=str(family_id),
                formula=formula,
                validation_status=status,
                evaluator=evaluator,
                pressure_observable=observable,
                valid_temperature_K=valid_temperature_K,
                fiat_routing=compiled_routing,
                vaporisation_coefficients=compiled_kinetics,
                code_metadata=compiled_code,
                validation_anchor_refs=anchor_refs,
                source_reaction_id=source_reaction_id,
                source_reaction_activity=source_reaction_activity,
            )
            legacy_group[str(species_id)] = _legacy_species_row(
                species_id=str(species_id),
                row=row,
                model=model,
                routing=routing,
                kinetics=kinetics,
                code=code,
            )
            reference = routing.get("condensation_reference_at_1mbar_C")
            if reference is not None and code.get(
                "compatibility_condensation_reference_table"
            ):
                condensation_reference[str(species_id)] = deepcopy(reference)

    if condensation_reference:
        legacy["condensation_reference_at_1mbar"] = {
            species_id: condensation_reference[species_id]
            for species_id in _LEGACY_CONDENSATION_REFERENCE_ORDER
            if species_id in condensation_reference
        }

    request_rules: tuple[Any, ...] = ()
    if emit_u0_request_rules:
        from simulator.vapour_rail.request import (
            VapourRequestConstructionError,
            emit_request_rules,
        )

        try:
            # Pass the same effective manifest that was digested into cache_key.
            request_rules = emit_request_rules(
                catalog_species=compiled,
                u0_manifest=effective_manifest,
                catalog_payload=payload,
            )
        except VapourRequestConstructionError as exc:
            raise CatalogCompileError(str(exc)) from exc

    result = VapourRailCatalog(
        species=compiled,
        legacy_projection=legacy,
        request_rules=request_rules,
        catalog_payload=payload,
    )
    # Schema validation passed; residual digest refusal still fail-closes so a
    # non-finite leaf that escaped field checks is never memoized.
    if deferred_digest_error is not None:
        raise deferred_digest_error
    assert cache_key is not None  # set whenever digest path succeeded
    # Insert / refresh LRU under the content-digest identity key.
    if cache_key in _COMPILE_CACHE:
        try:
            _COMPILE_CACHE_ORDER.remove(cache_key)
        except ValueError:
            pass
    _COMPILE_CACHE[cache_key] = result
    _COMPILE_CACHE_ORDER.append(cache_key)
    while len(_COMPILE_CACHE_ORDER) > _COMPILE_CACHE_MAX:
        evicted = _COMPILE_CACHE_ORDER.pop(0)
        _COMPILE_CACHE.pop(evicted, None)
    # Compilation may intern strings while validating. Refresh the fast
    # snapshot after those benign representation changes so the first warm
    # default call does not pay a needless canonical re-digest.
    post_compile_fingerprint = _compile_input_fingerprint(input_vector)
    if post_compile_fingerprint is not None:
        _remember_compile_identity_hint(
            payload,
            emit_u0_request_rules=emit_u0_request_rules,
            fingerprint=post_compile_fingerprint,
            content_key=cache_key,
        )
    _remember_compile_fast_hint(
        payload,
        emit_u0_request_rules=emit_u0_request_rules,
        owner_fingerprint=owner_fingerprint,
        input_vector=input_vector,
        content_key=cache_key,
    )
    return result


def vapor_pressure_legacy_view(
    payload: Mapping[str, Any] | None,
    *,
    content_key: str | None = None,
) -> dict[str, Any]:
    """Return the schema-v1 compatibility view without duplicating YAML authority.

    For schema-v2 payloads the compiled legacy projection is memoized by payload
    *content digest* so equal content shares one projection. The cached dict is
    shared across callers for a given payload content — treat it as read-only.
    In-place mutation of the payload changes the digest (when ``content_key`` is
    omitted) and forces a fresh projection.

    Owner-boundary perf: compute identity once and pass ``content_key``, or
    project once and pass the schema-v1 view into per-species consumers so the
    hot loop never re-enters digest+compile (see CondensationModel init).

    Compile uses the VR-6 hot entrypoint (emit_u0_request_rules=False) so this
    path reuses the content-digest compile memo without paying for U0 rule
    emission; the separate _legacy_view_cache then holds the projection dict so
    warm hits with a precomputed key are pure dict returns (VR-7 P1-1 budget).

    Already-projected schema-v1 views are returned as shared read-only mappings
    (no per-call deepcopy) so owner-projected hot paths stay O(1).
    """

    if not isinstance(payload, Mapping):
        return {}
    if payload.get("schema_version") == SCHEMA_VERSION and "families" in payload:
        # Payload content key (not full compile identity) keys this memo.
        # Owner may pass a precomputed key to skip the walk on warm hits.
        payload_key = (
            content_key if content_key is not None else _content_digest(payload)
        )
        cached = _legacy_view_cache.get(payload_key)
        if cached is not None:
            _legacy_view_cache.move_to_end(payload_key)
            return cached
        # Evaluator/legacy projection only — skip U0 rule emission on this
        # hot path; request rules are built by core's dedicated compile.
        # Propagate payload content key into compile identity only when the
        # owner supplied it — compile identity also includes the emit flag,
        # so we recompute compile identity rather than reuse payload_key.
        view = compiled_catalog_for(
            payload, emit_u0_request_rules=False
        ).legacy_view()
        _cache_put(
            _legacy_view_cache, payload, view, content_key=payload_key
        )
        return view
    # Already a compatibility / schema-v1 view: share read-only (no deepcopy).
    # Callers that need isolation must copy; condensation projects once at
    # the owner boundary and re-enters here per species with the projection.
    if isinstance(payload, dict):
        return payload
    return dict(payload)


def vapor_pressure_compatibility_view(
    payload: Mapping[str, Any],
) -> VaporPressureCompatibilityView:
    catalog = compile_vapour_rail_catalog(payload)
    return VaporPressureCompatibilityView(catalog.legacy_view(), payload)


def validate_species_catalog(payload: Mapping[str, Any]) -> None:
    """Enforce collision-gas closure and carrier-only non-flux semantics."""

    rows = payload.get("species") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise CatalogCompileError("species catalog must contain a species list")
    for index, value in enumerate(rows):
        row = _mapping(value, f"species[{index}]")
        species_id = _required_string(row.get("id"), f"species[{index}].id")
        if row.get("catalog_role") == "carrier_only":
            if row.get("formula") is not None:
                raise CatalogCompileError(
                    f"{species_id}: carrier_only rows must retain null formula"
                )
            if row.get("pressure_models"):
                raise CatalogCompileError(
                    f"{species_id}: carrier_only rows cannot declare pressure models"
                )
            if row.get("direct_vapour_flux") is not False:
                raise CatalogCompileError(
                    f"{species_id}: carrier_only rows must disable direct vapour flux"
                )
        if species_id.endswith("_gas"):
            _required_string(row.get("formula"), f"{species_id}.formula")
            _mapping(row.get("atoms"), f"{species_id}.atoms")
            if row.get("phase") != "gas" or row.get("catalog_role") != "gas":
                raise CatalogCompileError(
                    f"{species_id}: collision rows must be catalog gas rows"
                )
            _validation_status(
                _mapping(row.get("validation"), f"{species_id}.validation"),
                species_id,
            )
            PressureObservable(
                _required_string(
                    row.get("pressure_observable"),
                    f"{species_id}.pressure_observable",
                )
            )
            domain = _mapping(
                row.get("valid_domain"), f"{species_id}.valid_domain"
            )
            if "temperature_K" not in domain:
                raise CatalogCompileError(
                    f"{species_id}: valid_domain requires temperature_K"
                )
            if row.get("extrapolation_policy") != DEFAULT_EXTRAPOLATION_POLICY:
                raise CatalogCompileError(
                    f"{species_id}: collision gas requires conservative continuation"
                )
            if row.get("out_of_range_status") != OUT_OF_RANGE_STATUS:
                raise CatalogCompileError(
                    f"{species_id}: collision gas requires typed out-of-range status"
                )
            _required_string(
                row.get("acquisition_flag"), f"{species_id}.acquisition_flag"
            )
            code = _mapping(
                row.get("code_metadata"), f"{species_id}.code_metadata"
            )
            _required_string(
                code.get("formula_id"), f"{species_id}.code_metadata.formula_id"
            )
            aliases = code.get("canonical_aliases")
            if not isinstance(aliases, list):
                raise CatalogCompileError(
                    f"{species_id}.code_metadata.canonical_aliases must be a list"
                )


def _normalize_thermo_family(raw: str, *, field: str) -> str:
    key = raw.strip()
    # Accept ``evaluator: nasa9`` spelling as an alias of evaluator_family.
    if key not in _THERMO_FAMILY_ALIASES and key.lower() in _THERMO_FAMILY_ALIASES:
        key = key.lower()
    if key not in _THERMO_FAMILY_ALIASES:
        raise CatalogCompileError(
            f"{field}: unknown thermo evaluator family {raw!r}; "
            f"expected one of {sorted(set(_THERMO_FAMILY_ALIASES))}"
        )
    return _THERMO_FAMILY_ALIASES[key]


def _resolve_model_evaluator_family(
    model: Mapping[str, Any], species_id: str
) -> str:
    """Read ``evaluator_family`` or short ``evaluator`` key from a model row."""
    raw = model.get("evaluator_family", model.get("evaluator"))
    if raw is None:
        raise CatalogCompileError(
            f"{species_id}: pressure model requires evaluator_family (or evaluator)"
        )
    if not isinstance(raw, str) or not raw.strip():
        raise CatalogCompileError(
            f"{species_id}.evaluator_family must be a non-empty string"
        )
    return raw.strip()


def _compile_evaluator(
    *,
    family_id: str,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    validation_status: ValidationStatus,
    kinetics: Mapping[str, Any],
) -> CompiledPressureEvaluator:
    raw_family = _resolve_model_evaluator_family(model, species_id)
    # Thermo families normalize to canonical names; others pass through.
    if raw_family in _THERMO_FAMILY_ALIASES or raw_family.lower() in _THERMO_FAMILY_ALIASES:
        evaluator_family = _normalize_thermo_family(
            raw_family, field=f"{species_id}.evaluator_family"
        )
    else:
        evaluator_family = raw_family

    observable, (low, high) = _model_surface(species_id, model)
    species_basis = _required_string(
        model.get("species_basis"), f"{species_id}.species_basis"
    )
    _activity_raw = model.get("activity_exponent", 0.0)
    if _activity_raw is None or _activity_raw == "":
        activity_exponent = 0.0
    else:
        activity_exponent = _finite_real(
            _activity_raw, f"{species_id}.activity_exponent"
        )
    # Same parser historic reuse compares. Omitted exponent is 0.
    pO2_exponent, pO2_exponent_declared = _declared_pO2_exponent(
        species_id, model
    )
    pO2_reference = _declared_pO2_reference_bar(species_id, model)
    if evaluator_family in RUNTIME_THERMO_EVALUATOR_FAMILIES:
        reference_model, derived_pO2_exponent = _compile_thermo_reference_model(
            species_id=species_id,
            row=row,
            model=model,
            evaluator_family=evaluator_family,
            pressure_kind=observable.value,
            domain_low=low,
            domain_high=high,
            pO2_exponent=pO2_exponent,
            pO2_exponent_declared=pO2_exponent_declared,
            pO2_reference_bar=pO2_reference,
        )
        # Outer activity correction uses −ν_O2/ν_v. Prefer stoichiometry when
        # the declaration was omitted; when declared, require agreement.
        if abs(derived_pO2_exponent) > 0.0:
            if not pO2_exponent_declared:
                pO2_exponent = derived_pO2_exponent
            elif not math.isclose(
                pO2_exponent, derived_pO2_exponent, rel_tol=0.0, abs_tol=1.0e-9
            ):
                raise CatalogCompileError(
                    f"{species_id}: pO2_exponent {pO2_exponent} disagrees with "
                    f"stoichiometry-derived {derived_pO2_exponent} "
                    f"(−ν_O2/ν_vapor)"
                )
    elif evaluator_family == "standard_reaction_term":
        reaction_id = _required_string(
            model.get("source_reaction_id"), f"{species_id}.source_reaction_id"
        )
        reactions = row.get("source_reactions")
        if not isinstance(reactions, list):
            raise CatalogCompileError(
                f"{species_id}: standard_reaction_term requires source_reactions"
            )
        matched = [
            _mapping(item, f"{species_id}.source_reactions")
            for item in reactions
            if isinstance(item, Mapping) and item.get("id") == reaction_id
        ]
        if len(matched) != 1:
            raise CatalogCompileError(
                f"{species_id}: source reaction {reaction_id!r} must resolve once"
            )
        _validate_balanced_reaction(species_id, matched[0])
        reference = _mapping(
            model.get("reference_pressure_model"),
            f"{species_id}.reference_pressure_model",
        )
        reference_model = _compile_reference_model(species_id, reference)
    elif evaluator_family in {"antoine", "tabulated_equilibrium"}:
        reference_model = _compile_reference_model(species_id, model)
    else:
        raise CatalogCompileError(
            f"{species_id}: evaluator family {evaluator_family!r} belongs to a later chunk"
        )

    oxygen_fugacity_channel = _oxygen_channel_for_exponent(
        species_id, model, pO2_exponent
    )

    # t-571 Phase 1: emit the O2 channel term from the scalar exponent.
    # e_O2 = -nu_O2 / nu_g  ⇒  with nu_g = 1, nu_O2 = -e_O2.
    # When a balanced source reaction is later available with multi-channel
    # bindings, the compiler will replace this with the full term set. The
    # declared scalar pO2_exponent must then agree with the derived exponent
    # under math.isclose(rel_tol=0, abs_tol=1e-9). That is an absolute
    # tolerance, not bit identity; this module does not derive 1e-9 from a
    # pressure-error policy.
    reaction_terms: tuple[CompiledReactionTerm, ...] = ()
    if pO2_exponent != 0.0:
        plane = LEGACY_FO2_PLANE.get(
            oxygen_fugacity_channel or "", REACTION_PLANE_TRANSPORT_HEADSPACE
        )
        o2_term = compile_o2_channel_term(
            signed_nu_o2=-float(pO2_exponent),
            target_nu=1.0,
            reaction_plane=plane,
            pO2_reference_bar=pO2_reference,
        )
        # Guard: derived exponent must match the scalar compatibility view.
        if not math.isclose(
            o2_term.derived_exponent,
            float(pO2_exponent),
            rel_tol=0.0,
            abs_tol=1.0e-9,
        ):
            raise CatalogCompileError(
                f"{species_id}: O2 channel term exponent "
                f"{o2_term.derived_exponent} disagrees with pO2_exponent "
                f"{pO2_exponent}"
            )
        reaction_terms = (o2_term,)

    return CompiledPressureEvaluator(
        species_id=species_id,
        evaluator_family=evaluator_family,
        pressure_observable=observable,
        species_basis=species_basis,
        valid_temperature_K=(low, high),
        validation_status=validation_status,
        reference_model=reference_model,
        extrapolation_policy=str(kinetics["extrapolation_policy"]),
        out_of_range_status=str(kinetics["out_of_range_status"]),
        acquisition_flag=_required_string(
            kinetics.get("acquisition_flag"), f"{family_id}.acquisition_flag"
        ),
        activity_exponent=activity_exponent,
        pO2_exponent=pO2_exponent,
        pO2_reference_bar=pO2_reference,
        oxygen_fugacity_channel=oxygen_fugacity_channel,
        reaction_terms=reaction_terms,
    )


def _nonblank_observation_id_sequence(value: object) -> tuple[str, ...] | None:
    """Nonempty sequence of nonblank strings, or None when that is not the shape.

    A string is not a sequence of ids. ``null``, blanks, and booleans are not
    ids.
    """

    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    if len(value) == 0:
        return None
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        text = item.strip()
        if not text:
            return None
        ids.append(text)
    return tuple(ids)


def _provenance_cites_observations(item: Mapping[str, Any]) -> bool:
    """True when one provenance item cites real observation ids.

    A singular ``observation_id`` is one citation. ``observation_ids`` counts
    only as a nonempty sequence of nonblank strings. If either field is
    present and malformed, the item cites nothing: a valid sibling does not
    launder ``[null]``, ``[""]``, or ``true``.
    """

    has_singular = "observation_id" in item
    has_plural = "observation_ids" in item
    if not has_singular and not has_plural:
        return False
    if has_singular:
        raw = item.get("observation_id")
        if not isinstance(raw, str) or not raw.strip():
            return False
    if has_plural:
        if _nonblank_observation_id_sequence(item.get("observation_ids")) is None:
            return False
    return True


# engines.antoine._antoine_log10_pressure. Quoted on the diagnostic notice.
_ANTOINE_EVALUATOR_FORM = "log10(P) = A - B / (T + C)"
_DIAGNOSTIC_ONLY_STATUS = "diagnostic_only"
_DIAGNOSTIC_LAW_PROVENANCE = "backsolved from VapoRock, no coefficients fitted"
_DIAGNOSTIC_AUTHORITY = "diagnostic/extrapolated"
_DIAGNOSTIC_CLOSER = "t-1723"
_DIAGNOSTIC_BOUND_MARKER = "diagnostic_admission"
_DIAGNOSTIC_REASON = (
    "effective_pressure_reference_fit would legalize a cleaned-melt activity "
    "exponent of 0 without a certified executed fit; the executed Antoine law "
    "is diagnostic_only, backsolved from VapoRock, and no coefficients were fitted"
)


def _normalised_provenance(
    species_id: str, model: Mapping[str, Any]
) -> tuple[Mapping[str, Any], ...] | None:
    """The provenance list admission and certification both read.

    Absent provenance, or a value that is not a sequence of entries, is
    ``None``. A sequence is well-formed only when every entry is a mapping.
    Any other entry refuses compilation. Callers do not skip that entry and
    do not treat the list as "no diagnostic claim".
    """

    raw = model.get("provenance")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return None
    items: list[Mapping[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise CatalogCompileError(
                f"{species_id}: provenance[{index}] is not a mapping; "
                "malformed provenance is a compile refusal"
            )
        items.append(item)
    return tuple(items)


def _provenance_claims_diagnostic_only(
    items: tuple[Mapping[str, Any], ...] | None,
) -> bool:
    """True when a normalised provenance item says the law is diagnostic_only.

    That status is not a certified fit. A sibling citation cannot launder it.
    ``items`` is the list :func:`_normalised_provenance` returned. A missing
    list is not a diagnostic claim. A malformed list never reaches here: the
    normaliser already refused it.
    """

    if not items:
        return False
    return any(
        isinstance(item.get("status"), str)
        and item["status"].strip() == _DIAGNOSTIC_ONLY_STATUS
        for item in items
    )


def _claims_diagnostic_only(species_id: str, model: Mapping[str, Any]) -> bool:
    """Diagnostic claim from the shared normalised provenance list."""

    return _provenance_claims_diagnostic_only(
        _normalised_provenance(species_id, model)
    )


def _diagnostic_unfitted_item(
    species_id: str, model: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The law's own provenance, when it is the unfitted diagnostic citation.

    Exactly one provenance item, status diagnostic_only, and the backsolved
    statement. The disagreement anchor is not this citation. The item list
    is the same normalised provenance certification reads.
    """

    items = _normalised_provenance(species_id, model)
    if items is None or len(items) != 1:
        return None
    item = items[0]
    status = item.get("status")
    text = item.get("law_provenance")
    if not isinstance(status, str) or status.strip() != _DIAGNOSTIC_ONLY_STATUS:
        return None
    if not isinstance(text, str) or text.strip() != _DIAGNOSTIC_LAW_PROVENANCE:
        return None
    return item


def _disagreement_inputs(
    model: Mapping[str, Any],
) -> tuple[str, float, float, float] | None:
    """Anchor comparators carried on the compile payload.

    ``(anchor, temperature_K, rail_pressure_Pa, vaporock_pressure_Pa)``.
    This does not open the anchor file. The role must say the anchor is not
    the law's source.
    """

    raw = model.get("anchor_disagreement")
    if not isinstance(raw, Mapping):
        return None
    if raw.get("role") != "disagreement_not_source":
        return None
    anchor = raw.get("anchor")
    if not isinstance(anchor, str) or not anchor.strip():
        return None
    try:
        temperature = _finite_positive(
            raw.get("temperature_K"),
            "anchor_disagreement.temperature_K",
        )
        rail = _finite_positive(
            raw.get("rail_pressure_Pa"),
            "anchor_disagreement.rail_pressure_Pa",
        )
        vaporock = _finite_positive(
            raw.get("vaporock_pressure_Pa"),
            "anchor_disagreement.vaporock_pressure_Pa",
        )
    except CatalogCompileError:
        return None
    return (anchor.strip(), temperature, rail, vaporock)


def _notice_from_law_and_disagreement(
    *,
    executed_species_id: str,
    coefficients: Mapping[str, Any] | tuple[float, float, float],
    disagreement: tuple[str, float, float, float],
) -> dict[str, Any] | None:
    """Disclosure for one diagnostic Antoine law. Pressure is not modified.

    Premise: ``log10(P/Pa) = A - B / (T + C)`` via
    ``_antoine_log10_pressure``. ``gap_dex = log10(P_law / P_comparator)``.
    The rail comparator and the VapoRock comparator are the anchor row, which
    this law disagrees with. They are not the coefficients' source.
    """

    if isinstance(coefficients, tuple):
        if len(coefficients) != 3:
            return None
        A, B, C = coefficients
    else:
        try:
            A = float(coefficients["A"])
            B = float(coefficients["B"])
            C = float(coefficients["C"])
        except (KeyError, TypeError, ValueError):
            return None
    if isinstance(A, bool) or isinstance(B, bool) or isinstance(C, bool):
        return None
    try:
        A, B, C = float(A), float(B), float(C)
    except (TypeError, ValueError):
        return None
    anchor, temperature, rail, vaporock = disagreement
    if not all(math.isfinite(value) for value in (A, B, C, temperature, rail, vaporock)):
        return None
    if temperature + C <= 0.0:
        return None
    log10_pressure = _antoine_log10_pressure(A, B, C, temperature)
    if not math.isfinite(log10_pressure):
        return None
    law_pressure = 10.0 ** log10_pressure
    if not math.isfinite(law_pressure) or law_pressure <= 0.0:
        return None
    return {
        "authority": _DIAGNOSTIC_AUTHORITY,
        "reason": _DIAGNOSTIC_REASON,
        "law_provenance": _DIAGNOSTIC_LAW_PROVENANCE,
        "provenance_status": _DIAGNOSTIC_ONLY_STATUS,
        "evaluator_form": _ANTOINE_EVALUATOR_FORM,
        "closes_with": _DIAGNOSTIC_CLOSER,
        "executed_species_id": executed_species_id,
        "anchor": anchor,
        "anchor_role": "disagreement_not_source",
        "temperature_K": temperature,
        "law_pressure_Pa": law_pressure,
        "comparators": {
            "rail_pressure_Pa": rail,
            "gap_dex_law_vs_rail": math.log10(law_pressure / rail),
            "vaporock_pressure_Pa": vaporock,
            "gap_dex_law_vs_vaporock": math.log10(law_pressure / vaporock),
        },
    }


def _diagnostic_notice_from_model_coefficients(
    *,
    executed_species_id: str,
    model: Mapping[str, Any],
    coefficients: Mapping[str, Any] | tuple[float, float, float],
) -> dict[str, Any] | None:
    item = _diagnostic_unfitted_item(executed_species_id, model)
    disagreement = _disagreement_inputs(model)
    if item is None or disagreement is None:
        return None
    source_id = item.get("source_id")
    if isinstance(source_id, str) and source_id.strip() == disagreement[0]:
        return None
    return _notice_from_law_and_disagreement(
        executed_species_id=executed_species_id,
        coefficients=coefficients,
        disagreement=disagreement,
    )


def _is_diagnostic_bound_record(record: tuple[object, ...]) -> bool:
    if len(record) != 7 or not isinstance(record[6], tuple):
        return False
    marker = record[6]
    if len(marker) != 5 or marker[0] != _DIAGNOSTIC_BOUND_MARKER:
        return False
    anchor, temperature, rail, vaporock = marker[1:]
    return (
        isinstance(anchor, str)
        and bool(anchor)
        and isinstance(temperature, (int, float))
        and not isinstance(temperature, bool)
        and isinstance(rail, (int, float))
        and not isinstance(rail, bool)
        and isinstance(vaporock, (int, float))
        and not isinstance(vaporock, bool)
    )


def _bound_record_identity(record: tuple[object, ...]) -> tuple[object, ...]:
    if _is_diagnostic_bound_record(record):
        return record[:6]
    return record


def _notice_from_bound_record(record: tuple[object, ...]) -> dict[str, Any] | None:
    if not _is_diagnostic_bound_record(record):
        return None
    identity = record[:6]
    law = identity[5]
    if not isinstance(law, tuple) or not law or not isinstance(law[0], tuple):
        return None
    coefficients = law[0]
    if len(coefficients) != 3:
        return None
    marker = record[6]
    assert isinstance(marker, tuple)
    disagreement = (
        str(marker[1]),
        float(marker[2]),
        float(marker[3]),
        float(marker[4]),
    )
    return _notice_from_law_and_disagreement(
        executed_species_id=str(identity[0]),
        coefficients=(float(coefficients[0]), float(coefficients[1]), float(coefficients[2])),
        disagreement=disagreement,
    )


def _has_effective_pressure_reference_fit_evidence(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    validation_anchor_refs: tuple[str, ...],
) -> bool:
    # Same list as the diagnostic claim. A non-mapping entry raises here,
    # before a sibling citation can be accepted and before a malformed list
    # can be read as "no diagnostic claim".
    provenance_items = _normalised_provenance(species_id, model)
    # diagnostic_only is a flagged admission, not a certified fit. A residual
    # and an anchor the law disagrees with do not certify these coefficients.
    if _provenance_claims_diagnostic_only(provenance_items):
        return False
    backsolve = row.get("backsolve")
    backsolve = backsolve if isinstance(backsolve, Mapping) else {}
    backsolve_provenance = backsolve.get("provenance")
    has_backsolve_provenance = bool(
        isinstance(backsolve_provenance, Mapping)
        and isinstance(backsolve_provenance.get("generated_by"), str)
        and bool(backsolve_provenance["generated_by"].strip())
        and isinstance(backsolve_provenance.get("fit_objective"), str)
        and bool(backsolve_provenance["fit_objective"].strip())
    )
    has_model_provenance = bool(
        provenance_items
        and any(
            isinstance(item.get("source_id"), str)
            and bool(item["source_id"].strip())
            and _provenance_cites_observations(item)
            for item in provenance_items
        )
    )
    try:
        fit_residual_dex = _finite_real(
            backsolve.get("residual_dex"),
            f"{species_id}.backsolve.residual_dex",
        )
    except CatalogCompileError:
        fit_residual_dex = None
    return bool(
        has_model_provenance
        and has_backsolve_provenance
        and fit_residual_dex is not None
        and fit_residual_dex >= 0.0
        and validation_anchor_refs
    )


_OXYGEN_FUGACITY_CHANNELS = frozenset(
    {"intrinsic_melt", "transport_headspace"}
)


def _declared_pO2_exponent(
    species_id: str, model: Mapping[str, Any]
) -> tuple[float, bool]:
    """Return ``(exponent, was_declared)``. Omitted exponent is 0."""

    raw = model.get("pO2_exponent", None)
    declared = raw is not None and raw != ""
    if not declared:
        return 0.0, False
    return _finite_real(raw, f"{species_id}.pO2_exponent"), True


def _declared_pO2_reference_bar(
    species_id: str, model: Mapping[str, Any]
) -> float:
    """Return the stored reference. Omitted reference is 1 bar."""

    return _finite_positive(
        model.get("pO2_reference_bar", 1.0),
        f"{species_id}.pO2_reference_bar",
    )


def _oxygen_channel_for_exponent(
    species_id: str, model: Mapping[str, Any], exponent: float
) -> str | None:
    """Channel stored for ``exponent``. Exponent 0 stores no channel."""

    if exponent == 0.0:
        return None
    channel = _required_string(
        model.get("oxygen_fugacity_channel"),
        f"{species_id}.oxygen_fugacity_channel",
    )
    if channel not in _OXYGEN_FUGACITY_CHANNELS:
        raise CatalogCompileError(
            f"{species_id}.oxygen_fugacity_channel must be "
            "'intrinsic_melt' or 'transport_headspace'"
        )
    return channel


def _stored_oxygen_executable_law(
    species_id: str, model: Mapping[str, Any]
) -> tuple[float, float, str | None]:
    """Oxygen multiplier an Antoine evaluator stores and ``evaluate()`` applies.

    The tuple is ``(exponent, reference_bar, channel)``. Exponent 0 stores no
    channel and does not scale pressure. A non-zero exponent adds
    ``exponent * log10(pO2 / reference)`` to ``log10(P)``. Exponent 1 with
    reference 1 bar multiplies P by 1e-9 when pO2 is 1e-9 bar. Thermo families
    may replace the exponent from stoichiometry after this declaration is
    read; Antoine does not.
    """

    exponent, _declared = _declared_pO2_exponent(species_id, model)
    reference = _declared_pO2_reference_bar(species_id, model)
    channel = _oxygen_channel_for_exponent(species_id, model, exponent)
    return (exponent, reference, channel)


def _antoine_executable_law(
    *,
    species_id: str,
    model: Mapping[str, Any],
    evaluator_family: str,
    coefficients: Mapping[str, Any],
    observable: PressureObservable,
    valid_temperature_K: tuple[float, float],
) -> tuple[object, ...] | None:
    """Identity of the pressure ``evaluate()`` computes for an Antoine law.

    Coefficients and temperature bounds are the reference curve. The oxygen
    tuple is the multiplier applied on top of that curve. A historic match
    that keeps A, B, and C while changing the multiplier is a different
    pressure, not reuse of the evidenced fit. An oxygen declaration that
    cannot compile is not a reusable law.
    """

    if evaluator_family != "antoine":
        return None
    if observable is not PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE:
        return None
    try:
        law = tuple(float(coefficients[name]) for name in ("A", "B", "C"))
    except (KeyError, TypeError, ValueError):
        return None
    if any(isinstance(coefficients[name], bool) for name in ("A", "B", "C")):
        return None
    if not all(math.isfinite(item) for item in law):
        return None
    try:
        oxygen_law = _stored_oxygen_executable_law(species_id, model)
    except CatalogCompileError:
        return None
    low, high = valid_temperature_K
    return (law, float(low), float(high), oxygen_law)


def _context_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _bound_effective_fit_context(
    *,
    species_id: str,
    formula: object,
    parent_oxide: object,
    source_account: str,
    species_basis: object,
    model: Mapping[str, Any],
    evaluator_family: str,
    coefficients: Mapping[str, Any],
    observable: PressureObservable,
    valid_temperature_K: tuple[float, float],
) -> tuple[object, ...] | None:
    """Species, melt basis, and the full law ``evaluate()`` computes.

    A, B, C, the temperature bounds, and the oxygen multiplier are the law.
    Formula, parent oxide, source account, and species basis are the fit
    context those coefficients were solved for. A different species, or the
    same coefficients with a different oxygen multiplier, is a different law.
    """

    formula_text = _context_text(formula)
    parent_oxide_text = _context_text(parent_oxide)
    account_text = _context_text(source_account)
    basis_text = _context_text(species_basis)
    if (
        formula_text is None
        or parent_oxide_text is None
        or account_text is None
        or basis_text is None
    ):
        return None
    law = _antoine_executable_law(
        species_id=species_id,
        model=model,
        evaluator_family=evaluator_family,
        coefficients=coefficients,
        observable=observable,
        valid_temperature_K=valid_temperature_K,
    )
    if law is None:
        return None
    return (
        species_id,
        formula_text,
        parent_oxide_text,
        account_text,
        basis_text,
        law,
    )


def _diagnostic_identity_law(species_id: str, model: Mapping[str, Any]) -> bool:
    """True when evaluate() would run this Antoine curve with no oxygen scale.

    The identity multiplier is exponent 0, reference 1 bar, and no channel.
    A non-zero exponent is a different pressure and is not this admission.
    """

    if model.get("evaluator_family") != "antoine":
        return False
    if model.get("activity_semantics") != "effective_pressure_reference_fit":
        return False
    if model.get("activity_exponent", 0.0) not in (0, 0.0, None, ""):
        return False
    try:
        observable, _bounds = _model_surface(species_id, model)
        oxygen = _stored_oxygen_executable_law(species_id, model)
    except CatalogCompileError:
        return False
    return (
        observable is PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE
        and oxygen == (0.0, 1.0, None)
    )


def _evidenced_antoine_contexts(
    catalog: Mapping[str, Any],
) -> tuple[tuple[object, ...], ...]:
    """Evidenced Antoine fits carried by this catalog mapping.

    A certified fit is a 6-tuple: species, melt basis, coefficients,
    temperature domain, and stored oxygen multiplier. A diagnostic_only
    identity law is that tuple plus the disagreement marker. The marker
    records the anchor the law disagrees with. It is not the law's source.
    This does not read a file.
    """

    contexts: list[tuple[object, ...]] = []
    families = catalog.get("families")
    if not isinstance(families, Mapping):
        return ()
    for family in families.values():
        if not isinstance(family, Mapping):
            continue
        physical = family.get("physical_properties")
        if not isinstance(physical, Mapping):
            continue
        species_rows = physical.get("species")
        if not isinstance(species_rows, Mapping):
            continue
        code = family.get("code_metadata")
        source_account = ""
        if isinstance(code, Mapping) and isinstance(code.get("source_account"), str):
            source_account = code["source_account"]
        for species_id, row in species_rows.items():
            if not isinstance(row, Mapping):
                continue
            models = row.get("pressure_models")
            if not isinstance(models, list) or len(models) != 1:
                continue
            if not isinstance(models[0], Mapping):
                continue
            model = models[0]
            if model.get("activity_semantics") != "effective_pressure_reference_fit":
                continue
            exponent = model.get("activity_exponent", 0.0)
            if exponent not in (0, 0.0, None, ""):
                continue
            validation = row.get("validation")
            if not isinstance(validation, Mapping):
                continue
            try:
                observable, bounds = _model_surface(str(species_id), model)
                anchor_refs = _anchor_refs_from_validation(
                    validation, str(species_id)
                )
            except CatalogCompileError:
                continue
            coefficients = (
                model.get("coefficients")
                if isinstance(model.get("coefficients"), Mapping)
                else {}
            )
            diagnostic_marker: tuple[object, ...] | None = None
            if not _has_effective_pressure_reference_fit_evidence(
                species_id=str(species_id),
                row=row,
                model=model,
                validation_anchor_refs=anchor_refs,
            ):
                # A diagnostic_only claim does not fall through to a certified
                # match. Incomplete diagnostic evidence is omitted here and
                # refused at the admission chokepoint.
                if not _diagnostic_identity_law(str(species_id), model):
                    continue
                notice = _diagnostic_notice_from_model_coefficients(
                    executed_species_id=str(species_id),
                    model=model,
                    coefficients=coefficients,
                )
                if notice is None:
                    continue
                diagnostic_marker = (
                    _DIAGNOSTIC_BOUND_MARKER,
                    notice["anchor"],
                    float(notice["temperature_K"]),
                    float(notice["comparators"]["rail_pressure_Pa"]),
                    float(notice["comparators"]["vaporock_pressure_Pa"]),
                )
            context = _bound_effective_fit_context(
                species_id=str(species_id),
                formula=row.get("formula"),
                parent_oxide=row.get("parent_oxide"),
                source_account=source_account,
                species_basis=model.get("species_basis"),
                model=model,
                evaluator_family=str(model.get("evaluator_family") or ""),
                coefficients=coefficients,
                observable=observable,
                valid_temperature_K=bounds,
            )
            if context is None:
                continue
            if diagnostic_marker is not None:
                context = context + (diagnostic_marker,)
            contexts.append(context)
    return tuple(sorted(contexts))


def bound_effective_fit_evidence(
    catalog: Mapping[str, Any],
) -> tuple[tuple[object, ...], ...]:
    """Evidence records to pass as ``bound_effective_fits``.

    Resolve this once from the catalog payload the caller trusts. Compile
    does not open ``data/vapor_pressures.yaml``.
    """

    if not isinstance(catalog, Mapping):
        raise CatalogCompileError(
            "bound_effective_fit_evidence catalog must be a mapping"
        )
    return _evidenced_antoine_contexts(catalog)


def _normalize_bound_effective_fits(
    fits: Sequence[tuple[object, ...]] | None,
) -> tuple[tuple[object, ...], ...] | None:
    """Stable request identity for ``bound_effective_fits``.

    ``None`` and an empty sequence are the same request: no external fit
    may be reused, and the cache key omits the field. A non-empty sequence
    must already be the tuples :func:`bound_effective_fit_evidence` returns.
    """

    if fits is None:
        return None
    if isinstance(fits, (str, bytes)) or not isinstance(fits, Sequence):
        raise CatalogCompileError(
            "bound_effective_fits must be a sequence of fit evidence records"
        )
    records: list[tuple[object, ...]] = []
    for item in fits:
        if not isinstance(item, tuple):
            raise CatalogCompileError(
                "bound_effective_fits records must be tuples from "
                "bound_effective_fit_evidence"
            )
        records.append(item)
    if not records:
        return None
    try:
        ordered = tuple(sorted(records))
    except TypeError as exc:
        raise CatalogCompileError(
            "bound_effective_fits records cannot be ordered"
        ) from exc
    return ordered


def _matching_bound_record(
    *,
    species_id: str,
    formula: object,
    parent_oxide: object,
    source_account: str,
    species_basis: object,
    model: Mapping[str, Any],
    evaluator_family: str,
    coefficients: Mapping[str, Any],
    observable: PressureObservable,
    valid_temperature_K: tuple[float, float],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> tuple[object, ...] | None:
    """Return the evidence record whose law identity matches, marker included.

    Certified records are the 6-tuple identity. Diagnostic records append the
    disagreement marker. Matching compares the identity only, so a historic
    row that does not itself say diagnostic_only still finds the marker.
    """

    if not bound_effective_fits:
        return None
    context = _bound_effective_fit_context(
        species_id=species_id,
        formula=formula,
        parent_oxide=parent_oxide,
        source_account=source_account,
        species_basis=species_basis,
        model=model,
        evaluator_family=evaluator_family,
        coefficients=coefficients,
        observable=observable,
        valid_temperature_K=valid_temperature_K,
    )
    if context is None:
        return None
    for record in bound_effective_fits:
        if _bound_record_identity(record) == context:
            return record
    return None


def _matches_bound_effective_fit(
    *,
    species_id: str,
    formula: object,
    parent_oxide: object,
    source_account: str,
    species_basis: object,
    model: Mapping[str, Any],
    evaluator_family: str,
    coefficients: Mapping[str, Any],
    observable: PressureObservable,
    valid_temperature_K: tuple[float, float],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> bool:
    return (
        _matching_bound_record(
            species_id=species_id,
            formula=formula,
            parent_oxide=parent_oxide,
            source_account=source_account,
            species_basis=species_basis,
            model=model,
            evaluator_family=evaluator_family,
            coefficients=coefficients,
            observable=observable,
            valid_temperature_K=valid_temperature_K,
            bound_effective_fits=bound_effective_fits,
        )
        is not None
    )


def _effective_pressure_reference_fit_is_evidenced(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    validation_anchor_refs: tuple[str, ...],
    source_account: str,
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> bool:
    # diagnostic_only is never a certified citation. A sibling observation id
    # does not launder it, and a bound 6-tuple must not either.
    if _claims_diagnostic_only(species_id, model):
        coefficients = model.get("coefficients")
        if not isinstance(coefficients, Mapping):
            return False
        if not _diagnostic_identity_law(species_id, model):
            return False
        return (
            _diagnostic_notice_from_model_coefficients(
                executed_species_id=species_id,
                model=model,
                coefficients=coefficients,
            )
            is not None
        )
    if _has_effective_pressure_reference_fit_evidence(
        species_id=species_id,
        row=row,
        model=model,
        validation_anchor_refs=validation_anchor_refs,
    ):
        return True
    if model.get("activity_semantics") != "effective_pressure_reference_fit":
        return False
    exponent = model.get("activity_exponent", 0.0)
    if exponent not in (0, 0.0, None, ""):
        return False
    try:
        observable, bounds = _model_surface(species_id, model)
        reference = _compile_reference_model(species_id, model)
    except CatalogCompileError:
        return False
    return _matches_bound_effective_fit(
        species_id=species_id,
        formula=row.get("formula"),
        parent_oxide=row.get("parent_oxide"),
        source_account=source_account,
        species_basis=model.get("species_basis"),
        model=model,
        evaluator_family=reference.evaluator_family,
        coefficients=reference.coefficients,
        observable=observable,
        valid_temperature_K=bounds,
        bound_effective_fits=bound_effective_fits,
    )


def _captured_association_base(
    evaluator: CompiledPressureEvaluator,
) -> _ReferencePressureModel | None:
    """Return the base reference the compiled composite actually calls.

    ``_compile_thermo_reference_model`` sets this only on the gas-exchange
    composite whose closure evaluates that object. Antoine, tabulated, and
    standard-reaction compilation never set it, so a YAML copy of an
    evidenced base is not this object.
    """

    captured = getattr(evaluator.reference_model, "_association_base", None)
    if isinstance(captured, _ReferencePressureModel):
        return captured
    return None


def _uses_cited_fe_pure_component_base(
    *,
    species_id: str,
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator,
    base_row: Mapping[str, Any],
) -> bool:
    """Match the FeO association's captured curve to Fe's sourced sidecar."""

    if (
        species_id != "FeO_association_gas"
        or model.get("base_vapor_formula") != "Fe"
        or model.get("composition_mode") != "gas_association_from_effective_base"
        or base_row.get("formula") != "Fe"
    ):
        return False
    pure = base_row.get("pure_component_antoine")
    provenance = _normalised_provenance(species_id, model)
    if not isinstance(pure, Mapping) or not any(
        item.get("source_id") == "metals_fe_family"
        and item.get("observation_id") == "pure_component_antoine"
        and item.get("status") == "status_bearing_non_authoritative"
        for item in provenance
    ):
        return False
    if (
        pure.get("provenance_class") != "derived_from_evaluation"
        or not isinstance(pure.get("source"), str)
        or not pure["source"].strip()
    ):
        return False
    support = pure.get("construction_support_range_K")
    captured_raw = model.get("base_reference_pressure_model")
    if not isinstance(support, (list, tuple)) or len(support) != 2:
        return False
    if not isinstance(captured_raw, Mapping):
        return False
    if not all(key in pure for key in ("A", "B", "C")):
        return False
    try:
        support_low = _finite_positive(support[0], f"{species_id}.Fe_support_low")
        support_high = _finite_positive(support[1], f"{species_id}.Fe_support_high")
        _observable, association_domain = _model_surface(species_id, model)
        captured_oxygen = _stored_oxygen_executable_law(
            f"{species_id}.base_reference_pressure_model",
            captured_raw,
        )
        pure_reference = _compile_reference_model(
            "Fe",
            {
                "evaluator_family": "antoine",
                "coefficients": {key: pure[key] for key in ("A", "B", "C")},
            },
        )
    except CatalogCompileError:
        return False
    captured = _captured_association_base(evaluator)
    return bool(
        captured is not None
        and captured_oxygen == (0.0, 1.0, None)
        and support_low <= association_domain[0]
        and support_high >= association_domain[1]
        and captured.evaluator_family == pure_reference.evaluator_family
        and captured.coefficients == pure_reference.coefficients
        and captured.points == pure_reference.points
    )


def _verified_gas_association_base_has_fit_evidence(
    *,
    species_id: str,
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator,
    species_rows_by_id: Mapping[str, Mapping[str, Any]],
    species_source_account_by_id: Mapping[str, str],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> bool:
    """True when evaluate() runs an evidenced base, not merely names one."""

    captured = _captured_association_base(evaluator)
    if captured is None:
        return False
    if evaluator.activity_exponent != 0.0:
        return False
    if evaluator.evaluator_family not in RUNTIME_THERMO_EVALUATOR_FAMILIES:
        return False
    reference = evaluator.reference_model
    if (
        not reference.physical_composite_ood
        or reference.thermo_log10_pressure is None
        or reference.coefficients
        or reference.points
    ):
        return False

    base_species_id = model.get("base_vapor_formula")
    if not isinstance(base_species_id, str) or not base_species_id.strip():
        return False
    base_species_id = base_species_id.strip()
    base_row = species_rows_by_id.get(base_species_id)
    if base_row is None or base_row.get("formula") != base_species_id:
        return False
    if _uses_cited_fe_pure_component_base(
        species_id=species_id,
        model=model,
        evaluator=evaluator,
        base_row=base_row,
    ):
        return True

    base_models = base_row.get("pressure_models")
    if not isinstance(base_models, list) or len(base_models) != 1:
        return False
    base_model = _mapping(base_models[0], f"{base_species_id}.pressure_models[0]")
    if (
        base_model.get("activity_semantics") != "effective_pressure_reference_fit"
        or base_model.get("pressure_kind")
        != PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE.value
        or _pressure_model_availability(base_model, base_species_id)
        is not PressureModelAvailability.AVAILABLE
    ):
        return False
    base_validation = _mapping(
        base_row.get("validation"), f"{base_species_id}.validation"
    )
    base_anchor_refs = _anchor_refs_from_validation(base_validation, base_species_id)
    if not _effective_pressure_reference_fit_is_evidenced(
        species_id=base_species_id,
        row=base_row,
        model=base_model,
        validation_anchor_refs=base_anchor_refs,
        source_account=species_source_account_by_id.get(base_species_id, ""),
        bound_effective_fits=bound_effective_fits,
    ):
        return False

    base_reference_raw = model.get("base_reference_pressure_model")
    if not isinstance(base_reference_raw, Mapping):
        return False
    try:
        evidenced_base = _compile_reference_model(base_species_id, base_model)
        # The closure calls captured.log10_pressure(T) and does not multiply
        # by (pO2 / p_ref) ** exponent. That call is the identity multiplier:
        # exponent 0, reference 1 bar, no channel. A stored oxygen law on the
        # evidenced base or on the captured reference is a different pressure
        # unless it is exactly that identity. Refuse it. Do not fold the base
        # exponent into the exchange term: the closure has no pO2 argument.
        executed_oxygen = (0.0, 1.0, None)
        captured_oxygen = _stored_oxygen_executable_law(
            f"{species_id}.base_reference_pressure_model",
            base_reference_raw,
        )
        base_oxygen = _stored_oxygen_executable_law(base_species_id, base_model)
    except CatalogCompileError:
        return False
    return bool(
        captured.evaluator_family == evidenced_base.evaluator_family
        and captured.coefficients == evidenced_base.coefficients
        and captured.points == evidenced_base.points
        and captured_oxygen == executed_oxygen
        and base_oxygen == executed_oxygen
    )


def _direct_diagnostic_notice(
    *,
    species_id: str,
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator,
) -> dict[str, Any] | None:
    """Notice for the Antoine curve this evaluator runs, or None to refuse.

    ``diagnostic_only`` does not fall through to a certified citation or a
    bound record. The notice is present only when that status, the unfitted
    statement, and the disagreement anchor are complete, and ``evaluate()``
    runs the identity Antoine law.
    """

    if not _diagnostic_identity_law(species_id, model):
        return None
    if (
        evaluator.evaluator_family != "antoine"
        or evaluator.activity_exponent != 0.0
        or evaluator.pO2_exponent != 0.0
        or evaluator.pO2_reference_bar != 1.0
        or evaluator.oxygen_fugacity_channel is not None
        or evaluator.pressure_observable
        is not PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE
    ):
        return None
    coefficients = evaluator.reference_model.coefficients
    if not isinstance(coefficients, Mapping):
        return None
    return _diagnostic_notice_from_model_coefficients(
        executed_species_id=species_id,
        model=model,
        coefficients=coefficients,
    )


def _association_executed_law_notice(
    *,
    species_id: str,
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator,
    species_rows_by_id: Mapping[str, Mapping[str, Any]],
    species_source_account_by_id: Mapping[str, str],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> tuple[bool, Mapping[str, Any] | None]:
    """Notice for the base curve the association closure evaluates.

    The caller has already verified that closure. A diagnostic base must
    carry its notice. A historic base takes the notice from the bound
    record. A certified base has no notice. A diagnostic base whose notice
    cannot be built is refused rather than certified.
    """

    captured = _captured_association_base(evaluator)
    if captured is None:
        return False, None
    base_species_id = model.get("base_vapor_formula")
    if not isinstance(base_species_id, str) or not base_species_id.strip():
        return False, None
    base_species_id = base_species_id.strip()
    base_row = species_rows_by_id.get(base_species_id)
    if not isinstance(base_row, Mapping):
        return False, None
    base_models = base_row.get("pressure_models")
    if not isinstance(base_models, list) or len(base_models) != 1:
        return False, None
    if not isinstance(base_models[0], Mapping):
        return False, None
    base_model = base_models[0]
    if _uses_cited_fe_pure_component_base(
        species_id=species_id,
        model=model,
        evaluator=evaluator,
        base_row=base_row,
    ):
        # The association executes Fe's cited pure-component sidecar, but its
        # admission is grounded in Fe's primary diagnostic law. Keep that
        # identity on the notice so recording FeO does not create a second,
        # carrier-named copy of Fe's law or replace Fe's own evaluator.
        notice = _diagnostic_notice_from_model_coefficients(
            executed_species_id=base_species_id,
            model=base_model,
            coefficients=_mapping(
                base_model.get("coefficients"),
                f"{base_species_id}.pressure_models[0].coefficients",
            ),
        )
        return notice is not None, notice
    if _claims_diagnostic_only(base_species_id, base_model):
        notice = _diagnostic_notice_from_model_coefficients(
            executed_species_id=base_species_id,
            model=base_model,
            coefficients=captured.coefficients,
        )
        return notice is not None, notice
    try:
        observable, bounds = _model_surface(base_species_id, base_model)
    except CatalogCompileError:
        return True, None
    record = _matching_bound_record(
        species_id=base_species_id,
        formula=base_row.get("formula"),
        parent_oxide=base_row.get("parent_oxide"),
        source_account=species_source_account_by_id.get(base_species_id, ""),
        species_basis=base_model.get("species_basis"),
        model=base_model,
        evaluator_family=captured.evaluator_family,
        coefficients=captured.coefficients,
        observable=observable,
        valid_temperature_K=bounds,
        bound_effective_fits=bound_effective_fits,
    )
    if record is None or not _is_diagnostic_bound_record(record):
        return True, None
    notice = _notice_from_bound_record(record)
    return notice is not None, notice


def _zero_activity_melt_executable_is_evidenced(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator,
    validation_anchor_refs: tuple[str, ...],
    source_account: str,
    species_rows_by_id: Mapping[str, Mapping[str, Any]],
    species_source_account_by_id: Mapping[str, str],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> tuple[bool, Mapping[str, Any] | None]:
    """Admit cleaned-melt activity exponent 0 only for a cited executed law.

    Invariant: every cleaned-melt species with activity exponent 0 is refused,
    or admitted only when the pressure ``evaluate()`` computes is a cited
    executed law. A law whose provenance is ``diagnostic_only`` and
    "backsolved from VapoRock, no coefficients fitted" is admitted
    value-identical at authority diagnostic/extrapolated, with a notice. The
    disagreement anchor is evidence the law disagrees with, not the citation.
    A bare ``diagnostic_only`` token does not certify and does not admit.
    A sibling fitted citation cannot launder that status. A provenance
    entry that is not a mapping refuses compilation; it is not skipped
    and it is not read as the absence of a diagnostic claim.

    A certified citation is a nonblank ``observation_id`` or a nonempty
    sequence of nonblank ``observation_ids``, plus residual and anchors.
    ``null``, blanks, and booleans are not citations. The executed pressure
    is the reference curve times the oxygen multiplier the evaluator applies.

    A direct evaluator applies the oxygen law stored on that same model.
    Historic reuse admits only this species' own Antoine law, including that
    oxygen multiplier, when it matches ``bound_effective_fits``. The notice
    comes from the diagnostic marker on that record.

    A gas-association composite calls ``base_reference.log10_pressure()``.
    That call applies no base oxygen multiplier, so it executes only the
    identity law (exponent 0, reference 1 bar, no channel) on the captured
    curve. The notice is the base law's notice. Own-row provenance on the
    association does not evidence that call and cannot admit the composite.
    A non-mapping entry in that provenance still refuses compilation; the
    association branch must not return before that check.
    """

    # Before any branch, including the association return below. That return
    # does not use this list as evidence, so it must not be the first read.
    _normalised_provenance(species_id, model)
    # The captured base is the object the closure evaluates. Association
    # admission is only that executed law; do not fall through to this row's
    # own provenance.
    if _captured_association_base(evaluator) is not None:
        if not _verified_gas_association_base_has_fit_evidence(
            species_id=species_id,
            model=model,
            evaluator=evaluator,
            species_rows_by_id=species_rows_by_id,
            species_source_account_by_id=species_source_account_by_id,
            bound_effective_fits=bound_effective_fits,
        ):
            return False, None
        return _association_executed_law_notice(
            species_id=species_id,
            model=model,
            evaluator=evaluator,
            species_rows_by_id=species_rows_by_id,
            species_source_account_by_id=species_source_account_by_id,
            bound_effective_fits=bound_effective_fits,
        )
    # A row that claims diagnostic_only cannot be certified by a sibling
    # citation or by falling through to a bound record.
    if _claims_diagnostic_only(species_id, model):
        notice = _direct_diagnostic_notice(
            species_id=species_id,
            model=model,
            evaluator=evaluator,
        )
        return notice is not None, notice
    if _has_effective_pressure_reference_fit_evidence(
        species_id=species_id,
        row=row,
        model=model,
        validation_anchor_refs=validation_anchor_refs,
    ):
        return True, None
    reference = evaluator.reference_model
    if reference.physical_composite_ood or reference.thermo_log10_pressure is not None:
        return False, None
    record = _matching_bound_record(
        species_id=species_id,
        formula=row.get("formula"),
        parent_oxide=row.get("parent_oxide"),
        source_account=source_account,
        species_basis=evaluator.species_basis,
        model=model,
        evaluator_family=evaluator.evaluator_family,
        coefficients=reference.coefficients,
        observable=evaluator.pressure_observable,
        valid_temperature_K=evaluator.valid_temperature_K,
        bound_effective_fits=bound_effective_fits,
    )
    if record is None:
        return False, None
    if _is_diagnostic_bound_record(record):
        notice = _notice_from_bound_record(record)
        return notice is not None, notice
    return True, None


def _compile_source_reaction_activity(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    evaluator: CompiledPressureEvaluator | None,
    source_account: str,
    validation_anchor_refs: tuple[str, ...],
    species_rows_by_id: Mapping[str, Mapping[str, Any]],
    species_source_account_by_id: Mapping[str, str],
    bound_effective_fits: frozenset[tuple[object, ...]],
) -> tuple[str | None, ActivityInputDeclaration | None]:
    """Compile the activity-input declaration stored on one compiled species.

    This function reads the selected source reaction and builds
    ``ActivityInputDeclaration`` (component, standard state, missing-evidence
    policy). It does not evaluate pressure. On the
    ``CompiledPressureEvaluator.evaluate()`` path reachable from that
    evaluator, a numeric activity is taken as the first coercible
    ``reaction_inputs.activities`` value in insertion order; that path does
    not match mapping keys to this declaration's ``component_id`` and does
    not read ``reaction_id`` or ``state_fingerprint``.
    ``CompiledPressureEvaluator.evaluate_typed_shadow()`` is the path that
    compares component / standard-state / fingerprint against expected
    values. An activity-dependent model still may not inherit ``a=1`` from
    an evaluator default on either path.
    """

    reaction_id_raw = model.get("source_reaction_id")
    reaction_id = (
        str(reaction_id_raw).strip()
        if isinstance(reaction_id_raw, str) and reaction_id_raw.strip()
        else None
    )
    if (
        evaluator is not None
        and evaluator.evaluator_family == "standard_reaction_term"
        and "activity_exponent" not in model
    ):
        raise CatalogCompileError(
            f"{species_id}: standard_reaction_term requires explicit "
            "activity_exponent; implicit a=1 is forbidden"
        )
    activity_semantics = model.get("activity_semantics")
    if evaluator is not None and evaluator.activity_exponent != 0.0:
        activity_semantics = _required_string(
            activity_semantics,
            f"{species_id}.pressure_models[0].activity_semantics",
        )
        if activity_semantics != "source_reaction_activity":
            raise CatalogCompileError(
                f"{species_id}: activity-dependent evaluator requires "
                "activity_semantics='source_reaction_activity'; got "
                f"{activity_semantics!r}"
            )
    elif evaluator is not None and source_account == "process.cleaned_melt":
        activity_semantics = _required_string(
            activity_semantics,
            f"{species_id}.pressure_models[0].activity_semantics",
        )
        if activity_semantics != "effective_pressure_reference_fit":
            raise CatalogCompileError(
                f"{species_id}: activity-independent melt evaluator requires "
                "activity_semantics='effective_pressure_reference_fit'; got "
                f"{activity_semantics!r}. Pure condensed phases require a "
                "dedicated non-melt source account and identity."
            )
        if (
            evaluator.pressure_observable
            is not PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE
        ):
            raise CatalogCompileError(
                f"{species_id}: activity-independent melt answer must be an "
                "explicit effective-pressure reference fit, never pure P_sat"
            )
        admitted, diagnostic_notice = _zero_activity_melt_executable_is_evidenced(
            species_id=species_id,
            row=row,
            model=model,
            evaluator=evaluator,
            validation_anchor_refs=validation_anchor_refs,
            source_account=source_account,
            species_rows_by_id=species_rows_by_id,
            species_source_account_by_id=species_source_account_by_id,
            bound_effective_fits=bound_effective_fits,
        )
        if not admitted:
            raise CatalogCompileError(
                f"{species_id}: effective-pressure reference fit requires "
                "model provenance with source_id and a nonblank "
                "observation_id or a nonempty sequence of nonblank "
                "observation_ids, backsolve.provenance.generated_by, "
                "backsolve.provenance.fit_objective, a finite non-negative "
                "backsolve.residual_dex, validation.anchor_refs, a "
                "gas-association composite whose captured base curve matches "
                "an evidence-backed fit and whose base oxygen law is the "
                "identity multiplier the closure executes (pO2_exponent 0, "
                "pO2_reference_bar 1, no oxygen channel), or this species' "
                "Antoine law bound to the same formula, parent oxide, source "
                "account, species basis, and oxygen multiplier "
                "(pO2_exponent, pO2_reference_bar, oxygen_fugacity_channel) "
                "as a record in bound_effective_fits"
            )
        if diagnostic_notice is not None:
            # Non-field attribute. t-622 hashes dataclass fields only.
            object.__setattr__(
                evaluator,
                "diagnostic_admission_notice",
                diagnostic_notice,
            )

    if evaluator is not None and (
        activity_semantics == "pure_condensed_phase"
        or evaluator.pressure_observable
        is PressureObservable.PURE_COMPONENT_SATURATION_PRESSURE
    ):
        if activity_semantics != "pure_condensed_phase":
            raise CatalogCompileError(
                f"{species_id}: pure-component saturation requires explicit "
                "activity_semantics='pure_condensed_phase'"
            )
        if source_account == "process.cleaned_melt":
            raise CatalogCompileError(
                f"{species_id}: pure condensed phase cannot use mixed-melt "
                "source account process.cleaned_melt"
            )
        identity = _mapping(
            model.get("pure_condensed_phase_identity"),
            f"{species_id}.pure_condensed_phase_identity",
        )
        identity_component = _required_string(
            identity.get("component_id"),
            f"{species_id}.pure_condensed_phase_identity.component_id",
        )
        identity_phase = _required_string(
            identity.get("phase"),
            f"{species_id}.pure_condensed_phase_identity.phase",
        )
        if identity_phase not in {"condensed_solid", "condensed_liquid"}:
            raise CatalogCompileError(
                f"{species_id}.pure_condensed_phase_identity.phase must be "
                "'condensed_solid' or 'condensed_liquid'"
            )
        identity_account = _required_string(
            identity.get("source_account"),
            f"{species_id}.pure_condensed_phase_identity.source_account",
        )
        if identity_account != source_account:
            raise CatalogCompileError(
                f"{species_id}: pure condensed phase identity source_account "
                f"{identity_account!r} does not match code_metadata "
                f"{source_account!r}"
            )
        if (
            evaluator.pressure_observable
            is PressureObservable.PURE_COMPONENT_SATURATION_PRESSURE
            or (
                evaluator.pressure_observable
                is PressureObservable.TOTAL_MIXTURE_PRESSURE
                and reaction_id is None
            )
        ):
            # An empirical associated-vapour total (for example NO2/N2O4)
            # can still be anchored to one pure condensed component without
            # inventing a source reaction that the correlation never used.
            if _strip_phase_suffix(identity_component) != _strip_phase_suffix(
                str(row.get("formula", species_id))
            ):
                raise CatalogCompileError(
                    f"{species_id}: pure condensed phase component "
                    f"{identity_component!r} does not match species formula"
                )
        else:
            reactions = row.get("source_reactions")
            matched_reactions = (
                [
                    reaction
                    for reaction in reactions
                    if isinstance(reaction, Mapping)
                    and reaction.get("id") == reaction_id
                ]
                if isinstance(reactions, list) and reaction_id is not None
                else []
            )
            condensed_reactants = {
                str(reactant.get("formula", ""))
                for reaction in matched_reactions
                for reactant in reaction.get("reactants", [])
                if isinstance(reactant, Mapping)
                and str(reactant.get("formula", "")).lower().endswith(
                    ("(cr)", "(s)", "(l)", "(liq)", "(solid)")
                )
            }
            if identity_component not in condensed_reactants:
                raise CatalogCompileError(
                    f"{species_id}: pure condensed phase component "
                    f"{identity_component!r} is not a phase-tagged reactant"
                )
    if evaluator is None or evaluator.activity_exponent == 0.0:
        return reaction_id, None
    if reaction_id is None:
        raise CatalogCompileError(
            f"{species_id}: activity-dependent pressure model requires "
            "source_reaction_id"
        )

    reactions = row.get("source_reactions")
    if not isinstance(reactions, list):
        raise CatalogCompileError(
            f"{species_id}: activity-dependent pressure model requires "
            "source_reactions"
        )
    matched = [
        reaction
        for reaction in reactions
        if isinstance(reaction, Mapping) and reaction.get("id") == reaction_id
    ]
    if len(matched) != 1:
        raise CatalogCompileError(
            f"{species_id}: source reaction {reaction_id!r} must resolve once"
        )
    activity_raw = matched[0].get("activity_input")
    if not isinstance(activity_raw, Mapping):
        raise CatalogCompileError(
            f"{species_id}: activity-dependent source reaction {reaction_id!r} "
            "requires activity_input; silent a=1 is forbidden"
        )
    standard_raw = activity_raw.get("standard_state")
    if not isinstance(standard_raw, Mapping):
        raise CatalogCompileError(
            f"{species_id}.{reaction_id}.activity_input.standard_state must be a mapping"
        )

    component_id = _required_string(
        activity_raw.get("component_id"),
        f"{species_id}.{reaction_id}.activity_input.component_id",
    )
    reactants_raw = matched[0].get("reactants")
    if not isinstance(reactants_raw, list):
        raise CatalogCompileError(
            f"{species_id}.{reaction_id}.reactants must be a list"
        )
    reactant_components = {
        _strip_phase_suffix(str(reactant.get("formula", "")))
        for reactant in reactants_raw
        if isinstance(reactant, Mapping)
    }
    if _strip_phase_suffix(component_id) not in reactant_components:
        raise CatalogCompileError(
            f"{species_id}.{reaction_id}.activity_input.component_id "
            f"{component_id!r} is not a selected-reaction reactant"
        )
    activity_model = _required_string(
        activity_raw.get("activity_model"),
        f"{species_id}.{reaction_id}.activity_input.activity_model",
    )
    if activity_model != "provider_reported_thermodynamic_activity":
        raise CatalogCompileError(
            f"{species_id}.{reaction_id}.activity_input.activity_model "
            f"{activity_model!r} is unsupported by catalog channel evaluation"
        )

    def _declared_bool(field: str, default: bool) -> bool:
        value = activity_raw.get(field, default)
        if not isinstance(value, bool):
            raise CatalogCompileError(
                f"{species_id}.{reaction_id}.activity_input.{field} must be boolean"
            )
        return value

    reference_temperature = standard_raw.get("reference_temperature_K")
    if reference_temperature is not None:
        reference_temperature = _finite_positive(
            reference_temperature,
            f"{species_id}.{reaction_id}.activity_input.reference_temperature_K",
        )
    standard_state = StandardStateIdentity(
        convention=_required_string(
            standard_raw.get("convention"),
            f"{species_id}.{reaction_id}.activity_input.standard_state.convention",
        ),
        phase=_required_string(
            standard_raw.get("phase"),
            f"{species_id}.{reaction_id}.activity_input.standard_state.phase",
        ),
        reference_pressure_bar=_finite_positive(
            standard_raw.get("reference_pressure_bar"),
            f"{species_id}.{reaction_id}.activity_input.standard_state.reference_pressure_bar",
        ),
        reference_temperature_K=reference_temperature,
        component_basis=_required_string(
            standard_raw.get("component_basis"),
            f"{species_id}.{reaction_id}.activity_input.standard_state.component_basis",
        ),
    )
    return reaction_id, ActivityInputDeclaration(
        component_id=component_id,
        standard_state=standard_state,
        activity_model=activity_model,
        allow_henrian_upper_bound=_declared_bool(
            "allow_henrian_upper_bound", False
        ),
        compound_bearing=_declared_bool("compound_bearing", False),
        require_assemblage_match=_declared_bool(
            "require_assemblage_match", True
        ),
    )


def _compile_reference_model(
    species_id: str, model: Mapping[str, Any]
) -> _ReferencePressureModel:
    family = _required_string(
        model.get("evaluator_family"), f"{species_id}.reference.evaluator_family"
    )
    coefficients: Mapping[str, Any] = {}
    points: tuple[tuple[float, float], ...] = ()
    if family == "antoine":
        coefficients = _mapping(
            model.get("coefficients"), f"{species_id}.reference.coefficients"
        )
        try:
            _read_antoine_coefficients(coefficients)
        except _AntoineCoefficientRefusal as exc:
            raise CatalogCompileError(
                f"{species_id}.reference.coefficients: {exc}"
            ) from exc
    elif family == "tabulated_equilibrium":
        raw_points = model.get("points")
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            raise CatalogCompileError(
                f"{species_id}: tabulated reference requires at least two points"
            )
        parsed: list[tuple[float, float]] = []
        for index, value in enumerate(raw_points):
            point = _mapping(value, f"{species_id}.points[{index}]")
            parsed.append(
                (
                    _finite_positive(point.get("temperature_K"), "temperature_K"),
                    _finite_positive(point.get("pressure_Pa"), "pressure_Pa"),
                )
            )
        points = tuple(sorted(parsed))
        if len({item[0] for item in points}) != len(points):
            raise CatalogCompileError(f"{species_id}: duplicate table temperature")
    else:
        raise CatalogCompileError(
            f"{species_id}: unsupported reference evaluator {family!r}"
        )
    return _ReferencePressureModel(
        evaluator_family=family,
        coefficients=MappingProxyType(deepcopy(dict(coefficients))),
        points=points,
    )


def _compile_thermo_reference_model(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    evaluator_family: str,
    pressure_kind: str,
    domain_low: float,
    domain_high: float,
    pO2_exponent: float,
    pO2_exponent_declared: bool,
    pO2_reference_bar: float,
) -> tuple[_ReferencePressureModel, float]:
    """Compile nasa7/nasa9/shomate pressure dispatch onto landed thermo modules.

    Modes
    -----
    1. **Pure-component Psat** — gas + condensed polynomials →
       ``P_sat / P° = exp(−(G_gas − G_cond)/(R T))``.
    2. **Source-reaction partial** — balanced ``source_reactions`` entry +
       per-formula thermo → ``K = exp(−ΔG_rxn/(R T))``, then the unit-activity
       partial pressure of the vapor product at ``pO2_reference_bar``.

    Returns ``(reference_model, derived_pO2_exponent)`` where the derived
    exponent is ``−ν_O2/ν_vapor`` for the reaction path (else ``0.0``). The
    outer :class:`CompiledPressureEvaluator` uses that exponent for activity
    corrections away from ``pO2_reference_bar``.

    Phase-transition **locations** are never read from these polynomials;
    Ellingham remains the single home for physical breakpoints.
    """
    phase_props = row.get("phase_properties")
    thermo_by_key = _collect_phase_thermo_records(
        species_id, model, phase_props if isinstance(phase_props, list) else []
    )
    raw_source_reaction_id = model.get("source_reaction_id")
    has_source_reaction = (
        raw_source_reaction_id is not None
        and str(raw_source_reaction_id).strip() != ""
    )
    # Mode selection is driven by the declared pressure observable, not by
    # whether a source_reaction_id happens to be present (fail-closed).
    if pressure_kind == PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE.value:
        if not has_source_reaction:
            raise CatalogCompileError(
                f"{species_id}: equilibrium_partial_pressure requires a "
                "non-empty source_reaction_id"
            )
    elif pressure_kind == PressureObservable.PURE_COMPONENT_SATURATION_PRESSURE.value:
        if has_source_reaction:
            raise CatalogCompileError(
                f"{species_id}: pure_component_saturation_pressure must not "
                "declare source_reaction_id (use equilibrium_partial_pressure "
                "for source-reaction partials)"
            )
    elif has_source_reaction:
        # Other observables: reaction path only when explicitly requested.
        pass
    else:
        # No reaction id and not a pure-psat observable → cannot decide.
        if pressure_kind not in {
            PressureObservable.PURE_COMPONENT_SATURATION_PRESSURE.value,
            PressureObservable.EQUILIBRIUM_PARTIAL_PRESSURE.value,
        }:
            raise CatalogCompileError(
                f"{species_id}: thermo family does not support pressure_kind "
                f"{pressure_kind!r} without source_reaction_id"
            )

    Pstd = _finite_positive(
        model.get("reference_pressure_Pa", _THERMO_REFERENCE_PRESSURE_PA),
        f"{species_id}.reference_pressure_Pa",
    )

    if has_source_reaction:
        reaction_id = _required_string(
            raw_source_reaction_id, f"{species_id}.source_reaction_id"
        )
        reactions = row.get("source_reactions")
        if not isinstance(reactions, list):
            raise CatalogCompileError(
                f"{species_id}: thermo source-reaction path requires source_reactions"
            )
        matched = [
            _mapping(item, f"{species_id}.source_reactions")
            for item in reactions
            if isinstance(item, Mapping) and item.get("id") == reaction_id
        ]
        if len(matched) != 1:
            raise CatalogCompileError(
                f"{species_id}: source reaction {reaction_id!r} must resolve once"
            )
        reaction = matched[0]
        _validate_balanced_reaction(species_id, reaction)
        species_thermo_raw = model.get("species_thermo") or thermo_by_key
        if not isinstance(species_thermo_raw, Mapping):
            raise CatalogCompileError(
                f"{species_id}: species_thermo must be a mapping of formula → record"
            )
        polys: dict[str, Any] = {}
        for formula, rec in species_thermo_raw.items():
            rec_map = _mapping(rec, f"{species_id}.species_thermo[{formula}]")
            rec_map = _resolve_thermo_record(
                rec_map, field=f"{species_id}.species_thermo[{formula}]"
            )
            fam = evaluator_family
            if rec_map.get("evaluator_family") or rec_map.get("evaluator"):
                fam = _normalize_thermo_family(
                    str(rec_map.get("evaluator_family") or rec_map.get("evaluator")),
                    field=f"{species_id}.species_thermo[{formula}].evaluator",
                )
            polys[str(formula)] = _polynomial_from_thermo_record(
                name=f"{species_id}:{formula}",
                family=fam,
                record=rec_map,
            )
        # Target vapor identity: species_id and optional row formula, bare +
        # phase-suffixed spellings.
        target_keys = {str(species_id), _strip_phase_suffix(str(species_id))}
        row_formula = row.get("formula")
        if row_formula is not None and str(row_formula).strip():
            target_keys.add(str(row_formula).strip())
            target_keys.add(_strip_phase_suffix(str(row_formula)))

        base_reference_raw = model.get("base_reference_pressure_model")
        if base_reference_raw is not None:
            # Composite carrier mode reuses the already-grounded liquid-reservoir
            # standard reaction for a monatomic gas, then applies a gas-only CEA
            # exchange reaction.  It never invents a condensed NASA polynomial.
            #
            # Premise: base pressure supplies r_b=p_b/P° at a=1 and pO2_ref.
            # For m B(g)+n O2(g)->ν V(g), dimensionless mass action is
            #   K = r_v^ν/(r_b^m r_O2^n)
            # hence r_v=(K r_b^m r_O2^n)^(1/ν).  K=exp(-ΔG°/RT), with
            # ΔG° from CEA gas polynomials.  Unit check: K and every r are
            # dimensionless; r_v*P° returns Pa.  Sanity: m=ν=1, n=0, K=1
            # exactly recovers the base pressure.
            base_reference = _compile_reference_model(
                species_id,
                _mapping(
                    base_reference_raw,
                    f"{species_id}.base_reference_pressure_model",
                ),
            )
            composition_mode = str(
                model.get("composition_mode", "source_reaction_activity")
            ).strip()
            if composition_mode not in {
                "source_reaction_activity",
                "gas_association_from_effective_base",
            }:
                raise CatalogCompileError(
                    f"{species_id}: unsupported composite composition_mode "
                    f"{composition_mode!r}"
                )
            exchange = _mapping(
                model.get("gas_exchange_reaction"),
                f"{species_id}.gas_exchange_reaction",
            )
            _validate_balanced_reaction(species_id, exchange)
            base_formula = _required_string(
                model.get("base_vapor_formula"), f"{species_id}.base_vapor_formula"
            )

            exchange_terms: list[tuple[float, Any, str]] = []
            target_exchange_nu = 0.0
            base_reactant_nu = 0.0
            exchange_nu_o2 = 0.0
            for sign, key in ((-1.0, "reactants"), (1.0, "products")):
                participants = exchange.get(key)
                if not isinstance(participants, list):
                    raise CatalogCompileError(
                        f"{species_id}: gas_exchange_reaction requires {key}"
                    )
                for item in participants:
                    part = _mapping(item, f"{species_id}.gas_exchange_reaction.{key}")
                    formula = _required_string(
                        part.get("formula"), f"{species_id}.gas_exchange_reaction.formula"
                    )
                    amount = _finite_positive(
                        part.get("stoichiometry"),
                        f"{species_id}.gas_exchange_reaction.stoichiometry",
                    )
                    if formula not in polys:
                        raise CatalogCompileError(
                            f"{species_id}: missing thermo for gas-exchange species {formula!r}"
                        )
                    poly = polys[formula]
                    if getattr(poly, "standard_state", None) != "gas":
                        raise CatalogCompileError(
                            f"{species_id}: gas-exchange species {formula!r} must use gas thermo"
                        )
                    nu = sign * amount
                    exchange_terms.append((nu, poly, formula))
                    formula_keys = {formula, _strip_phase_suffix(formula)}
                    if sign > 0.0 and not formula_keys.isdisjoint(target_keys):
                        target_exchange_nu += amount
                    if sign < 0.0 and _strip_phase_suffix(formula) == _strip_phase_suffix(base_formula):
                        base_reactant_nu += amount
                    if is_dioxygen_formula(formula):
                        exchange_nu_o2 += nu
            if target_exchange_nu <= 0.0 or base_reactant_nu <= 0.0:
                raise CatalogCompileError(
                    f"{species_id}: gas exchange must consume base vapor {base_formula!r} "
                    "and produce the target vapor"
                )

            if composition_mode == "gas_association_from_effective_base":
                if any(
                    reaction.get(side) != exchange.get(side)
                    for side in ("reactants", "products")
                ):
                    raise CatalogCompileError(
                        f"{species_id}: association source reaction must exactly "
                        "match gas_exchange_reaction stoichiometry"
                    )
                if reaction.get("activity_input") is not None:
                    raise CatalogCompileError(
                        f"{species_id}: association from an effective base must "
                        "not apply a second condensed activity"
                    )
                # Premise: the base evaluator already owns the melt/reservoir
                # dependence; this layer adds only m B(g)+n O2(g)->nu V(g).
                # Algebra: e_O2=-nu_O2/nu_V and e_activity=0.  For
                # M+0.5 O2->MO, signed nu_O2=-0.5 gives e_O2=+0.5.
                # Unit check: the channel contributes to dimensionless p/Pstd.
                # Sanity: n=0 derives zero and exactly recovers the base curve.
                final_vapor_nu = target_exchange_nu
                final_nu_o2 = exchange_nu_o2
                derived_activity_exponent = 0.0
            else:
                # Derive final pO2 and activity powers from the atom-balanced
                # source reaction, not from carrier intuition.  If
                # q A_cond -> nu V + n O2, mass action gives
                # p_V proportional to a_A^(q/nu) pO2^(-n/nu).
                final_vapor_nu = 0.0
                final_nu_o2 = 0.0
                condensed_activity_nu = 0.0
                activity_input = _mapping(
                    reaction.get("activity_input"),
                    f"{species_id}.reaction.activity_input",
                )
                activity_component = _required_string(
                    activity_input.get("component_id"),
                    f"{species_id}.reaction.activity_input.component_id",
                )
                components = _source_reaction_components(reaction)
                if components is None:
                    raise CatalogCompileError(
                        f"{species_id}: reaction terms are unreadable"
                    )
                for sign, formula, coefficient in components:
                    amount = float(coefficient)
                    formula_keys = {formula, _strip_phase_suffix(formula)}
                    if sign > 0 and not formula_keys.isdisjoint(target_keys):
                        final_vapor_nu += amount
                    if is_dioxygen_formula(formula):
                        final_nu_o2 += sign * amount
                    if sign < 0 and formula == activity_component:
                        condensed_activity_nu += amount
                if final_vapor_nu <= 0.0 or condensed_activity_nu <= 0.0:
                    raise CatalogCompileError(
                        f"{species_id}: final reaction must consume its declared "
                        "activity component and produce the target vapor"
                    )
                derived_activity_exponent = (
                    condensed_activity_nu / final_vapor_nu
                )
            derived_pO2_exponent = -final_nu_o2 / final_vapor_nu
            declared_activity_exponent = float(model.get("activity_exponent", 0.0) or 0.0)
            if not math.isclose(
                declared_activity_exponent,
                derived_activity_exponent,
                rel_tol=0.0,
                abs_tol=1.0e-9,
            ):
                raise CatalogCompileError(
                    f"{species_id}: activity_exponent {declared_activity_exponent} "
                    f"disagrees with stoichiometry-derived {derived_activity_exponent}"
                )
            if pO2_exponent_declared and not math.isclose(
                pO2_exponent,
                derived_pO2_exponent,
                rel_tol=0.0,
                abs_tol=1.0e-9,
            ):
                raise CatalogCompileError(
                    f"{species_id}: pO2_exponent {pO2_exponent} disagrees with "
                    f"stoichiometry-derived {derived_pO2_exponent}"
                )
            for formula, poly in polys.items():
                _require_poly_covers_domain(
                    species_id=species_id,
                    label=formula,
                    poly=poly,
                    domain_low=domain_low,
                    domain_high=domain_high,
                )

            # Melt-source SiO2(l) -> Si(g) + O2(g) combines the catalog's
            # SiO2 -> SiO + 0.5 O2 reference with the CEA gas-exchange
            # deltaG for SiO -> Si + 0.5 O2. K(T)=exp(-deltaG_standard/RT);
            # K=(p_Si/P_standard)*(p_O2/P_standard)/a_SiO2, so
            # p_Si=P_standard*K*a_SiO2/(p_O2/P_standard). AlO1.5(l) ->
            # Al(g) + 0.75 O2 follows the same law with exponent -0.75.
            # K, oxide activity and pressure ratios are dimensionless;
            # multiplying by P_standard returns Pa. Pure-element sidecars
            # describe saturation at a wall deposit, never this source term.
            # Sanity: lunar low-Ti at 1800 K and pO2=1e-9 bar gives about
            # 1e-9 Pa Si, versus 0.140 Pa from the old sidecar path (8 dex).
            # evaluate() predicts and flags outside the band's limits.
            def _log10_from_composite(temperature_K: float) -> float:
                # Physical composite in pure log space (b-145 regrind).
                #
                # Premise: exchange m B + n O2 <=> ν V gives
                #   (p_V/P°) = (K_ex · (p_B/P°)^m · (p_O2/P°)^n)^{1/ν}
                # Algebra (log10 form, identical when every intermediate is
                # representable):
                #   log10 K_ex = −ΔG°_ex / (R T ln 10)
                #              = −(Σ ν_i g_i°/RT) / ln(10)
                #   log10(p_V/P°) = (1/ν)[log10 K_ex + m log10(p_B/P°)
                #                           + n log10(p_O2/P°)]
                #   log10 p_V(Pa) = log10(p_V/P°) + log10 P°
                # Why log space: cluster carriers (Si3: m=3) at Stage-0 bakeout
                # (~400 K) have K·ratio^m ~ 10^{-349}, which underflows float64
                # to 0 in linear products even though the true log10 P is finite
                # (~−200). The outer CompiledPressureEvaluator still clamps to
                # the float range; only the intermediate arithmetic changes.
                # Units: returns log10(Pa). Sanity: algebraically equivalent to
                # the prior linear products when every intermediate is
                # representable; IEEE-754 bit identity after rearranging through
                # log/pow is unestablished (TiO2_gas @ 1350–2200 K is a
                # representable window, not a bit-identity proof). Si3 @
                # 448.15 K now returns a finite physical log instead of
                # raising CatalogCompileError.
                delta_g_over_RT = 0.0
                for nu, poly, _formula in exchange_terms:
                    state = poly.evaluate(temperature_K)
                    delta_g_over_RT += float(nu) * float(state.g_over_RT)
                log10_K = -delta_g_over_RT / math.log(10.0)
                # Base Antoine is the van't Hoff 1/(T+C) continuation of the
                # fitted liquid-reservoir reaction dH; evaluate at actual T.
                # This call does not apply the base oxygen multiplier.
                # Zero-activity association admission therefore requires that
                # multiplier to be the identity (exponent 0, reference 1 bar,
                # no channel) on both the evidenced base and this reference.
                log10_base_pa = float(base_reference.log10_pressure(temperature_K))
                log10_base_ratio = log10_base_pa - math.log10(Pstd)
                log10_pO2_over_Pstd = math.log10(
                    (pO2_reference_bar * PA_PER_BAR) / Pstd
                )
                log10_target_ratio = (
                    log10_K
                    + base_reactant_nu * log10_base_ratio
                    + (-exchange_nu_o2) * log10_pO2_over_Pstd
                ) / target_exchange_nu
                log10_pressure_pa = log10_target_ratio + math.log10(Pstd)
                if not math.isfinite(log10_pressure_pa):
                    raise CatalogCompileError(
                        f"{species_id}: composite thermo evaluator produced "
                        f"non-finite log10 pressure at T={temperature_K}"
                    )
                return log10_pressure_pa

            compiled_reference = _ReferencePressureModel(
                evaluator_family=evaluator_family,
                coefficients=MappingProxyType({}),
                points=(),
                thermo_log10_pressure=_log10_from_composite,
                physical_composite_ood=True,
            )
            # The closure above calls this object. Admission of a
            # zero-activity association reads it back; a YAML token cannot
            # stand in for it.
            object.__setattr__(compiled_reference, "_association_base", base_reference)
            return compiled_reference, derived_pO2_exponent

        # Stoichiometric (ν, poly, formula) terms: products +, reactants −.
        terms_builders: list[tuple[float, Any, str]] = []
        vapor_candidates: list[tuple[float, str]] = []
        for sign, key in ((-1.0, "reactants"), (1.0, "products")):
            participants = reaction.get(key)
            if not isinstance(participants, list):
                raise CatalogCompileError(
                    f"{species_id}: reaction requires {key}"
                )
            for item in participants:
                part = _mapping(item, f"{species_id}.reaction.{key}")
                formula = _required_string(
                    part.get("formula"), f"{species_id}.reaction.formula"
                )
                amount = _finite_positive(
                    part.get("stoichiometry"),
                    f"{species_id}.reaction.stoichiometry",
                )
                if formula not in polys:
                    raise CatalogCompileError(
                        f"{species_id}: missing thermo for reaction species {formula!r}"
                    )
                poly = polys[formula]
                nu = sign * amount
                terms_builders.append((nu, poly, formula))
                if sign <= 0.0:
                    continue
                # Product matching the target species — must be gas-standard-state.
                formula_keys = {formula, _strip_phase_suffix(formula)}
                if formula_keys.isdisjoint(target_keys):
                    continue
                std = getattr(poly, "standard_state", None)
                if std != "gas":
                    raise CatalogCompileError(
                        f"{species_id}: target vapor product {formula!r} must "
                        f"have gas standard_state; got {std!r}"
                    )
                vapor_candidates.append((amount, formula))
        if len(vapor_candidates) == 0:
            raise CatalogCompileError(
                f"{species_id}: source reaction has no gas product matching "
                f"target species {species_id!r} "
                f"(normalized targets {sorted(target_keys)})"
            )
        if len(vapor_candidates) > 1:
            raise CatalogCompileError(
                f"{species_id}: source reaction has multiple gas products "
                f"matching target species: "
                f"{[f for _, f in vapor_candidates]}"
            )
        vapor_nu = float(vapor_candidates[0][0])
        if vapor_nu <= 0.0:
            raise CatalogCompileError(
                f"{species_id}: vapor stoichiometry must be positive; got {vapor_nu}"
            )

        # ν_O2 from reaction stoich (product positive, reactant negative).
        # Recognize O2 / O2(g) / … — phase suffix must not silently zero this.
        nu_o2 = 0.0
        for nu, _poly, formula in terms_builders:
            if is_dioxygen_formula(formula):
                nu_o2 += nu

        # Outer activity exponent: −ν_O2 / ν_v (0 when no O2 in the reaction).
        derived_pO2_exponent = (
            -nu_o2 / vapor_nu if abs(nu_o2) > 0.0 else 0.0
        )
        # Validate an explicit declaration against stoichiometry (caller also
        # re-checks and fills omitted exponents).
        if pO2_exponent_declared and abs(nu_o2) > 0.0:
            if not math.isclose(
                pO2_exponent, derived_pO2_exponent, rel_tol=0.0, abs_tol=1.0e-9
            ):
                raise CatalogCompileError(
                    f"{species_id}: pO2_exponent {pO2_exponent} disagrees with "
                    f"stoichiometry-derived {derived_pO2_exponent} "
                    f"(−ν_O2/ν_vapor with ν_O2={nu_o2}, ν_vapor={vapor_nu})"
                )
        elif pO2_exponent_declared and abs(nu_o2) == 0.0 and abs(pO2_exponent) > 0.0:
            raise CatalogCompileError(
                f"{species_id}: pO2_exponent {pO2_exponent} declared but "
                "reaction has no O2 participant"
            )

        for formula, poly in polys.items():
            _require_poly_covers_domain(
                species_id=species_id,
                label=formula,
                poly=poly,
                domain_low=domain_low,
                domain_high=domain_high,
            )

        def _log10_from_reaction(temperature_K: float) -> float:
            # K(T) = exp(−ΔG_rxn / RT) from per-species G°/(RT).
            # Derivation (premise → algebra → units → sanity): see
            # reaction_equilibrium_constant in nasa_cea.py.
            states = [
                (nu, poly.evaluate(temperature_K))
                for nu, poly, _formula in terms_builders
            ]
            K = reaction_equilibrium_constant(states, T_K=temperature_K)
            # Unit-activity partial of the vapor product at pO2_reference.
            #
            # For ν_v vapor + ν_O2 O2 (ν_O2 may be 0; sign follows reaction):
            #   K = (p_v/P°)^{ν_v} · (p_O2/P°)^{ν_O2} / a_cond...
            # At a=1, p_O2 = pO2_ref (bar) → p_O2/P° = pO2_ref_bar * 1e5 / P°.
            #   p_v/P° = [ K / (p_O2/P°)^{ν_O2} ]^{1/ν_v}
            #
            # Use stoichiometric ν_O2 in the pre-root division — NOT
            # −pO2_exponent. The declared outer exponent is already
            # −ν_O2/ν_v; using its negation here double-applies 1/ν_v.
            pO2_over_Pstd = (pO2_reference_bar * PA_PER_BAR) / Pstd
            if abs(nu_o2) > 0.0:
                K_eff = K / (pO2_over_Pstd**nu_o2)
            else:
                K_eff = K
            ratio = K_eff ** (1.0 / vapor_nu)
            pressure_pa = ratio * Pstd
            if not math.isfinite(pressure_pa) or pressure_pa <= 0.0:
                raise CatalogCompileError(
                    f"{species_id}: thermo reaction evaluator produced invalid "
                    f"pressure at T={temperature_K}"
                )
            return math.log10(pressure_pa)

        return (
            _ReferencePressureModel(
                evaluator_family=evaluator_family,
                coefficients=MappingProxyType({}),
                points=(),
                thermo_log10_pressure=_log10_from_reaction,
            ),
            derived_pO2_exponent,
        )

    # Pure-component saturation from gas + condensed pair.
    gas_rec = (
        model.get("gas_thermo_record")
        or model.get("thermo_record")
        or thermo_by_key.get("gas")
    )
    condensed_rec = (
        model.get("condensed_thermo_record")
        or thermo_by_key.get("condensed")
        or thermo_by_key.get("condensed_solid")
        or thermo_by_key.get("condensed_liquid")
    )
    if gas_rec is None or condensed_rec is None:
        raise CatalogCompileError(
            f"{species_id}: thermo pure-psat path requires gas + condensed "
            "thermo records (thermo_record/gas_thermo_record + "
            "condensed_thermo_record, or phase_properties entries)"
        )
    gas_map = _mapping(gas_rec, f"{species_id}.gas_thermo")
    cond_map = _mapping(condensed_rec, f"{species_id}.condensed_thermo")
    gas_poly = _polynomial_from_thermo_record(
        name=f"{species_id}:gas",
        family=evaluator_family,
        record=gas_map,
        default_standard_state="gas",
    )
    cond_poly = _polynomial_from_thermo_record(
        name=f"{species_id}:condensed",
        family=evaluator_family,
        record=cond_map,
        default_standard_state="condensed",
    )
    # Standard-state guard (matches NasaCeaPolynomial.pure_psat_over_Pstd).
    if gas_poly.standard_state != "gas":
        raise CatalogCompileError(
            f"{species_id}: pure-psat gas record requires standard_state 'gas'; "
            f"got {gas_poly.standard_state!r}"
        )
    if cond_poly.standard_state == "gas":
        raise CatalogCompileError(
            f"{species_id}: pure-psat condensed record requires condensed "
            f"standard_state; got {cond_poly.standard_state!r}"
        )
    _require_poly_covers_domain(
        species_id=species_id,
        label="gas",
        poly=gas_poly,
        domain_low=domain_low,
        domain_high=domain_high,
    )
    _require_poly_covers_domain(
        species_id=species_id,
        label="condensed",
        poly=cond_poly,
        domain_low=domain_low,
        domain_high=domain_high,
    )

    def _log10_from_psat(temperature_K: float) -> float:
        g_gas = gas_poly.evaluate(temperature_K).g_over_RT
        g_cond = cond_poly.evaluate(temperature_K).g_over_RT
        # P_sat / P° = exp(−(G_gas − G_cond)/(R T))
        ratio = math.exp(-(g_gas - g_cond))
        pressure_pa = ratio * Pstd
        if not math.isfinite(pressure_pa) or pressure_pa <= 0.0:
            raise CatalogCompileError(
                f"{species_id}: thermo pure-psat evaluator produced invalid "
                f"pressure at T={temperature_K}"
            )
        return math.log10(pressure_pa)

    return (
        _ReferencePressureModel(
            evaluator_family=evaluator_family,
            coefficients=MappingProxyType({}),
            points=(),
            thermo_log10_pressure=_log10_from_psat,
        ),
        0.0,
    )


def _collect_phase_thermo_records(
    species_id: str,
    model: Mapping[str, Any],
    phase_properties: Sequence[Any],
) -> dict[str, Mapping[str, Any]]:
    """Gather thermo records from pressure model + phase_properties.

    ``phase_properties`` entries may declare ``evaluator: nasa9`` (or
    ``evaluator_family``) alongside ``thermo_record`` / inline coefficients.
    """
    out: dict[str, Mapping[str, Any]] = {}
    for index, raw in enumerate(phase_properties):
        if not isinstance(raw, Mapping):
            raise CatalogCompileError(
                f"{species_id}.phase_properties[{index}] must be a mapping"
            )
        phase = raw.get("phase") or raw.get("standard_state")
        record = raw.get("thermo_record")
        if record is None and (
            raw.get("segments") is not None or raw.get("coefficients") is not None
        ):
            record = raw
        if record is None:
            continue
        if not isinstance(record, Mapping):
            raise CatalogCompileError(
                f"{species_id}.phase_properties[{index}].thermo_record must be a mapping"
            )
        # Propagate evaluator declaration from the phase row when missing.
        merged = dict(record)
        if "evaluator_family" not in merged and "evaluator" not in merged:
            if raw.get("evaluator_family") is not None:
                merged["evaluator_family"] = raw["evaluator_family"]
            elif raw.get("evaluator") is not None:
                merged["evaluator"] = raw["evaluator"]
        if "standard_state" not in merged and phase is not None:
            merged["standard_state"] = phase
        key = str(phase) if phase is not None else f"phase_{index}"
        out[key] = merged
    # Inline model thermo_record defaults to gas when standard_state says so.
    inline = model.get("thermo_record")
    if isinstance(inline, Mapping):
        std = inline.get("standard_state") or model.get("standard_state") or "gas"
        out.setdefault(str(std), inline)
        if std == "gas":
            out.setdefault("gas", inline)
    return out


def _polynomial_from_thermo_record(
    *,
    name: str,
    family: str,
    record: Mapping[str, Any],
    default_standard_state: str | None = None,
) -> NasaCeaPolynomial | ShomatePolynomial:
    """Build a landed NASA or Shomate polynomial from a catalog thermo record."""
    fam = family
    if record.get("evaluator_family") or record.get("evaluator"):
        fam = _normalize_thermo_family(
            str(record.get("evaluator_family") or record.get("evaluator")),
            field=f"{name}.evaluator",
        )
    standard_state = (
        record.get("standard_state")
        or default_standard_state
    )
    if not isinstance(standard_state, str) or not standard_state.strip():
        raise CatalogCompileError(
            f"{name}: thermo record requires standard_state convention"
        )
    standard_state = standard_state.strip()
    delta_f = record.get("delta_f_H_298_15_J_per_mol")
    delta_f_f = float(delta_f) if delta_f is not None else None
    formula = record.get("formula")
    formula_s = str(formula) if formula is not None else None
    citation = record.get("citation")
    citation_s = str(citation) if citation is not None else None
    Pstd = _finite_positive(
        record.get("reference_pressure_Pa", _THERMO_REFERENCE_PRESSURE_PA),
        f"{name}.reference_pressure_Pa",
    )

    if fam in ("nasa_cea_7", "nasa_cea_9"):
        segments_raw = record.get("segments")
        if not isinstance(segments_raw, list) or not segments_raw:
            raise CatalogCompileError(
                f"{name}: NASA thermo record requires a non-empty segments list"
            )
        segs: list[Any] = []
        for index, seg in enumerate(segments_raw):
            sm = _mapping(seg, f"{name}.segments[{index}]")
            t_min = float(sm.get("T_min_K", sm.get("t_min_K")))
            t_max = float(sm.get("T_max_K", sm.get("t_max_K")))
            if fam == "nasa_cea_7":
                coeffs = sm.get("coefficients") or sm.get("a_coefficients")
                if not isinstance(coeffs, (list, tuple)) or len(coeffs) != 7:
                    raise CatalogCompileError(
                        f"{name}: NASA-7 segment needs 7 coefficients"
                    )
                segs.append(
                    Nasa7Segment(
                        t_min,
                        t_max,
                        tuple(float(c) for c in coeffs),  # type: ignore[arg-type]
                    )
                )
            else:
                coeffs = sm.get("a_coefficients") or sm.get("coefficients")
                if not isinstance(coeffs, (list, tuple)) or len(coeffs) != 7:
                    raise CatalogCompileError(
                        f"{name}: NASA-9 segment needs 7 a-coefficients"
                    )
                try:
                    b1 = float(sm["b1"])
                    b2 = float(sm["b2"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise CatalogCompileError(
                        f"{name}: NASA-9 segment requires b1 and b2"
                    ) from exc
                segs.append(
                    Nasa9Segment(
                        t_min,
                        t_max,
                        tuple(float(c) for c in coeffs),  # type: ignore[arg-type]
                        b1,
                        b2,
                    )
                )
        return NasaCeaPolynomial(
            name=name,
            family=fam,  # type: ignore[arg-type]
            standard_state=standard_state,  # type: ignore[arg-type]
            segments=tuple(segs),
            formula=formula_s,
            delta_f_H_298_15_J_per_mol=delta_f_f,
            citation=citation_s,
            reference_pressure_Pa=Pstd,
        )

    if fam == "shomate":
        segments_raw = record.get("segments")
        segs_s: list[ShomateSegment] = []
        if isinstance(segments_raw, list) and segments_raw:
            for index, seg in enumerate(segments_raw):
                sm = _mapping(seg, f"{name}.segments[{index}]")
                t_min = float(sm.get("T_min_K", sm.get("range_K", [None, None])[0]))
                t_max = float(sm.get("T_max_K", sm.get("range_K", [None, None])[1]))
                coeffs_raw = sm.get("coefficients") or sm.get("coeffs")
                coeffs = coefficients_from_mapping(coeffs_raw)
                segs_s.append(
                    ShomateSegment(t_min, t_max, coeffs)  # type: ignore[arg-type]
                )
        else:
            # Single-segment form: coefficients + valid domain on the record.
            domain = record.get("valid_domain") or record.get("range_K")
            if isinstance(domain, Mapping) and "temperature_K" in domain:
                bounds = domain["temperature_K"]
                t_min, t_max = float(bounds[0]), float(bounds[1])
            elif isinstance(domain, (list, tuple)) and len(domain) == 2:
                t_min, t_max = float(domain[0]), float(domain[1])
            else:
                raise CatalogCompileError(
                    f"{name}: Shomate record needs segments or valid temperature bounds"
                )
            coeffs_raw = record.get("coefficients") or record.get("coeffs")
            coeffs = coefficients_from_mapping(coeffs_raw)
            segs_s.append(
                ShomateSegment(t_min, t_max, coeffs)  # type: ignore[arg-type]
            )
        return ShomatePolynomial(
            name=name,
            standard_state=standard_state,  # type: ignore[arg-type]
            segments=tuple(segs_s),
            formula=formula_s,
            delta_f_H_298_15_J_per_mol=delta_f_f,
            citation=citation_s,
            reference_pressure_Pa=Pstd,
        )

    raise CatalogCompileError(f"{name}: unsupported thermo family {fam!r}")


def _validate_balanced_reaction(species_id: str, reaction: Mapping[str, Any]) -> None:
    reactants = reaction.get("reactants")
    products = reaction.get("products")
    if not isinstance(reactants, list) or not reactants:
        raise CatalogCompileError(f"{species_id}: reaction requires reactants")
    if not isinstance(products, list) or not products:
        raise CatalogCompileError(f"{species_id}: reaction requires products")
    balance: dict[str, float] = {}
    for sign, participants in ((-1.0, reactants), (1.0, products)):
        for item in participants:
            participant = _mapping(item, f"{species_id}.reaction participant")
            formula = _required_string(
                participant.get("formula"), f"{species_id}.reaction.formula"
            )
            amount = _finite_positive(
                participant.get("stoichiometry"),
                f"{species_id}.reaction.stoichiometry",
            )
            for element, count in _formula_atoms(formula).items():
                balance[element] = balance.get(element, 0.0) + sign * amount * count
    unbalanced = {key: value for key, value in balance.items() if abs(value) > 1.0e-9}
    if unbalanced:
        raise CatalogCompileError(
            f"{species_id}: source reaction is not atom balanced: {unbalanced}"
        )


def _formula_atoms(formula: str) -> dict[str, float]:
    cleaned = re.sub(r"\([^)]*\)$", "", formula.strip())
    matches = list(re.finditer(r"([A-Z][a-z]?)(\d+(?:\.\d+)?|\.\d+)?", cleaned))
    if not matches or "".join(match.group(0) for match in matches) != cleaned:
        raise CatalogCompileError(f"unsupported reaction formula {formula!r}")
    atoms: dict[str, float] = {}
    for match in matches:
        atoms[match.group(1)] = atoms.get(match.group(1), 0.0) + float(
            match.group(2) or 1.0
        )
    return atoms


def _legacy_species_row(
    *,
    species_id: str,
    row: Mapping[str, Any],
    model: Mapping[str, Any],
    routing: Mapping[str, Any],
    kinetics: Mapping[str, Any],
    code: Mapping[str, Any],
) -> dict[str, Any]:
    result = deepcopy(dict(row))
    result.pop("pressure_models", None)
    result.pop("source_reactions", None)
    result.pop("validation", None)
    result["fit_target"] = model.get(
        "compatibility_fit_target",
        model.get("fit_target", model.get("evaluator_family")),
    )
    domain = _mapping(model.get("valid_domain"), "valid_domain")
    if not model.get("compatibility_omit_valid_range_K"):
        # Accept both temperature_K:[lo,hi] and CEA-ingest T_min_K/T_max_K.
        compatibility_range = model.get("compatibility_valid_range_K")
        if compatibility_range is not None:
            if (
                not isinstance(compatibility_range, Sequence)
                or isinstance(compatibility_range, (str, bytes))
                or len(compatibility_range) != 2
            ):
                raise CatalogCompileError(
                    f"{species_id}.compatibility_valid_range_K must be [low, high]"
                )
            low = _finite_positive(
                compatibility_range[0],
                f"{species_id}.compatibility_valid_range_K[0]",
            )
            high = _finite_positive(
                compatibility_range[1],
                f"{species_id}.compatibility_valid_range_K[1]",
            )
            if high <= low:
                raise CatalogCompileError(
                    f"{species_id}.compatibility_valid_range_K must be increasing"
                )
        else:
            low, high = _domain_temperature_bounds(
                domain, field=f"{species_id}.valid_domain"
            )
        result["valid_range_K"] = [low, high]
    evaluator_family = model.get("evaluator_family")
    reference = (
        _mapping(model.get("reference_pressure_model"), "reference_pressure_model")
        if evaluator_family == "standard_reaction_term"
        else model
    )
    compatibility_antoine = model.get("compatibility_antoine")
    if compatibility_antoine is not None:
        # The schema-v2 evaluator may move from a pure-component Antoine row to
        # an activity-corrected standard reaction without changing the legacy
        # backend projection.  Keeping that compatibility row explicit prevents
        # the catalog migration from changing the pre-RG effective-pressure seam.
        compatibility_coefficients = _mapping(
            compatibility_antoine, f"{species_id}.compatibility_antoine"
        )
        if set(compatibility_coefficients) != {"A", "B", "C"}:
            raise CatalogCompileError(
                f"{species_id}.compatibility_antoine must contain exactly A, B, C"
            )
        for coefficient_name in ("A", "B", "C"):
            coefficient_value = compatibility_coefficients[coefficient_name]
            if isinstance(coefficient_value, bool) or not isinstance(
                coefficient_value, (int, float)
            ) or not math.isfinite(float(coefficient_value)):
                raise CatalogCompileError(
                    f"{species_id}.compatibility_antoine.{coefficient_name} "
                    "must be a finite number"
                )
        result["antoine"] = deepcopy(dict(compatibility_coefficients))
    elif (
        reference.get("evaluator_family") == "antoine"
        and not model.get("compatibility_omit_antoine")
    ):
        result["antoine"] = deepcopy(dict(_mapping(reference.get("coefficients"), "coefficients")))
    elif (
        model.get("availability") != "unavailable_pending_acquisition"
        and not model.get("compatibility_omit_antoine")
    ):
        result["reference_pressure_model"] = deepcopy(dict(reference))
    alpha = kinetics.get("evaporation_alpha")
    if isinstance(alpha, Mapping) and alpha.get("status") == "no_data":
        legacy_policy = alpha.get("compatibility_policy_field")
        if legacy_policy is not None:
            result["evaporation_alpha_policy"] = deepcopy(legacy_policy)
    elif alpha is not None:
        result["evaporation_alpha"] = deepcopy(alpha)
    if "condensation_temperature_C" in routing:
        result["condensation_T_C"] = deepcopy(routing["condensation_temperature_C"])
    if (
        "condensation_reference_at_1mbar_C" in routing
        and not code.get("compatibility_condensation_reference_top_level_only")
    ):
        result["condensation_T_C_at_1mbar"] = deepcopy(
            routing["condensation_reference_at_1mbar_C"]
        )
    compatibility_fields = routing.get("compatibility_fields", {})
    if isinstance(compatibility_fields, Mapping):
        result.update(deepcopy(dict(compatibility_fields)))
    # b-133 namespace bridge: the builtin pressure provider consumes the
    # compatibility projection, while P carrier eligibility is authoritative
    # in schema-v2 code_metadata.  Project only this family's stage boundary so
    # the retired P2O5_gas tombstone and the six live stage-0 carriers cannot be
    # mistaken for unrestricted hot-train rows.
    if code.get("chemical_family") == "phosphorus_carrier":
        result["hot_train_applicability"] = deepcopy(
            code.get("hot_train_applicability")
        )
    legacy_extrapolation = model.get("legacy_extrapolation_policy")
    if legacy_extrapolation is not None:
        result["extrapolation_policy"] = deepcopy(legacy_extrapolation)
    field_order = _LEGACY_FIELD_ORDER.get(species_id, ())
    return {
        key: result[key]
        for key in (*field_order, *result)
        if key in result
    }


def _model_surface(
    species_id: str, model: Mapping[str, Any]
) -> tuple[PressureObservable, tuple[float, float]]:
    try:
        observable = PressureObservable(
            _required_string(
                model.get("pressure_kind"), f"{species_id}.pressure_kind"
            )
        )
    except ValueError as exc:
        raise CatalogCompileError(
            f"{species_id}: unknown pressure observable {model.get('pressure_kind')!r}"
        ) from exc
    domain = _mapping(model.get("valid_domain"), f"{species_id}.valid_domain")
    low, high = _domain_temperature_bounds(
        domain, field=f"{species_id}.valid_domain"
    )
    return observable, (low, high)


def _pressure_model_availability(
    model: Mapping[str, Any],
    species_id: str,
) -> PressureModelAvailability:
    raw = model.get("availability", PressureModelAvailability.AVAILABLE.value)
    if not isinstance(raw, str):
        raise CatalogCompileError(
            f"{species_id}.pressure_models[0].availability must be a scalar enum"
        )
    try:
        return PressureModelAvailability(raw)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in PressureModelAvailability)
        raise CatalogCompileError(
            f"{species_id}.pressure_models[0].availability must be one of {allowed}"
        ) from exc


def _compile_fiat_routing(
    family_id: str, routing: Mapping[str, Any]
) -> CompiledFiatRouting:
    destination = _required_string(
        routing.get("process_or_terminal_destination"),
        f"{family_id}.fiat_routing.process_or_terminal_destination",
    )
    capture_policy = _required_string(
        routing.get("engineering_capture_policy"),
        f"{family_id}.fiat_routing.engineering_capture_policy",
    )
    plant_bin_value = routing.get("plant_bin")
    if plant_bin_value is not None and not isinstance(plant_bin_value, str):
        raise CatalogCompileError(
            f"{family_id}.fiat_routing.plant_bin must be a string or null"
        )
    products = routing.get("products_and_coproducts")
    if not isinstance(products, list):
        raise CatalogCompileError(
            f"{family_id}.fiat_routing.products_and_coproducts must be a list"
        )
    return CompiledFiatRouting(
        process_or_terminal_destination=destination,
        engineering_capture_policy=capture_policy,
        plant_bin=plant_bin_value,
        products_and_coproducts=tuple(deepcopy(products)),
        raw=MappingProxyType(deepcopy(dict(routing))),
    )


def _compile_vaporisation_coefficients(
    family_id: str, kinetics: Mapping[str, Any]
) -> CompiledVaporisationCoefficients:
    _validate_kinetics(family_id, kinetics)
    evaporation_alpha = _mapping(
        kinetics.get("evaporation_alpha"),
        f"{family_id}.vaporisation_coefficients.evaporation_alpha",
    )
    alpha_domain = _mapping(
        kinetics.get("alpha_domain_and_uncertainty"),
        f"{family_id}.vaporisation_coefficients.alpha_domain_and_uncertainty",
    )
    return CompiledVaporisationCoefficients(
        extrapolation_policy=DEFAULT_EXTRAPOLATION_POLICY,
        out_of_range_status=OUT_OF_RANGE_STATUS,
        acquisition_flag=_required_string(
            kinetics.get("acquisition_flag"),
            f"{family_id}.vaporisation_coefficients.acquisition_flag",
        ),
        evaporation_alpha=MappingProxyType(deepcopy(dict(evaporation_alpha))),
        alpha_domain_and_uncertainty=MappingProxyType(
            deepcopy(dict(alpha_domain))
        ),
    )


def _compile_code_metadata(
    family_id: str, code: Mapping[str, Any]
) -> CompiledCodeMetadata:
    aliases = code.get("canonical_aliases")
    if not isinstance(aliases, list) or not all(
        isinstance(alias, str) and alias.strip() for alias in aliases
    ):
        raise CatalogCompileError(
            f"{family_id}.code_metadata.canonical_aliases must be a string list"
        )
    return CompiledCodeMetadata(
        formula_id=_required_string(
            code.get("formula_id"), f"{family_id}.code_metadata.formula_id"
        ),
        source_account=_required_string(
            code.get("source_account"), f"{family_id}.code_metadata.source_account"
        ),
        request_rule=_required_string(
            code.get("request_rule"), f"{family_id}.code_metadata.request_rule"
        ),
        solve_group_id=_required_string(
            code.get("solve_group_id"), f"{family_id}.code_metadata.solve_group_id"
        ),
        canonical_aliases=tuple(alias.strip() for alias in aliases),
        compatibility_projection=_required_string(
            code.get("compatibility_projection"),
            f"{family_id}.code_metadata.compatibility_projection",
        ),
        hot_train_applicability=_required_string(
            code.get("hot_train_applicability"),
            f"{family_id}.code_metadata.hot_train_applicability",
        ),
        raw=MappingProxyType(deepcopy(dict(code))),
    )


def _assert_alpha_provenance_not_vaporock(
    family_id: str, alpha: Mapping[str, Any]
) -> None:
    """Scan named provenance fields for VapoRock-fit alpha sources (SC-50).

    ``assert_alpha_source_not_vaporock`` also runs from kinetics-anchor
    loaders; this compile-time scan is the catalog's copy of that denial.
    It inspects only these keys on this mapping:

    * outer alpha: ``source``, ``provenance``, ``citation``, ``source_note``
    * nested ``value`` mapping: ``cite``, ``source``, ``provenance``,
      ``citation``, ``source_note``
    * ``competing_sources[i]``: ``source``, ``provenance``, ``citation``,
      ``source_note``

    Keys outside those names are not scanned. ``parse_alpha_contract`` may
    retain extra fields on a scalar specification; those extra fields are
    denied here only when their names match the nested set above.
    """

    from simulator.vapour_rail.kinetics_anchors import (
        KineticsAnchorError,
        assert_alpha_source_not_vaporock,
    )

    def _check(source: Any, *, field: str) -> None:
        if source is None:
            return
        try:
            assert_alpha_source_not_vaporock(str(source))
        except KineticsAnchorError as exc:
            raise CatalogCompileError(
                f"{family_id}.vaporisation_coefficients.evaporation_alpha"
                f".{field}: {exc}"
            ) from exc

    # source_note is a supported provenance shape (kinetics_anchors loader);
    # omitting it lets VapoRock-fit alphas bypass compile via
    # {value, source_note} contracts.
    for key in ("source", "provenance", "citation", "source_note"):
        if key in alpha:
            _check(alpha.get(key), field=key)
    value = alpha.get("value")
    if isinstance(value, Mapping):
        for key in ("cite", "source", "provenance", "citation", "source_note"):
            if key in value:
                _check(value.get(key), field=f"value.{key}")
    competing = alpha.get("competing_sources")
    if isinstance(competing, list):
        for index, item in enumerate(competing):
            if not isinstance(item, Mapping):
                continue
            for key in ("source", "provenance", "citation", "source_note"):
                if key in item:
                    _check(item.get(key), field=f"competing_sources[{index}].{key}")


def _validate_kinetics(family_id: str, kinetics: Mapping[str, Any]) -> None:
    if kinetics.get("extrapolation_policy") != DEFAULT_EXTRAPOLATION_POLICY:
        raise CatalogCompileError(
            f"{family_id}: extrapolation_policy must be {DEFAULT_EXTRAPOLATION_POLICY}"
        )
    if kinetics.get("out_of_range_status") != OUT_OF_RANGE_STATUS:
        raise CatalogCompileError(
            f"{family_id}: out_of_range_status must be {OUT_OF_RANGE_STATUS}"
        )
    _required_string(kinetics.get("acquisition_flag"), f"{family_id}.acquisition_flag")
    alpha_contract = kinetics.get("evaporation_alpha")
    try:
        parse_alpha_contract(alpha_contract)
    except AlphaSpecError as exc:
        raise CatalogCompileError(
            f"{family_id}.vaporisation_coefficients.evaporation_alpha: {exc}"
        ) from exc
    if isinstance(alpha_contract, Mapping):
        if "value" in alpha_contract:
            # Legacy measured/analytical rows predate typed authority status and
            # keep their established behavior. Once a row declares a status,
            # fail closed on misspellings or invented authority classes.
            authority_status = str(alpha_contract.get("status") or "").strip()
            if authority_status and authority_status not in {
                "analytical_upper_bound",
                "diagnostic_upper_bound",
            }:
                raise CatalogCompileError(
                    f"{family_id}.vaporisation_coefficients.evaporation_alpha.status "
                    f"has unsupported authority class {authority_status!r}"
                )
        _assert_alpha_provenance_not_vaporock(family_id, alpha_contract)


def _anchor_refs_from_validation(
    validation: Mapping[str, Any], species_id: str
) -> tuple[str, ...]:
    """Return stripped string anchors; refuse non-string or blank members."""

    anchors = validation.get("anchor_refs")
    if not isinstance(anchors, list):
        raise CatalogCompileError(
            f"{species_id}: validation.anchor_refs must be a list"
        )
    compiled: list[str] = []
    for index, item in enumerate(anchors):
        if not isinstance(item, str) or not item.strip():
            raise CatalogCompileError(
                f"{species_id}: validation.anchor_refs[{index}] must be a "
                "non-empty string"
            )
        compiled.append(item.strip())
    return tuple(compiled)


def _validation_status(
    validation: Mapping[str, Any], species_id: str
) -> ValidationStatus:
    try:
        status = ValidationStatus(validation.get("status"))
    except ValueError as exc:
        raise CatalogCompileError(
            f"{species_id}: validation.status must be pending_validation or validated"
        ) from exc
    anchors = _anchor_refs_from_validation(validation, species_id)
    if status is ValidationStatus.VALIDATED and not anchors:
        raise CatalogCompileError(
            f"{species_id}: validated rows require at least one non-empty "
            "string anchor reference"
        )
    return status


def _interpolate_log_pressure(
    points: tuple[tuple[float, float], ...], temperature_K: float
) -> float:
    if temperature_K <= points[0][0]:
        left, right = points[0], points[1]
    elif temperature_K >= points[-1][0]:
        left, right = points[-2], points[-1]
    else:
        for left, right in zip(points, points[1:]):
            if left[0] <= temperature_K <= right[0]:
                break
    fraction = (temperature_K - left[0]) / (right[0] - left[0])
    return math.log10(left[1]) + fraction * (
        math.log10(right[1]) - math.log10(left[1])
    )


def _mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CatalogCompileError(f"{field_name} must be a mapping")
    return value


def _required_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogCompileError(f"{field_name} must be a non-empty string")
    return value.strip()


def _finite_real(value: Any, field_name: str) -> float:
    """Coerce a finite real, including zero and negatives; refuse bool/NaN/inf."""

    if isinstance(value, bool):
        raise CatalogCompileError(f"{field_name} must be numeric, not boolean")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogCompileError(f"{field_name} must be numeric") from exc
    if not math.isfinite(result):
        raise CatalogCompileError(f"{field_name} must be finite")
    return result


def _evaluation_pO2_bar_used(
    *,
    o2_potential: Any | None,
    pO2_bar: float | None,
) -> float | None:
    if o2_potential is not None:
        used = getattr(o2_potential, "legacy_pO2_bar", None)
        if used is not None:
            try:
                value = float(used)
            except (TypeError, ValueError):
                value = None
            else:
                if math.isfinite(value) and value > 0.0:
                    return value
    if pO2_bar is None:
        return None
    try:
        raw = float(pO2_bar)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(raw) or raw <= 0.0:
        return None
    return validate_physical_pO2_bar(raw)


def _pO2_floor_inversion_notice(
    *,
    species_id: str,
    pressure_pa: float,
    pO2_exponent: float,
    pO2_bar_used: float | None,
    was_clamped: bool,
) -> Mapping[str, Any] | None:
    """Reuse the builtin floor notice; lazy import avoids catalog cycle."""

    if pO2_bar_used is None:
        return None
    from engines.builtin.vapor_pressure import (
        melt_dissociation_pO2_floor_inversion_notice,
    )

    try:
        fO2_log = math.log10(float(pO2_bar_used))
    except (TypeError, ValueError):
        fO2_log = None
    if fO2_log is not None and not math.isfinite(fO2_log):
        fO2_log = None
    return melt_dissociation_pO2_floor_inversion_notice(
        species=str(species_id),
        pressure_Pa=float(pressure_pa),
        pO2_bar_used=float(pO2_bar_used),
        pO2_exponent=pO2_exponent,
        pressure_rail=None,
        fO2_log=fO2_log,
        was_clamped=bool(was_clamped),
    )


def _finite_positive(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise CatalogCompileError(f"{field_name} must be numeric, not boolean")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogCompileError(f"{field_name} must be numeric") from exc
    if not math.isfinite(result) or result <= 0.0:
        raise CatalogCompileError(f"{field_name} must be finite and positive")
    return result
