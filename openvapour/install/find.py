"""Locate installed engines without launching them."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .pins import EngineLock, EnginePin, EnginePlatformAsset, artifact_for_platform

_ALPHAMELTS_BINARY_NAMES = (
    "alphamelts2",
    "alphamelts_macos",
    "alphamelts_linux",
    "alphamelts_win64.exe",
)


def real_path(path: Path) -> Path:
    """Resolve links and recover on-disk case, including for a new install root."""
    path = path.resolve()
    if sys.platform != "darwin":
        return path
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return real_path(path.parent) / path.name
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
    finally:
        os.close(fd)


def engine_install_root() -> Path:
    return Path.home() / "repos" / "engine-bin"


def engine_install_path(
    lock: EngineLock,
    root: Path | None,
    engine: str,
    *,
    platform_key: str | None = None,
) -> Path:
    return explicit_engine_install_path(
        lock, engine_install_root() if root is None else root, engine, platform_key=platform_key,
    )


def explicit_engine_install_path(
    lock: EngineLock,
    root: Path,
    engine: str,
    *,
    platform_key: str | None = None,
) -> Path:
    pin = lock.engines[str(engine).strip().lower()]
    if pin.source_kind == "artifact":
        asset = artifact_for_platform(pin, platform_key)
        return Path(root).expanduser() / pin.directory / asset.pin
    return Path(root).expanduser() / pin.install_dir


def sha256_file(path: Path) -> str:
    return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"


def sha256_combined(*parts: bytes) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(part)
    return f"sha256:{hasher.hexdigest()}"


def git_rev(clone_root: Path) -> str:
    try:
        rev = subprocess.check_output(
            ["git", "-C", str(clone_root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return rev or "unknown"
    except Exception:
        return "unknown"


def checkout_matches_pin(
    pin: EnginePin, path: Path, revision: Callable[[Path], str] | None = None,
) -> bool:
    return path.is_dir() and (revision or git_rev)(path) == pin.pin


def normalize_digest(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("sha256:"):
        return text
    return f"sha256:{text}"


def installed_identity_digest(
    pin: EnginePin,
    install_dir: Path,
    asset: EnginePlatformAsset | None = None,
    digest: Callable[[Path], str] = sha256_file,
) -> str:
    if pin.key in {"magemin", "alphamelts"}:
        relative = asset.runtime_artifact if asset is not None else pin.runtime_artifact
        artifact = install_dir / PurePosixPath(relative or "")
        return digest(artifact) if artifact.is_file() else ""
    if pin.key == "thermoengine":
        artifacts = [install_dir / PurePosixPath(path) for path in pin.artifacts]
        if not all(path.is_file() for path in artifacts):
            return ""
        return sha256_combined(*(path.read_bytes() for path in artifacts))
    if pin.source_kind == "git":
        return f"sha256:{pin.pin}"
    return ""


def reference_digest(
    pin: EnginePin, engine_dir: Path, asset: EnginePlatformAsset | None,
    digest: Callable[[Path], str] = sha256_file,
) -> str:
    reference = asset if asset is not None else pin
    source = reference.reference_sha256_source
    if source == "combined":
        paths = [engine_dir / PurePosixPath(path) for path in reference.artifacts]
        if all(path.is_file() for path in paths):
            parts = [path.read_bytes() for path in paths]
            parts.append((pin.pin or "").encode("utf-8"))
            return sha256_combined(*parts).removeprefix("sha256:")
    elif source is not None:
        path = engine_dir / PurePosixPath(source)
        if path.is_file():
            return digest(path).removeprefix("sha256:")
    return ""


def locked_binary_version(
    pin: EnginePin, binary: Path, digest: Callable[[Path], str] = sha256_file,
) -> str | None:
    if (
        pin.reference_version_banner is not None
        and digest(binary) == f"sha256:{pin.reference_sha256}"
    ):
        return pin.reference_version_banner
    return None


def magemin_binary_candidates(
    engine_root: Path,
    *,
    sibling_root: Path | None = None,
) -> tuple[Path, ...]:
    """Return MAGEMin's in-tree and optional sibling checkout candidates."""
    root = Path(engine_root)
    candidates = (root / "MAGEMin", root / "bin" / "MAGEMin")
    if sibling_root is not None:
        candidates += (Path(sibling_root) / "MAGEMin" / "MAGEMin",)
    return candidates


def _alphamelts_groups(root: Path) -> Iterator[tuple[Path, ...]]:
    def candidates(directory: Path) -> tuple[Path, ...]:
        return tuple(directory / name for name in _ALPHAMELTS_BINARY_NAMES)

    if root.exists():
        yield candidates(root)
        yield from (candidates(child) for child in sorted(root.iterdir()) if child.is_dir())


def alphamelts_candidates(engine_root: Path) -> tuple[Path, ...]:
    """List direct candidates only when a direct binary is present."""
    groups = _alphamelts_groups(Path(engine_root))
    direct = next(groups, ())
    if any(path.exists() for path in direct):
        return direct
    return direct + tuple(path for group in groups for path in group)


def find_project_alphamelts_binary(engine_root: Path) -> Path | None:
    for group in _alphamelts_groups(engine_root):
        for candidate in group:
            if candidate.exists():
                return candidate
    return None


@dataclass(frozen=True)
class Registration:
    """An exact installation and the identity expected at READY."""

    engine: str
    pin: str
    kind: str
    executable: Path
    version: str
    patches: tuple[str, ...]
    datafile_fingerprint: str

    def __post_init__(self) -> None:
        if self.kind not in ("python", "binary"):
            raise ValueError("expected python or binary")
        if not self.executable.is_absolute():
            raise ValueError("expected an absolute executable path")
        if not isinstance(self.patches, tuple):
            raise ValueError("expected ordered patch names")
        for value in (self.engine, self.pin, self.version, self.datafile_fingerprint, *self.patches):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("expected non-empty engine, pin, version, fingerprint and patch names")

    def check(self) -> None:
        if not self.executable.is_file():
            raise FileNotFoundError(f"missing {self.engine} {self.kind}: {self.executable}")
        if not os.access(self.executable, os.X_OK):
            raise PermissionError(f"not executable: {self.executable}")


def registry_path(registry: Path | None = None) -> Path:
    path = (Path(registry).expanduser() if registry is not None
            else Path.home() / ".config" / "openvapour" / "engines.toml")
    if path.is_dir():
        raise IsADirectoryError(f"--registry must be a file, not a directory: {path}")
    return path


def _read_registry(path: Path) -> dict[tuple[str, str], Registration]:
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}
    entries = {}
    try:
        raw = tomllib.loads(contents.decode("utf-8"))
        if raw.keys() != {"engines"} or not isinstance(raw["engines"], list):
            raise ValueError("expected [[engines]] entries")
        for row in raw["engines"]:
            if not isinstance(row, dict) or not isinstance(row.get("patches"), list):
                raise ValueError("expected an engine table with a patches array")
            row["patches"] = tuple(row["patches"])
            row["executable"] = Path(row["executable"])
            entry = Registration(**row)
            key = (entry.engine, entry.pin)
            if key in entries:
                raise ValueError(f"duplicate entry for {key}")
            entries[key] = entry
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid engine registry {path}: {exc}") from exc
    return entries


def find_registered(
    engine: str, pin: str, *, registry: Path | None = None,
) -> Registration | None:
    """Only an unregistered pin can be absent. A stale entry is an error."""
    entry = _read_registry(registry_path(registry)).get((engine, pin))
    if entry is not None:
        entry.check()
    return entry


@contextmanager
def sibling_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock stable across replacement of the protected path.
    sibling = path.with_name(path.name + ".lock")
    if sibling.is_symlink():
        raise ValueError(f"refusing symlink {sibling}")
    with sibling.open("a+b") as guard:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            yield
        finally:
            # A child forked meanwhile shares this lock. Closing alone would leave it held.
            if os.name != "nt":
                fcntl.flock(guard, fcntl.LOCK_UN)


def register(entry: Registration, *, registry: Path | None = None) -> None:
    """Record an existing executable without running or modifying it."""
    entry.check()
    path = registry_path(registry).resolve()
    with sibling_lock(path):
        entries = _read_registry(path)
        if entries.get((entry.engine, entry.pin)) == entry:
            return
        entries[entry.engine, entry.pin] = entry
        lines = []
        for record in entries.values():
            lines.append("[[engines]]")
            for key, value in vars(record).items():
                encoded = json.dumps(value, default=str, ensure_ascii=False)
                lines.append(f"{key} = " + encoded.replace("\x7f", r"\u007f"))
            lines.append("")
        with TemporaryDirectory(dir=path.parent) as directory:
            temporary = Path(directory) / path.name
            temporary.write_text("\n".join(lines), encoding="utf-8")
            if _read_registry(temporary) != entries:
                raise ValueError(f"registry failed to round-trip: {path}")
            temporary.replace(path)
