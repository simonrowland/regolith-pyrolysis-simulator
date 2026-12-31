"""Per-machine engine paths, version identity, and provenance."""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import tomllib
import warnings
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from openvapour.install.find import (
    alphamelts_candidates as _legacy_alphamelts_binary_candidates,
    checkout_matches_pin as _checkout_matches_pin,
    explicit_engine_install_path as engine_install_path,
    engine_install_root,
    git_rev,
    installed_identity_digest,
    magemin_binary_candidates as _legacy_magemin_binary_candidates,
    normalize_digest,
    reference_digest,
    sha256_combined,
    sha256_file,
)
from openvapour.install.pins import (
    EngineLock,
    EnginePin,
    EnginePlatformAsset,
    artifact_for_platform,
    engine_lock_path,
    load_engine_lock,
    thermoengine_artifact_names,
)

logger = logging.getLogger(__name__)
_WARNING_REPEAT_COUNTS: dict[str, int] = {}
_WARNING_REPEAT_LOCK = threading.RLock()
_BINARY_SHA256_CACHE: dict[tuple[str, int, int], str] = {}
_BINARY_SHA256_CACHE_LOCK = threading.Lock()

_LEGACY_ENGINE_PATH_COMMANDS = {
    "alphamelts": "alphamelts",
    "magemin": "MAGEMin",
}
_CONFIG_FILENAME = "engines.local.toml"


def _cache_version_label(engine: str, version: str) -> str:
    text = str(version or "").strip()
    if str(engine).strip().lower() not in {"alphamelts", "alphamelts2"}:
        return text

    first_line = text.splitlines()[0] if text else ""
    release = re.search(
        r"\b(?:alphamelts2|alphamelts)\s+v?(\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?)",
        first_line,
        flags=re.IGNORECASE,
    )
    if release:
        return f"alphaMELTS {release.group(1)}"

    bare_release = re.match(
        r"\s*v?(\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?)",
        first_line,
        flags=re.IGNORECASE,
    )
    if bare_release:
        return f"alphaMELTS {bare_release.group(1)}"
    return "alphaMELTS"


@dataclass(frozen=True)
class EngineIdentity:
    name: str
    version: str
    digest: str
    extra: Mapping[str, str] = field(default_factory=dict)

    def cache_version(self) -> str:
        version = _cache_version_label(self.name, self.version)
        digest = normalize_digest(self.digest)
        if not digest:
            return version
        return f"{version} (digest={digest})"


@dataclass(frozen=True)
class EnginePaths:
    thermoengine_dylib_dir: Path | None = None
    alphamelts_binary_path: Path | None = None
    magemin_binary_path: Path | None = None


@dataclass(frozen=True)
class EngineLocalConfig:
    paths: EnginePaths
    identities: Mapping[str, EngineIdentity]


@dataclass(frozen=True)
class EngineDrift:
    code: str
    engine: str
    path: Path
    message: str
    severity: str = "error"


@dataclass(frozen=True)
class EngineCheckReport:
    host: str
    drifts: tuple[EngineDrift, ...]
    artifact_shas: tuple[tuple[str, str, str], ...]

    @property
    def has_errors(self) -> bool:
        return any(drift.severity == "error" for drift in self.drifts)


class EngineInstallRequiredError(FileNotFoundError):
    """A pinned engine layout is unavailable; run the engine installer."""


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def config_path() -> Path:
    return repo_root() / "engines" / _CONFIG_FILENAME


def checkout_matches_pin(pin: EnginePin, path: Path) -> bool:
    return _checkout_matches_pin(pin, path, git_rev)


def render_locked_config(
    lock: EngineLock,
    root: Path,
    *,
    platform_key: str | None = None,
) -> EngineLocalConfig:
    install_root = Path(root).expanduser()
    dirs = {
        key: engine_install_path(
            lock,
            install_root,
            key,
            platform_key=platform_key if key == "alphamelts" else None,
        )
        for key in lock.engines
    }
    assets = {
        key: artifact_for_platform(pin, platform_key)
        for key, pin in lock.engines.items()
        if pin.source_kind == "artifact"
    }
    identities: dict[str, EngineIdentity] = {}
    for key, pin in lock.engines.items():
        digest = installed_identity_digest(pin, dirs[key], assets.get(key), sha256_file)
        if digest:
            identities[key] = EngineIdentity(
                name=key,
                version=pin.version,
                digest=digest,
                extra=pin.identity_extra,
            )

    paths = EnginePaths(
        thermoengine_dylib_dir=(
            dirs["thermoengine"] / PurePosixPath(
                lock.engines["thermoengine"].runtime_directory or "lib"
            )
        ),
        alphamelts_binary_path=(
            dirs["alphamelts"]
            / PurePosixPath(assets["alphamelts"].runtime_artifact)
        ),
        magemin_binary_path=(
            dirs["magemin"]
            / PurePosixPath(lock.engines["magemin"].runtime_artifact or "MAGEMin")
        ),
    )
    return EngineLocalConfig(paths=paths, identities=identities)


def write_locked_config(
    lock: EngineLock,
    root: Path,
    *,
    platform_key: str | None = None,
) -> Path:
    return write_config(render_locked_config(lock, root, platform_key=platform_key))


def _legacy_engine_path_command(engine: str) -> str | None:
    return _LEGACY_ENGINE_PATH_COMMANDS.get(str(engine).strip().lower())


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_engine_checkout(candidate: Path, key: str, pin: EnginePin) -> bool:
    aliases = {key.casefold(), pin.name.casefold(), pin.directory.casefold()}
    if candidate.name.casefold() not in aliases:
        return False
    if (candidate / ".git").exists():
        return True
    if key == "alphamelts" and (
        (candidate / "run_alphamelts.command").exists()
        or any(
            path.exists()
            for path in _legacy_alphamelts_binary_candidates(candidate)
        )
    ):
        return True
    if key == "magemin" and any(
        path.is_file() for path in _legacy_magemin_binary_candidates(candidate)
    ):
        return True
    artifact_paths = list(pin.artifacts)
    artifact_paths.extend(
        relative
        for asset in pin.platform_assets.values()
        for relative in asset.artifacts
    )
    return any((candidate / PurePosixPath(relative)).is_file() for relative in artifact_paths)


def _find_extra_builds(
    lock: EngineLock,
    install_root: Path,
    repos_root: Path,
) -> dict[str, tuple[Path, ...]]:
    if not repos_root.is_dir():
        return {}
    found: dict[str, list[Path]] = {key: [] for key in lock.engines}
    excluded = {".git", ".venv", "__pycache__", "node_modules"}
    for current, directories, _files in os.walk(repos_root, followlinks=False):
        current_path = Path(current)
        directories[:] = [
            name
            for name in directories
            if name not in excluded
            and not _is_within(current_path / name, install_root)
        ]
        for name in tuple(directories):
            candidate = current_path / name
            for key, pin in lock.engines.items():
                if _is_within(candidate, install_root) or not _is_engine_checkout(
                    candidate, key, pin
                ):
                    continue
                found[key].append(candidate)
    for key in lock.engines:
        command = _legacy_engine_path_command(key)
        executable = shutil.which(command) if command else None
        if executable:
            executable_path = Path(executable)
            if _is_within(executable_path, repos_root) and not _is_within(
                executable_path, install_root
            ):
                found[key].append(executable_path.parent)
    return {key: tuple(sorted(set(paths))) for key, paths in found.items() if paths}


def _config_drifts(
    expected: EngineLocalConfig,
    actual_path: Path,
) -> list[EngineDrift]:
    if not actual_path.is_file():
        return [
            EngineDrift(
                "missing_config", "", actual_path, "engines.local.toml is missing"
            )
        ]
    try:
        actual = tomllib.loads(actual_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [EngineDrift("invalid_config", "", actual_path, str(exc))]
    expected_raw = tomllib.loads(render_toml(expected))
    drifts: list[EngineDrift] = []
    expected_paths = expected_raw.get("paths", {})
    actual_paths = actual.get("paths", {})
    if actual_paths != expected_paths:
        drifts.append(
            EngineDrift(
                "config_paths_drift",
                "",
                actual_path,
                "[paths] differs from the lock-generated config",
            )
        )

    expected_identities = expected_raw.get("identity", {})
    actual_identities = actual.get("identity", {})
    if not isinstance(actual_identities, Mapping):
        actual_identities = {}
    for engine in sorted(set(expected_identities) | set(actual_identities)):
        expected_identity = expected_identities.get(engine, {})
        actual_identity = actual_identities.get(engine, {})
        if not isinstance(actual_identity, Mapping):
            actual_identity = {}
        if normalize_digest(str(actual_identity.get("digest") or "")) != normalize_digest(
            str(expected_identity.get("digest") or "")
        ):
            drifts.append(
                EngineDrift(
                    "config_digest_drift",
                    engine,
                    actual_path,
                    "identity digest differs from the lock-generated config",
                )
            )
        if any(
            actual_identity.get(field) != expected_identity.get(field)
            for field in ("name", "version")
        ) or {
            key: value
            for key, value in actual_identity.items()
            if key not in {"name", "version", "digest"}
        } != {
            key: value
            for key, value in expected_identity.items()
            if key not in {"name", "version", "digest"}
        }:
            drifts.append(
                EngineDrift(
                    "config_identity_drift",
                    engine,
                    actual_path,
                    "identity name or version differs from the lock-generated config",
                )
            )
    return drifts


def check_engine_install(
    lock: EngineLock,
    root: Path,
    *,
    repos_root: Path | None = None,
    local_config: Path | None = None,
    library_root: Path | None = None,
    host: str | None = None,
) -> EngineCheckReport:
    install_root = Path(root).expanduser()
    repo_scan_root = repos_root or (Path.home() / "repos")
    drifts: list[EngineDrift] = []
    artifact_shas: list[tuple[str, str, str]] = []

    for key, pin in sorted(lock.engines.items()):
        engine_dir = engine_install_path(lock, install_root, key)
        artifact_pin = (
            artifact_for_platform(pin)
            if pin.source_kind == "artifact"
            else None
        )
        expected_artifacts = artifact_pin.artifacts if artifact_pin else pin.artifacts
        if pin.source_kind == "git":
            if not engine_dir.is_dir():
                drifts.append(
                    EngineDrift("missing_clone", key, engine_dir, "locked clone is missing")
                )
            else:
                actual_commit = git_rev(engine_dir)
                if actual_commit != pin.pin:
                    drifts.append(
                        EngineDrift(
                            "wrong_commit",
                            key,
                            engine_dir,
                            f"expected {pin.pin}, found {actual_commit}",
                        )
                    )
        for relative in expected_artifacts:
            artifact_path = engine_dir / PurePosixPath(relative)
            if not artifact_path.is_file():
                drifts.append(
                    EngineDrift(
                        "missing_artifact",
                        key,
                        artifact_path,
                        "locked artifact is missing",
                    )
                )
                continue
            digest = sha256_file(artifact_path).removeprefix("sha256:")
            artifact_shas.append((key, relative, digest))
            if (
                artifact_pin is not None
                and relative == artifact_pin.archive_filename
                and digest != artifact_pin.pin
            ):
                drifts.append(
                    EngineDrift(
                        "archive_sha256_mismatch",
                        key,
                        artifact_path,
                        f"locked {artifact_pin.pin}, found {digest}",
                    )
                )

        reference_sha256 = (artifact_pin if artifact_pin is not None else pin).reference_sha256
        if reference_sha256 is not None:
            actual_reference = reference_digest(pin, engine_dir, artifact_pin, sha256_file)
            if actual_reference and actual_reference != reference_sha256:
                drifts.append(
                    EngineDrift(
                        "artifact_sha256_drift",
                        key,
                        engine_dir,
                        f"reference {reference_sha256}, found {actual_reference}",
                        severity="error" if artifact_pin is not None else "warning",
                    )
                )

    thermoengine = lock.engines["thermoengine"]
    thermoengine_dir = engine_install_path(lock, install_root, "thermoengine")
    home_library = library_root or (Path.home() / "lib")
    for relative, dylib in zip(
        thermoengine.artifacts,
        thermoengine_artifact_names(lock),
        strict=True,
    ):
        link = home_library / dylib
        target = thermoengine_dir / PurePosixPath(relative)
        if not link.is_symlink() or not target.is_file() or link.resolve() != target.resolve():
            drifts.append(
                EngineDrift(
                    "thermoengine_library_link_drift",
                    "thermoengine",
                    link,
                    f"expected symlink to {target}",
                )
            )

    expected_config = render_locked_config(lock, install_root)
    drifts.extend(_config_drifts(expected_config, local_config or config_path()))
    extras = _find_extra_builds(lock, install_root, repo_scan_root)
    for key, paths in extras.items():
        for extra_path in paths:
            drifts.append(
                EngineDrift(
                    "extra_build",
                    key,
                    extra_path,
                    "engine checkout or build exists outside the canonical engine root",
                    severity="warning",
                )
            )

    return EngineCheckReport(
        host=host or socket.gethostname(),
        drifts=tuple(drifts),
        artifact_shas=tuple(artifact_shas),
    )


def _cached_binary_sha256(binary_path: str | Path) -> str | None:
    path = Path(binary_path).expanduser()
    try:
        resolved = path.resolve()
        stat = resolved.stat()
        if not resolved.is_file():
            return None
        cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
        with _BINARY_SHA256_CACHE_LOCK:
            digest = _BINARY_SHA256_CACHE.get(cache_key)
            if digest is None:
                digest = sha256_file(resolved)
                _BINARY_SHA256_CACHE[cache_key] = digest
            return digest
    except OSError:
        return None


def _cache_version_for_binary(
    engine: str,
    binary_path: str | Path,
    reported_version: str,
) -> str | None:
    path = Path(binary_path).expanduser()
    if not path.is_file():
        resolved = shutil.which(str(binary_path))
        if resolved is None:
            return None
        path = Path(resolved)
    digest = _cached_binary_sha256(path)
    if digest is None:
        return None
    identity = identity_for(engine)
    if identity is not None:
        configured_digest = normalize_digest(identity.digest)
        if configured_digest != digest:
            logger.warning(
                "Configured %s binary digest mismatch; using actual binary "
                "SHA-256 (configured=%s, actual=%s)",
                engine,
                configured_digest,
                digest,
            )
        version = identity.version
        if (
            str(engine).strip().lower() in {"alphamelts", "alphamelts2"}
            and _cache_version_label(engine, version) == "alphaMELTS"
            and reported_version
        ):
            version = reported_version
        return EngineIdentity(
            name=identity.name,
            version=version,
            digest=digest,
            extra=identity.extra,
        ).cache_version()
    return EngineIdentity(
        name=engine,
        version=reported_version,
        digest=digest,
    ).cache_version()


def _parse_identity_block(
    engine_key: str,
    block: Mapping[str, Any],
) -> EngineIdentity | None:
    if not isinstance(block, Mapping):
        return None
    name = str(block.get("name") or engine_key).strip()
    version = str(block.get("version") or "").strip()
    digest = str(block.get("digest") or "").strip()
    if not version or not digest:
        return None
    extra = {
        str(key): str(value).strip()
        for key, value in block.items()
        if str(key) not in {"name", "version", "digest"} and value not in (None, "")
    }
    return EngineIdentity(name=name, version=version, digest=digest, extra=extra)


def load_config(*, required: bool = False) -> EngineLocalConfig | None:
    path = config_path()
    if not path.is_file():
        if required:
            raise EngineInstallRequiredError(
                f"engine local config missing: {path}; run install-engines.py"
            )
        return None
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    paths_block = raw.get("paths", {})
    if not isinstance(paths_block, Mapping):
        paths_block = {}

    def _optional_path(key: str) -> Path | None:
        value = paths_block.get(key)
        if value in (None, ""):
            return None
        candidate = Path(str(value)).expanduser()
        return candidate if candidate.exists() else Path(str(value)).expanduser()

    paths = EnginePaths(
        thermoengine_dylib_dir=_optional_path("thermoengine_dylib_dir"),
        alphamelts_binary_path=_optional_path("alphamelts_binary_path"),
        magemin_binary_path=_optional_path("magemin_binary_path"),
    )

    identities: dict[str, EngineIdentity] = {}
    identity_root = raw.get("identity", {})
    if isinstance(identity_root, Mapping):
        for engine_key, block in identity_root.items():
            parsed = _parse_identity_block(str(engine_key), block)
            if parsed is not None:
                identities[str(engine_key)] = parsed
    return EngineLocalConfig(paths=paths, identities=identities)


def identity_for(engine: str, *, required: bool = False) -> EngineIdentity | None:
    config = load_config()
    identity = config.identities.get(str(engine).strip().lower()) if config else None
    if identity is None and required:
        raise EngineInstallRequiredError(
            f"engine identity for {engine} is missing from {config_path()}; "
            "run install-engines.py"
        )
    return identity


def cache_version_for(engine: str, *, required: bool = False) -> str | None:
    identity = identity_for(engine, required=required)
    if identity is None:
        return None
    return identity.cache_version()


def is_legacy_cache_version(version: str) -> bool:
    text = str(version or "").strip()
    if not text:
        return False
    if "path=" in text or "server=" in text:
        return True
    if "digest=sha256:" in text:
        return False
    if "alphaMELTS subprocess (" in text and "/" in text:
        return True
    if "; /" in text:
        return True
    return False


def _effective_warning_action(
    message: str,
    category: type[Warning],
    module: str,
    lineno: int,
) -> str:
    """Return the first warnings.filterwarnings rule matching this warning."""
    # Match warnings.warn_explicit: first matching message/category/module/line
    # rule wins, and a line number of zero matches every line.
    for (
        action,
        message_pattern,
        filter_category,
        module_pattern,
        filter_lineno,
    ) in warnings.filters:
        if not issubclass(category, filter_category):
            continue
        if message_pattern is not None and message_pattern.match(message) is None:
            continue
        if module_pattern is not None and module_pattern.match(module) is None:
            continue
        if filter_lineno != 0 and filter_lineno != lineno:
            continue
        return action
    return "default"


def warn_once_with_summary(
    key: str,
    message: str,
    *,
    category: type[Warning] = UserWarning,
    stacklevel: int = 2,
) -> bool:
    """Emit according to the active filter and summarize process repeats.

    ``default``, ``once`` and ``module`` filters dedupe by the explicit key,
    so changes to ``warnings.filters`` cannot invalidate the once registry and
    re-flood scorer stderr. ``always`` and ``error`` still reach ``warn`` on
    every call for tests and warnings-as-errors.
    """
    # Preserve the callsite of the direct warnings.warn this helper replaces.
    stacklevel += 1
    warning_key = str(key)
    try:
        warning_frame = sys._getframe(stacklevel - 1)
    except ValueError:
        warning_module = ""
        warning_lineno = 0
    else:
        warning_module = str(warning_frame.f_globals.get("__name__", ""))
        warning_lineno = warning_frame.f_lineno

    with _WARNING_REPEAT_LOCK:
        previous_count = _WARNING_REPEAT_COUNTS.get(warning_key, 0)
        action = _effective_warning_action(
            message, category, warning_module, warning_lineno
        )
        if action == "ignore":
            return False
        if action in {"default", "once", "module"} and previous_count:
            _WARNING_REPEAT_COUNTS[warning_key] = previous_count + 1
            return False

        # Production keys have distinct text; warnings' module action can
        # collapse distinct keys if their message text becomes identical.
        warnings.warn(message, category, stacklevel=stacklevel)
        if previous_count == 0:
            _WARNING_REPEAT_COUNTS[warning_key] = 1
        return previous_count == 0


def _flush_warning_repeat_summaries() -> None:
    with _WARNING_REPEAT_LOCK:
        summaries = tuple(
            (key, count - 1)
            for key, count in sorted(_WARNING_REPEAT_COUNTS.items())
            if count > 1
        )
        for key in _WARNING_REPEAT_COUNTS:
            _WARNING_REPEAT_COUNTS[key] = 1
    for key, count in summaries:
        logger.warning("%s: %d repeats suppressed", key, count)


atexit.register(_flush_warning_repeat_summaries)


def warn_legacy_once(engine: str, message: str) -> None:
    key = str(engine).strip().lower()
    if warn_once_with_summary(
        f"legacy_engine_identity:{key}",
        message,
        stacklevel=3,
    ):
        logger.warning(message)


def find_alphamelts_binary(engine_root: Path | None = None) -> Path | None:
    config = load_config()
    if config is not None and config.paths.alphamelts_binary_path is not None:
        path = config.paths.alphamelts_binary_path.expanduser()
        if path.exists():
            return path

    root = engine_root or (repo_root() / "engines" / "alphamelts")
    for candidate in _legacy_alphamelts_binary_candidates(root):
        if candidate.exists():
            return candidate
    return None


def configured_magemin_binary_path() -> Path | None:
    config = load_config()
    if config is None or config.paths.magemin_binary_path is None:
        return None
    path = config.paths.magemin_binary_path.expanduser()
    return path if path.exists() else None


def resolve_magemin_binary_path(explicit: Any = None) -> Path | None:
    if explicit:
        path = Path(str(explicit)).expanduser()
        return path if path.exists() else None
    return configured_magemin_binary_path()


def setup_thermoengine_dylib_path() -> Path:
    config = load_config()
    dylib_names = thermoengine_artifact_names(load_engine_lock())
    candidates: list[Path] = []
    configured_dir = (
        config.paths.thermoengine_dylib_dir
        if config is not None
        else None
    )
    if configured_dir is not None:
        candidates.append(configured_dir.expanduser())
    candidates.append(Path.home() / "lib")
    for variable in ("DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH"):
        candidates.extend(
            Path(entry).expanduser()
            for entry in os.environ.get(variable, "").split(os.pathsep)
            if entry
        )

    dylib_dir = next(
        (
            candidate
            for candidate in dict.fromkeys(candidates)
            if candidate.is_dir()
            and all((candidate / name).is_file() for name in dylib_names)
        ),
        None,
    )
    if dylib_dir is None:
        missing = ", ".join(dylib_names)
        raise ImportError(
            "ThermoEngine dylibs missing: "
            f"{missing}. Configure {config_path()} "
            "[paths].thermoengine_dylib_dir, provide them under $HOME/lib, "
            "or add their directory to DYLD_LIBRARY_PATH or "
            "DYLD_FALLBACK_LIBRARY_PATH."
        )

    existing = os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "")
    parts = [str(dylib_dir), *(entry for entry in existing.split(os.pathsep) if entry)]
    os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(parts)
    return dylib_dir


def _thermoengine_phaseobjc_library_path() -> Path:
    dylib_dir = setup_thermoengine_dylib_path()
    library_name = next(
        (
            Path(name).name
            for name in thermoengine_artifact_names(load_engine_lock())
            if Path(name).name.startswith("libphaseobjc.")
        ),
        None,
    )
    if library_name is None:
        raise ImportError(
            "ThermoEngine engine lock does not declare its phaseobjc library"
        )
    return dylib_dir / library_name


# Set only after libphaseobjc is mapped. Fork copies that Objective-C runtime
# into the child; Python module names do not show the ctypes load.
_THERMOENGINE_PHASEOBJC_LOADED = False


def thermoengine_phaseobjc_runtime_loaded() -> bool:
    """Whether this process has loaded ThermoEngine's Objective-C runtime."""

    return _THERMOENGINE_PHASEOBJC_LOADED


def _load_thermoengine_phaseobjc_library() -> Path:
    global _THERMOENGINE_PHASEOBJC_LOADED
    library_path = _thermoengine_phaseobjc_library_path()
    try:
        ctypes.CDLL(str(library_path))
    except OSError as exc:
        raise ImportError(
            "ThermoEngine Objective-C library could not be loaded from "
            f"{library_path}: {exc}"
        ) from exc
    _THERMOENGINE_PHASEOBJC_LOADED = True
    return library_path


def render_toml(config: EngineLocalConfig) -> str:
    lines = ["[paths]"]
    paths = config.paths
    if paths.thermoengine_dylib_dir is not None:
        lines.append(
            f"thermoengine_dylib_dir = {json.dumps(str(paths.thermoengine_dylib_dir))}"
        )
    if paths.alphamelts_binary_path is not None:
        lines.append(
            f"alphamelts_binary_path = {json.dumps(str(paths.alphamelts_binary_path))}"
        )
    if paths.magemin_binary_path is not None:
        lines.append(
            f"magemin_binary_path = {json.dumps(str(paths.magemin_binary_path))}"
        )

    for engine_key in sorted(config.identities):
        identity = config.identities[engine_key]
        lines.append("")
        lines.append(f"[identity.{engine_key}]")
        lines.append(f'name = "{identity.name}"')
        lines.append(f'version = "{identity.version}"')
        digest = normalize_digest(identity.digest)
        lines.append(f'digest = "{digest}"')
        for extra_key in sorted(identity.extra):
            value = identity.extra[extra_key]
            if extra_key == "db":
                lines.append(f'db = "{value}"')
            else:
                lines.append(f'{extra_key} = "{value}"')
    lines.append("")
    return "\n".join(lines)


def write_config(config: EngineLocalConfig) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_toml(config), encoding="utf-8")
    return path


__all__ = (
    "EngineCheckReport",
    "EngineDrift",
    "EngineInstallRequiredError",
    "EngineIdentity",
    "EngineLock",
    "EngineLocalConfig",
    "EnginePlatformAsset",
    "EnginePin",
    "EnginePaths",
    "cache_version_for",
    "artifact_for_platform",
    "check_engine_install",
    "checkout_matches_pin",
    "config_path",
    "engine_install_path",
    "engine_install_root",
    "engine_lock_path",
    "find_alphamelts_binary",
    "git_rev",
    "identity_for",
    "is_legacy_cache_version",
    "load_engine_lock",
    "load_config",
    "render_locked_config",
    "render_toml",
    "repo_root",
    "configured_magemin_binary_path",
    "resolve_magemin_binary_path",
    "setup_thermoengine_dylib_path",
    "thermoengine_artifact_names",
    "sha256_combined",
    "sha256_file",
    "warn_legacy_once",
    "write_config",
    "write_locked_config",
)
