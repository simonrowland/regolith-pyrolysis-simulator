"""Shared typed records for diagnostics captured without affecting a run."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Callable

UNRESOLVED_RUN_DIAGNOSTIC_CODE = "diagnostic_unresolved"


def validated_diagnostic_flags(value: Any) -> list[Mapping[str, Any]]:
    """Require a flag collection to be a list of mappings."""
    if not isinstance(value, list) or any(
        not isinstance(flag, Mapping) for flag in value
    ):
        raise TypeError("diagnostic flags must be a list of mappings")
    return [dict(flag) for flag in value]


def serialize_diagnostic_flag(value: Any, index: int) -> dict[str, Any]:
    """Serialize one optional flag, retaining an unresolved entry on failure."""
    try:
        return json.loads(json.dumps(
            validated_diagnostic_flags([value])[0],
            allow_nan=False,
        ))
    except Exception as exc:  # noqa: BLE001 -- isolate each flag
        unresolved = unresolved_run_diagnostic(exc)
        unresolved["index"] = index
        return unresolved


def unresolved_run_diagnostic(error: Exception) -> dict[str, Any]:
    return {
        "kind": "run_diagnostic",
        "code": UNRESOLVED_RUN_DIAGNOSTIC_CODE,
        "error_type": type(error).__name__,
    }


def guard_run_diagnostic(
    build: Callable[[], Any],
    *,
    partial_diagnostic: Mapping[str, Any] | None = None,
) -> Any:
    """Build and JSON-check an optional diagnostic without affecting a run."""
    try:
        diagnostic = json.loads(json.dumps(build(), allow_nan=False))
    except Exception as exc:  # noqa: BLE001 -- diagnostics never stop a run
        unresolved = unresolved_run_diagnostic(exc)
        if partial_diagnostic is not None:
            unresolved = [dict(partial_diagnostic), unresolved]
        return json.loads(json.dumps(unresolved, allow_nan=False))
    return diagnostic


def serialize_diagnostic_flags(value: Any) -> list[Mapping[str, Any]]:
    """Normalize a diagnostic flag collection while preserving valid siblings."""
    if isinstance(value, list):
        return [
            serialize_diagnostic_flag(flag, index)
            for index, flag in enumerate(value)
        ]
    result = guard_run_diagnostic(lambda: validated_diagnostic_flags(value))
    return result if isinstance(result, list) else [result]
