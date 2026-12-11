"""Paths into the external regolith-corpus checkout used by tests."""

from __future__ import annotations

from collections.abc import Iterable
import glob
from pathlib import Path

import pytest

from simulator.corpus_paths import regolith_corpus_root as regolith_corpus_root

__all__ = (
    "regolith_corpus_root",
    "require_corpus_files",
    "require_fidelity_corpus_root",
)


def require_fidelity_corpus_root(
    root: str | None, mount_dependent_pins: int
) -> Path:
    """Skip when source-fidelity pins cannot be checked against the corpus."""
    corpus_root = Path(root).expanduser() if root else None
    if corpus_root is None or not corpus_root.is_dir():
        pytest.skip(
            "REGOLITH_CORPUS_ROOT is not an existing directory; "
            f"{mount_dependent_pins} mount-dependent pins could not be verified"
        )
    return corpus_root


def require_corpus_files(paths: Iterable[Path]) -> None:
    """Skip with the first missing corpus file (or file glob) in test order."""
    for path in paths:
        path = Path(path)
        if glob.has_magic(str(path)):
            present = any(
                Path(match).is_file()
                for match in glob.glob(str(path), recursive=True)
            )
        else:
            present = path.is_file()
        if not present:
            pytest.skip(f"corpus input is missing: {path}")
