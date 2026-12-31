"""Offline checks for package pins and per-machine engine discovery."""

from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from openvapour.install.find import (
    Registration,
    engine_install_path,
    find_registered,
    locked_binary_version,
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

    def test_package_alone_and_read_only_defaults(self):
        package = Path(__file__).parents[1] / "openvapour"
        shutil.copytree(package, self.root / "openvapour")
        subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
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
