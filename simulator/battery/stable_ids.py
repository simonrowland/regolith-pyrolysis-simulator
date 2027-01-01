"""Content-stable observation / point id fragments (F4 / S15 R-ord).

Durable ids must not embed list ordinals (segment-N, row=N, ::point:N).
Key by published temperature, column/field name, or closed T-bounds instead.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Mapping

from simulator.battery.enums import Engine, Quantity, Rail


_ENGINE_ID_VALUES = frozenset(item.value for item in Engine)
_QUANTITY_ID_VALUES = frozenset(item.value for item in Quantity)
_RAIL_ID_VALUES = frozenset(item.value for item in Rail)


class PinChannel(StrEnum):
    INTERNAL_ANALYTICAL = "internal-analytical"
    NASA_CEA_9 = "nasa_cea_9"
    VAPOUR_RAIL_PSAT = "vapour_rail_psat"
    ELLINGHAM = "ellingham"
    NASA_CEA_VS_ELLINGHAM = "nasa_cea_vs_ellingham"
    VAPOROCK = "vaporock"
    MASS_SPEC = "mass_spec"
    MELTS = "melts"
    ALPHAMELTS = "alphamelts"
    THERMOENGINE = "thermoengine"
    MAGEMIN = "magemin"
    OPENIMCC = "openimcc"
    TABLE_SELF_CHECK = "table_self_check"


CHANNEL_NASA_CEA = PinChannel.NASA_CEA_9.value
CHANNEL_ELLINGHAM = PinChannel.ELLINGHAM.value
CHANNEL_CEA_VS_ELLINGHAM = PinChannel.NASA_CEA_VS_ELLINGHAM.value
CHANNEL_VAPOUR_RAIL_PSAT = PinChannel.VAPOUR_RAIL_PSAT.value
CHANNEL_TABLE_SELF_CHECK = PinChannel.TABLE_SELF_CHECK.value
QUANTITY_DELTA_FG_KJ_MOL = "delta_fG_kJ_mol"
QUANTITY_DELTA_FG_KJ_PER_MOL_O2 = "delta_fG_kJ_per_mol_O2"
QUANTITY_LOG10_KF = "log10_Kf"
QUANTITY_LOG10_PSAT = "log10_Psat_over_P0"

_COMPILATION_COMPARISON_CHANNELS = frozenset(
    {
        CHANNEL_NASA_CEA,
        CHANNEL_ELLINGHAM,
        CHANNEL_CEA_VS_ELLINGHAM,
        CHANNEL_VAPOUR_RAIL_PSAT,
        PinChannel.TABLE_SELF_CHECK.value,
    }
)
_COMPILATION_COMPARISON_QUANTITIES = frozenset(
    {
        QUANTITY_DELTA_FG_KJ_MOL,
        QUANTITY_DELTA_FG_KJ_PER_MOL_O2,
        QUANTITY_LOG10_KF,
        QUANTITY_LOG10_PSAT,
    }
)
_SERIES_POINT_SUFFIX_PATTERN = re.compile(
    r"^(?P<temperature>[^:]+)(?::row=(?P<row>[^:]*))?"
    r"(?::h=(?P<digest>[^:]+))?$"
)
_LEGACY_WRAPPED_REFERENCE_PATTERN = re.compile(
    r"^(?P<prefix>[^:]+)::(?P<reference>.+)::(?P<engine>"
    + "|".join(re.escape(engine.value) for engine in Engine)
    + r")$"
)
SeriesPointIdParts = tuple[str, str, str, str, str]


@dataclass(frozen=True)
class AmbiguousSeriesPointId:
    """Possible parses when a source prefix cannot be distinguished from a record."""

    candidates: tuple[SeriesPointIdParts, ...]


def parse_series_point_id(
    value: object,
) -> SeriesPointIdParts | AmbiguousSeriesPointId | None:
    """Parse a stored point id without guessing whether its prefix is a source."""

    if not isinstance(value, str):
        return None
    record_prefix, marker, suffix = value.partition("::T=")
    if not marker:
        return None
    match = _SERIES_POINT_SUFFIX_PATTERN.fullmatch(suffix)
    if match is None:
        return None
    tail = (
        match.group("temperature"),
        match.group("row") or "",
        match.group("digest") or "",
    )
    source_stripped = ("", record_prefix, *tail)
    source, separator, record = record_prefix.partition("::")
    if not separator or not source or not record:
        return source_stripped
    source_prefixed = (source, record, *tail)
    return AmbiguousSeriesPointId((source_stripped, source_prefixed))


def _identity_interpretations(value: object) -> tuple[str, ...]:
    """Return identities carried by scorer, compilation, and legacy keys."""

    if not isinstance(value, str):
        return ()
    from simulator.battery.score import NO_HEADLINE_RAIL_TOKEN, _residual_key_parts

    identities: list[str] = []
    pending = [value]
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        if current.startswith("engine:"):
            marker, separator, suffix = current.partition(":")
            engine, separator, reference = suffix.partition(":")
            if marker == "engine" and separator and engine and reference:
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)

        # Compilation comparison keys put the referenced observation in
        # field two; residual keys put it in the head. Recognize the former
        # before the generic four-field residual grammar so the compilation
        # id cannot be mistaken for the observation identity.
        comparison_fields = current.rsplit("::", 2)
        if len(comparison_fields) == 3:
            comparison_prefix, comparison_channel, comparison_quantity = (
                comparison_fields
            )
            _compilation_id, separator, reference = comparison_prefix.partition(
                "::"
            )
            if (
                separator
                and _compilation_id
                and reference
                and comparison_channel in _COMPILATION_COMPARISON_CHANNELS
                and comparison_quantity
                in _COMPILATION_COMPARISON_QUANTITIES
                and (
                    _residual_temperature_parts(reference) is not None
                    or parse_series_point_id(reference) is not None
                )
            ):
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)
                continue

        legacy_fields = current.split("::")
        if len(legacy_fields) in {4, 7}:
            source, record_temperature, engine, quantity = legacy_fields[:4]
            temperature_parts = _residual_temperature_parts(record_temperature)
            has_pin_suffix = len(legacy_fields) == 4 or (
                all(legacy_fields[4:6])
                and legacy_fields[6] in _ENGINE_ID_VALUES
            )
            if (
                source
                and quantity
                and (quantity in _QUANTITY_ID_VALUES or len(legacy_fields) == 7)
                and temperature_parts is not None
                and engine in _ENGINE_ID_VALUES
                and has_pin_suffix
            ):
                record, _temperature = temperature_parts
                for identity in (
                    f"{source}::{record_temperature}",
                    f"{source}::{record}",
                    record,
                ):
                    if identity not in identities:
                        identities.append(identity)
                    pending.append(identity)
                continue

        residual_parts = _residual_key_parts(current)
        point_id = current
        is_residual_key = (
            residual_parts is not None
            and residual_parts[1] in _QUANTITY_ID_VALUES | {"quantity_unknown"}
            and residual_parts[2] in _RAIL_ID_VALUES | {NO_HEADLINE_RAIL_TOKEN}
        )
        if is_residual_key and residual_parts is not None:
            head, _quantity, _rail, _engine = residual_parts
            if head and head not in identities:
                identities.append(head)
            if head != current:
                pending.append(head)
            point_id = head
        else:
            wrapped = _LEGACY_WRAPPED_REFERENCE_PATTERN.fullmatch(current)
            # A synthetic vapour pin wraps a species, not a catalog reference.
            if wrapped is not None and wrapped["prefix"] != "vapour_rail_validation_pins":
                reference = wrapped.group("reference")
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)
        temperature_reference = temperature_identity_parts(point_id)
        if temperature_reference is not None:
            identity = temperature_reference[0]
            if identity and identity not in identities:
                identities.append(identity)
        temperature_parts = _residual_temperature_parts(point_id)
        if temperature_parts is not None:
            point_id = temperature_parts[0]
        parsed = parse_series_point_id(point_id)
        if isinstance(parsed, AmbiguousSeriesPointId):
            candidates = parsed.candidates
        elif parsed is not None:
            candidates = (parsed,)
        else:
            continue
        for source, record, _temperature, _row, _digest in candidates:
            for identity in (f"{source}::{record}" if source else record, record):
                if identity and identity not in identities:
                    identities.append(identity)
    return tuple(identities)


def temperature_identity_parts(value: str) -> tuple[str, str] | None:
    """Return the record and temperature from a point id or legacy ``record:T=`` id."""

    point = parse_series_point_id(value)
    if isinstance(point, tuple):
        source, record, temperature, _row, _digest = point
        return (f"{source}::{record}" if source else record, temperature)
    if isinstance(point, AmbiguousSeriesPointId):
        return None
    parts = _residual_temperature_parts(value)
    if parts is None:
        return None
    prefix, temperature = parts
    return (prefix, str(temperature))


def residual_temperature(value: object) -> Decimal | None:
    """Read a residual ``:T=`` suffix without consuming a stored point suffix."""

    parts = _residual_temperature_parts(value)
    return None if parts is None else parts[1]


def _residual_temperature_parts(value: object) -> tuple[str, Decimal] | None:
    """Split one numeric residual temperature suffix from its identity."""

    if not isinstance(value, str):
        return None
    index = value.rfind(":T=")
    if index <= 0 or value[index - 1] == ":":
        return None
    token = value[index + 3 :]
    if not token or ":" in token:
        return None
    try:
        temperature = Decimal(token)
    except InvalidOperation:
        return None
    return (value[:index], temperature) if temperature.is_finite() else None


def temperature_token(value: Any) -> str:
    """Canonical temperature fragment for an id (as-published when given a str)."""

    if value is None:
        raise ValueError("temperature token is required for a content-stable id")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("temperature token is empty")
        return text
    if isinstance(value, Decimal):
        return format(value, "f")
    return format(Decimal(str(value)), "f")


def phase_window_suffix(
    quantity: str,
    *,
    lower_K: Any = None,
    upper_K: Any = None,
) -> str:
    """JANAF series segment key from closed T-bounds, not ordinal segment index."""

    lo = "open" if lower_K is None else temperature_token(lower_K)
    hi = "open" if upper_K is None else temperature_token(upper_K)
    if lo == "open" and hi == "open":
        return f"{quantity}:phase-window:whole"
    return f"{quantity}:phase-window:T={lo}..{hi}"


def _name_slug(name: str) -> str:
    return "-".join(str(name).strip().lower().split())


def tabulated_cell_suffix(
    quantity: str,
    *,
    temperature: Any,
    column: str,
    basis: str | None = None,
    name: str | None = None,
    extra: str | None = None,
) -> str:
    """USGS (and peers) cell key: quantity + T + column (+ printed name) — no row ordinal."""

    mid = f"{basis}:" if basis else ""
    suffix = f"{quantity}:{mid}T={temperature_token(temperature)}:col={column}"
    if name:
        suffix = f"{suffix}:name={_name_slug(name)}"
    if extra:
        suffix = f"{suffix}:{extra}"
    return suffix


# d89649a90c legacy IDs, grouped by source::parent. Each (T_K, SHA-256
# of the complete located row at b61feff231) maps to its original h= suffix.
# Include the measured point as well as composition, locator and flags since
# several points share both a temperature and a starting charge.
_LOCATED_POINT_CONTINUITY = {
    "shornikov-2016-cao-mgo-silicate::shornikov_2016_fig1a_SiO2_rein1965_activity": {
        ("1873", "fadd1ae4a35ec2cb1f52fe4db338ba325228ac5b4d62bfc6e917938f73b9a656"): "4d7795b3594d",
        ("1873", "fb26f01d69eba8a0e198fba5b61311e98a711bb4ee2c73719404a84ac9fb911f"): "a6bc7968f933",
        ("1873", "152e4f9d3c984407a317d5a0ee35a3f888e692748d4d23b393d257ddbd8cd599"): "59e73aa2bc67",
        ("1873", "d2fd725b3c8d32b9ebd3fbb5222e7b55859ecdca5e7078f8f7b5dfe37d4be574"): "89a67a83b5a8",
        ("1873", "8225bfdc3adb3c09ee2e2b4a69114b8bd3252b61fbcc1636e9c52a6a1b76214c"): "b7cde921d000",
        ("1873", "ef8e2d543ed452a59d7ee61438cbfc8a543a625c5c3aed2ac9c80cf261211b39"): "e9d86336675c",
        ("1873", "570617fee05a7e3b04c50049deb0f15a73622a18d1bcc997871840d5052ace48"): "32e6ccb3b4a6",
        ("1873", "23f3eda933e85546a666ee96c04e4112d2c6c5d8908b7430ad5205e96b5bcd9a"): "cdd45003c61f",
        ("1873", "4bb72b98357b423b63026ac6e46e7b794e8499e6c33fef565cbdf1f421f89021"): "96933a63b65d",
        ("1873", "f5e0fe85c1777008237be0f1571c8b780f4f350da820c313d2929ac5ee193cf1"): "223435e551ce",
        ("1873", "21de9b029160a2039eda2023e649e6b4c5f87e672e71333d9e6f6ae532c42a09"): "faf1fbf202e4",
        ("1873", "62f65e49427e6eb341543fd8d8426583abae5b5c6bfd87773909a38c7a4e7fa6"): "98fda061ce25",
        ("1873", "8d49f05efe756fcb728c02c51471459fec19b33bb9fd2efc70fcc541aebd5401"): "9e55a6530b00",
    },
    "shornikov-2016-cao-mgo-silicate::shornikov_2016_fig1b_SiO2_rein1965_activity": {
        ("1873", "053a208b23cc7f2b3a9cec976d011cb0ae3242cf6747bdfaf2a63d1316f9860c"): "87e021933718",
        ("1873", "322219afba87d375969d34fcf927eb2dc0199173c004c8ec8759f38c0c3932a6"): "1ece7a29bbaf",
        ("1873", "bfe8293e28c94475f463db642657373f80287d916d45330439cbe81f0eae3bc7"): "1a42d2b7f925",
        ("1873", "7f13f97afb886f3c4bb3416bfe9f5996e749c50c76c2feab909659c753530bd6"): "6090f91210c6",
        ("1873", "feda8e0d933ff9aec744dc48557dafb04b10800e8b3bb76ed16cf501983b4eb9"): "5b58f14f25a2",
        ("1873", "b343c1d21e24630dd850a8d83ba1d5be062df2ea6e8b4ba8841c2f4ae2f0e536"): "7c59bf4dde96",
        ("1873", "2286b60ca5350afb6f98276763f65cf6f18fbb53543acefa49a1bd69f3fb40d2"): "428b6eb863ed",
        ("1873", "07a25c6514e7e5fb13a78860bb52e9f513a6ea5c6f678cfa8fe65e836e31d171"): "f859a9af825f",
        ("1873", "761b329809c36b4b2876c4c40716fe4a0cb050b1317133b1eb1758bdd7836067"): "c6524d8ac957",
        ("1873", "141bf048222a766efee7498b2f570c2a4bf93efabb24472fbf94164928f725af"): "727cd36227eb",
        ("1873", "d7e55c22dda245a4fe9b17affba311cf844aab12f0a17ab4c9513a8b437c9ddb"): "0f4be1bd7060",
        ("1873", "41052dcc469b16afeb5b4b56c71bd519ea7eca692273f15045a72c9aedfb07cc"): "6247aa91ab59",
    },
    "kems-007-costa-2015::costa_2015_mg_partial_pressure_re_piacente_comparator": {
        ("1913.28", "faa5c400c5ef81eb1d39cecf33a1c6ea2640ba69704391d9d8456356121921de"): "4160295c755f",
        ("1907.19", "275204ad5ab6e0e8182905e40fa9acb44f27b93c8a6b3bf6bdd4d081055ac7a6"): "fa7d70855b6e",
        ("1898.35", "6b283137be501394a677dd680df317f8ebae3ee9ada36cf9f171e7e655daad74"): "af7c7e0ffbf3",
        ("1890.51", "56028378ea7e71456021d5da520c101a8f9007bcce710b4123cab605900b1a94"): "0809a4063d82",
        ("1881.82", "2974b02c695bb3a9efa1bbc23a0c89d5761b8dee09525e2e3604d79b4bf16d19"): "5973498ba899",
        ("1868.27", "e2cf4d01cc1349329721ae52531de1b3cf8b0bb6047f28b0a028dc02bfcca572"): "67a97e9df462",
        ("1858.45", "9e374026ccfc48db0c61fb669d2f23508914093ed29979d88aec55c550ea6c90"): "a6ea6af3f64b",
        ("1846.99", "09780db1b5ecccbcac87bd8aeadcf58d0a55273ce7a0c8d254ff36d6e3d50f48"): "e6a0140b8119",
        ("1836.52", "fe3d630924006a179d3432e60c536cb1c599be8dfac2aab6a4c8a0742446878d"): "ce04fbf10d08",
        ("1820.2", "5f5b11df92f2c25be2b2c9f19dca256a912fb661a93a10706dc97b84b5ddfe9d"): "43476bfb10ce",
        ("1805.84", "3f510c9c7338b6a03ee8e8ceb1efe168507d116b50de5c29ef69fe0b1d92812b"): "deac1333a2cb",
        ("1789.23", "28e256911c326cba9aa8e229bea8799fe42a6bc3485d6b76acd73589a49833cf"): "978b9a718636",
        ("1778.19", "854ddc149afa65abdc3b445786fa51b8e17deac815b506457035484eff637a49"): "706657490484",
        ("1768.09", "0bc1293ed5141ea871430ec1b906d7f15288eca199aa73838850e437957f68b4"): "4772968f55e1",
        ("1758.11", "7322a53b92cb25bae76af05ae495caa9326a7598acf5fcd1322d474d210e431f"): "c15800c8872b",
        ("1751.78", "a6d2ac4a324c3982b6e4c0848f1818447c90912361efba59669de7555aeaf19e"): "6b7626c4b3bc",
        ("1743.93", "28320ff0a9a90646424564ba241e867a07f89d41f5bbdb460b8a39031f2b518f"): "1494e6bb6e58",
        ("1734.21", "748c75d3dd56b8b084b18b5a43872be460a771be7ebd3cafc809025c0ba50a43"): "cc0d7abcec19",
        ("1727.28", "dc7e06e58c3779359ab8d84d2ee258cfa9833ae9a557582a7c8e7cb877edbf46"): "6ab81f795d2f",
        ("1720.79", "1e0f0894cade95a37ed56cec904ca652573682d3dc1187b404e437f240239d72"): "87272e2b1286",
    },
    "kems-022-demaria-1971::demaria_1971_k_psat_figure2_digitized": {
        ("1497.01", "6e46c64de421cc0f784504ffc46862329e534d8442caa4cd216668a2b3e1ea61"): "0230aa799c30",
        ("1479.29", "5146c24ad93d499a7aca19858fc5bc67ed48a34d88b1a522bafafadf43e328f3"): "3ee14b867cdc",
        ("1468.43", "1c44a1369a8bce82ec5d47cd26fb9a7e421974a891a9b3b6a080c9de50d2703f"): "cff4ee42e531",
        ("1457.73", "3dc29ba2d00dccaa3fc0ab997b893d2311aba86ca796114b610a6e9fde972d3d"): "7575b1f92baa",
        ("1428.57", "0b45e356cb504a5f6b64441021d2b73f544297956434c6d481c3d980e714a908"): "c6fd0abe4489",
        ("1392.76", "4d21e72ab3f914d9dffeb839feb0b61329c0634d6700653cdfb35c8753c6646d"): "d7fc0bac7bd7",
        ("1351.35", "73126b4fdcd7922f56b19cdbc761bd020c1373577e5130c7ef6d61dd9d680bd6"): "56002e653246",
        ("1308.9", "4a94bd610cd6f5d11fa875227196b58d8152a6989ccb65886983c0c029a0dba7"): "2bd6349d0eab",
    },
}


def series_row_extra(
    raw_item: Any,
    *,
    parent_id: str | None = None,
    include_locator: bool = True,
) -> str | None:
    """Content suffix for a series row when T alone is not unique.

    Prefer a printed row label (run / sample / locator.paragraph) plus a
    short sha1 of the row payload with temperature fields removed. Distinct
    printed rows rematerialize to distinct ids without encounter ordinals.
    New row/point containers can retain the full printed locator in that
    payload; legacy series children leave it out to preserve their ids.
    """

    if not isinstance(raw_item, Mapping):
        return None
    # Sampling scope describes the series, not the printed point.
    if "assay_scope" in raw_item:
        raw_item = {key: value for key, value in raw_item.items() if key != "assay_scope"}
    if parent_id in _LOCATED_POINT_CONTINUITY and raw_item.get("T_K") is not None:
        evidence = json.dumps(raw_item, sort_keys=True, default=str, separators=(",", ":"))
        key = (str(raw_item["T_K"]), hashlib.sha256(evidence.encode()).hexdigest())
        legacy = _LOCATED_POINT_CONTINUITY[parent_id].get(key)
        if legacy is not None:
            return f"h={legacy}"
    parts: list[str] = []
    label = raw_item.get("run")
    if label is None:
        label = raw_item.get("sample")
    if label is None:
        loc = raw_item.get("locator")
        if isinstance(loc, Mapping):
            label = loc.get("paragraph") or loc.get("row")
    if label is not None and str(label).strip():
        parts.append(f"row={_name_slug(str(label))}")
    point_conditions = raw_item.get("point_conditions")
    recorded_run_id = (
        point_conditions.get("run_id")
        if isinstance(point_conditions, Mapping)
        else None
    )
    run_state = (
        recorded_run_id.get("state")
        if isinstance(recorded_run_id, Mapping)
        else None
    )
    if isinstance(run_state, Mapping) and run_state.get("tag") == "value":
        recorded_run_id = run_state.get("value")
    is_demaria_derived_step = (
        isinstance(recorded_run_id, str)
        and recorded_run_id.startswith("demaria-1973:")
    )
    is_legacy_demaria_quoted_na_row = (
        isinstance(parent_id, str)
        and parent_id.endswith(
            "demaria_1973_na_psat_table1_quoted_demaria_1971"
        )
        and (
            raw_item.get("sample") == "12022"
            and raw_item.get("T_K") in (1300, 1400)
            or (
                raw_item.get("sample") == "12065"
                and raw_item.get("T_K") in (1300, 1400, 1500)
            )
        )
    )
    # These fields annotate a row's identity or provenance without changing
    # De Maria 1973's printed content, so declaring them must not rename its
    # point id. Other sources keep their existing hash inputs.
    skip = {
        "T_K",
        "T_C",
        "temperature_K",
        "temperature_quote",
        "quote",
        "composition_role",
        "derived_from",
        "duplicate_of_observation_id",
    }
    if is_demaria_derived_step and is_legacy_demaria_quoted_na_row:
        # These five quoted Na points already hashed source-composition
        # metadata in green. Ignore only fields added since then; retain the
        # original sample, composition, source text, and basis in the digest.
        skip.update(
            {
                "admission_status",
                "composition_source_kind",
                "composition_source_locator",
                "printed_composition_source_locator",
                "smales_method_by_oxide",
                "composition_overlay_wt_pct",
                "point_conditions",
            }
        )
        if raw_item.get("sample") == "12065":
            # This field was added to 12065 after green; 12022 had it already.
            skip.add("composition_basis")
    elif is_demaria_derived_step:
        # De Maria's row label already contains the sample token, and these
        # source annotations are carried beside the printed point data.
        skip.update(
            {
                "admission_status",
                "composition_from_sample_catalog",
                "composition_source_kind",
                "composition_source_observation_id",
                "composition_basis",
                "printed_composition",
                "printed_composition_source",
                "printed_composition_source_locator",
                "composition_source",
                "composition_source_locator",
                "sample_oxide_composition_wt_pct",
                "composition_overlay_wt_pct",
                "smales_method_by_oxide",
            }
        )
        if (
            not is_legacy_demaria_quoted_na_row
            and label is not None
            and raw_item.get("sample") == label
        ):
            skip.add("sample")
    printed_species = raw_item.get("species_as_printed")
    if isinstance(printed_species, str) and printed_species in (
        raw_item.get("sample"),
        raw_item.get("formula"),
    ):
        # Repeating the row's sample/formula must not change its stable id.
        skip.add("species_as_printed")
    if not include_locator:
        skip.add("locator")
    residual = {k: raw_item[k] for k in raw_item if k not in skip}
    point_conditions = residual.get("point_conditions")
    if isinstance(point_conditions, Mapping):
        # Keep measured conditions in the hash; only discard De Maria's
        # derived join key, evidence reference, and typed unknown oxygen
        # placeholder.
        ignored_conditions: set[str] = set()
        if is_demaria_derived_step:
            ignored_conditions.update(
                {"run_id", "phase_evidence", "cell_material"}
            )
        oxygen = point_conditions.get("fO2_log")
        oxygen_state = oxygen.get("state") if isinstance(oxygen, Mapping) else None
        if (
            is_demaria_derived_step
            and isinstance(oxygen_state, Mapping)
            and oxygen_state.get("tag") == "unknown"
        ):
            ignored_conditions.add("fO2_log")
        retained_conditions = {
            key: value
            for key, value in point_conditions.items()
            if key not in ignored_conditions
        }
        if retained_conditions:
            residual["point_conditions"] = retained_conditions
        elif is_demaria_derived_step:
            # Only this extract added point-condition annotations after its
            # legacy IDs were minted. Other sources keep even an empty map in
            # the content fingerprint, as they did at green.
            residual.pop("point_conditions")
    if residual:
        blob = json.dumps(residual, sort_keys=True, default=str, separators=(",", ":"))
        digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]
        parts.append(f"h={digest}")
    return ":".join(parts) if parts else None



def series_point_id(
    parent_id: str,
    *,
    temperature: Any = None,
    field: str | None = None,
    extra: str | None = None,
) -> str:
    """Exploded series / multi-field child id without an encounter-order index."""

    if field:
        base = f"{parent_id}::field:{field}"
        return f"{base}:{extra}" if extra else base
    if temperature is not None:
        base = f"{parent_id}::T={temperature_token(temperature)}"
        return f"{base}:{extra}" if extra else base
    # No temperature: the printed row/content suffix is the identity.
    # An encounter index would rename the row when the table is reordered.
    if extra:
        return f"{parent_id}::{extra}"
    raise ValueError(
        "series point id requires a temperature, field name, or printed-row identity (no ordinal index)"
    )


def cao_raw_pca_id(*, temperature: Any) -> str:
    return f"cao_raw_pCa:T={temperature_token(temperature)}"
