"""Install a private engine. Trust host Python 3.12 and its bootstrap pip,
the compiler, and Homebrew's nlopt, open-mpi and gsl. Manual edits inside
the private environment are outside the build record's trust boundary.
"""

from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir, mkdtemp

from openvapour.engines.alphamelts import run_env
from . import build
from .find import (
    Registration, engine_install_path, engine_install_root, real_path,
    register, registry_path, sibling_lock,
)
from .patches import apply_patches, git_environment
from .verify import RECORD, UNFINISHED, build_record, selected_lock
from .pins import artifact_for_platform, private_pin


def _process_env(home):
    # Apple's own choice of tools: the linker of an older Xcode cannot read a newer default SDK.
    chosen = {key: value for key, value in os.environ.items() if key in ("DEVELOPER_DIR", "SDKROOT")}
    return dict(chosen, HOME=str(home), PATH=os.pathsep.join(os.get_exec_path()), TMPDIR=gettempdir())


def _run(command, cwd=None, extra_env=None, *, environment):
    try:
        subprocess.run(command, cwd=cwd, env={**environment, **(extra_env or {})},
                       stderr=subprocess.PIPE, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(build.command_failure(exc)) from None


def _environment(pin, src, te, te_pin, python, run, requirements):
    version = private_pin(pin.key)["python"]
    env = python.parent.parent
    run(["python" + version, "-I", "-m", "venv", "--copies", env])
    pip = [python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
           "install", "--no-build-isolation"]
    run([*pip, "--require-hashes", "--only-binary=:all:", "-r", requirements])
    if te:
        run([*pip, "--no-deps", "-e", te / "thermoengine"], extra_env=te_pin.build_env)
    else:
        # tinynumpy ships only source and needs the hashed setuptools above.
        run([*pip, "--require-hashes", "-r", requirements.with_name("tinynumpy.txt")])
    if pin.editable_subdir:
        run([*pip, "--no-deps", "-e", src / pin.editable_subdir])
    site = env / "lib" / ("python" + version) / "site-packages"
    shutil.copytree(Path(__file__).parents[1], site / "openvapour",
                    ignore=shutil.ignore_patterns("__pycache__"))


def _verify(key, src, exe, te):
    python = exe if te or key == "petthermotools" else sys.executable
    with TemporaryDirectory() as directory:
        env = _process_env(directory)
        if key == "alphamelts":
            env.update(run_env("MELTS", 0, "1200", "1200"))
        if te:
            env.update(DYLD_LIBRARY_PATH=str(te / "lib"), DYLD_FALLBACK_LIBRARY_PATH=str(te / "lib"))
        # Always verify with the invoking version of openvapour.
        code = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                "runpy.run_module('openvapour.install.verify',run_name='__main__')")
        subprocess.run(
            [python, "-IB", "-X", f"pycache_prefix={directory}", "-c", code,
             Path(__file__).resolve().parents[2], key, src, exe],
            env=env, cwd=directory, timeout=180, check=True, stderr=subprocess.PIPE, text=True,
        )
        return json.loads((Path(directory) / "identity.json").read_text())


def _preflight(requirements, key, environment):
    build._ensure_platform("python -m openvapour install")
    build.ensure_tools(key == "petthermotools")
    if requirements:
        if not requirements.is_file():
            raise ValueError(f"missing hashed requirements for {key}")
        python = "python" + private_pin(key)["python"]
        if not shutil.which(python):
            raise RuntimeError(f"missing {python}")
    if key == "petthermotools":
        return
    if subprocess.run(["clang", "--version"], capture_output=True).returncode:
        raise RuntimeError("missing command-line tools; run xcode-select --install")
    missing = [f for f in build.BREW_BUILD_DEPS if not build.brew_installed(f, environment)]
    if missing:
        raise RuntimeError("missing dependencies; run brew install " + " ".join(missing))


def _staging_dir(target, phase):
    path = Path(mkdtemp(dir=target.parent, prefix=f".{target.name}.{phase}."))
    (path / UNFINISHED).write_bytes(target.name.encode())
    return path


def _owned(path, pin_name):
    marker = path / UNFINISHED
    return (not path.is_symlink() and not marker.is_symlink() and marker.is_file()
            and marker.read_bytes() == pin_name.encode())


def install(key, root=None, registry=None):
    step = "target"
    try:
        root = real_path((root or engine_install_root() / "openvapour").expanduser())
        if root == real_path(engine_install_root()):
            raise ValueError("reserved regolith install root; choose another --root")
        lock = selected_lock(key)
        pin = lock.engines[key]
        target = engine_install_path(lock, root, key)
        asset = artifact_for_platform(pin) if key == "alphamelts" else None
        src = target if asset else engine_install_path(lock, target, key)
        te = engine_install_path(lock, target, "thermoengine") if "thermoengine" in lock.engines else None
        requirements = Path(__file__).with_name(key + ".txt") if te or key == "petthermotools" else None
        exe = target / "env/bin/python" if requirements else src / (asset or pin).runtime_artifact
        refusal = f"{target} exists and is not a finished openvapour build; remove it or choose another --root"
        if target.parent.is_symlink():
            raise ValueError(refusal)
        # Without case: macOS usually ignores it, also for folders not made yet.
        where = [part.casefold() for part in real_path(registry_path(registry)).parts]
        if where[:len(target.parts)] == [part.casefold() for part in target.parts]:
            raise ValueError("--registry must be outside the install target")
        with sibling_lock(target):
            for phase in ("new", "old"):
                for leftover in target.parent.glob(f".{target.name}.{phase}.*"):
                    if _owned(leftover, target.name):
                        shutil.rmtree(leftover)
            marker = target / UNFINISHED
            record = target / RECORD
            if target.is_symlink() or marker.is_symlink() or record.is_symlink():
                raise ValueError(refusal)
            if marker.exists():
                if not _owned(target, target.name):
                    raise ValueError(refusal)
                old = _staging_dir(target, "old")
                target.rename(old / target.name)
                shutil.rmtree(old)
            if target.exists():
                try:
                    finished = record.is_file() and record.read_bytes() == build_record(
                        lock, target, exe, requirements)
                except (OSError, RuntimeError, ValueError):
                    finished = False
                if not finished:
                    raise ValueError(refusal)
            else:
                step = "platform and tools"
                environment = _process_env(Path.home())
                io = build.BuildIO(print, print, partial(_run, environment=environment), environment)
                if not asset:
                    _preflight(requirements, key, environment)
                # Venv scripts and editable installs embed absolute paths.
                _staging_dir(target, "new").rename(target)
                step = "fetch"
                if asset:
                    build.extract_alphamelts(lock, root, io)
                    exe.chmod(0o755)
                else:
                    with git_environment(environment):
                        build.clone_locked_sources(lock, target, io)
                        step = "patch and build"
                        if key == "vaporock":
                            apply_patches(pin, src, io.record)
                        if te:
                            build.build_thermoengine(lock, target, io)
                        if key == "petthermotools":
                            build.extract_alphamelts_py(target, io)
                        if requirements:
                            step = "private environment"
                            _environment(pin, src, te, lock.engines.get("thermoengine"), exe, io.run, requirements)
                        else:
                            build.build_magemin(lock, target, io)
                step = "build record"
                record.write_bytes(build_record(lock, target, exe, requirements))
                marker.unlink()
            step = "verify"
            version, digest = _verify(key, target, exe, te)
            entry = Registration(key, (asset or pin).pin, "python" if requirements else "binary",
                                 exe, version, pin.patches, digest)
            step = "register"
            register(entry, registry=registry)
            print(f"Registered {version} {digest} at {exe}")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"{key} {step}: {build.command_failure(exc)}") from None
    except (Exception, SystemExit) as exc:
        raise SystemExit(f"{key} {step}: {exc}") from exc
