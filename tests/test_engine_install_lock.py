from __future__ import annotations

import hashlib
from dataclasses import replace
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from openvapour.engines.magemin import child_env
from openvapour.install import build, find, patches

from simulator.engine_local_config import (
    EngineLocalConfig,
    EngineLock,
    EnginePaths,
    artifact_for_platform,
    check_engine_install,
    engine_install_path,
    load_engine_lock,
    load_config,
    render_locked_config,
    render_toml,
    thermoengine_artifact_names,
    write_config,
    write_locked_config,
)


REPO = Path(__file__).resolve().parents[1]
LOCK_PATH = REPO / "openvapour" / "install" / "engines.lock.toml"


def _checked_extra_builds(
    lock: EngineLock,
    install_root: Path,
    repos_root: Path,
) -> set[tuple[str, Path]]:
    report = check_engine_install(
        lock,
        install_root,
        repos_root=repos_root,
        local_config=repos_root / "engines.local.toml",
        library_root=repos_root / "home-lib",
        host="fake-host",
    )
    return {
        (drift.engine, drift.path)
        for drift in report.drifts
        if drift.code == "extra_build"
    }


def _load_install_engines_module():
    installer_path = REPO / "install-engines.py"
    spec = importlib.util.spec_from_file_location("install_engines_test", installer_path)
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    return installer


def _patch_hunks(patch_file: Path) -> tuple[tuple[Path, int, bytes, bytes], ...]:
    lines = patch_file.read_bytes().splitlines(keepends=True)
    target: Path | None = None
    hunks: list[tuple[Path, int, bytes, bytes]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith(b"+++ b/"):
            target = Path(line[len(b"+++ b/") :].rstrip(b"\r\n").decode())
        elif line.startswith(b"@@ "):
            old_spec, new_spec = line.split(b"@@", 2)[1].split()[:2]
            old_range = old_spec[1:].split(b",", 1)
            new_range = new_spec[1:].split(b",", 1)
            old_start = int(old_range[0])
            old_count = int(old_range[1]) if len(old_range) == 2 else 1
            new_count = int(new_range[1]) if len(new_range) == 2 else 1
            old_remaining = old_count
            new_remaining = new_count
            before = bytearray()
            after = bytearray()
            while old_remaining or new_remaining:
                line = lines[index]
                index += 1
                if line.startswith(b" "):
                    before.extend(line[1:])
                    after.extend(line[1:])
                    old_remaining -= 1
                    new_remaining -= 1
                elif line.startswith(b"-"):
                    before.extend(line[1:])
                    old_remaining -= 1
                elif line.startswith(b"+"):
                    after.extend(line[1:])
                    new_remaining -= 1
                elif line.startswith(b"\\"):
                    continue
                else:
                    raise AssertionError(f"invalid hunk line in {patch_file}: {line!r}")
            assert target is not None
            assert len(before.splitlines(keepends=True)) == old_count
            assert len(after.splitlines(keepends=True)) == new_count
            hunks.append((target, old_start, bytes(before), bytes(after)))
    assert hunks
    return tuple(hunks)


def test_engine_lock_contains_the_reviewed_studio_source_pins(
    tmp_path: Path,
) -> None:
    lock = load_engine_lock(LOCK_PATH)

    assert lock.engines["magemin"].pin == "40ed109d07d4246001cab59382596d33fed79086"
    assert lock.engines["magemin"].patches == (
        "0001-thermocalc-amgo-periclase-reference",
        "0002-lp-iteration-cap-terminates-without-pc-recheck",
        "0003-sb-feo-activity-keeps-four-cation-scaling",
        "0004-headless-singleton-mpi-defaults",
    )
    assert lock.engines["magemin"].reference_sha256 == (
        "52302582d47ec439f560784f6903bab2e1608b3a1ac0ac893ef5291ce106c8a1"
    )
    assert lock.engines["magemin"].reference_version_banner == (
        "MAGEMin    1.9.6 04/06/2026]"
    )
    assert lock.engines["thermoengine"].pin == "df7a5f4609116a83bf40a5a352a19e3826a822d9"
    assert lock.engines["thermoengine"].patches == ("0001-comp-hashability",)
    assert lock.engines["vaporock"].patches == (
        "0001-mn-ni-co-carriers", "0002-janaf-multi-interval-closure",
    )
    assert lock.engines["vaporock"].pin == "0159678a8eefb51dfe3f12bb646dc38507a07230"
    assert lock.engines["pysulfsat"].pin == "ed7c4a03e2e03b327e962d83f7f07ebf418c7bb7"
    assert lock.engines["petthermotools"].pin == "74a41ff5685d9c8280b90667bfa43efe97fca87c"
    assert lock.engines["thermobar"].pin == "90ea2cd71eb41ea7d507263787a2b232446bc822"
    alpha_assets = lock.engines["alphamelts"].platform_assets
    assert set(alpha_assets) == {
        "Darwin-arm64",
        "Darwin-x86_64",
        "Linux-x86_64",
        "Windows-AMD64",
    }
    assert alpha_assets["Darwin-arm64"].url.endswith(
        "alphamelts-app-2.3.1-macos-arm64.zip"
    )
    assert alpha_assets["Darwin-arm64"].reference_sha256 == (
        "d91bd8baee106dee03136e7bf16a9e2c6c17d0dda6c978ff1bfd698c0b073a85"
    )
    canonical_root = tmp_path / "engine-bin"
    alpha_pin = lock.engines["alphamelts"]
    for platform_key, asset in lock.engines["alphamelts"].platform_assets.items():
        assert engine_install_path(
            lock, canonical_root, "alphamelts", platform_key=platform_key
        ) == canonical_root / alpha_pin.directory / asset.pin


def test_build_magemin_applies_locked_patches_before_build_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    lock = load_engine_lock(LOCK_PATH)
    pin = lock.engines["magemin"]
    patch_root = patches.PATCH_DIR / "magemin"
    patch_hunks = tuple(
        _patch_hunks(patch_root / f"{patch_name}.patch")
        for patch_name in pin.patches
    )
    source_lines: dict[Path, list[bytes]] = {}
    line_delta: dict[Path, int] = {}
    padding = b"/* fixture padding */\r\n"
    for hunks in patch_hunks:
        for relative_path, old_start, before, after in hunks:
            old_lines = before.splitlines(keepends=True)
            for patch_bytes in (before, after):
                assert b"\r\n" in patch_bytes
                assert b"\n" not in patch_bytes.replace(b"\r\n", b"")
            initial_start = old_start - 1 - line_delta.get(relative_path, 0)
            assert initial_start >= 0
            fixture = source_lines.setdefault(relative_path, [])
            required_length = initial_start + len(old_lines)
            if len(fixture) < required_length:
                fixture.extend([padding] * (required_length - len(fixture)))
            assert fixture[initial_start:required_length] == [padding] * len(old_lines)
            fixture[initial_start:required_length] = old_lines
        for relative_path in {hunk[0] for hunk in hunks}:
            line_delta[relative_path] = line_delta.get(relative_path, 0) + sum(
                len(after.splitlines(keepends=True)) - len(before.splitlines(keepends=True))
                for path, _old_start, before, after in hunks
                if path == relative_path
            )

    expected_lines = {
        relative_path: list(lines)
        for relative_path, lines in source_lines.items()
    }
    for hunks in patch_hunks:
        for relative_path in {hunk[0] for hunk in hunks}:
            target = expected_lines[relative_path]
            for _path, old_start, before, after in sorted(
                (hunk for hunk in hunks if hunk[0] == relative_path),
                key=lambda hunk: hunk[1],
                reverse=True,
            ):
                old_lines = before.splitlines(keepends=True)
                start = old_start - 1
                assert target[start : start + len(old_lines)] == old_lines
                target[start : start + len(old_lines)] = after.splitlines(keepends=True)
    expected = {
        relative_path: b"".join(lines)
        for relative_path, lines in expected_lines.items()
    }

    fixture_repo = tmp_path / "magemin-source-fixture"
    for relative_path, lines in source_lines.items():
        target = fixture_repo / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"".join(lines))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    (fixture_repo / "extra").write_bytes(b"before\n")
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Engine installer test",
            "GIT_AUTHOR_EMAIL": "engine-test@example.invalid",
            "GIT_COMMITTER_NAME": "Engine installer test",
            "GIT_COMMITTER_EMAIL": "engine-test@example.invalid",
        }
    )
    subprocess.run(
        ["git", "-C", str(fixture_repo), "init", "--quiet"],
        check=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(fixture_repo), "add", "--all"],
        check=True,
        env=git_env,
    )
    subprocess.run(
        [
            "git", "-C", str(fixture_repo), "commit", "--quiet", "-m",
            "MAGEMin patch fixture",
        ],
        check=True,
        env=git_env,
    )
    fixture_pin = subprocess.check_output(
        ["git", "-C", str(fixture_repo), "rev-parse", "HEAD"],
        text=True,
        env=git_env,
    ).strip()

    build_count = tmp_path / "build-invocations"
    build_check = "import hashlib; from pathlib import Path; " + "; ".join(
        f"assert hashlib.sha256(Path({str(path)!r}).read_bytes()).hexdigest() == {hashlib.sha256(data).hexdigest()!r}"
        for path, data in expected.items()
    ) + (
        f"; counter = Path({str(build_count)!r}); "
        "counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1'); "
        "Path('build.ok').touch()"
    )
    lock = EngineLock(
        engines={
            **lock.engines,
            "magemin": replace(
                pin,
                pin=fixture_pin,
                build_commands=((sys.executable, "-c", build_check),),
                artifacts=(),
            ),
        }
    )
    root = tmp_path / "engine-bin"
    source = engine_install_path(lock, root, "magemin")
    source.parent.mkdir(parents=True)
    fixture_repo.rename(source)
    root.mkdir(exist_ok=True)
    outside_marker = root / "outside-magemin-source"
    outside_marker.write_bytes(b"must survive MAGEMin clean")

    build.build_magemin(lock, root, installer._build_io())
    first_build = {
        path: (source / path).read_bytes()
        for path in expected
    }
    build.build_magemin(lock, root, installer._build_io())
    second_build = {
        path: (source / path).read_bytes()
        for path in expected
    }

    assert first_build == expected
    assert second_build == first_build
    assert build_count.read_text() == "2"
    assert (source / "build.ok").is_file()
    assert outside_marker.read_bytes() == b"must survive MAGEMin clean"

    # Upgrade a previously built tree when the lock gains another patch.
    import shutil

    patch_dir = tmp_path / "patches" / "magemin"
    shutil.copytree(patch_root, patch_dir)
    monkeypatch.setattr(patches, "PATCH_DIR", patch_dir.parent)
    (patch_dir / "0005-extra.patch").write_bytes(
        b"--- a/extra\n+++ b/extra\n@@ -1 +1 @@\n-before\n+after\n"
    )
    upgraded = replace(lock.engines["magemin"], patches=(*pin.patches, "0005-extra"))
    installer._REPORT.clear()
    build.build_magemin(EngineLock({"magemin": upgraded}), root, installer._build_io())
    assert installer._REPORT[:5] == [
        f"MAGEMin: applied {name}.patch" for name in upgraded.patches
    ]
    assert (source / "extra").read_bytes() == b"after\n"
    assert build_count.read_text() == "3"


@pytest.mark.parametrize("patch_name", ("../x", "/abs", "a/b"))
def test_apply_magemin_patches_rejects_path_shaped_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_name: str,
) -> None:
    installer = _load_install_engines_module()
    monkeypatch.setattr(patches, "PATCH_DIR", tmp_path / "patches")

    with pytest.raises(ValueError, match="invalid MAGEMin patch name"):
        pin = replace(load_engine_lock().engines["magemin"], patches=(patch_name,))
        patches.apply_patches(pin, tmp_path, installer._record)


def test_apply_magemin_patches_raises_for_missing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(patches, "PATCH_DIR", tmp_path / "patches")

    with pytest.raises(FileNotFoundError, match="locked MAGEMin patch is missing"):
        pin = replace(load_engine_lock().engines["magemin"], patches=("missing",))
        patches.apply_patches(pin, source, installer._record)


@pytest.mark.parametrize(
    ("patch_name", "source_text", "patch_text"),
    (
        (
            "conflict",
            "conflict\n",
            "diff --git a/src/sample.c b/src/sample.c\n"
            "--- a/src/sample.c\n+++ b/src/sample.c\n"
            "@@ -1 +1 @@\n-before\n+after\n",
        ),
        (
            "0002-partial",
            "after-one\nleft\nmiddle\nright\nbefore-two\n",
            "diff --git a/src/sample.c b/src/sample.c\n"
            "--- a/src/sample.c\n+++ b/src/sample.c\n"
            "@@ -1,2 +1,2 @@\n-before-one\n+after-one\n left\n"
            "@@ -4,2 +4,2 @@\n right\n-before-two\n+after-two\n",
        ),
    ),
)
def test_apply_magemin_patches_raises_for_conflict_or_partial_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_name: str,
    source_text: str,
    patch_text: str,
) -> None:
    installer = _load_install_engines_module()
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    subprocess.run(
        ["git", "-C", str(source), "init", "--quiet"],
        check=True,
        env=os.environ.copy(),
    )
    target = source / "src" / "sample.c"
    target.parent.mkdir(parents=True)
    target.write_text(source_text, encoding="utf-8")
    patch_dir = tmp_path / "patches" / "magemin"
    patch_dir.mkdir(parents=True)
    (patch_dir / f"{patch_name}.patch").write_text(patch_text, encoding="utf-8")
    monkeypatch.setattr(patches, "PATCH_DIR", tmp_path / "patches")

    with pytest.raises(RuntimeError, match="cannot apply locked MAGEMin patch"):
        pin = replace(load_engine_lock().engines["magemin"], patches=(patch_name,))
        patches.apply_patches(pin, source, installer._record)

    assert target.read_text(encoding="utf-8") == source_text


@pytest.mark.parametrize("key", ("vaporock", "thermoengine"))
def test_locked_patch_set_is_idempotent_and_applies_missing_patches(
    tmp_path: Path, key: str,
) -> None:
    pin = load_engine_lock().engines[key]
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    files = [patches.PATCH_DIR / key / f"{name}.patch" for name in pin.patches]
    for patch in files:
        for relative, _, before, _ in _patch_hunks(patch):
            target = tmp_path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("ab") as stream:
                stream.write(b"padding\n" * 10 + before)

    records = []
    with patches.git_environment(os.environ):
        assert patches.apply_patches(pin, tmp_path, records.append)
        assert records == [f"{pin.name}: applied {f.name}" for f in files]
        records.clear()
        assert not patches.apply_patches(pin, tmp_path, records.append)
        assert records == [f"{pin.name}: already applied {f.name}" for f in files]
        if len(files) > 1:
            subprocess.run(
                ["git", "-C", str(tmp_path), "apply", "--reverse",
                 "--whitespace=nowarn", str(files[-1])], check=True,
            )
            records.clear()
            assert patches.apply_patches(pin, tmp_path, records.append)
            assert records == [
                f"{pin.name}: already applied {files[0].name}",
                f"{pin.name}: applied {files[1].name}",
            ]
            assert _patch_hunks(files[1])[0][3] in target.read_bytes()


def test_build_magemin_rejects_a_source_nested_in_another_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    lock = load_engine_lock(LOCK_PATH)
    root = tmp_path / "engine-bin"
    source = engine_install_path(lock, root, "magemin")
    source.mkdir(parents=True)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    subprocess.run(
        ["git", "-C", str(tmp_path), "init", "--quiet"],
        check=True,
        env=os.environ.copy(),
    )
    monkeypatch.setattr(build, "checkout_matches_pin", lambda pin, path, revision=None: True)
    monkeypatch.setattr(installer, "_run", lambda command, cwd=None, extra_env=None: pytest.fail("git/build ran"))

    with pytest.raises(RuntimeError, match="not its own Git repository root") as exc_info:
        build.build_magemin(lock, root, installer._build_io())

    assert str(source.resolve()) in str(exc_info.value)
    assert str(tmp_path.resolve()) in str(exc_info.value)


def test_build_magemin_accepts_case_variant_of_source_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    lock = load_engine_lock(LOCK_PATH)
    pin = lock.engines["magemin"]
    actual_root = tmp_path / "Engine-Bin"
    source = engine_install_path(lock, actual_root, "magemin")
    target = source / "src" / "sample.c"
    target.parent.mkdir(parents=True)
    target.write_text("before\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Engine installer test",
            "GIT_AUTHOR_EMAIL": "engine-test@example.invalid",
            "GIT_COMMITTER_NAME": "Engine installer test",
            "GIT_COMMITTER_EMAIL": "engine-test@example.invalid",
        }
    )
    subprocess.run(
        ["git", "-C", str(source), "init", "--quiet"],
        check=True,
        env=git_env,
    )
    subprocess.run(["git", "-C", str(source), "add", "--all"], check=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(source), "commit", "--quiet", "-m", "fixture"],
        check=True,
        env=git_env,
    )
    fixture_pin = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        text=True,
        env=git_env,
    ).strip()
    lock = EngineLock(
        engines={
            **lock.engines,
            "magemin": replace(
                pin,
                pin=fixture_pin,
                patches=("case-variant",),
                build_commands=(),
                artifacts=(),
            ),
        }
    )
    relocated_source = engine_install_path(lock, actual_root, "magemin")
    if relocated_source != source:
        relocated_source.parent.mkdir(parents=True, exist_ok=True)
        source.rename(relocated_source)
        source = relocated_source
        target = source / "src" / "sample.c"

    case_variant_root = actual_root.with_name(actual_root.name.lower())
    if not case_variant_root.exists() or not os.path.samefile(actual_root, case_variant_root):
        pytest.skip("case-variant path skipped because this filesystem is case-sensitive")

    patch_dir = tmp_path / "patches" / "magemin"
    patch_dir.mkdir(parents=True)
    patch_name = "case-variant"
    (patch_dir / f"{patch_name}.patch").write_text(
        "diff --git a/src/sample.c b/src/sample.c\n"
        "--- a/src/sample.c\n+++ b/src/sample.c\n"
        "@@ -1 +1 @@\n-before\n+after\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(patches, "PATCH_DIR", tmp_path / "patches")

    build.build_magemin(lock, case_variant_root, installer._build_io())

    assert target.read_text(encoding="utf-8") == "after\n"


def test_apply_magemin_patches_rejects_nested_parent_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    parent = tmp_path / "parent-repository"
    source = parent / "nested" / "source"
    target = source / "src" / "sample.c"
    target.parent.mkdir(parents=True)
    target.write_text("before\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    subprocess.run(
        ["git", "-C", str(parent), "init", "--quiet"],
        check=True,
        env=os.environ.copy(),
    )
    patch_dir = tmp_path / "patches" / "magemin"
    patch_dir.mkdir(parents=True)
    patch_name = "nested"
    (patch_dir / f"{patch_name}.patch").write_text(
        "diff --git a/src/sample.c b/src/sample.c\n"
        "--- a/src/sample.c\n+++ b/src/sample.c\n"
        "@@ -1 +1 @@\n-before\n+after\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(patches, "PATCH_DIR", tmp_path / "patches")

    with pytest.raises(RuntimeError, match="not its own Git repository root") as exc_info:
        pin = replace(load_engine_lock().engines["magemin"], patches=(patch_name,))
        patches.apply_patches(pin, source, installer._record)

    assert str(source.resolve()) in str(exc_info.value)
    assert str(parent.resolve()) in str(exc_info.value)
    assert target.read_text(encoding="utf-8") == "before\n"


@pytest.mark.parametrize(
    "banner,with_digest", [('"   "', True), ("42", True), ('"MAGEMin"', False)]
)
def test_engine_lock_rejects_invalid_reference_banner(
    tmp_path: Path, banner: str, with_digest: bool,
) -> None:
    lines = LOCK_PATH.read_text(encoding="utf-8").splitlines()
    lock_path = tmp_path / "engines.lock.toml"
    lock_path.write_text(
        "\n".join(
            f"reference_version_banner = {banner}"
            if line.startswith("reference_version_banner = ") else line
            for line in lines
            if with_digest or not line.startswith("reference_sha256 = ")
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reference_version_banner"):
        load_engine_lock(lock_path)


def test_engine_lock_rejects_short_git_commits(tmp_path: Path) -> None:
    source = LOCK_PATH.read_text(encoding="utf-8")
    invalid = source.replace(
        'commit = "40ed109d07d4246001cab59382596d33fed79086"',
        'commit = "40ed109"',
        1,
    )
    lock_path = tmp_path / "engines.lock.toml"
    lock_path.write_text(invalid, encoding="utf-8")

    with pytest.raises(ValueError, match="full 40-character"):
        load_engine_lock(lock_path)


def test_clone_locked_sources_refuses_a_wrong_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = _load_install_engines_module()
    lock = load_engine_lock(LOCK_PATH)
    root = tmp_path / "engine-bin"
    revisions: dict[Path, str] = {}
    for key, pin in lock.engines.items():
        if pin.source_kind != "git":
            continue
        source = engine_install_path(lock, root, key)
        source.mkdir(parents=True)
        revisions[source] = pin.pin
    destination = engine_install_path(lock, root, "magemin")
    marker = destination / "existing-data"
    marker.write_bytes(b"preserve wrong-pin checkout")
    commands: list[list[str]] = []
    revisions[destination] = "0" * 40
    monkeypatch.setattr(
        find,
        "git_rev",
        lambda clone_root: revisions[clone_root],
    )
    monkeypatch.setattr(installer, "_run", lambda command, cwd=None, extra_env=None: commands.append(command))

    build.clone_locked_sources(lock, root, installer._build_io())

    assert commands == []
    assert marker.read_bytes() == b"preserve wrong-pin checkout"


def test_engine_verify_fails_install_when_a_fresh_import_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from simulator.melt_backend import alphamelts as alphamelts_backend
    from simulator.melt_backend import magemin as magemin_backend

    installer = _load_install_engines_module()
    lock = load_engine_lock(LOCK_PATH)
    root = tmp_path / "engine-bin"
    magemin = engine_install_path(lock, root, "magemin") / "MAGEMin"
    magemin.parent.mkdir(parents=True)
    magemin.write_bytes(b"fake binary")
    import_environments: list[dict[str, str]] = []
    magemin_verifications: list[list[str]] = []
    launch_order: list[str] = []
    launch_envs: list[dict[str, str] | None] = []

    def fail_import(command, **kwargs):
        if "-c" in command:
            import_environments.append(kwargs["env"])
            return SimpleNamespace(returncode=1, stdout="", stderr="import failed")
        return SimpleNamespace(returncode=0, stdout="MAGEMin", stderr="")

    def verify_magemin(command, **kwargs):
        launch_order.append("launch")
        magemin_verifications.append(command)
        launch_envs.append(kwargs.get("env"))
        return SimpleNamespace(returncode=0, stdout="MAGEMin", stderr="")

    @contextmanager
    def recording_slot(_timeout: float):
        launch_order.append("enter")
        try:
            yield
        finally:
            launch_order.append("exit")

    # Parent values differ from the launch contract so a bare environ copy
    # cannot satisfy the child-env assertions.
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("OMPI_MCA_btl", "tcp")
    monkeypatch.setenv("OMPI_MCA_pml", "cm")
    monkeypatch.setenv("HWLOC_COMPONENTS", "opencl")
    monkeypatch.setenv("MPLBACKEND", "MacOSX")
    monkeypatch.setattr(installer.subprocess, "run", fail_import)
    monkeypatch.setattr(
        alphamelts_backend,
        "_run_alphamelts_subprocess",
        verify_magemin,
    )
    monkeypatch.setattr(
        magemin_backend,
        "_magemin_subprocess_slot",
        recording_slot,
    )
    monkeypatch.setattr(installer, "checkout_matches_pin", lambda _pin, _path: True)

    with pytest.raises(SystemExit, match="Engine verification failed"):
        installer.verify(Path("/fake/python"), lock, root)

    assert len(import_environments) == 5
    assert magemin_verifications == [[str(magemin), "--version"]]
    assert launch_order == ["enter", "launch", "exit"]
    assert len(launch_envs) == 1 and launch_envs[0] is not None
    child = launch_envs[0]
    expected = child_env()
    assert child["OMPI_MCA_btl"] == expected["OMPI_MCA_btl"] == "self"
    assert child["OMPI_MCA_pml"] == expected["OMPI_MCA_pml"] == "ob1"
    assert child["HWLOC_COMPONENTS"] == expected["HWLOC_COMPONENTS"] == "-opencl"
    assert child["MPLBACKEND"] == expected["MPLBACKEND"] == "Agg"
    assert "DISPLAY" not in child
    assert "DISPLAY" not in expected
    assert os.environ["DISPLAY"] == ":99"
    assert os.environ["OMPI_MCA_btl"] == "tcp"
    assert all(
        environment["DYLD_FALLBACK_LIBRARY_PATH"].startswith(
            str(Path.home() / "lib")
        )
        for environment in import_environments
    )


def test_lock_rendering_is_deterministic_and_pathless_in_identity_versions(
    tmp_path: Path,
) -> None:
    lock = load_engine_lock(LOCK_PATH)
    root = tmp_path / "repos" / "engine-bin"
    other_root = tmp_path / "other-host" / "engine-bin"

    for install_root in (root, other_root):
        for key, pin in lock.engines.items():
            engine_dir = engine_install_path(lock, install_root, key)
            artifacts = (
                artifact_for_platform(pin).artifacts
                if pin.source_kind == "artifact"
                else pin.artifacts
            )
            for artifact in artifacts:
                path = engine_dir / artifact
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f"{key}/{artifact}".encode())

    config = render_locked_config(lock, root)
    first = render_toml(config)
    second = render_toml(render_locked_config(lock, root))
    other_magemin = engine_install_path(lock, other_root, "magemin") / "MAGEMin"
    other_magemin.write_bytes(b"same source pin, different native build")
    other_root_config = render_locked_config(lock, other_root)

    assert first == second
    assert f'"{root}/MAGEMin/{lock.engines["magemin"].pin}/MAGEMin"' in first
    assert 'version = "source 40ed109d07d4246001cab59382596d33fed79086"' in first
    assert config.identities["magemin"].extra == {"db": "ig"}
    assert config.identities["magemin"].version == other_root_config.identities[
        "magemin"
    ].version
    assert config.identities["magemin"].digest != other_root_config.identities[
        "magemin"
    ].digest
    assert config.identities["magemin"].cache_version() != other_root_config.identities[
        "magemin"
    ].cache_version()
    assert {
        key: identity.version for key, identity in config.identities.items()
    } == {
        key: identity.version
        for key, identity in other_root_config.identities.items()
    }
    assert str(tmp_path) not in "\n".join(
        line for line in first.splitlines() if line.startswith("version = ")
    )


def test_render_toml_round_trips_windows_style_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module

    windows_paths = {
        "thermoengine_dylib_dir": (
            r"C:\Users\operator\repos\engine-bin\thermoengine\pin\lib"
        ),
        "alphamelts_binary_path": (
            r"C:\Users\operator\repos\engine-bin\alphamelts\pin\alphamelts.exe"
        ),
        "magemin_binary_path": (
            r"C:\Users\operator\repos\engine-bin\magemin\pin\MAGEMin.exe"
        ),
    }
    config = EngineLocalConfig(
        paths=EnginePaths(
            **{key: Path(value) for key, value in windows_paths.items()}
        ),
        identities={},
    )
    path = tmp_path / "engines.local.toml"
    monkeypatch.setattr(module, "config_path", lambda: path)

    write_config(config)
    loaded = load_config(required=True)

    assert loaded is not None
    assert {
        key: str(getattr(loaded.paths, key))
        for key in windows_paths
    } == windows_paths


def test_lock_rendering_does_not_discover_legacy_engine_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module

    lock = load_engine_lock(LOCK_PATH)
    checkout = tmp_path / "checkout"
    root = tmp_path / "home" / "repos" / "engine-bin"
    legacy_magemin = checkout / "engines" / "magemin" / "MAGEMin"
    sibling_magemin = checkout.parent / "MAGEMin" / "MAGEMin"
    legacy_alpha = checkout / "engines" / "alphamelts" / "alphamelts2"
    legacy_magemin.parent.mkdir(parents=True)
    sibling_magemin.parent.mkdir(parents=True)
    legacy_alpha.parent.mkdir(parents=True)
    legacy_magemin.write_bytes(b"legacy binary")
    sibling_magemin.write_bytes(b"legacy sibling binary")
    legacy_alpha.write_bytes(b"legacy alphaMELTS")
    home = tmp_path / "home"
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    for name in ("MAGEMin", "alphamelts"):
        executable = path_bin / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    (home / "lib").mkdir(parents=True)
    for name in thermoengine_artifact_names(lock):
        (home / "lib" / name).write_bytes(b"legacy dylib")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path_bin))
    monkeypatch.setattr(
        module,
        "config_path",
        lambda: checkout / "engines" / "engines.local.toml",
    )

    for key, pin in lock.engines.items():
        engine_dir = engine_install_path(lock, root, key)
        if pin.source_kind == "git":
            (engine_dir / ".git").mkdir(parents=True, exist_ok=True)
            artifacts = pin.artifacts
        else:
            asset = artifact_for_platform(pin)
            artifacts = asset.artifacts
        for artifact in artifacts:
            path = engine_dir / artifact
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"{key}/{artifact}".encode())

    config_path = write_locked_config(lock, root)
    config = load_config(required=True)
    report = check_engine_install(
        lock,
        root,
        repos_root=tmp_path,
        local_config=config_path,
        library_root=home / "lib",
        host="fake-host",
    )

    assert config is not None
    assert config.paths.magemin_binary_path == (
        engine_install_path(lock, root, "magemin") / "MAGEMin"
    )
    alpha_asset = artifact_for_platform(lock.engines["alphamelts"])
    assert config.paths.alphamelts_binary_path == engine_install_path(
        lock, root, "alphamelts"
    ) / alpha_asset.runtime_artifact
    drift_codes = {drift.code for drift in report.drifts}
    assert "extra_build" in drift_codes
    assert "config_paths_drift" not in drift_codes
    assert "config_digest_drift" not in drift_codes
    extra_paths = {
        drift.path for drift in report.drifts if drift.code == "extra_build"
    }
    assert legacy_magemin.parent in extra_paths
    assert sibling_magemin.parent in extra_paths
    assert legacy_alpha.parent in extra_paths
    written = config_path.read_text(encoding="utf-8")
    assert all(
        str(path) not in written
        for path in (
            checkout,
            sibling_magemin.parent,
            legacy_alpha.parent,
            path_bin,
            home / "lib",
        )
    )


def test_check_reports_each_magemin_runtime_binary_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module
    from simulator.melt_backend import magemin as runtime

    lock = load_engine_lock(LOCK_PATH)
    repos_root = tmp_path / "repos"
    install_root = tmp_path / "home" / "repos" / "engine-bin"
    empty_project = repos_root / "magemin-order" / "project"
    empty_engine_root = empty_project / "engines" / "magemin"
    empty_engine_root.mkdir(parents=True)
    empty_candidates = module._legacy_magemin_binary_candidates(
        empty_engine_root,
        sibling_root=empty_project.parent,
    )
    monkeypatch.setattr(
        runtime,
        "__file__",
        str(empty_project / "simulator" / "melt_backend" / "magemin.py"),
    )
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    observed: list[Path] = []
    original_exists = Path.exists

    def record_candidates(path: Path) -> bool:
        observed.append(path)
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", record_candidates)
    assert runtime.MAGEMinBackend._locate_binary(None) is None
    assert tuple(observed) == empty_candidates
    monkeypatch.setattr(Path, "exists", original_exists)
    assert not _checked_extra_builds(lock, install_root, repos_root)

    for index in range(3):
        project_root = repos_root / f"magemin-case-{index}" / "project"
        engine_root = project_root / "engines" / "magemin"
        candidates = module._legacy_magemin_binary_candidates(
            engine_root,
            sibling_root=project_root.parent,
        )
        assert candidates == (
            engine_root / "MAGEMin",
            engine_root / "bin" / "MAGEMin",
            project_root.parent / "MAGEMin" / "MAGEMin",
        )
        selected = candidates[index]
        selected.parent.mkdir(parents=True, exist_ok=True)
        selected.write_bytes(b"legacy MAGEMin executable")
        selected.chmod(0o755)
        monkeypatch.setattr(
            runtime,
            "__file__",
            str(project_root / "simulator" / "melt_backend" / "magemin.py"),
        )
        assert runtime.MAGEMinBackend._locate_binary(None) == selected

        expected_checkout = engine_root if index < 2 else selected.parent
        assert ("magemin", expected_checkout) in _checked_extra_builds(
            lock,
            install_root,
            repos_root,
        )


def test_check_reports_each_alphamelts_runtime_binary_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    lock = load_engine_lock(LOCK_PATH)
    repos_root = tmp_path / "repos"
    install_root = tmp_path / "home" / "repos" / "engine-bin"
    order_root = (
        repos_root
        / "alphamelts-order"
        / "project"
        / "engines"
        / "alphamelts"
    )
    order_root.mkdir(parents=True)
    (order_root / "bundle-a").mkdir()
    (order_root / "bundle-z").mkdir()
    expected_candidates = module._legacy_alphamelts_binary_candidates(order_root)
    backend = AlphaMELTSBackend()
    observed: list[Path] = []
    original_exists = Path.exists

    def record_candidates(path: Path) -> bool:
        if path != order_root:
            observed.append(path)
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", record_candidates)
    assert backend._find_project_binary(order_root) is None
    assert tuple(observed) == expected_candidates
    monkeypatch.setattr(Path, "exists", original_exists)
    assert ("alphamelts", order_root) not in _checked_extra_builds(
        lock,
        install_root,
        repos_root,
    )

    for index in range(len(expected_candidates)):
        engine_root = (
            repos_root
            / f"alphamelts-case-{index}"
            / "project"
            / "engines"
            / "alphamelts"
        )
        engine_root.mkdir(parents=True)
        (engine_root / "bundle-a").mkdir()
        (engine_root / "bundle-z").mkdir()
        selected = module._legacy_alphamelts_binary_candidates(engine_root)[
            index
        ]
        selected.parent.mkdir(parents=True, exist_ok=True)
        selected.write_bytes(b"legacy alphaMELTS executable")
        selected.chmod(0o755)

        assert AlphaMELTSBackend()._find_project_binary(engine_root) == selected
        assert ("alphamelts", engine_root) in _checked_extra_builds(
            lock,
            install_root,
            repos_root,
        )


def test_check_reports_runtime_selected_alphamelts_launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as local_config
    from simulator.melt_backend import alphamelts as runtime

    class UnavailableVapoRock:
        def initialize(self, _config: dict) -> None:
            return None

        def is_available(self) -> bool:
            return False

    lock = load_engine_lock(LOCK_PATH)
    repos_root = tmp_path / "repos"
    install_root = tmp_path / "home" / "repos" / "engine-bin"
    project_root = repos_root / "launcher-only" / "project"
    engine_root = project_root / "engines" / "alphamelts"
    launcher = engine_root / "run_alphamelts.command"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr(
        runtime,
        "__file__",
        str(project_root / "simulator" / "melt_backend" / "alphamelts.py"),
    )
    monkeypatch.setattr(local_config, "find_alphamelts_binary", lambda _root: None)
    monkeypatch.setattr(runtime, "VapoRockBackend", UnavailableVapoRock)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    backend = runtime.AlphaMELTSBackend()
    assert backend.initialize({"mode": "subprocess"})
    assert backend._engine_path == launcher
    assert backend._binary_path is None
    assert ("alphamelts", engine_root) in _checked_extra_builds(
        lock,
        install_root,
        repos_root,
    )

    launcher.unlink()
    unavailable = runtime.AlphaMELTSBackend()
    with pytest.raises(ImportError, match="subprocess transport unavailable"):
        unavailable.initialize({"mode": "subprocess"})
    assert ("alphamelts", engine_root) not in _checked_extra_builds(
        lock,
        install_root,
        repos_root,
    )


@pytest.mark.parametrize(
    ("engine", "command"),
    (("magemin", "MAGEMin"), ("alphamelts", "alphamelts")),
    ids=("magemin", "alphamelts"),
)
def test_check_reports_runtime_path_lookup_inside_repos(
    engine: str,
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module

    lock = load_engine_lock(LOCK_PATH)
    repos_root = tmp_path / "repos"
    install_root = tmp_path / "home" / "repos" / "engine-bin"
    path_bin = repos_root / "path-bin"
    path_bin.mkdir(parents=True)
    executable = path_bin / (command + (".exe" if os.name == "nt" else ""))
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(path_bin))

    assert module._legacy_engine_path_command(engine) == command
    if engine == "magemin":
        from simulator.melt_backend import magemin as runtime

        project_root = repos_root / "runtime-magemin" / "project"
        monkeypatch.setattr(
            runtime,
            "__file__",
            str(project_root / "simulator" / "melt_backend" / "magemin.py"),
        )
        assert runtime.MAGEMinBackend._locate_binary(None) == executable
    else:
        from simulator.melt_backend import installer as runtime

        project_root = repos_root / "runtime-alphamelts" / "project"
        monkeypatch.setattr(
            runtime,
            "__file__",
            str(project_root / "simulator" / "melt_backend" / "installer.py"),
        )
        assert runtime.EngineInstaller()._check_binary()
        assert Path(runtime.shutil.which(command)) == executable

    assert (engine, path_bin) in _checked_extra_builds(
        lock,
        install_root,
        repos_root,
    )


def test_installer_detects_importlib_visible_petthermotools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.melt_backend import installer

    site_packages = tmp_path / "site-packages"
    package = site_packages / "petthermotools"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site_packages))
    monkeypatch.delitem(sys.modules, "petthermotools", raising=False)
    monkeypatch.setitem(sys.modules, "PetThermoTools", None)
    importlib.invalidate_caches()

    expected = importlib.util.find_spec("petthermotools") is not None
    assert expected
    assert installer.EngineInstaller().check_status()["PetThermoTools"] == expected


def test_check_reports_thermoengine_library_checkout(
    tmp_path: Path,
) -> None:
    lock = load_engine_lock(LOCK_PATH)
    repos_root = tmp_path / "repos"
    install_root = tmp_path / "home" / "repos" / "engine-bin"
    engine_root = repos_root / "legacy" / "engines" / "thermoengine"
    for artifact in lock.engines["thermoengine"].artifacts:
        path = engine_root / artifact
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"legacy ThermoEngine dylib")

    assert ("thermoengine", engine_root) in _checked_extra_builds(
        lock,
        install_root,
        repos_root,
    )


def test_check_classifies_source_artifact_config_and_extra_build_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as module

    lock_text = LOCK_PATH.read_text(encoding="utf-8").replace(
        'reference_sha256 = "d91bd8baee106dee03136e7bf16a9e2c6c17d0dda6c978ff1bfd698c0b073a85"\n'
        'reference_sha256_source = "alphamelts-app-2.3.1-macos-arm64/alphamelts_macos"\n',
        "",
        1,
    )
    local_lock_path = tmp_path / "engines.lock.toml"
    local_lock_path.write_text(lock_text, encoding="utf-8")
    lock = load_engine_lock(local_lock_path)
    root = tmp_path / "engine-bin"
    repos_root = tmp_path / "repos"
    config_path = tmp_path / "engines.local.toml"
    commits: dict[Path, str] = {}

    for key, pin in lock.engines.items():
        if pin.source_kind != "git":
            continue
        source = engine_install_path(lock, root, key)
        source.mkdir(parents=True)
        commits[source] = pin.pin
        for artifact in pin.artifacts:
            if key == "magemin" and artifact == "libMAGEMin.dylib":
                continue
            artifact_path = source / artifact
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path.write_bytes(f"{key}:{artifact}".encode())

    wrong_checkout = engine_install_path(lock, root, "vaporock")
    commits[wrong_checkout] = "0" * 40
    alpha = lock.engines["alphamelts"]
    alpha_asset = artifact_for_platform(alpha)
    alpha_binary = engine_install_path(lock, root, "alphamelts") / alpha_asset.runtime_artifact
    alpha_binary.parent.mkdir(parents=True, exist_ok=True)
    alpha_binary.write_bytes(b"wrong alphaMELTS")
    alpha_archive = engine_install_path(lock, root, "alphamelts") / alpha_asset.archive_filename
    alpha_archive.write_bytes(b"wrong archive")

    extra_magemin = repos_root / "MAGEMin"
    (extra_magemin / ".git").mkdir(parents=True)
    monkeypatch.setattr(
        module,
        "git_rev",
        lambda path: commits.get(Path(path), "unknown"),
    )

    expected = render_toml(render_locked_config(lock, root))
    drifted = expected.replace(str(root), str(tmp_path / "wrong-root"), 1)
    drifted = drifted.replace('digest = "sha256:', 'digest = "sha256:bad', 1)
    config_path.write_text(drifted, encoding="utf-8")

    report = check_engine_install(
        lock,
        root,
        repos_root=repos_root,
        local_config=config_path,
        library_root=tmp_path / "home-lib",
        host="fake-host",
    )

    codes = {drift.code for drift in report.drifts}
    assert report.host == "fake-host"
    assert "wrong_commit" in codes
    assert "missing_artifact" in codes
    assert "archive_sha256_mismatch" in codes
    assert "artifact_sha256_drift" in codes
    assert {
        drift.severity
        for drift in report.drifts
        if drift.code == "artifact_sha256_drift" and drift.engine == "magemin"
    } == {"warning"}
    assert "extra_build" in codes
    assert "thermoengine_library_link_drift" in codes
    assert "config_paths_drift" in codes
    assert "config_digest_drift" in codes
    assert report.artifact_shas


def test_install_engines_loads_owner_by_path_without_simulator() -> None:
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    code = (
        "import runpy, sys; "
        f"runpy.run_path({str(repo / 'install-engines.py')!r}, "
        "run_name='installer_import_check'); "
        "assert '_regolith_engine_local_config' in sys.modules; "
        "assert 'simulator' not in sys.modules"
    )
    loaded = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert loaded.returncode == 0, loaded.stderr


def test_stdlib_bootstrap_and_check_entrypoint_are_read_only(tmp_path: Path) -> None:
    import hashlib
    import os
    import shutil
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    import_code = (
        "import sys; "
        f"sys.path.insert(0, {str(repo)!r}); "
        "from pathlib import Path; "
        "from engine_local_config_loader import load_engine_local_config; "
        f"config = load_engine_local_config(Path({str(repo)!r})); "
        "config.load_engine_lock(); "
        "assert 'simulator' not in sys.modules"
    )
    imported = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", import_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert imported.returncode == 0, imported.stderr
    dependencies_code = (
        "import runpy, sys; "
        f"runpy.run_path({str(repo / 'install-dependencies.py')!r}, "
        "run_name='installer_import_check'); "
        "assert 'simulator' not in sys.modules"
    )
    dependencies_imported = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", dependencies_code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dependencies_imported.returncode == 0, dependencies_imported.stderr

    fixture_repo = tmp_path / "repo"
    (fixture_repo / "engines").mkdir(parents=True)
    (fixture_repo / "simulator").mkdir()
    package = fixture_repo / "openvapour"
    package.mkdir()
    shutil.copyfile(repo / "openvapour" / "__init__.py", package / "__init__.py")
    shutil.copytree(repo / "openvapour" / "install", package / "install")
    shutil.copyfile(
        repo / "simulator" / "engine_local_config.py",
        fixture_repo / "simulator" / "engine_local_config.py",
    )
    shutil.copyfile(
        repo / "engine_local_config_loader.py",
        fixture_repo / "engine_local_config_loader.py",
    )
    shutil.copyfile(repo / "install-engines.py", fixture_repo / "install-engines.py")
    lock_text = LOCK_PATH.read_text(encoding="utf-8")
    lock_text = "\n".join(
        line for line in lock_text.splitlines()
        if not line.startswith(("reference_sha256", "reference_version_banner"))
    ) + "\n"
    archive_sha = hashlib.sha256(b"fixture archive").hexdigest()
    lock_text = "\n".join(
        f'sha256 = "{archive_sha}"' if line.startswith("sha256 = ") else line
        for line in lock_text.splitlines()
    ) + "\n"
    fixture_lock_path = package / "install" / LOCK_PATH.name
    fixture_lock_path.write_text(lock_text, encoding="utf-8")
    fixture_lock = load_engine_lock(fixture_lock_path)

    home = tmp_path / "readonly-home"
    install_root = home / "repos" / "engine-bin"
    library_root = home / "lib"
    library_root.mkdir(parents=True)
    for key, pin in fixture_lock.engines.items():
        engine_dir = engine_install_path(fixture_lock, install_root, key)
        engine_dir.mkdir(parents=True, exist_ok=True)
        if pin.source_kind == "git":
            for artifact in pin.artifacts:
                path = engine_dir / artifact
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f"{key}/{artifact}".encode())
        else:
            asset = artifact_for_platform(pin)
            for artifact in asset.artifacts:
                path = engine_dir / artifact
                path.parent.mkdir(parents=True, exist_ok=True)
                content = b"fixture archive" if artifact == asset.archive_filename else b"fixture runtime"
                path.write_bytes(content)

    thermoengine_dir = engine_install_path(fixture_lock, install_root, "thermoengine")
    for artifact in fixture_lock.engines["thermoengine"].artifacts:
        target = thermoengine_dir / artifact
        (library_root / Path(artifact).name).symlink_to(target)

    fixture_config = render_toml(render_locked_config(fixture_lock, install_root))
    (fixture_repo / "engines" / "engines.local.toml").write_text(
        fixture_config, encoding="utf-8"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  -C) path=\"$2\"; commit=${path##*/}; printf '%s\\n' \"$commit\" ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)

    env = os.environ.copy()
    env.update({"HOME": str(home), "PATH": str(bin_dir)})

    def run_check(entrypoint: Path):
        return subprocess.run(
            [sys.executable, "-I", "-S", str(entrypoint), "--check"],
            cwd=fixture_repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    installed_entrypoint = fixture_repo / "install-engines.py"
    bytecode_enabled_entrypoint = fixture_repo / "install-engines-bytecode-enabled.py"
    installed_text = installed_entrypoint.read_text(encoding="utf-8")
    suppression = "sys.dont_write_bytecode = True"
    assert suppression in installed_text
    enabled_text = installed_text.replace(
        suppression,
        "sys.dont_write_bytecode = False",
        1,
    )
    bytecode_enabled_entrypoint.write_text(enabled_text, encoding="utf-8")
    bytecode_enabled = run_check(bytecode_enabled_entrypoint)
    assert bytecode_enabled.returncode == 0, (
        bytecode_enabled.stdout + bytecode_enabled.stderr
    )
    bytecode_caches = (
        fixture_repo / "__pycache__",
        fixture_repo / "simulator" / "__pycache__",
    )
    assert all(path.is_dir() for path in bytecode_caches)
    assert any(
        path.name.startswith("engine_local_config_loader.")
        and path.suffix == ".pyc"
        for path in bytecode_caches[0].iterdir()
    )
    assert any(
        path.name.startswith("engine_local_config.") and path.suffix == ".pyc"
        for path in bytecode_caches[1].iterdir()
    )
    for bytecode_cache in bytecode_caches:
        shutil.rmtree(bytecode_cache)
    bytecode_enabled_entrypoint.unlink()

    def tree_contents(root: Path) -> dict[str, tuple[str, object]]:
        contents: dict[str, tuple[str, object]] = {}
        for current, directories, files in os.walk(root):
            current_path = Path(current)
            for name in directories:
                path = current_path / name
                contents[str(path.relative_to(root))] = ("directory", None)
            for name in files:
                path = current_path / name
                if path.is_symlink():
                    contents[str(path.relative_to(root))] = ("symlink", os.readlink(path))
                else:
                    contents[str(path.relative_to(root))] = ("file", path.read_bytes())
        return contents

    home_before = tree_contents(home)
    repo_before = tree_contents(fixture_repo)

    writable_check = run_check(installed_entrypoint)
    assert writable_check.returncode == 0, (
        writable_check.stdout + writable_check.stderr
    )
    assert not any(path.exists() for path in bytecode_caches)
    assert tree_contents(home) == home_before
    assert tree_contents(fixture_repo) == repo_before

    for readonly_root in (home, fixture_repo):
        for current, directories, files in os.walk(readonly_root):
            Path(current).chmod(0o555)
            for name in files:
                path = Path(current) / name
                if not path.is_symlink():
                    path.chmod(0o444)

    checked = run_check(installed_entrypoint)
    home_after = tree_contents(home)
    repo_after = tree_contents(fixture_repo)
    for readonly_root in (home, fixture_repo):
        for current, directories, files in os.walk(readonly_root):
            for name in files:
                path = Path(current) / name
                if not path.is_symlink():
                    path.chmod(0o644)
            for name in directories:
                (Path(current) / name).chmod(0o755)
        readonly_root.chmod(0o755)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert home_after == home_before
    assert repo_after == repo_before


@pytest.mark.parametrize(
    "platform_key",
    ("Darwin-arm64", "Darwin-x86_64", "Linux-x86_64", "Windows-AMD64"),
)
def test_base_installer_writes_alpha_config_for_each_locked_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_key: str,
) -> None:
    import dataclasses
    import hashlib
    import importlib.util
    import io
    import zipfile
    import simulator.engine_local_config as engine_config

    repo = Path(__file__).resolve().parents[1]
    installer_path = repo / "install-dependencies.py"
    spec = importlib.util.spec_from_file_location("install_dependencies_test", installer_path)
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    lock = load_engine_lock(LOCK_PATH)
    system, machine = platform_key.split("-", 1)
    original_pin = lock.engines["alphamelts"]
    original_asset = original_pin.platform_assets[platform_key]
    runtime_bytes = f"alphaMELTS {platform_key}".encode()
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr(original_asset.runtime_artifact, runtime_bytes)
    archive_bytes = archive_buffer.getvalue()
    asset = dataclasses.replace(
        original_asset,
        pin=hashlib.sha256(archive_bytes).hexdigest(),
        reference_sha256=None,
        reference_sha256_source=None,
    )
    platform_assets = dict(original_pin.platform_assets)
    platform_assets[platform_key] = asset
    alpha_pin = dataclasses.replace(original_pin, platform_assets=platform_assets)
    engines = dict(lock.engines)
    engines["alphamelts"] = alpha_pin
    lock = dataclasses.replace(lock, engines=engines)

    root = tmp_path / "home" / "repos" / "engine-bin"
    config_path = tmp_path / "project" / "engines.local.toml"
    monkeypatch.setattr(installer, "load_engine_lock", lambda: lock)
    monkeypatch.setattr(installer, "engine_install_root", lambda: root)
    monkeypatch.setattr(installer.platform, "system", lambda: system)
    monkeypatch.setattr(installer.platform, "machine", lambda: machine)
    monkeypatch.setattr(installer._engine_config, "config_path", lambda: config_path)
    monkeypatch.setattr(engine_config, "config_path", lambda: config_path)
    assert installer._engine_config.config_path() == config_path
    monkeypatch.setattr(
        build,
        "_download",
        lambda url, target, io: target.write_bytes(archive_bytes),
    )

    installer._install_alphamelts()

    assert config_path.is_file()
    config = engine_config.load_config(required=True)
    assert config is not None
    expected_binary = engine_install_path(
        lock,
        root,
        "alphamelts",
        platform_key=platform_key,
    ) / asset.runtime_artifact
    assert config.paths.alphamelts_binary_path == expected_binary
    assert config.identities["alphamelts"].version == "2.3.1"
    assert config.identities["alphamelts"].digest == (
        f"sha256:{hashlib.sha256(runtime_bytes).hexdigest()}"
    )
