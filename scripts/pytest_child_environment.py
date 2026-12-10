"""Environment helpers for pytest processes spawned by project tools."""

from __future__ import annotations

import os
from collections.abc import Mapping


def child_pytest_environment(
    parent: Mapping[str, str] | None = None,
) -> dict[str, str]:
    environment = dict(os.environ if parent is None else parent)
    environment.pop("PYTEST_ADDOPTS", None)
    # PYTEST_PLUGINS can force-load report plugins into a child pytest process.
    environment.pop("PYTEST_PLUGINS", None)
    return environment
