"""Prove the post-recv state-loss path is EngineWorkerDied, not RuntimeError."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._pytest_env import pytest_child_environment


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "simulator/engine_pool.py"
TEST = (
    "tests/test_engine_worker.py::"
    "test_inflight_disable_after_recv_is_call_death"
)
NARROW = (
    "            # The result arrived after the slot was dropped. Same death\n"
    "            # as a mid-call EOF: the pool owns it.\n"
    "            raise EngineWorkerDied(\n"
    "                'call',\n"
    "                f'{self.name} worker exited without a result',\n"
    "            )\n"
)
MUTANT = (
    "            raise RuntimeError(\n"
    "                f'{self.name} worker exited without a result'\n"
    "            )\n"
)


def main() -> int:
    original = SOURCE.read_text()
    if original.count(NARROW) != 1:
        raise SystemExit(
            "expected one post-recv call-death raise, "
            f"found {original.count(NARROW)}"
        )

    SOURCE.write_text(original.replace(NARROW, MUTANT, 1))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-n",
                "0",
                "--timeout=300",
                "-p",
                "no:cacheprovider",
                TEST,
            ],
            cwd=ROOT,
            env=pytest_child_environment(env),
            check=False,
        )
    finally:
        SOURCE.write_text(original)

    if result.returncode == 0:
        raise SystemExit(
            "mutation survived: post-recv state loss stayed typed"
        )
    print("mutation killed: plain RuntimeError escaped the recv-disable path")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
