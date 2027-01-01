"""Verify in a disposable working directory in the selected interpreter."""

import ctypes
from dataclasses import asdict
from decimal import Decimal
import importlib.metadata
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import zipfile

from openvapour.engines.alphamelts import solve_args
from .build import command_failure
from .find import checkout_matches_pin, engine_install_path, real_path, sha256_combined, sha256_file
from .patches import verified_patches
from .pins import EngineLock, artifact_for_platform, load_engine_lock, private_pin


def _check(actual, expected):
    # Absolute error in the reported units, including rounded CLI output.
    if not math.isclose(float(actual), expected, rel_tol=0, abs_tol=1e-5):
        raise ValueError(f"solve returned {actual}, expected {expected} ± 1e-5")


def _solve(key, module):
    # "cool" from nodes-tecap2-full and "basalt" from nodes-vapcap2-full
    wt = dict(TiO2=1.5, Al2O3=14., FeO=10., MgO=9., CaO=11., Na2O=2.5,
              K2O=.8, Cr2O3=.2, MnO=.2)
    if key == "petthermotools":
        result, _ = module.equilibrate_MELTS(
            Model="MELTSv1.0.2", P_bar=1., T_C=1400.,
            comp=[50., 1.5, 14., 1., .2, 10., .2, 9., 0., 0., 11., 2.5, .8, .3, 0., 0., 0., 0., 0.],
        )
        _check(result["Conditions"].iloc[0]["temperature"], 1400.)
        if not result["liquid1_prop"].iloc[0]["mass"] > 0:
            raise ValueError("no liquid from PetThermoTools")
    elif key == "thermoengine":
        melts = module.equilibrate.MELTSmodel(version="1.0.2")
        melts.set_bulk_composition(dict(wt, SiO2=49., Fe2O3=1., P2O5=.3))
        status, _, _, root = melts.equilibrate_tp(1200., .1, initialize=True)[-1]
        if not status.startswith("success"):
            raise ValueError(status)
        phases = melts.get_list_of_phases_in_assemblage(root)
        if set(phases) != {"Liquid", "Spinel"}:
            raise ValueError(f"wrong assemblage: {phases}")
        liquid = melts.get_composition_of_phase(root, phase_name="Liquid")
        _check(liquid["Cr2O3"], 0.0709494081198439)
    else:
        system = module.System()
        system.set_melt_comp(dict(wt, SiO2=50., P2O5=.8))
        gas, _, _ = system.eval_gas_abundances(1750., -8., full_output=True)
        _check(gas.loc["Mg(g)"].iloc[0], -7.985807128670482)
        _check(gas.loc["Mn(g)"].iloc[0], -8.116795315376057)


def _binary(pin, exe):
    options = dict(text=True, capture_output=True, timeout=60, check=True)
    if pin.key == "magemin":
        # nodes-magcap-full, mare_1200_corrected, first native attempt
        output = subprocess.run([
            exe, "--Verb=0", "--db=ig", "--Temp=1200.000000", "--Pres=0.001000",
            "--sys_in=wt", "--Bulk=45.294414,11.071968,11.071968,10.065425,16.994904,"
            "0.050327,0.402617,2.516356,2.129404,0.402617,0.000000",
            "--buffer=qfm", "--buffer_n=-0.575622", "--out_matlab=1",
        ], **options).stdout
        if " ".join(pin.reference_version_banner.split()) not in " ".join(output.split()):
            raise ValueError("wrong MAGEMin banner")
        _check(re.search(r"SOL = \[G:\s*([^\]]+)", output)[1], -892.461)
        return
    asset = artifact_for_platform(pin)
    if asset.reference_sha256:
        expected = "sha256:" + asset.reference_sha256
    else:
        archive = exe.parent.parent / asset.archive_filename
        if sha256_file(archive) != "sha256:" + asset.pin:
            raise ValueError("wrong alphaMELTS archive")
        with zipfile.ZipFile(archive) as bundle:
            expected = sha256_combined(bundle.read(asset.runtime_artifact))
    if sha256_file(exe) != expected:
        raise ValueError("wrong alphaMELTS binary")
    Path("input.melts").write_text("""Title: smoke
Initial Composition: SiO2 49
Initial Composition: TiO2 1.5
Initial Composition: Al2O3 14
Initial Composition: Fe2O3 1
Initial Composition: FeO 10
Initial Composition: MgO 9
Initial Composition: CaO 11
Initial Composition: Na2O 2.5
Initial Composition: K2O 0.8
Initial Temperature: 1200
Initial Pressure: 1
Log fO2 Path: Absolute
Log fO2 Offset: -9
""")
    result = subprocess.run(solve_args(exe), input="1\ninput.melts\n4\n1\n1\nx\n",
                            **options)
    if pin.version not in result.stdout + result.stderr:
        raise ValueError("wrong alphaMELTS banner")
    lines = iter(Path("Liquid_comp_tbl.txt").read_text().splitlines())
    header = next(line.split() for line in lines if line.split()[:1] == ["index"])
    row = next(line.split() for line in lines if line.split()[:1] == ["1"])
    # One unit in the last printed place of each reference value.
    for name, value in (("mass", "95.974392"), ("SiO2", "49.8761"),
                        ("MgO", "8.08776"), ("FeO", "9.55315")):
        reference = Decimal(value)
        actual = Decimal(row[header.index(name)])
        tolerance = Decimal(1).scaleb(reference.as_tuple().exponent)
        if not actual.is_finite() or abs(actual - reference) > tolerance:
            raise ValueError(f"liquid {name} returned {actual}, expected {reference}")


RECORD = ".openvapour-build.json"
UNFINISHED = ".openvapour-unfinished"


def selected_lock(key):
    pins = load_engine_lock().engines
    keys = ("thermoengine", key) if key == "vaporock" else (key,)
    return EngineLock({k: pins[k] for k in keys})


def _digests(target, paths):
    for path in sorted(paths):
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"missing or linked output {path}")
        yield path.relative_to(target).as_posix(), sha256_file(path)


def _package(src, pin):
    return src / ("src" if pin.key == "petthermotools" else pin.editable_subdir or pin.key) / pin.key


def build_record(lock, target, exe, requirements):
    """Bind the selected sources and patches to the shipped runtime files."""
    inputs = {}
    files = {exe}
    for key, pin in lock.engines.items():
        inputs[key] = asdict(pin)
        if pin.source_kind == "artifact":
            files.update(p for p in target.rglob("*") if p not in (target / RECORD, target / UNFINISHED)
                         and (p.is_symlink() or not p.is_dir()))
        else:
            src = engine_install_path(lock, target, key)
            if src.resolve() != src or (src / ".git").is_symlink() or not checkout_matches_pin(pin, src):
                raise ValueError(f"wrong checkout at {src}")
            inputs[key]["patch_digests"] = [sha256_file(p) for p in verified_patches(pin, src)]
            files.update(src / name for name in pin.artifacts)
            if requirements:
                inputs[key]["private"] = private_pin(key)
                package = _package(src, pin)
                files.update(p for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    if "petthermotools" in lock.engines:
        asset = inputs["alphamelts_py"] = private_pin("alphamelts_py")
        inputs["tinynumpy"] = sha256_file(requirements.with_name("tinynumpy.txt"))
        archive = target / Path(asset["url"]).name
        if sha256_file(archive) != "sha256:" + asset["sha256"]:
            raise ValueError("wrong alphaMELTS Python archive")
        directory = archive.with_suffix("")
        files.add(directory / "meltsdynamic.py")
        files.update(p for p in directory.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    if requirements:
        inputs["requirements"] = sha256_file(requirements)
    outputs = dict(_digests(target, files))
    return json.dumps(dict(inputs=inputs, outputs=outputs), sort_keys=True).encode()


def _load_thermoengine(src, pin):
    libraries = [real_path(src / name) for name in pin.artifacts]
    for path in reversed(libraries):
        path.relative_to(src)
        try:
            ctypes.CDLL(str(path))
        except OSError as exc:
            raise ImportError(f"ThermoEngine library could not be loaded from {path}: {exc}") from exc
    import thermoengine
    from thermoengine import equilibrate
    if not real_path(Path(equilibrate.__file__)).is_relative_to(src):
        raise ValueError("wrong equilibrium module")
    dyld = ctypes.CDLL(None)
    dyld._dyld_get_image_name.restype = ctypes.c_char_p
    mapped = {Path(dyld._dyld_get_image_name(i).decode()) for i in range(dyld._dyld_image_count())}
    for path in libraries:
        if {real_path(p) for p in mapped if p.name == path.name} != {path}:
            raise ValueError(f"wrong loaded library: {path}")
    return thermoengine


PETTHERMOTOOLS_OPERATIONS = ("equilibrate_MELTS", "findLiq_MELTS", "findLiq", "isothermal_decompression")


def petthermotools_api(module):
    return ",".join(name for name in PETTHERMOTOOLS_OPERATIONS if callable(getattr(module, name, None)))


def alphamelts_py_directory(target):
    return target / Path(private_pin("alphamelts_py")["url"]).stem


def identity(key, target, exe, *, solve=False):
    """Return READY fields from actual engine files. Runners omit the smoke solve."""
    target, exe = real_path(target), real_path(exe)
    record = target / RECORD
    outputs = json.loads(record.read_bytes())["outputs"]
    lock = selected_lock(key)
    if "thermoengine" in lock.engines:
        src = engine_install_path(lock, target, "thermoengine")
        for name in lock.engines["thermoengine"].artifacts:
            path = src / name
            if not path.is_file() and not path.is_symlink():
                raise ImportError(f"ThermoEngine dylibs missing: {path}")
    if key == "petthermotools":
        library = alphamelts_py_directory(target)
        for name in outputs:
            path = target / name
            if path.is_relative_to(library) and not path.is_file() and not path.is_symlink():
                raise ImportError(f"alphaMELTS Python payload missing: {path}")
    digests = list(_digests(target, [target / name for name in outputs]))
    if exe.relative_to(target).as_posix() not in outputs or dict(digests) != outputs:
        raise ValueError("engine files differ from the build record")
    digests.append((RECORD, sha256_file(record)))
    versions = []
    for name, pin in lock.engines.items():
        if name in ("magemin", "alphamelts"):
            model = pin.identity_extra["db"] if name == "magemin" else "MELTS"
            if solve:
                _binary(pin, exe)
            release = []
        else:
            src = real_path(engine_install_path(lock, target, name))
            src.relative_to(target)
            private = private_pin(name)
            if sys.version_info[:2] != tuple(map(int, private["python"].split("."))):
                raise ValueError("wrong Python version")
            if name == "thermoengine":
                module = _load_thermoengine(src, pin)
                model = "MELTSv1.0.2/Berman"
            elif name == "petthermotools":
                sys.path.insert(0, str(library))
                import meltsdynamic
                if real_path(Path(meltsdynamic.__file__)) != library / "meltsdynamic.py":
                    raise ValueError("wrong meltsdynamic import path")
                import petthermotools as module
                if not callable(getattr(meltsdynamic, "MELTSdynamic", None)):
                    raise ImportError("MELTSdynamic loader not found")
                model = f"{library.name} api={petthermotools_api(module)}"
            else:
                import vaporock as module
                model = "v1.0/JANAF"
            package = real_path(Path(module.__file__)).parent
            if package != _package(src, pin):
                raise ValueError(f"wrong {name} import path {package}")
            version = importlib.metadata.version(name)
            if version != private["version"]:
                raise ValueError(f"wrong {name} version {version}")
            release = [version]
            if solve and name == key:
                _solve(key, module)
        versions[:0] = [pin.name, pin.version, model, *pin.patches, *release]
    return " ".join(versions), sha256_combined(json.dumps(digests).encode())


if __name__ == "__main__":
    try:
        result = identity(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), solve=True)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(command_failure(exc)) from None
    Path("identity.json").write_text(json.dumps(result))
