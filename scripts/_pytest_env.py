"""Build a clean environment for child pytest processes."""

from __future__ import annotations

from collections.abc import Mapping


def pytest_child_environment(
    parent: Mapping[str, str],
) -> dict[str, str]:
    """Copy the environment without parent pytest options or plugin injection."""
    environment = dict(parent)
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_PLUGINS", None)
    return environment
