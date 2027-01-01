"""Fetch and build pinned engines using the caller's output and command hooks."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import signal
import subprocess
from typing import NamedTuple
import urllib.request
import zipfile

from .find import checkout_matches_pin, engine_install_path, sha256_file
from .patches import apply_patches, git_environment, require_repository_root
from .pins import EngineLock, artifact_for_platform, private_pin, thermoengine_artifact_names

BREW_BUILD_DEPS = ["nlopt", "open-mpi", "gsl"]


class BuildIO(NamedTuple):
    say: Callable[[str], None]
    record: Callable[[str], None]
    run: Callable[..., None]
    environment: MutableMapping[str, str]


def command_failure(exc: subprocess.CalledProcessError) -> str:
    if exc.returncode < 0:
        return signal.Signals(-exc.returncode).name
    if exc.stderr and exc.stderr.strip():
        lines = exc.stderr.strip().splitlines()
        if exc.cmd[0] == "git":
            return "\n".join(lines[-5:])
        causes = [line for line in lines[:-1]
                  if "error:" in line or line.startswith(("ld:", "Undefined symbols"))]
        return "\n".join([*causes[:5], lines[-1]])
    return f"exit {exc.returncode}"


def ensure_platform() -> None:
    _ensure_platform("install-engines.py")


def _ensure_platform(command: str) -> None:
    system, machine = platform.system(), platform.machine()
    if system != "Darwin" or machine != "arm64":
        raise SystemExit(
            f"{command} supports macOS arm64 only "
            f"(detected {system} {machine}).\n"
            f"On other platforms, build MAGEMin and ThermoEngine using each "
            f"project's own instructions, then pip install the editable clones."
        )


def ensure_tools(skip_compiles: bool) -> None:
    needed = ["git"]
    if not skip_compiles:
        needed += ["brew", "make", "clang"]
    missing = [t for t in needed if shutil.which(t) is None]
    if missing:
        raise SystemExit(
            f"Missing required tools: {', '.join(missing)}\n"
            f"Install the Xcode command line tools (xcode-select --install) "
            f"and Homebrew (https://brew.sh)."
        )


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------

def clone_locked_sources(lock: EngineLock, root: Path, io: BuildIO) -> None:
    io.say("Installing pinned engine source checkouts")
    root.mkdir(parents=True, exist_ok=True)
    for key, pin in sorted(lock.engines.items()):
        if pin.source_kind != "git":
            continue
        dest = engine_install_path(lock, root, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if not checkout_matches_pin(pin, dest):
                io.record(
                    f"{pin.name}: REFUSED - {dest} does not match locked "
                    f"commit {pin.pin}; existing data was preserved"
                )
                continue
            io.record(f"{pin.name}: pinned clone preexisting ({dest})")
            continue
        try:
            io.run(["git", "clone", "--no-checkout", pin.url, str(dest)])
            io.run(["git", "-C", str(dest), "checkout", "--detach", pin.pin])
            io.record(f"{pin.name}: cloned at {pin.pin}")
        except subprocess.CalledProcessError as exc:
            io.record(f"{pin.name}: clone FAILED ({exc})")


def brew_installed(formula, environment):
    return subprocess.run(
        ["brew", "list", "--versions", formula], env=environment,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def brew_deps(io: BuildIO) -> None:
    io.say("Installing native build dependencies via Homebrew")
    for formula in BREW_BUILD_DEPS:
        if brew_installed(formula, io.environment):
            io.record(f"{formula}: preexisting")
            continue
        io.run(["brew", "install", formula])
        io.record(f"{formula}: installed")


def build_magemin(lock: EngineLock, root: Path, io: BuildIO) -> None:
    io.say("Compiling MAGEMin (C library + executable)")
    pin = lock.engines["magemin"]
    src = engine_install_path(lock, root, "magemin")
    with git_environment(io.environment):
        require_repository_root(src, pin.name)
        if not checkout_matches_pin(pin, src):
            io.record(f"MAGEMin: SKIPPED - source is not at locked commit {pin.pin}")
            return

        io.run(["git", "checkout", "--force", "--detach", pin.pin], cwd=src)
        io.run(["git", "clean", "-fdx"], cwd=src)
        apply_patches(pin, src, io.record)
    try:
        for command in pin.build_commands:
            io.run(list(command), cwd=src, extra_env=dict(pin.build_env))
        if all((src / artifact).is_file() for artifact in pin.artifacts):
            io.record(f"MAGEMin: built from {pin.pin}")
        else:
            io.record("MAGEMin: build ran but artifacts missing")
    except subprocess.CalledProcessError as exc:
        io.record(f"MAGEMin: build FAILED ({exc})")


def build_thermoengine(lock: EngineLock, root: Path, io: BuildIO) -> Path | None:
    io.say("Compiling ThermoEngine (Objective-C/C dylibs + Cython package)")
    pin = lock.engines["thermoengine"]
    src = engine_install_path(lock, root, "thermoengine")
    if not checkout_matches_pin(pin, src):
        io.record(f"ThermoEngine: SKIPPED - source is not at locked commit {pin.pin}")
        return
    # Preserve the two legacy records for the single hashability patch.
    with git_environment(io.environment):
        changed = apply_patches(pin, src, lambda line: None)
    if changed:
        io.record("ThermoEngine: patched chem_library.py (Atom.__hash__)")
        io.record("ThermoEngine: patched chemistry.py (Comp unsafe_hash)")
    try:
        for command in pin.build_commands:
            io.run(list(command), cwd=src, extra_env=dict(pin.build_env))
    except subprocess.CalledProcessError as exc:
        io.record(f"ThermoEngine: dylib build FAILED ({exc})")
        return

    dylib_dir = src / (pin.runtime_directory or "lib")
    dylib_dir.mkdir(parents=True, exist_ok=True)
    staged = []
    dylib_names = thermoengine_artifact_names(lock)
    for artifact, dylib in zip(pin.artifacts, dylib_names, strict=True):
        built = src / "src" / dylib
        if built.exists():
            target = src / artifact
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(built, target)
            staged.append(dylib)
    expected_dylibs = list(dylib_names)
    if len(staged) != len(expected_dylibs):
        io.record(f"ThermoEngine: only staged {staged} - expected {expected_dylibs}")
        return
    io.record(f"ThermoEngine: dylibs built and staged in {dylib_dir}")
    return src


def _download(url: str, target: Path, io: BuildIO) -> None:
    io.say(f"Downloading {url}")
    with urllib.request.urlopen(url) as response:
        target.write_bytes(response.read())


def _write_runner(engine_dir: Path, package_dir: Path, binary_name: str) -> None:
    if os.name == "nt":
        runner = engine_dir / "run_alphamelts.command"
        runner.write_text(
            "@echo off\r\n"
            f"\"%~dp0{package_dir.name}\\run-alphamelts.command\" %*\r\n",
            encoding="utf-8",
        )
        return

    runner = engine_dir / "run_alphamelts.command"
    runner.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        f'exec "$SCRIPT_DIR/{package_dir.name}/run-alphamelts.command" "$@"\n',
        encoding="utf-8",
    )
    runner.chmod(0o755)

    link = package_dir / "alphamelts2"
    binary = package_dir / binary_name
    if link.exists() or link.is_symlink():
        link.unlink()
    try:
        link.symlink_to(binary.name)
    except OSError:
        shutil.copy2(binary, link)
    binary.chmod(0o755)
    link.chmod(0o755)
    for script in package_dir.glob("*.command"):
        script.chmod(0o755)


def install_alphamelts(lock: EngineLock, root: Path, io: BuildIO) -> Path:
    engine_dir, package_dir, binary_name = extract_alphamelts(lock, root, io)
    _write_runner(engine_dir, package_dir, binary_name)
    return engine_dir


def extract_alphamelts(lock: EngineLock, root: Path, io: BuildIO) -> tuple[Path, Path, str]:
    system, machine = platform.system(), platform.machine()
    pin = lock.engines["alphamelts"]
    try:
        asset = artifact_for_platform(pin, f"{system}-{machine}")
    except ValueError as exc:
        raise SystemExit(f"No locked alphaMELTS app asset for {system}/{machine}") from exc
    filename = asset.archive_filename
    expected_hash = asset.pin
    binary_name = PurePosixPath(asset.runtime_artifact).name
    version = pin.version
    url = asset.url
    engine_dir = engine_install_path(
        lock,
        root,
        "alphamelts",
        platform_key=f"{system}-{machine}",
    )
    package_dir = engine_dir / PurePosixPath(asset.runtime_artifact).parent
    binary = package_dir / binary_name

    engine_dir.mkdir(parents=True, exist_ok=True)
    zip_path = engine_dir / filename

    _checked_archive(url, zip_path, expected_hash, io)

    if not binary.exists():
        if package_dir.exists():
            shutil.rmtree(package_dir)
        io.say(f"Extracting alphaMELTS {version}")
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(engine_dir)
    if not binary.is_file():
        raise SystemExit(f"alphaMELTS binary missing after extraction: {binary}")

    if asset.reference_sha256 is not None:
        actual_binary_hash = sha256_file(binary).removeprefix("sha256:")
        if actual_binary_hash != asset.reference_sha256:
            raise SystemExit(
                "alphaMELTS binary hash mismatch: "
                f"expected {asset.reference_sha256}, found {actual_binary_hash}"
            )

    return engine_dir, package_dir, binary_name


def _checked_archive(url, zip_path, expected_hash, io):
    filename = zip_path.name
    if (
        not zip_path.exists()
        or sha256_file(zip_path).removeprefix("sha256:") != expected_hash
    ):
        _download(url, zip_path, io)
    actual_hash = sha256_file(zip_path).removeprefix("sha256:")
    if actual_hash != expected_hash:
        raise SystemExit(
            f"alphaMELTS archive hash mismatch for {filename}: {actual_hash}"
        )


def extract_alphamelts_py(target, io):
    asset = private_pin("alphamelts_py")
    archive = target / Path(asset["url"]).name
    _checked_archive(asset["url"], archive, asset["sha256"], io)
    with zipfile.ZipFile(archive) as bundle:
        for name in bundle.namelist():
            path = PurePosixPath(name)
            if not path.parts or path.parts[0] != archive.stem or ".." in path.parts:
                raise ValueError(f"unsafe alphaMELTS Python archive member: {name}")
        bundle.extractall(target)
