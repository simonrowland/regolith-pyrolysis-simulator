from __future__ import annotations

from hashlib import sha256
from datetime import date
import multiprocessing
import os
from pathlib import Path
import pickle
import shutil
import subprocess
import sys
import tempfile

import pytest
import yaml

import simulator.config as config_module
import simulator.yaml_cache as yaml_cache_module
from simulator.config import (
    DEFAULT_DATA_DIR,
    functional_data_yaml_digest,
    load_config_bundle,
)
from simulator.yaml_cache import load_cached_safe_yaml


REQUIRED_CONFIGS = {
    "setpoints": "setpoints.yaml",
    "feedstocks": "feedstocks.yaml",
    "foulant_thermo": "foulant_thermo.yaml",
    "vapor_pressures": "vapor_pressures.yaml",
    "materials": "materials.yaml",
    "species_catalog": "species_catalog.yaml",
}
FUNCTIONAL_DATA_CONFIGS = {"setpoints", "vapor_pressures"}


def _unique_cache_payload(index: int) -> bytes:
    return f"value: item-{index:064d}\n".encode("ascii")


def _yaml_cache_concurrent_worker(cache_root: str, worker_index: int) -> None:
    os.environ["REGOLITH_PARSED_YAML_CACHE_DIR"] = cache_root
    os.environ["REGOLITH_PARSED_YAML_CACHE_MAX_BYTES"] = "1024"
    os.environ.pop("REGOLITH_PARSED_YAML_CACHE", None)
    yaml_cache_module._CACHE_EVICTION_GRACE_SECONDS = 0
    for index in range(48):
        item = (index + worker_index) % 8
        expected = {"value": f"item-{item:064d}"}
        actual = load_cached_safe_yaml(_unique_cache_payload(item))
        if actual != expected:
            raise AssertionError(f"cache value changed: {actual!r} != {expected!r}")


def _write_minimal_config_bundle(root: Path) -> None:
    functional_content = (
        "b: 2\n"
        "a: 1\n"
        "nested:\n"
        "  z: 3\n"
        "  y:\n"
        "    - 1\n"
        "    - 2\n"
    )
    for name, filename in REQUIRED_CONFIGS.items():
        content = functional_content if name in FUNCTIONAL_DATA_CONFIGS else "{}\n"
        if name == 'setpoints':
            content += yaml.safe_dump({
                'condensation_train': load_cached_safe_yaml(
                    (DEFAULT_DATA_DIR / 'setpoints.yaml').read_text()
                )['condensation_train'],
            })
        (root / filename).write_text(content)


def test_load_config_bundle_returns_all_required_data_and_digests() -> None:
    bundle = load_config_bundle()

    assert bundle.setpoints
    assert bundle.feedstocks
    assert bundle.foulant_thermo
    assert bundle.vapor_pressures
    assert bundle.materials
    assert bundle.species_catalog
    assert set(bundle.source_paths) == set(REQUIRED_CONFIGS)
    assert set(bundle.digests) == set(REQUIRED_CONFIGS)


def test_yaml_cache_default_root_is_stable_outside_tmpdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    shared_temp = tmp_path / "shared-temp"
    shared_temp.mkdir()
    shared_temp.chmod(0o770)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(shared_temp))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", None)

    def unexpected_mkdtemp(*args: object, **kwargs: object) -> str:
        pytest.fail("the cache root must not allocate a per-process temp directory")

    monkeypatch.setattr(tempfile, "mkdtemp", unexpected_mkdtemp)

    first = yaml_cache_module._cache_root()
    cache_parent = (
        home / "Library" / "Caches"
        if sys.platform == "darwin"
        else home / ".cache"
    )
    assert first == cache_parent / "regolith-pyrolysis-simulator" / "parsed-yaml"
    assert not first.is_relative_to(shared_temp)

    second = yaml_cache_module._cache_root()

    assert second == first


def test_yaml_cache_root_resolves_xdg_cache_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    private_cache = tmp_path / "private-cache"
    private_cache.mkdir(mode=0o700)
    xdg_link = tmp_path / "xdg-cache-link"
    xdg_link.symlink_to(private_cache, target_is_directory=True)

    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_link))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", "ignored")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)

    def unexpected_mkdtemp(*args: object, **kwargs: object) -> str:
        pytest.fail("private resolved XDG cache should not use a fresh cache")

    monkeypatch.setattr(tempfile, "mkdtemp", unexpected_mkdtemp)

    cache_root = yaml_cache_module._cache_root()

    assert cache_root.is_relative_to(private_cache.resolve())


def test_yaml_cache_root_falls_back_from_untrusted_xdg_to_home_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    unsafe_xdg = tmp_path / "unsafe-xdg"
    unsafe_xdg.mkdir()
    unsafe_xdg.chmod(0o770)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(unsafe_xdg))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)

    cache_root = yaml_cache_module._cache_root()

    cache_parent = (
        home / "Library" / "Caches"
        if sys.platform == "darwin"
        else home / ".cache"
    )
    assert cache_root == (
        cache_parent / "regolith-pyrolysis-simulator" / "parsed-yaml"
    )
    assert not cache_root.is_relative_to(unsafe_xdg)


def test_load_config_bundle_digests_are_stable_and_scoped() -> None:
    first = load_config_bundle()
    second = load_config_bundle()

    assert first.digests == second.digests
    for name, path in first.source_paths.items():
        if name in FUNCTIONAL_DATA_CONFIGS:
            assert first.digests[name] == functional_data_yaml_digest(
                load_cached_safe_yaml(path.read_text())
            )
        else:
            assert first.digests[name] == sha256(path.read_bytes()).hexdigest()


def test_load_config_bundle_reuses_exact_yaml_parse_without_sharing_mutations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    config_module._parse_required_yaml.cache_clear()
    original_yaml_load = yaml.load
    parse_calls = 0

    def counted_yaml_load(value: str, *args, **kwargs) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)
    first = load_config_bundle()
    first.setpoints["perf_cache_mutation_probe"] = True
    second = load_config_bundle()

    # Catalog validation may parse its three referenced thermo extracts in the
    # same call; the required config files still parse only once each.
    assert len(REQUIRED_CONFIGS) <= parse_calls < 2 * len(REQUIRED_CONFIGS)
    assert "perf_cache_mutation_probe" not in second.setpoints


def test_load_config_bundle_parse_cache_tracks_exact_file_bytes(tmp_path: Path) -> None:
    _write_minimal_config_bundle(tmp_path)
    first = load_config_bundle(tmp_path)
    setpoints_path = tmp_path / REQUIRED_CONFIGS["setpoints"]
    setpoints_path.write_text(setpoints_path.read_text() + "changed: true\n")

    second = load_config_bundle(tmp_path)

    assert "changed" not in first.setpoints
    assert second.setpoints["changed"] is True
    assert first.digests["setpoints"] != second.digests["setpoints"]


def test_parsed_yaml_process_cache_is_keyed_by_exact_content(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    original = (
        b"date: 2026-11-11\n"
        b"integer: 1\n"
        b"float: 1.0\n"
        b"none: null\n"
        b"boolean: false\n"
        b"pairs: !!pairs [alpha: 1, beta: 2]\n"
        b"duplicate: first\n"
        b"duplicate: last\n"
    )
    changed = original + b"new: true\n"
    original_yaml_load = yaml.load
    parse_calls = 0

    def counted_yaml_load(value: str | bytes, *args, **kwargs) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)
    first = load_cached_safe_yaml(original)
    second = load_cached_safe_yaml(original)
    third = load_cached_safe_yaml(changed)

    assert first == second
    assert type(first["date"]) is date
    assert type(first["integer"]) is int
    assert type(first["float"]) is float
    assert first["integer"] == first["float"]
    assert first["none"] is None
    assert first["boolean"] is False
    assert type(first["pairs"][0]) is tuple
    assert first["duplicate"] == "last"
    assert third["new"] is True
    assert parse_calls == 2


def test_parsed_yaml_process_cache_preserves_shared_aliases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    original_yaml_load = yaml.load
    parse_calls = 0

    def counted_yaml_load(value: str | bytes, *args, **kwargs) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)
    payload = "base: &shared\n  value: 1\ncopy: *shared\n"
    first = load_cached_safe_yaml(payload)
    second = load_cached_safe_yaml(payload)

    assert first["base"] is first["copy"]
    assert second["base"] is second["copy"]
    assert parse_calls == 1


def test_parsed_yaml_cache_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE", "off")
    original_yaml_load = yaml.load
    parse_calls = 0

    def counted_yaml_load(value: str | bytes, *args, **kwargs) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)
    payload = b"root:\n  value: 1\n"

    assert load_cached_safe_yaml(payload) == {"root": {"value": 1}}
    assert load_cached_safe_yaml(payload) == {"root": {"value": 1}}
    assert parse_calls == 2
    assert not list((tmp_path / "yaml-cache").rglob("*.pickle"))


def test_corrupt_parsed_yaml_cache_entry_is_a_miss(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    payload = b"value: cached\n"
    first = load_cached_safe_yaml(payload)
    cache_path = yaml_cache_module._cache_path(sha256(payload).hexdigest())
    cache_path.write_bytes(b"truncated pickle")

    second = load_cached_safe_yaml(payload)

    assert first["value"] == "cached"
    assert second == first


def test_parsed_yaml_cache_obeys_byte_cap_after_many_writes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "2048")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_EVICTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    for index in range(2 * yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL + 1):
        load_cached_safe_yaml(_unique_cache_payload(index))

    cache_entries = list(cache_root.rglob("*.pickle"))
    assert cache_entries
    total_bytes = sum(path.stat().st_size for path in cache_entries)
    target_bytes = yaml_cache_module._cache_eviction_target_bytes(2048)
    assert target_bytes == 1843
    assert total_bytes <= target_bytes


def test_parsed_yaml_cache_grace_protects_recent_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)

    old_payload = _unique_cache_payload(0)
    recent_payload = _unique_cache_payload(1)
    load_cached_safe_yaml(old_payload)
    load_cached_safe_yaml(recent_payload)
    old_path = yaml_cache_module._cache_path(sha256(old_payload).hexdigest())
    recent_path = yaml_cache_module._cache_path(sha256(recent_payload).hexdigest())
    old_ns = yaml_cache_module.time.time_ns() - (
        yaml_cache_module._CACHE_EVICTION_GRACE_SECONDS + 1
    ) * 1_000_000_000
    yaml_cache_module.os.utime(old_path, ns=(old_ns, old_ns))
    recent_ns = yaml_cache_module.time.time_ns()
    yaml_cache_module.os.utime(recent_path, ns=(old_ns, recent_ns))

    yaml_cache_module._evict_cache(root=cache_root, max_bytes=0)

    assert not old_path.exists()
    assert recent_path.exists()


def test_parsed_yaml_cache_drops_stale_loader_token_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)

    first_payload = _unique_cache_payload(0)
    load_cached_safe_yaml(first_payload)
    stale_loader_directory = yaml_cache_module._cache_path(
        sha256(first_payload).hexdigest()
    ).parents[1]
    stale_ns = yaml_cache_module.time.time_ns() - 60_000_000_000
    for stale_path in stale_loader_directory.rglob("*"):
        if stale_path.is_file():
            yaml_cache_module.os.utime(stale_path, ns=(stale_ns, stale_ns))
    monkeypatch.setattr(yaml_cache_module, "_loader_identity", lambda: "new-loader")
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    current_payload = _unique_cache_payload(1)
    load_cached_safe_yaml(current_payload)
    current_path = yaml_cache_module._cache_path(
        sha256(current_payload).hexdigest()
    )

    assert not stale_loader_directory.exists()
    assert current_path.exists()
    assert current_path.parents[1] != stale_loader_directory


def test_stale_loader_tokens_are_dropped_on_current_token_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_loader_identity", lambda: "current-loader")
    monkeypatch.setattr(yaml_cache_module, "_CACHE_LAST_LOADER_DIRECTORY", None)
    payload = b"value: cached\n"
    expected = load_cached_safe_yaml(payload)
    current_path = yaml_cache_module._cache_path(
        sha256(payload).hexdigest(), "current-loader"
    )
    stale_directory = cache_root / "pyyaml-old" / "yaml12-stale"
    stale_entry = stale_directory / "v1" / "entry.pickle"
    stale_entry.parent.mkdir(parents=True)
    stale_entry.write_bytes(b"stale loader data")
    stale_ns = yaml_cache_module.time.time_ns() - 60_000_000_000
    yaml_cache_module.os.utime(stale_entry, ns=(stale_ns, stale_ns))

    # A fresh process can hit an existing current-token entry before it writes.
    monkeypatch.setattr(yaml_cache_module, "_CACHE_LAST_LOADER_DIRECTORY", None)

    def unexpected_parse(*_args, **_kwargs):
        pytest.fail("current-token cache hit reparsed YAML")

    monkeypatch.setattr(yaml_cache_module.yaml, "load", unexpected_parse)
    assert load_cached_safe_yaml(payload) == expected

    assert not stale_directory.exists()
    assert current_path.exists()


def test_stale_loader_cleanup_keeps_recent_files_inside_grace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_loader_identity", lambda: "current-loader")
    monkeypatch.setattr(yaml_cache_module, "_CACHE_LAST_LOADER_DIRECTORY", None)
    payload = b"value: cached\n"
    expected = load_cached_safe_yaml(payload)
    current_path = yaml_cache_module._cache_path(
        sha256(payload).hexdigest(), "current-loader"
    )
    stale_directory = cache_root / "pyyaml-old" / "yaml12-stale"
    stale_entry = stale_directory / "v1" / "entry.pickle"
    stale_entry.parent.mkdir(parents=True)
    stale_entry.write_bytes(b"recent stale loader data")

    # A new process sees the token change, but the grace period protects a
    # recently created file that another process may still be using.
    monkeypatch.setattr(yaml_cache_module, "_CACHE_LAST_LOADER_DIRECTORY", None)
    assert load_cached_safe_yaml(payload) == expected
    assert stale_entry.exists()

    stale_ns = yaml_cache_module.time.time_ns() - 60_000_000_000
    yaml_cache_module.os.utime(stale_entry, ns=(stale_ns, stale_ns))
    yaml_cache_module._drop_stale_loader_token_directories(
        cache_root, current_path.parents[1]
    )
    assert not stale_directory.exists()


def test_parsed_yaml_cache_concurrent_process_readers_and_writers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "1024")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)

    context = multiprocessing.get_context("spawn")
    workers = [
        context.Process(
            target=_yaml_cache_concurrent_worker,
            args=(str(cache_root), worker_index),
        )
        for worker_index in range(4)
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
        hanging_workers = [worker for worker in workers if worker.is_alive()]
        for worker in hanging_workers:
            worker.terminate()
            worker.join(timeout=5)

        assert not hanging_workers, "concurrent YAML cache workers did not finish"
        assert [worker.exitcode for worker in workers] == [0, 0, 0, 0]
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)


def test_first_write_in_fresh_process_evicts_over_cap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_WRITES_SINCE_EVICTION", 0)

    for index in range(12):
        load_cached_safe_yaml(_unique_cache_payload(index))
    prior_entries = sorted(cache_root.rglob("*.pickle"))
    cap_bytes = prior_entries[0].stat().st_size * 4
    assert sum(path.stat().st_size for path in prior_entries) > cap_bytes
    old_ns = yaml_cache_module.time.time_ns() - 60_000_000_000
    for path in prior_entries:
        yaml_cache_module.os.utime(path, ns=(old_ns, old_ns))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", str(cap_bytes))

    child = """
import os
from hashlib import sha256
from pathlib import Path

root = Path(os.environ["REGOLITH_PARSED_YAML_CACHE_DIR"])
os.environ["REGOLITH_PARSED_YAML_CACHE"] = "off"
# Package import loads optimize_costs.yaml through cost_energy's cache call.
import simulator.yaml_cache as cache
os.environ.pop("REGOLITH_PARSED_YAML_CACHE", None)
writes_before = cache._CACHE_WRITES_SINCE_EVICTION
assert writes_before == cache._CACHE_EVICTION_WRITE_INTERVAL, writes_before
payload = f"value: item-{1000:064d}\\n".encode("ascii")
cache.load_cached_safe_yaml(payload)
entries = sorted(
    (str(path), path.stat().st_size)
    for path in root.rglob("*.pickle")
)
writes_after = cache._CACHE_WRITES_SINCE_EVICTION
max_bytes = int(os.environ["REGOLITH_PARSED_YAML_CACHE_MAX_BYTES"])
diagnostics = {
    "entries": entries,
    "writes_before": writes_before,
    "writes_after": writes_after,
    "cap_bytes": max_bytes,
    "target_bytes": cache._cache_eviction_target_bytes(max_bytes),
}
total_bytes = sum(size for _path, size in entries)
assert writes_after == 0, diagnostics
assert total_bytes <= cache._cache_eviction_target_bytes(max_bytes), diagnostics
assert cache._cache_path(sha256(payload).hexdigest()).exists()
"""
    subprocess.run(
        [sys.executable, "-c", child],
        check=True,
        cwd=DEFAULT_DATA_DIR.parent,
        capture_output=True,
        text=True,
    )


def test_parsed_yaml_cache_hit_refreshes_lru_timestamps_and_keeps_newest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_EVICTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    payloads = [
        _unique_cache_payload(index)
        for index in range(yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL + 1)
    ]
    first_result = load_cached_safe_yaml(payloads[0])
    first_path = yaml_cache_module._cache_path(sha256(payloads[0]).hexdigest())
    old_time_ns = first_path.stat().st_atime_ns - 10_000_000_000
    yaml_cache_module.os.utime(first_path, ns=(old_time_ns, old_time_ns))
    monkeypatch.setenv(
        "REGOLITH_PARSED_YAML_CACHE_MAX_BYTES",
        str(first_path.stat().st_size * 4),
    )
    for payload in payloads[1:-1]:
        load_cached_safe_yaml(payload)

    assert load_cached_safe_yaml(payloads[0]) == first_result
    refreshed_metadata = first_path.stat()
    assert refreshed_metadata.st_atime_ns > old_time_ns
    assert refreshed_metadata.st_mtime_ns > old_time_ns
    load_cached_safe_yaml(payloads[-1])

    second_path = yaml_cache_module._cache_path(sha256(payloads[1]).hexdigest())
    assert first_path.exists()
    assert not second_path.exists()


def test_zero_byte_yaml_cache_budget_keeps_entries_inside_grace_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        0,
    )
    cold_payload = _unique_cache_payload(0)
    recent_payload = _unique_cache_payload(1)
    new_payload = _unique_cache_payload(2)

    load_cached_safe_yaml(cold_payload)
    cold_path = yaml_cache_module._cache_path(sha256(cold_payload).hexdigest())
    cold_ns = yaml_cache_module.time.time_ns() - 60_000_000_000
    yaml_cache_module.os.utime(cold_path, ns=(cold_ns, cold_ns))
    load_cached_safe_yaml(recent_payload)
    recent_path = yaml_cache_module._cache_path(sha256(recent_payload).hexdigest())

    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "0")
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL - 1,
    )

    load_cached_safe_yaml(new_payload)

    new_path = yaml_cache_module._cache_path(sha256(new_payload).hexdigest())
    assert cold_path.parents[1] == recent_path.parents[1] == new_path.parents[1]
    assert not cold_path.exists()
    assert recent_path.exists()
    assert new_path.exists()


@pytest.mark.parametrize("value", ["a lot", "-1"])
def test_parsed_yaml_cache_rejects_invalid_byte_cap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    value: str,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", value)
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)

    with pytest.raises(
        ValueError,
        match="REGOLITH_PARSED_YAML_CACHE_MAX_BYTES",
    ):
        load_cached_safe_yaml(b"value: valid\n")


def test_parsed_yaml_cache_eviction_ignores_racing_deleted_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_EVICTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    payloads = [
        _unique_cache_payload(index)
        for index in range(yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL + 1)
    ]
    for payload in payloads[:-1]:
        load_cached_safe_yaml(payload)
    cache_entries = list(cache_root.rglob("*.pickle"))
    cap_bytes = cache_entries[0].stat().st_size * 4
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", str(cap_bytes))
    raced_path = min(
        cache_entries,
        key=lambda path: (path.stat().st_mtime_ns, str(path)),
    )
    original_unlink = Path.unlink
    raced = False

    def unlink_with_race(path: Path, *args, **kwargs) -> None:
        nonlocal raced
        if path == raced_path and not raced:
            raced = True
            original_unlink(path, *args, **kwargs)
            raise FileNotFoundError(path)
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_with_race)
    load_cached_safe_yaml(payloads[-1])

    assert raced
    assert not raced_path.exists()
    cache_entries = list(cache_root.rglob("*.pickle"))
    total_bytes = sum(path.stat().st_size for path in cache_entries)
    assert total_bytes <= yaml_cache_module._cache_eviction_target_bytes(cap_bytes)


def test_read_racing_yaml_cache_eviction_misses_and_reparses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    payload = b"root:\n  value: 7\n"
    expected = load_cached_safe_yaml(payload)
    cache_path = yaml_cache_module._cache_path(sha256(payload).hexdigest())
    original_utime = yaml_cache_module.os.utime
    evicted_during_read = False

    def unlink_during_read(path, *args, **kwargs) -> None:
        nonlocal evicted_during_read
        if Path(path) == cache_path and not evicted_during_read:
            evicted_during_read = True
            Path(path).unlink()
            raise FileNotFoundError(path)
        original_utime(path, *args, **kwargs)

    original_yaml_load = yaml_cache_module.yaml.load
    parse_calls = 0

    def counted_yaml_load(value, *args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.os, "utime", unlink_during_read)
    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)

    reparsed = load_cached_safe_yaml(payload)

    assert evicted_during_read
    assert parse_calls == 1
    assert reparsed == expected


def test_failed_yaml_cache_write_still_runs_eviction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "off")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_EVICTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_WRITES_SINCE_EVICTION", 0)

    for index in range(12):
        load_cached_safe_yaml(_unique_cache_payload(index))
    prior_entries = list(cache_root.rglob("*.pickle"))
    cap_bytes = prior_entries[0].stat().st_size * 4
    assert sum(path.stat().st_size for path in prior_entries) > cap_bytes
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", str(cap_bytes))
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    def fail_replace(*_args, **_kwargs) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(yaml_cache_module.os, "replace", fail_replace)
    payload = _unique_cache_payload(1000)

    parsed = load_cached_safe_yaml(payload)

    assert parsed == {"value": f"item-{1000:064d}"}
    cache_entries = list(cache_root.rglob("*.pickle"))
    total_bytes = sum(path.stat().st_size for path in cache_entries)
    assert total_bytes <= yaml_cache_module._cache_eviction_target_bytes(cap_bytes)


def test_yaml_cache_walk_oserror_does_not_interrupt_parse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "1")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )
    walk_attempted = False

    def fail_directory_walk(_root: Path, _pattern: str):
        nonlocal walk_attempted
        walk_attempted = True
        raise OSError("directory unavailable")

    monkeypatch.setattr(Path, "rglob", fail_directory_walk)

    assert load_cached_safe_yaml(b"value: parse survives\n") == {
        "value": "parse survives"
    }
    assert walk_attempted


def test_evicted_yaml_cache_entry_reparses_to_same_bytes_as_cache_off(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "yaml-cache"
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(cache_root))
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_MAX_BYTES", "1")
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.setattr(yaml_cache_module, "_CACHE_EVICTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        yaml_cache_module,
        "_CACHE_WRITES_SINCE_EVICTION",
        yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL,
    )

    payloads = [
        _unique_cache_payload(index)
        for index in range(yaml_cache_module._CACHE_EVICTION_WRITE_INTERVAL + 1)
    ]
    for payload in payloads:
        load_cached_safe_yaml(payload)
    evicted_path = yaml_cache_module._cache_path(sha256(payloads[0]).hexdigest())
    assert not evicted_path.exists()

    original_yaml_load = yaml_cache_module.yaml.load
    parse_calls = 0

    def counted_yaml_load(value: str | bytes, *args, **kwargs) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return original_yaml_load(value, *args, **kwargs)

    monkeypatch.setattr(yaml_cache_module.yaml, "load", counted_yaml_load)
    after_eviction = load_cached_safe_yaml(payloads[0])
    assert parse_calls == 1

    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE", "off")
    with_cache_off = load_cached_safe_yaml(payloads[0])

    assert parse_calls == 2
    assert pickle.dumps(after_eviction) == pickle.dumps(with_cache_off)


def test_parsed_yaml_cache_is_reused_by_fresh_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REGOLITH_PARSED_YAML_CACHE_DIR", str(tmp_path / "yaml-cache"))
    payload = b"root:\n  value: 1\n"
    assert load_cached_safe_yaml(payload) == {"root": {"value": 1}}

    child = """
import simulator.yaml_cache as cache_module

def fail_if_parsed(*args, **kwargs):
    raise AssertionError(f"fresh process reparsed cached YAML: {args!r}")

cache_module.yaml.load = fail_if_parsed
assert cache_module.load_cached_safe_yaml(b"root:\\n  value: 1\\n") == {
    "root": {"value": 1}
}
"""
    subprocess.run(
        [sys.executable, "-c", child],
        check=True,
        cwd=DEFAULT_DATA_DIR.parent,
        capture_output=True,
        text=True,
    )


def test_parsed_yaml_cache_default_path_uses_stable_home_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    shared_temp = tmp_path / "shared-temp"
    shared_temp.mkdir()

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(shared_temp))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    path = yaml_cache_module._cache_path("a" * 64)

    assert home in path.parents
    assert shared_temp not in path.parents
    assert path.name == f"{'a' * 64}.pickle"


def test_unusable_stable_cache_root_creates_no_temp_dirs_in_fresh_processes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    unsafe_home = tmp_path / "unsafe-home"
    unsafe_home.mkdir()
    unsafe_home.chmod(0o777)
    unsafe_temp = tmp_path / "unsafe-temp"
    unsafe_temp.mkdir()
    unsafe_temp.chmod(0o770)

    monkeypatch.setenv("HOME", str(unsafe_home))
    monkeypatch.setenv("TMPDIR", str(unsafe_temp))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", None)
    child = """
import tempfile
import simulator.yaml_cache as cache

def unexpected_mkdtemp(*args, **kwargs):
    raise AssertionError("unusable cache root allocated a temp directory")

cache.tempfile.mkdtemp = unexpected_mkdtemp
assert cache._cache_root() is None
original_load = cache.yaml.load
parse_calls = 0

def counted_load(*args, **kwargs):
    global parse_calls
    parse_calls += 1
    return original_load(*args, **kwargs)

cache.yaml.load = counted_load
for _ in range(4):
    assert cache.load_cached_safe_yaml(b"value: 7\\n") == {"value": 7}
assert parse_calls == 4, parse_calls
"""
    for _ in range(3):
        subprocess.run(
            [sys.executable, "-c", child],
            check=True,
            cwd=DEFAULT_DATA_DIR.parent,
            capture_output=True,
            text=True,
        )

    assert list(unsafe_temp.iterdir()) == []


def test_unresolvable_home_bypasses_cache_without_temp_dirs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home_loop = tmp_path / "loop-home"
    home_loop.symlink_to(home_loop, target_is_directory=True)
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()

    monkeypatch.setenv("HOME", str(home_loop))
    monkeypatch.setenv("TMPDIR", str(system_temp))
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE_DIR", raising=False)
    monkeypatch.delenv("REGOLITH_PARSED_YAML_CACHE", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", None)

    def unexpected_mkdtemp(*args: object, **kwargs: object) -> str:
        pytest.fail("unresolvable home must not allocate a temp cache")

    monkeypatch.setattr(tempfile, "mkdtemp", unexpected_mkdtemp)

    assert yaml_cache_module._cache_root() is None
    assert load_cached_safe_yaml(b"value: 7\n") == {"value": 7}
    assert list(system_temp.iterdir()) == []


def test_functional_data_digest_resolves_mre_canonical_voltage_tokens() -> None:
    numeric = {
        "mre_voltage_sequence": {
            "sequence": [
                {"species": "FeO", "decomposition_V": 0.75},
                {"species": "SiO2", "decomposition_V": 1.45},
            ],
        },
        "mre_stepped_voltage_holds": {
            "sequence": [
                {"species": ["FeO"], "voltage": 0.75},
                {"species": ["SiO2"], "voltage": 1.45},
            ],
        },
    }
    canonical = {
        "mre_voltage_sequence": {
            "sequence": [
                {"species": "FeO", "decomposition_V": "canonical"},
                {"species": "SiO2", "decomposition_V": "canonical"},
            ],
        },
        "mre_stepped_voltage_holds": {
            "sequence": [
                {"species": ["FeO"], "voltage": "canonical"},
                {"species": ["SiO2"], "voltage": "canonical"},
            ],
        },
    }

    assert functional_data_yaml_digest(canonical) == functional_data_yaml_digest(numeric)


@pytest.mark.parametrize("name", sorted(FUNCTIONAL_DATA_CONFIGS))
def test_functional_data_yaml_digests_ignore_comments_and_mapping_order(
    tmp_path: Path,
    name: str,
) -> None:
    _write_minimal_config_bundle(tmp_path)
    path = tmp_path / REQUIRED_CONFIGS[name]
    baseline = load_config_bundle(tmp_path).digests[name]

    path.write_text("# documentation-only note\n" + path.read_text())
    assert load_config_bundle(tmp_path).digests[name] == baseline

    collector_config = (
        yaml.safe_dump({'condensation_train': load_cached_safe_yaml(path.read_text())['condensation_train']})
        if name == 'setpoints' else ''
    )
    path.write_text(
        "nested:\n"
        "  y:\n"
        "    - 1\n"
        "    - 2\n"
        "  z: 3\n"
        "a: 1\n"
        "b: 2\n"
        + collector_config
    )
    assert load_config_bundle(tmp_path).digests[name] == baseline


@pytest.mark.parametrize("name", sorted(FUNCTIONAL_DATA_CONFIGS))
def test_functional_data_yaml_digests_track_values_and_added_keys(
    tmp_path: Path,
    name: str,
) -> None:
    _write_minimal_config_bundle(tmp_path)
    path = tmp_path / REQUIRED_CONFIGS[name]
    baseline = load_config_bundle(tmp_path).digests[name]
    data = load_cached_safe_yaml(path.read_text())

    value_changed = dict(data)
    value_changed["a"] = 9
    path.write_text(yaml.safe_dump(value_changed, sort_keys=False))
    assert load_config_bundle(tmp_path).digests[name] != baseline

    added_key = dict(data)
    added_key["added_functional_key"] = True
    path.write_text(yaml.safe_dump(added_key, sort_keys=False))
    assert load_config_bundle(tmp_path).digests[name] != baseline


@pytest.mark.parametrize("name", sorted(FUNCTIONAL_DATA_CONFIGS))
@pytest.mark.parametrize("invalid_root", ["[]\n", "null\n", "false\n", "0\n"])
def test_functional_data_yaml_refuses_non_mapping_roots(
    tmp_path: Path,
    name: str,
    invalid_root: str,
) -> None:
    _write_minimal_config_bundle(tmp_path)
    path = tmp_path / REQUIRED_CONFIGS[name]
    path.write_text(invalid_root)

    with pytest.raises(TypeError, match="must have a mapping root"):
        load_config_bundle(tmp_path)


def test_load_config_bundle_missing_required_file_raises(tmp_path: Path) -> None:
    for filename in REQUIRED_CONFIGS.values():
        shutil.copy2(DEFAULT_DATA_DIR / filename, tmp_path / filename)
    (tmp_path / "materials.yaml").unlink()

    with pytest.raises(FileNotFoundError, match="required config file missing"):
        load_config_bundle(tmp_path)


@pytest.mark.parametrize('band', [
    None, [], [350], [350, 700, 800], '350,700',
    [True, 700], ['warm', 700], [float('nan'), 700], [350, float('inf')],
    [-273.15, 0], [700, 350],
])
def test_collector_band_resolver_refuses_malformed_supplied_band(band):
    setpoints = load_config_bundle().setpoints
    setpoints['condensation_train']['metals_train'][
        'stage_4_alkali_mg_cyclone']['temp_range_C'] = band
    with pytest.raises(ValueError, match='stage_4_alkali_mg_cyclone.temp_range_C'):
        config_module.resolve_collector_bands_C(setpoints)


def test_collector_band_resolver_checks_declared_service_ceiling(tmp_path):
    setpoints = load_config_bundle().setpoints
    stage = setpoints['condensation_train']['metals_train']['stage_3_sio_zone']
    stage['temp_range_C'] = [900, stage['max_service_T_C'] + 1]
    path = tmp_path / 'setpoints.yaml'
    path.write_text(yaml.safe_dump(setpoints))
    with pytest.raises(ValueError, match='stage_3_sio_zone.*max_service_T_C'):
        load_config_bundle(setpoints_path=path)


def test_collector_band_defaults_are_yaml_owned_and_detached():
    from simulator.condensation_routing import COLLECTOR_STAGE_KEY_BY_NUMBER
    from simulator.state import CondensationTrain

    setpoints = load_config_bundle().setpoints
    resolved = config_module.resolve_collector_bands_C()
    assert resolved == {
        number: tuple(setpoints['condensation_train']['metals_train'][key]['temp_range_C'])
        for number, key in COLLECTOR_STAGE_KEY_BY_NUMBER.items()
    }
    assert config_module.resolve_collector_bands_C({}) == resolved
    resolved[4] = (1.0, 2.0)
    assert CondensationTrain.create_default().stages[4].temp_range_C != resolved[4]


@pytest.mark.parametrize('missing_path', [
    ('condensation_train',),
    ('condensation_train', 'metals_train'),
    *(
        ('condensation_train', 'metals_train', key)
        for key in (
            *config_module.COLLECTOR_STAGE_KEY_BY_NUMBER.values(),
            *config_module.SUBSTAGE_COLLECTOR_KEYS,
        )
    ),
    ('condensation_train', 'metals_train', 'stage_4_alkali_mg_cyclone', 'temp_range_C'),
])
def test_setpoints_file_refuses_missing_collector_input(tmp_path, missing_path):
    setpoints = load_cached_safe_yaml((DEFAULT_DATA_DIR / 'setpoints.yaml').read_text())
    parent = setpoints
    for key in missing_path[:-1]:
        parent = parent[key]
    del parent[missing_path[-1]]
    # A custom filename must be checked by its declared config role, too.
    path = tmp_path / 'custom-setpoints.yaml'
    path.write_text(yaml.safe_dump(setpoints))
    with pytest.raises(ValueError, match=r'\.'.join(missing_path)):
        load_config_bundle(setpoints_path=path)


def test_setpoints_file_refuses_typo_in_collector_stage_key(tmp_path):
    setpoints = load_cached_safe_yaml((DEFAULT_DATA_DIR / 'setpoints.yaml').read_text())
    stages = setpoints['condensation_train']['metals_train']
    stages['stage_4_alkali_mg_cylcone'] = stages.pop('stage_4_alkali_mg_cyclone')
    path = tmp_path / 'setpoints.yaml'
    path.write_text(yaml.safe_dump(setpoints))
    with pytest.raises(ValueError, match='stage_4_alkali_mg_cyclone'):
        load_config_bundle(setpoints_path=path)


@pytest.mark.parametrize('reader', [
    'strict_file', 'memory_defaults', 'recipe_defaults', 'recipe_ceiling',
    'runner', 'three_product', 'web_routes', 'web_events', 'web_feedstocks',
    'profile_mre', 'profile_hold',
    'selectivity_script', 'profile_script', 'map_script', 'thermal_fixture_script',
])
def test_other_setpoints_file_readers_refuse_missing_stage(tmp_path, monkeypatch, reader):
    import importlib

    setpoints = load_cached_safe_yaml((DEFAULT_DATA_DIR / 'setpoints.yaml').read_text())
    del setpoints['condensation_train']['metals_train']['stage_4_alkali_mg_cyclone']
    path = tmp_path / 'setpoints.yaml'
    path.write_text(yaml.safe_dump(setpoints))

    if reader == 'strict_file':
        load = lambda: config_module._load_setpoints_file(path)
    elif reader == 'memory_defaults':
        monkeypatch.setattr(config_module, 'DEFAULT_DATA_DIR', tmp_path)
        load = lambda: config_module.resolve_collector_bands_C({})
    elif reader in ('recipe_defaults', 'recipe_ceiling'):
        from simulator import recipe
        monkeypatch.setattr(recipe, 'DEFAULT_DATA_DIR', tmp_path)
        # Bypass the value cache to exercise the file boundary without leaking
        # an invalid temporary source into subsequent default-schema tests.
        load = (
            recipe._default_setpoints.__wrapped__ if reader == 'recipe_defaults'
            else recipe._c5_allow_mre_voltage_cap_upper_bound
        )
    elif reader == 'runner':
        from simulator.runner import PyrolysisRun
        load = PyrolysisRun(
            feedstock_id='lunar_mare_low_ti', setpoints_path=path,
        )._load_setpoints
    elif reader == 'three_product':
        from simulator.three_product_runner import _load_yaml
        load = lambda: _load_yaml(tmp_path, 'setpoints.yaml')
    elif reader.startswith('web_'):
        name = {'web_routes': 'routes', 'web_events': 'events',
                'web_feedstocks': 'feedstock_data'}[reader]
        module = importlib.import_module(f'web.{name}')
        monkeypatch.setattr(module, 'DATA_DIR', tmp_path)
        loader = module.load_yaml if name == 'feedstock_data' else module._load_yaml
        load = lambda: loader('setpoints.yaml')
    elif reader in ('profile_mre', 'profile_hold'):
        from simulator.optimize import profiles
        monkeypatch.setattr(profiles, 'DEFAULT_DATA_DIR', tmp_path)
        load = (
            lambda: profiles._canonical_mre_ladder_for_profile('test.yaml')
        ) if reader == 'profile_mre' else (
            lambda: profiles._campaign_max_hold_hr_for_profile('test.yaml', 'C4')
        )
    else:
        from types import SimpleNamespace
        data = tmp_path / 'data'
        data.mkdir()
        (data / 'setpoints.yaml').write_text(path.read_text())
        name, root, entry = {
            'selectivity_script': ('evaporation_selectivity_map', 'REPO_ROOT', '_build_sim'),
            'profile_script': ('make_recipe_db_profile', 'REPO_ROOT', '_setpoint_campaign_config'),
            'map_script': ('sso_r_validation_map', 'REPO_ROOT', '_load_data'),
            'thermal_fixture_script': ('generate_thermal_train_default_fixture', 'DATA', 'main'),
        }[reader]
        module = importlib.import_module(f'scripts.{name}')
        monkeypatch.setattr(module, root, data if root == 'DATA' else tmp_path)
        args = (SimpleNamespace(),) if reader == 'selectivity_script' else (
            ('C4',) if reader == 'profile_script' else ()
        )
        load = lambda: getattr(module, entry)(*args)
    with pytest.raises(ValueError, match='stage_4_alkali_mg_cyclone'):
        load()
