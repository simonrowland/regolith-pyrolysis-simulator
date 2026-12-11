"""Run pytester subprocesses without the parent pytest environment options."""

from __future__ import annotations

import os
from unittest.mock import patch

from scripts._pytest_env import pytest_child_environment


def run_pytester_subprocess(pytester, *args: str):
    with patch.dict(os.environ, pytest_child_environment(os.environ), clear=True):
        return pytester.runpytest_subprocess(*args)
