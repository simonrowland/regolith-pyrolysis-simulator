#!/usr/bin/env python3
"""One-command dependency installer for the simulator."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import venv
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine_local_config_loader import load_engine_local_config
from openvapour.install import build

_engine_config = load_engine_local_config(Path(__file__).resolve().parent)
engine_install_root = _engine_config.engine_install_root
load_engine_lock = _engine_config.load_engine_lock
write_locked_config = _engine_config.write_locked_config


ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / ".venv"
REQUIREMENTS = ROOT / "requirements.txt"
MIN_PYTHON = (3, 12)


def _is_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def _venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _run(command: list[str | os.PathLike[str]]) -> None:
    printable = " ".join(str(part) for part in command)
    print(f"+ {printable}", flush=True)
    subprocess.check_call([str(part) for part in command], cwd=ROOT)


def _ensure_python_version() -> None:
    if sys.version_info < MIN_PYTHON:
        required = ".".join(str(part) for part in MIN_PYTHON)
        current = ".".join(str(part) for part in sys.version_info[:3])
        raise SystemExit(
            f"Python {required}+ is required; current interpreter is {current}"
        )


def _ensure_requirements_file() -> None:
    if not REQUIREMENTS.exists():
        raise SystemExit(f"Missing dependency file: {REQUIREMENTS}")


def _ensure_target_python() -> Path:
    if _is_venv():
        return Path(sys.executable)

    python = _venv_python()
    if not python.exists():
        print(f"Creating virtual environment: {VENV_DIR}", flush=True)
        venv.EnvBuilder(with_pip=True).create(VENV_DIR)
    return python


def _ensure_pip(python: Path) -> None:
    try:
        _run([python, "-m", "pip", "--version"])
    except subprocess.CalledProcessError:
        _run([python, "-m", "ensurepip", "--upgrade"])


def _install_with_uv(python: Path) -> bool:
    uv = shutil.which("uv")
    if uv is None:
        return False
    try:
        _run([uv, "pip", "install", "--python", python, "-r", REQUIREMENTS])
    except subprocess.CalledProcessError:
        print("uv install failed; falling back to pip.", flush=True)
        return False
    return True


def _install_with_pip(python: Path) -> None:
    _ensure_pip(python)
    _run([python, "-m", "pip", "install", "--upgrade", "pip"])
    _run([python, "-m", "pip", "install", "-r", REQUIREMENTS])


def _install_alphamelts() -> None:
    system, machine = platform.system(), platform.machine()
    lock = load_engine_lock()
    root = engine_install_root()
    io = build.BuildIO(lambda msg: print(msg, flush=True), print, _run, os.environ)
    engine_dir = build.install_alphamelts(lock, root, io)
    local_config = write_locked_config(
        lock,
        root,
        platform_key=f"{system}-{machine}",
    )
    print(f"Engine paths written from lock: {local_config}", flush=True)
    print(f"alphaMELTS installed: {engine_dir / 'run_alphamelts.command'}")


def _install_recipe_db_starter(python: Path) -> None:
    """Unpack the shipped starter recipe DB into the optimizer runs root.

    Idempotent + non-destructive (skips if the user already has runs). Gives a
    fresh install a browsable recipe database out of the box.
    """
    script = ROOT / "scripts" / "install_recipe_db_starter.py"
    if not script.exists():
        return
    subprocess.run([str(python), str(script)], check=False)


def _ensure_local_runs_dir() -> None:
    """Create the gitignored local-runs/ root for grind/optimizer run data.

    Idempotent. On macOS, marks it Dropbox-ignored: this repo may live inside
    a synced folder, and live sqlite run caches must not churn the sync. The
    xattr cannot ride along in git (the directory is untracked), so a fresh
    checkout needs it re-applied here.
    """
    local_runs = ROOT / "local-runs"
    local_runs.mkdir(exist_ok=True)
    if sys.platform == "darwin":
        result = subprocess.run(
            ["xattr", "-w", "com.dropbox.ignored", "1", str(local_runs)],
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            print(
                "warning: could not set com.dropbox.ignored on local-runs/ — "
                "if this repo lives in Dropbox, set it manually: "
                f"xattr -w com.dropbox.ignored 1 {local_runs}"
            )


def main() -> int:
    if len(sys.argv) != 1:
        raise SystemExit("Usage: python3 install-dependencies.py")

    _ensure_python_version()
    _ensure_requirements_file()
    python = _ensure_target_python()

    if not _install_with_uv(python):
        _install_with_pip(python)
    _install_alphamelts()
    _install_recipe_db_starter(python)
    _ensure_local_runs_dir()

    print("\nInstall complete.")
    print(f"Run: {python} regolith-pyrolysis-run.py")
    print("Open: http://localhost:3000/")
    print(
        "Optional browser e2e: .venv/bin/python -m pip install -e '.[e2e]' && "
        ".venv/bin/python -m playwright install chromium"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
