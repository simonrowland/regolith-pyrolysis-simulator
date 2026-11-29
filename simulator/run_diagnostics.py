"""Shared typed records for diagnostics captured without affecting a run."""

from __future__ import annotations

UNRESOLVED_RUN_DIAGNOSTIC_CODE = "diagnostic_unresolved"


def unresolved_run_diagnostic(error: Exception) -> dict[str, str]:
    return {
        "kind": "run_diagnostic",
        "code": UNRESOLVED_RUN_DIAGNOSTIC_CODE,
        "error_type": type(error).__name__,
    }
