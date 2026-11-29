"""Shared typed records for diagnostics captured without affecting a run."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Callable

UNRESOLVED_RUN_DIAGNOSTIC_CODE = "diagnostic_unresolved"


def unresolved_run_diagnostic(error: Exception) -> dict[str, str]:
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
