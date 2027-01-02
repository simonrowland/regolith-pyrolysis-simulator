"""Offline checks for package pins and per-machine engine discovery."""

from dataclasses import replace
from pathlib import Path
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openvapour.install import command
from openvapour.install.find import (
    Registration,
    engine_install_path,
    find_registered,
    locked_binary_version,
    real_path,
    register,
    sha256_file,
)
from openvapour.install.pins import engine_lock_path, load_engine_lock


class InstallationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.registry = self.root / "config" / "engines.toml"

    def test_failed_make_preserves_diagnostics(self):
        causes = ["a.c:3: error: unknown type", "ld: missing library", "Undefined symbols for arm64:",
                  "b.c:2: error: missing header", "ld: link failed"]
        last = "make: *** [libphaseobjc.dylib] Error 1"
        stderr = "\n".join(["warning", *causes, "ld: another failure", last])
        failure = subprocess.CalledProcessError(2, ["make"], stderr=stderr)
        with patch.object(subprocess, "run", autospec=True, side_effect=failure):
            with self.assertRaises(RuntimeError) as caught:
                command._run(["make"], environment={})
        self.assertEqual(str(caught.exception).splitlines(), [*causes, last])

    def test_builds_see_only_the_chosen_apple_tools(self):
        ambient = dict(DEVELOPER_DIR="/tools", SDKROOT="/sdk", PATH="/bin", CC="other", PYTHONPATH="/elsewhere")
        with patch.dict(os.environ, ambient, clear=True):
            env = command._process_env(self.root)
        self.assertEqual(env.keys(), {"DEVELOPER_DIR", "SDKROOT", "HOME", "PATH", "TMPDIR"})
        self.assertEqual((env["DEVELOPER_DIR"], env["SDKROOT"]), ("/tools", "/sdk"))

    def test_install_root_symlink(self):
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(real_path(link), self.root)

    def test_install_root_case(self):
        directory = self.root / "Repos"
        directory.mkdir()
        alias = self.root / "repos"
        if not alias.exists():
            self.skipTest("case-sensitive volume")
        self.assertEqual(real_path(alias), directory)

    def test_failed_verification_retries_without_build(self):
        key = "alphamelts"
        lock = command.selected_lock(key)
        target = engine_install_path(lock, self.root, key)
        asset = command.artifact_for_platform(lock.engines[key])
        exe = target / asset.runtime_artifact

        def extract(lock, root, io):
            exe.parent.mkdir()
            exe.touch(mode=0o755)
            (target / asset.archive_filename).write_bytes(b"archive")
            return target, exe.parent, exe.name

        with patch.object(command.build, "extract_alphamelts", autospec=True, side_effect=extract) as build, \
             patch.object(command, "_verify", autospec=True, side_effect=[
                 subprocess.CalledProcessError(-11, ["python"]), ("version", "digest")
             ]) as verify:
            with self.assertRaisesRegex(SystemExit, "^alphamelts verify: SIGSEGV$"):
                command.install(key, self.root, self.registry)
            self.assertFalse(self.registry.exists())
            command.install(key, self.root, self.registry)
            entry = find_registered(key, asset.pin, registry=self.registry)
            self.assertEqual(entry.executable, exe)
            before = self.registry.read_bytes()
            archive = target / asset.archive_filename
            archive.unlink()
            with self.assertRaisesRegex(SystemExit, "not a finished openvapour build"):
                command.install(key, self.root, self.registry)
            archive.write_bytes(b"archive")
            exe.write_bytes(b"replaced")
            with self.assertRaisesRegex(SystemExit, "not a finished openvapour build"):
                command.install(key, self.root, self.registry)
            self.assertEqual(self.registry.read_bytes(), before)
            self.assertEqual(exe.read_bytes(), b"replaced")
            build.assert_called_once()
            self.assertEqual(verify.call_count, 2)

    def test_private_petthermotools(self):
        from openvapour.install import build, verify

        key = "petthermotools"
        lock = command.selected_lock(key)
        pin = lock.engines[key]
        target = engine_install_path(lock, self.root, key)
        src = engine_install_path(lock, target, key)
        exe = target / "env/bin/python"
        asset = command.private_pin("alphamelts_py")
        archive = target / Path(asset["url"]).name
        library = archive.with_suffix("")
        commands = []

        def run(command, cwd=None, extra_env=None, *, environment):
            commands.append(command)
            if command[:2] == ["git", "clone"]:
                src.mkdir(parents=True)
            if "venv" in command:
                exe.parent.mkdir(parents=True)
                exe.touch(mode=0o755)

        def download(url, target, io):
            self.assertEqual((url, target), (asset["url"], archive))
            target.write_bytes(b"archive")

        def digest(path):
            return "sha256:" + asset["sha256"] if path == archive else sha256_file(path)

        with patch.object(build.platform, "system", return_value="Linux"), \
             patch.object(command, "_run", autospec=True, side_effect=run), \
             patch.object(build, "_download", autospec=True, side_effect=download) as fetch, \
             patch.object(build.zipfile, "ZipFile", autospec=True) as unzip:
            with self.assertRaisesRegex(SystemExit, "macOS arm64 only"):
                command.install(key, self.root, self.registry)
            fetch.assert_not_called()
            with patch.object(command, "_preflight", autospec=True), \
                 patch.object(verify, "checkout_matches_pin", autospec=True, return_value=True), \
                 patch.object(command, "_verify", autospec=True, return_value=("version", "digest")):
                with self.assertRaisesRegex(SystemExit, "archive hash mismatch"):
                    command.install(key, self.root, self.registry)
                unzip.assert_not_called()
                bundle = unzip.return_value.__enter__.return_value
                with patch.object(build, "sha256_file", side_effect=digest), \
                     patch.object(verify, "sha256_file", side_effect=digest):
                    bundle.namelist.return_value = [library.name + "/../../escape"]
                    with self.assertRaisesRegex(SystemExit, "unsafe"):
                        command.install(key, self.root, self.registry)
                    bundle.extractall.assert_not_called()
                    bundle.namelist.return_value = [library.name + "/meltsdynamic.py"]

                    def extractall(path=None, members=None, pwd=None):
                        self.assertEqual(path, target)
                        library.mkdir()
                        (library / "meltsdynamic.py").touch()

                    bundle.extractall.side_effect = extractall
                    command.install(key, self.root, self.registry)
                    self.assertIn(["git", "-C", str(src), "checkout", "--detach", pin.pin], commands)
                    self.assertEqual(sum("--require-hashes" in cmd for cmd in commands), 2)
                    self.assertEqual(find_registered(key, pin.pin, registry=self.registry).executable, exe)
                    (library / "meltsdynamic.py").write_bytes(b"replaced")
                    with self.assertRaisesRegex(SystemExit, "not a finished"):
                        command.install(key, self.root, self.registry)

    def test_reserved_destinations_fail_before_build(self):
        legacy = self.root / "engine-bin"
        with patch.object(command, "engine_install_root", autospec=True, return_value=legacy):
            with self.assertRaisesRegex(SystemExit, "reserved regolith"):
                command.install("magemin", legacy, self.registry)
        self.assertFalse(legacy.exists())
        target = engine_install_path(load_engine_lock(), self.root, "magemin")
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        nested = target / "config" / "engines.toml"
        other_case = self.root / str(nested.relative_to(self.root)).swapcase()
        for registry in (target, self.root, nested, alias / nested.relative_to(self.root), other_case):
            with self.assertRaisesRegex(SystemExit, "--registry"):
                command.install("magemin", self.root, registry)
            self.assertFalse(target.parent.exists())

    def test_interrupted_directory_transitions_are_recovered(self):
        target = engine_install_path(load_engine_lock(), self.root, "magemin")
        target.mkdir(parents=True)
        (target / command.UNFINISHED).write_bytes(target.name.encode())
        siblings = [command._staging_dir(target, phase) for phase in ("new", "old")]
        backups = [target.with_name(f".{target.name}.{suffix}")
                   for suffix in ("new", "old", "new.backup", "old.backup")]
        for path in backups:
            path.mkdir()
            (path / "keep").write_bytes(b"mine")
        (backups[-1] / command.UNFINISHED).write_bytes(b"wrong pin")
        with patch.object(command, "_preflight", autospec=True, side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(SystemExit, "platform and tools: stop"):
                command.install("magemin", self.root, self.registry)
        self.assertFalse(any(path.exists() for path in [target, *siblings]))
        for path in backups:
            self.assertEqual((path / "keep").read_bytes(), b"mine")

    def test_unowned_target_and_link_are_preserved(self):
        target = engine_install_path(load_engine_lock(), self.root, "magemin")
        target.mkdir(parents=True)
        sentinel = target / "MAGEMin"
        sentinel.write_bytes(b"keep")
        alias = self.root / "alias"
        alias.mkdir()
        (alias / target.parent.name).symlink_to(target.parent, target_is_directory=True)
        for root in (self.root, alias):
            with self.assertRaisesRegex(SystemExit, "not a finished openvapour build"):
                command.install("magemin", root, self.registry)
            self.assertEqual(list(target.iterdir()), [sentinel])
            self.assertEqual(sentinel.read_bytes(), b"keep")
            self.assertFalse(self.registry.exists())

    def test_simulator_pressure_bits(self):
        from simulator.vapour_rail import catalog
        from tests.fixtures.openvapour.pressure import COMPILED_EXPECTED, EXPECTED, compiled_pressures, pressures

        self.assertEqual(pressures(catalog), EXPECTED)
        self.assertEqual(compiled_pressures(catalog), COMPILED_EXPECTED)

    def test_package_alone_and_read_only_defaults(self):
        package = Path(__file__).parents[1] / "openvapour"
        shutil.copytree(package, self.root / "openvapour")
        fixture = Path(__file__).parent / "fixtures" / "openvapour" / "pressure.py"
        subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from openvapour import antoine, nasa_cea, numeric, physical_constants, shomate, standard_state
from openvapour import catalog, channels, gas_row, notices, vapor_pressure_common
""" + fixture.read_text() + """
assert pressures(catalog) == EXPECTED
assert compiled_pressures(catalog) == COMPILED_EXPECTED
check_pressure_resource()
from openvapour.install.find import engine_install_root, registry_path, find_registered
from openvapour.install.pins import load_engine_lock
assert engine_install_root() == Path.cwd() / "repos" / "engine-bin"
assert registry_path() == Path.cwd() / ".config" / "openvapour" / "engines.toml"
assert find_registered("magemin", load_engine_lock().engines["magemin"].pin) is None
assert "simulator" not in sys.modules
"""],
            cwd=self.root, env={"HOME": str(self.root), "USERPROFILE": str(self.root)}, check=True,
        )
        self.assertEqual(list(self.root.iterdir()), [self.root / "openvapour"])

    def test_wheel_contains_pressure_resource(self):
        from importlib.metadata import PackageNotFoundError, version
        from zipfile import ZipFile

        try:
            backend = tuple(map(int, version("setuptools").split(".")[:2]))
            if backend < (61, 0):
                self.skipTest("Building pyproject metadata needs setuptools 61 or newer")
            if backend < (70, 1):
                version("wheel")
        except PackageNotFoundError as exc:
            self.skipTest(f"Offline wheel build unavailable: {exc}")

        root = Path(__file__).parents[1]
        shutil.copy(root / "pyproject.toml", self.root)
        shutil.copytree(root / "openvapour", self.root / "openvapour")
        subprocess.run(
            [sys.executable, "-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('dist')"],
            cwd=self.root, check=True,
        )
        wheel, = (self.root / "dist").glob("*.whl")
        with ZipFile(wheel) as archive:
            self.assertIn("openvapour/pressure_models.json", archive.namelist())

    def test_lock_rejects_invalid_entries(self):
        text = engine_lock_path().read_text(encoding="utf-8")
        path = self.root / "bad.toml"
        for invalid, reason in (
            (text + "\n[engines.unknown]\n", "unknown"),
            (text.replace('name = "MAGEMin"', ''), "magemin.name"),
            (text.replace('sha256 = "', 'sha256 = "z', 1), "sha256"),
        ):
            path.write_text(invalid, encoding="utf-8")
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                load_engine_lock(path)

    def test_banner_requires_matching_digest(self):
        binary = self.root / "MAGEMin"
        binary.write_bytes(b"fixture")
        pin = replace(load_engine_lock().engines["magemin"],
                      reference_sha256=sha256_file(binary).removeprefix("sha256:"))
        self.assertEqual(locked_binary_version(pin, binary), pin.reference_version_banner)
        binary.write_bytes(b"changed")
        self.assertIsNone(locked_binary_version(pin, binary))

    def test_side_by_side_and_missing_interpreter(self):
        lock = load_engine_lock()
        pin = lock.engines["vaporock"]
        python = engine_install_path(lock, self.root, pin.key) / "bin" / "python"
        binary = self.root / "other installation" / "engine"
        for path in (python, binary):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"never run this")
            path.chmod(0o555)
        first = Registration(pin.key, pin.pin, "python", python, pin.version, ("b", "a"), "data1")
        second = replace(first, pin="other", kind="binary", executable=binary,
                         version="other version", datafile_fingerprint="data2")
        for entry in (first, second):
            register(entry, registry=self.registry)
        for entry in (first, second):
            self.assertEqual(find_registered(pin.key, entry.pin, registry=self.registry), entry)
            self.assertEqual(entry.executable.read_bytes(), b"never run this")
        python.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "python"):
            find_registered(pin.key, first.pin, registry=self.registry)
        self.assertEqual(find_registered(pin.key, second.pin, registry=self.registry), second)

    def test_register_through_symlink_preserves_target_entries(self):
        first = Registration("vaporock", "pin", "python", Path(sys.executable), "v", (), "data")
        register(first, registry=self.registry)
        link = self.root / "alias.toml"
        link.symlink_to(self.registry)
        second = replace(first, engine="thermoengine", version="v\x7f")
        register(second, registry=link)
        self.assertTrue(link.is_symlink())
        for entry in (first, second):
            self.assertEqual(find_registered(entry.engine, entry.pin, registry=self.registry), entry)

    def test_broken_registry_is_never_ignored_or_overwritten(self):
        entry = Registration("vaporock", "pin", "python", Path(sys.executable), "v", (), "data")
        self.registry.parent.mkdir()
        for text in ("[broken", "[[engines]]\npatches = []", "[other]"):
            self.registry.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid engine registry"):
                find_registered(entry.engine, entry.pin, registry=self.registry)
            with self.assertRaisesRegex(ValueError, "invalid engine registry"):
                register(entry, registry=self.registry)
            self.assertEqual(self.registry.read_text(encoding="utf-8"), text)
