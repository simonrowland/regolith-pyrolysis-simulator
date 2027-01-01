"""Read the packaged engine pins without inspecting the local installation."""

from __future__ import annotations

import platform
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

_LOCK_FILENAME = "engines.lock.toml"
_REQUIRED_ENGINE_KEYS = frozenset(
    {
        "alphamelts",
        "magemin",
        "petthermotools",
        "pysulfsat",
        "thermobar",
        "thermoengine",
        "vaporock",
    }
)


@dataclass(frozen=True)
class EnginePlatformAsset:
    url: str
    pin: str
    archive_filename: str
    artifacts: tuple[str, ...]
    runtime_artifact: str
    reference_sha256: str | None = None
    reference_sha256_source: str | None = None


@dataclass(frozen=True)
class EnginePin:
    key: str
    name: str
    source_kind: str
    url: str
    pin: str
    directory: str
    release_version: str = ""
    build_commands: tuple[tuple[str, ...], ...] = ()
    build_env: Mapping[str, str] = field(default_factory=dict)
    identity_extra: Mapping[str, str] = field(default_factory=dict)
    editable_subdir: str | None = None
    patches: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    runtime_artifact: str | None = None
    runtime_directory: str | None = None
    reference_sha256: str | None = None
    reference_sha256_source: str | None = None
    platform_assets: Mapping[str, EnginePlatformAsset] = field(default_factory=dict)
    reference_version_banner: str | None = None

    @property
    def install_dir(self) -> Path:
        return Path(self.directory) / self.pin

    @property
    def version(self) -> str:
        if self.source_kind == "git":
            return f"source {self.pin}"
        return self.release_version


@dataclass(frozen=True)
class EngineLock:
    engines: Mapping[str, EnginePin]


def engine_lock_path() -> Path:
    return Path(__file__).with_name(_LOCK_FILENAME)


def artifact_for_platform(
    pin: EnginePin,
    platform_key: str | None = None,
) -> EnginePlatformAsset:
    if pin.source_kind != "artifact":
        raise ValueError(f"{pin.name} is not a release artifact")
    key = platform_key or f"{platform.system()}-{platform.machine()}"
    try:
        return pin.platform_assets[key]
    except KeyError as exc:
        raise ValueError(f"{pin.name} has no locked asset for {key}") from exc


def _relative_lock_path(value: Any, field_name: str) -> str:
    text = str(value or "").strip()
    candidate = PurePosixPath(text)
    if not text or candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"engine lock {field_name} must be a safe relative path")
    return text


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"engine lock {field_name} must be an array of strings")
    return tuple(item.strip() for item in value)


def _parse_platform_asset(
    engine_key: str,
    platform_key: str,
    raw: Any,
) -> EnginePlatformAsset:
    field_prefix = f"engines.{engine_key}.platform_assets.{platform_key}"
    if not isinstance(raw, Mapping):
        raise ValueError(f"engine lock {field_prefix} must be a table")

    def required(name: str) -> str:
        value = str(raw.get(name) or "").strip()
        if not value:
            raise ValueError(f"engine lock {field_prefix}.{name} is required")
        return value

    url = required("url")
    pin = required("sha256").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError(f"engine lock {field_prefix}.sha256 must be a full SHA-256")
    archive_filename = _relative_lock_path(
        raw.get("archive_filename"), f"{field_prefix}.archive_filename"
    )
    artifacts = tuple(
        _relative_lock_path(path, f"{field_prefix}.artifacts")
        for path in _string_tuple(raw.get("artifacts", []), f"{field_prefix}.artifacts")
    )
    runtime_artifact = _relative_lock_path(
        raw.get("runtime_artifact"), f"{field_prefix}.runtime_artifact"
    )
    if archive_filename not in artifacts or runtime_artifact not in artifacts:
        raise ValueError(
            f"engine lock {field_prefix} requires archive and runtime artifacts"
        )

    reference_sha256 = str(raw.get("reference_sha256") or "").strip().lower() or None
    if reference_sha256 is not None and not re.fullmatch(
        r"[0-9a-f]{64}", reference_sha256
    ):
        raise ValueError(
            f"engine lock {field_prefix}.reference_sha256 must be a 64-character SHA-256"
        )
    reference_source_raw = raw.get("reference_sha256_source")
    reference_source = (
        str(reference_source_raw).strip()
        if reference_source_raw not in (None, "")
        else None
    )
    if reference_sha256 is not None and reference_source != runtime_artifact:
        raise ValueError(
            f"engine lock {field_prefix}.reference_sha256_source must name "
            "the runtime artifact"
        )

    return EnginePlatformAsset(
        url=url,
        pin=pin,
        archive_filename=archive_filename,
        artifacts=artifacts,
        runtime_artifact=runtime_artifact,
        reference_sha256=reference_sha256,
        reference_sha256_source=reference_source,
    )


def _parse_engine_pin(key: str, raw: Any) -> EnginePin:
    if not isinstance(raw, Mapping):
        raise ValueError(f"engine lock engines.{key} must be a table")

    def required(name: str) -> str:
        value = str(raw.get(name) or "").strip()
        if not value:
            raise ValueError(f"engine lock engines.{key}.{name} is required")
        return value

    source_kind = required("source_kind")
    if source_kind not in {"git", "artifact"}:
        raise ValueError(
            f"engine lock engines.{key}.source_kind must be 'git' or 'artifact'"
        )
    url = str(raw.get("url") or "").strip()
    if source_kind == "git" and not url:
        raise ValueError(f"engine lock engines.{key}.url is required for git sources")
    pin = required("commit").lower() if source_kind == "git" else ""
    if source_kind == "git" and not re.fullmatch(r"[0-9a-f]{40}", pin):
        raise ValueError(
            f"engine lock engines.{key}.commit must be a full "
            "40-character hexadecimal pin"
        )

    build_commands_raw = raw.get("build_commands", [])
    if not isinstance(build_commands_raw, list):
        raise ValueError(f"engine lock engines.{key}.build_commands must be an array")
    build_commands: list[tuple[str, ...]] = []
    for index, command in enumerate(build_commands_raw):
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or not part for part in command)
        ):
            raise ValueError(
                f"engine lock engines.{key}.build_commands[{index}] "
                "must be a non-empty array of strings"
            )
        build_commands.append(tuple(command))

    build_env_raw = raw.get("build_env", {})
    if not isinstance(build_env_raw, Mapping) or any(
        not isinstance(env_key, str) or not isinstance(env_value, str)
        for env_key, env_value in build_env_raw.items()
    ):
        raise ValueError(f"engine lock engines.{key}.build_env must be a string table")
    identity_extra_raw = raw.get("identity_extra", {})
    if not isinstance(identity_extra_raw, Mapping) or any(
        not isinstance(extra_key, str) or not isinstance(value, str)
        for extra_key, value in identity_extra_raw.items()
    ):
        raise ValueError(f"engine lock engines.{key}.identity_extra must be a string table")

    platform_assets: dict[str, EnginePlatformAsset] = {}
    artifacts: tuple[str, ...] = ()
    editable_subdir: str | None = None
    runtime_artifact: str | None = None
    runtime_directory: str | None = None
    reference_sha256: str | None = None
    reference_sha256_source: str | None = None
    release_version = ""
    if source_kind == "artifact":
        platform_assets_raw = raw.get("platform_assets")
        if not isinstance(platform_assets_raw, Mapping):
            raise ValueError(f"engine lock engines.{key}.platform_assets table is required")
        required_platforms = {
            "Darwin-arm64",
            "Darwin-x86_64",
            "Linux-x86_64",
            "Windows-AMD64",
        }
        missing_platforms = required_platforms - set(platform_assets_raw)
        if missing_platforms:
            raise ValueError(
                f"engine lock engines.{key} is missing platform assets: "
                + ", ".join(sorted(missing_platforms))
            )
        platform_assets = {
            str(platform_key): _parse_platform_asset(key, str(platform_key), asset_raw)
            for platform_key, asset_raw in platform_assets_raw.items()
        }
        release_version = required("version")
    else:
        artifacts = tuple(
            _relative_lock_path(path, f"engines.{key}.artifacts")
            for path in _string_tuple(raw.get("artifacts", []), f"engines.{key}.artifacts")
        )
        editable_subdir_raw = raw.get("editable_subdir")
        editable_subdir = (
            _relative_lock_path(editable_subdir_raw, f"engines.{key}.editable_subdir")
            if editable_subdir_raw not in (None, "")
            else None
        )
        runtime_artifact_raw = raw.get("runtime_artifact")
        runtime_artifact = (
            _relative_lock_path(runtime_artifact_raw, f"engines.{key}.runtime_artifact")
            if runtime_artifact_raw not in (None, "")
            else None
        )
        runtime_directory_raw = raw.get("runtime_directory")
        runtime_directory = (
            _relative_lock_path(runtime_directory_raw, f"engines.{key}.runtime_directory")
            if runtime_directory_raw not in (None, "")
            else None
        )
        reference_sha256 = str(raw.get("reference_sha256") or "").strip().lower() or None
        if reference_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", reference_sha256
        ):
            raise ValueError(
                f"engine lock engines.{key}.reference_sha256 must be a 64-character sha256"
            )
        reference_sha256_source_raw = raw.get("reference_sha256_source")
        reference_sha256_source = (
            str(reference_sha256_source_raw).strip()
            if reference_sha256_source_raw not in (None, "")
            else None
        )
        if reference_sha256 is not None and reference_sha256_source is None:
            raise ValueError(
                f"engine lock engines.{key}.reference_sha256_source is required "
                "with reference_sha256"
            )
        if reference_sha256_source not in (None, "combined"):
            reference_sha256_source = _relative_lock_path(
                reference_sha256_source, f"engines.{key}.reference_sha256_source"
            )
    banner = raw.get("reference_version_banner")
    if "reference_version_banner" in raw:
        if not isinstance(banner, str) or not banner.strip():
            raise ValueError(
                f"engine lock engines.{key}.reference_version_banner must be a non-empty string"
            )
        if reference_sha256 is None:
            raise ValueError(
                f"engine lock engines.{key}.reference_version_banner requires reference_sha256"
            )
    return EnginePin(
        key=key,
        name=required("name"),
        source_kind=source_kind,
        url=url,
        pin=pin,
        directory=_relative_lock_path(raw.get("directory"), f"engines.{key}.directory"),
        release_version=release_version,
        build_commands=tuple(build_commands),
        build_env=dict(build_env_raw),
        identity_extra=dict(identity_extra_raw),
        editable_subdir=editable_subdir,
        patches=_string_tuple(raw.get("patches", []), f"engines.{key}.patches"),
        artifacts=artifacts,
        runtime_artifact=runtime_artifact,
        runtime_directory=runtime_directory,
        reference_sha256=reference_sha256,
        reference_sha256_source=reference_sha256_source,
        platform_assets=platform_assets,
        reference_version_banner=banner,
    )


def load_engine_lock(path: Path | None = None) -> EngineLock:
    lock_file = path or engine_lock_path()
    if not lock_file.is_file():
        raise FileNotFoundError(f"engine lock missing: {lock_file}")
    raw = tomllib.loads(lock_file.read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise ValueError("engine lock schema_version must be 1")
    engines_raw = raw.get("engines")
    if not isinstance(engines_raw, Mapping):
        raise ValueError("engine lock [engines] table is required")
    unknown = set(engines_raw) - _REQUIRED_ENGINE_KEYS
    if unknown:
        raise ValueError("engine lock has unknown engines: " + ", ".join(sorted(unknown)))
    missing = _REQUIRED_ENGINE_KEYS - set(engines_raw)
    if missing:
        raise ValueError(
            "engine lock is missing required engines: " + ", ".join(sorted(missing))
        )
    engines = {
        str(key).strip().lower(): _parse_engine_pin(str(key).strip().lower(), entry)
        for key, entry in engines_raw.items()
    }
    return EngineLock(engines=engines)


def thermoengine_artifact_names(lock: EngineLock) -> tuple[str, ...]:
    return tuple(
        PurePosixPath(path).name
        for path in lock.engines["thermoengine"].artifacts
    )


def private_pin(key: str) -> dict[str, str]:
    with engine_lock_path().open("rb") as stream:
        return tomllib.load(stream)["private"][key]
