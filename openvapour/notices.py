"""Publication and selection of gas-law notices."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _is_continuation_only_notice(notice: Mapping[str, Any]) -> bool:
    return bool(notice) and set(notice) == {"continuation"}


def _singular_notice_key(key: object) -> str | None:
    """Map a singular or plural notice key onto the singular publication key."""

    if not isinstance(key, str):
        return None
    if key.endswith("_notices"):
        singular = key[:-1]
        if singular.endswith("_notice"):
            return singular
        return None
    if key.endswith("_notice"):
        return key
    return None


def _plain_public_value(value: Any) -> Any:
    """Plain data. Nested mapping proxies pickle and deepcopy as dicts.

    Tuples stay tuples. Certified-band endpoints compare equal to
    ``(low, high)``. This is not the authority-record copier: that one
    turns tuples into lists.
    """

    if isinstance(value, Mapping):
        return {
            key: _plain_public_value(item)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(_plain_public_value(item) for item in value)
    if isinstance(value, list):
        return [_plain_public_value(item) for item in value]
    return value


def _copy_public_notice(notice: Mapping[str, Any]) -> dict[str, Any]:
    # ``dict(notice)`` is shallow. A frozen carrier leaves MappingProxyType
    # values inside, and deepcopy then fails with
    # ``TypeError: cannot pickle 'mappingproxy' object``.
    return _plain_public_value(notice)


def _iter_notice_mappings(value: Any) -> tuple[dict[str, Any], ...]:
    """Unfold one mapping or a sequence of mappings. Strings are not sequences."""

    def public_notice(notice: Any) -> dict[str, Any] | None:
        if not isinstance(notice, Mapping) or not notice:
            return None
        if _is_continuation_only_notice(notice):
            return None
        return _copy_public_notice(notice)

    if isinstance(value, Mapping):
        copied = public_notice(value)
        return () if copied is None else (copied,)
    if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes)):
        items = [
            copied
            for item in value
            if (copied := public_notice(item)) is not None
        ]
        return tuple(items)
    return ()


def _freeze_notice(value: Any) -> Any:
    """Identity key for exact-duplicate disclosure collapse."""

    if isinstance(value, Mapping):
        return tuple(
            sorted(
                (str(key), _freeze_notice(item))
                for key, item in value.items()
            )
        )
    if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes)):
        return tuple(_freeze_notice(item) for item in value)
    return value


def _dedupe_notices(
    notices: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    seen: set[Any] = set()
    kept: list[dict[str, Any]] = []
    for notice in notices:
        copied = _copy_public_notice(notice)
        identity = _freeze_notice(copied)
        if identity in seen:
            continue
        seen.add(identity)
        kept.append(copied)
    return tuple(kept)


def public_carrier_notices(carrier: Any) -> dict[str, tuple[dict[str, Any], ...]]:
    """Every notice on a carrier, as a list under the singular key.

    Invariant: a public surface publishes every distinct disclosure on that
    carrier. Singular ``*_notice`` mappings, singular keys whose value is
    already a sequence, and plural ``*_notices`` sequences all fold into the
    singular key. Exact duplicates collapse. Callers do not select
    ``extrapolation_notice`` by name.

    A mapping contributes its own notice values and, when it has an
    ``extra`` mapping, that extra too. An object contributes notice
    attributes stored on the instance. Empty values are omitted.
    """

    collected: dict[str, list[dict[str, Any]]] = {}

    def take(mapping: Mapping[Any, Any]) -> None:
        for key, value in mapping.items():
            singular = _singular_notice_key(key)
            if singular is None:
                continue
            for item in _iter_notice_mappings(value):
                collected.setdefault(singular, []).append(item)

    if isinstance(carrier, Mapping):
        take(carrier)
        extra = carrier.get("extra")
        if isinstance(extra, Mapping):
            take(extra)
    else:
        attributes = getattr(carrier, "__dict__", None)
        if isinstance(attributes, Mapping):
            take(attributes)
    return {
        key: _dedupe_notices(items)
        for key, items in collected.items()
        if items
    }


def explicit_singular_notice(
    carrier: Any,
    key: str | Sequence[str],
) -> dict[str, Any] | None:
    """Select the first explicitly singular mapping notice from a carrier.

    ``public_carrier_notices`` intentionally folds plural and list-valued
    notices into collections. Primary selection must use this narrower view so
    a plural carrier cannot become a scalar primary by iteration order.
    """
    keys = (key,) if isinstance(key, str) else tuple(key)
    if any(
        not item.endswith("_notice") or item.endswith("_notices")
        for item in keys
    ):
        return None
    if isinstance(carrier, Mapping):
        mappings = (carrier, carrier.get("extra"))
    else:
        attributes = getattr(carrier, "__dict__", None)
        mappings = (attributes,) if isinstance(attributes, Mapping) else ()
    for notice_key in keys:
        for mapping in mappings:
            if not isinstance(mapping, Mapping):
                continue
            value = mapping.get(notice_key)
            if isinstance(value, Mapping):
                return dict(value)
    return None


def notice_attribute(
    items: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Legacy attribute shape: one dict, or a list when there are several.

    Evaluation attributes and the physics-metadata digest use this. Typed
    publishers choose their list or singleton shape at the call site.
    """

    copied = _dedupe_notices(tuple(items or ()))
    if not copied:
        return None
    if len(copied) == 1:
        return copied[0]
    return list(copied)


def merge_public_notice(
    target: dict[str, Any],
    key: str,
    notice: Mapping[str, Any],
) -> None:
    """Append one disclosure onto a typed publication surface.

    Extrapolation keeps a selected singular primary and adds the plural key
    when distinct siblings are stacked. Plural-only input stays plural and
    never acquires an invented primary. Other notice keys remain list-valued
    so a surface can preserve distinct notices from multiple carriers.
    """

    if not isinstance(notice, Mapping) or not notice:
        return
    plural_source = key == "extrapolation_notices"
    if plural_source:
        key = "extrapolation_notice"
    if key == "extrapolation_notice":
        existing_primary = _iter_notice_mappings(target.get(key))
        current = [
            *_iter_notice_mappings(target.get(key)),
            *_iter_notice_mappings(target.get("extrapolation_notices")),
        ]
        merged = _dedupe_notices((*current, notice))
        if existing_primary:
            primary = existing_primary[0]
        elif plural_source or not merged:
            primary = None
        else:
            primary = merged[0]
        if primary is None:
            target.pop(key, None)
            if merged:
                target["extrapolation_notices"] = list(merged)
            else:
                target.pop("extrapolation_notices", None)
        elif tuple(merged) != (primary,):
            target[key] = primary
            target["extrapolation_notices"] = list(merged)
        else:
            target[key] = primary
            target.pop("extrapolation_notices", None)
        return
    existing = target.get(key)
    current = list(_iter_notice_mappings(existing))
    merged = _dedupe_notices((*current, notice))
    target[key] = list(merged)


def apply_public_carrier_notices(target: dict[str, Any], carrier: Any) -> None:
    """Copy every carrier notice onto ``target``.

    An explicit singular extrapolation notice selects the primary. Distinct
    siblings stay in the plural list; plural-only input remains plural. Other
    notice keys retain every distinct item as a list. Exact duplicates
    collapse.
    """

    notices_by_key = public_carrier_notices(carrier)
    extrapolation_primary = explicit_singular_notice(
        carrier, "extrapolation_notice"
    )
    if extrapolation_primary is not None:
        merge_public_notice(
            target, "extrapolation_notice", extrapolation_primary
        )
    for key, notices in notices_by_key.items():
        publication_key = (
            "extrapolation_notices"
            if key == "extrapolation_notice"
            and extrapolation_primary is None
            else key
        )
        for notice in notices:
            merge_public_notice(target, publication_key, notice)
