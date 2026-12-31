"""Apply the ordered engine patches shipped with the lock."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess

from .pins import EnginePin

PATCH_DIR = Path(__file__).with_name("patches")


@contextmanager
def git_environment(environment: MutableMapping[str, str]):
    overrides = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    previous = {key: environment.get(key) for key in overrides}
    environment.update(overrides)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value


def require_repository_root(src: Path, name: str) -> None:
    repository = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    resolved_root = repository.stdout.strip()
    same_root = False
    if repository.returncode == 0 and resolved_root:
        try:
            same_root = os.path.samefile(resolved_root, src)
        except OSError:
            pass
    if not same_root:
        source_root = src.resolve()
        resolved_root_path = Path(resolved_root).resolve() if resolved_root else None
        root_label = str(resolved_root_path) if resolved_root_path else "<no Git repository>"
        detail = repository.stderr.strip() or repository.stdout.strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"{name} source {source_root} is not its own Git repository root; "
            f"Git resolved {root_label}{suffix}"
        )


def _git_apply(src: Path, patch: Path, *options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(src), "apply", *options, "--no-3way",
         "--whitespace=nowarn", "--", str(patch)],
        capture_output=True, text=True, check=False,
    )


def _locked_patches(pin: EnginePin, src: Path):
    for index, name in enumerate(pin.patches):
        if not name or Path(name).name != name:
            raise ValueError(f"invalid {pin.name} patch name: {name!r}")
        patch = PATCH_DIR / pin.key / f"{name}.patch"
        if not patch.is_file():
            raise FileNotFoundError(f"locked {pin.name} patch is missing: {patch}")
        if index == 0:
            require_repository_root(src, pin.name)
        yield patch


def apply_patches(
    pin: EnginePin, src: Path, record: Callable[[str], None],
) -> bool:
    """Apply each patch atomically in order. Return whether any changed the tree."""
    changed = False
    for patch in _locked_patches(pin, src):
        # Without --reject, a failed git apply leaves the entire patch untouched.
        result = _git_apply(src, patch, "--apply")
        if result.returncode:
            if _git_apply(src, patch, "--reverse", "--check").returncode == 0:
                record(f"{pin.name}: already applied {patch.name}")
                continue
            raise RuntimeError(
                f"cannot apply locked {pin.name} patch {patch.name}: does not fit "
                f"(partial patch or conflict): "
                f"{result.stderr.strip() or result.stdout.strip() or result.returncode}"
            )
        checked = _git_apply(src, patch, "--reverse", "--check")
        if checked.returncode:
            raise RuntimeError(
                f"cannot verify locked {pin.name} patch {patch.name} after apply: "
                f"{checked.stderr.strip() or checked.stdout.strip() or checked.returncode}"
            )
        record(f"{pin.name}: applied {patch.name}")
        changed = True
    return changed


def verified_patches(pin: EnginePin, src: Path) -> list[Path]:
    """Read-only counterpart of apply_patches for existing installs."""
    paths = []
    for patch in _locked_patches(pin, src):
        if _git_apply(src, patch, "--reverse", "--check").returncode:
            raise RuntimeError(f"{pin.name}: missing or partial patch {patch.name}")
        paths.append(patch)
    return paths
