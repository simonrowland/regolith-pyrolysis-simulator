from __future__ import annotations

import importlib
import inspect
import json
import os
from functools import partial
from pathlib import Path
import subprocess
from types import ModuleType
from typing import Any

from tests._plugins.loadgroup_order import strip_loadgroup_suffix


REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_PATH = Path(__file__).with_name("_signature_double_allowlist.txt")
SIGNATURE_CENSUS_ENV = "REGOLITH_SIGNATURE_CENSUS"
_UNSET = object()
_PRODUCTION_TARGETS: dict[
    str, tuple[str | None, inspect.Signature | None, bool]
] = {}
_STRING_TARGET_CACHE: dict[str, tuple[object, str]] = {}
_LIVE_ALLOWLISTED_VIOLATIONS: set[tuple[str, str]] = set()
_ORIGINAL_MONKEYPATCH_SETATTR: dict[type, Any] = {}
_CURRENT_NODEID: str | None = None


def load_allowlist(path: Path = ALLOWLIST_PATH) -> frozenset[tuple[str, str]]:
    return _parse_allowlist(path.read_text(encoding="utf-8"))


def live_allowlisted_violations() -> frozenset[tuple[str, str]]:
    return frozenset(_LIVE_ALLOWLISTED_VIOLATIONS)


def assert_allowlist_rows_were_violated(nodeid: str) -> None:
    """Reject allowlist rows whose test no longer trips the signature guard."""

    if os.environ.get(SIGNATURE_CENSUS_ENV):
        return
    canonical = strip_loadgroup_suffix(nodeid)
    stale = {
        (target, strip_loadgroup_suffix(test))
        for target, test in _ALLOWLIST
        if strip_loadgroup_suffix(test) == canonical
    } - {
        (target, strip_loadgroup_suffix(test))
        for target, test in _LIVE_ALLOWLISTED_VIOLATIONS
    }
    if stale:
        rows = ", ".join(f"{target} in {test}" for target, test in sorted(stale))
        raise AssertionError(f"stale monkeypatch signature allowlist rows: {rows}")


def previous_allowlist() -> frozenset[tuple[str, str]]:
    relative_path = ALLOWLIST_PATH.relative_to(REPO_ROOT).as_posix()
    parent = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if parent.returncode != 0:
        raise AssertionError(
            f"cannot read previous commit for allowlist ratchet: {parent.stderr}"
        )
    parent_sha = parent.stdout.strip()
    tracked = subprocess.run(
        ["git", "ls-tree", "--name-only", parent_sha, "--", relative_path],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if tracked.returncode != 0:
        raise AssertionError(
            f"cannot inspect previous signature allowlist path: {tracked.stderr}"
        )
    if not tracked.stdout.strip():
        return frozenset()
    contents = subprocess.run(
        ["git", "show", f"{parent_sha}:{relative_path}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if contents.returncode != 0:
        raise AssertionError(
            f"cannot read previous signature allowlist: {contents.stderr}"
        )
    return _parse_allowlist(contents.stdout)


def signature_conforms(
    production: inspect.Signature,
    replacement: inspect.Signature,
) -> bool:
    """Return whether replacement accepts production's positional or keyword forms.

    Positional-or-keyword names do not matter when a replacement accepts the
    positional slots. A replacement with ``**kwargs`` can accept their named
    form. Keyword-only names remain part of the contract.
    """

    production_parameters = tuple(production.parameters.values())
    replacement_parameters = tuple(replacement.parameters.values())
    if any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in production_parameters
    ) and not any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in replacement_parameters
    ):
        return False
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in production_parameters
    ) and not any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in replacement_parameters
    ):
        return False

    marker = object()
    positional_parameters = tuple(
        parameter
        for parameter in production_parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    required_keyword_only = {
        parameter.name: marker
        for parameter in production_parameters
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
        and parameter.default is inspect.Parameter.empty
    }
    required_positionals = tuple(
        marker
        for parameter in production_parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and parameter.default is inspect.Parameter.empty
    )
    production_has_positional_only = any(
        parameter.kind is inspect.Parameter.POSITIONAL_ONLY
        for parameter in production_parameters
    )
    production_has_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in production_parameters
    )
    replacement_has_varkw = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in replacement_parameters
    )
    if (
        replacement_has_varkw
        and not production_has_positional_only
        and not production_has_varargs
    ):
        # This fast path proves keyword and mixed forms. It does not prove
        # optional positional forms for parameters accepted only through **kwargs.
        required_named = {
            parameter.name: marker
            for parameter in production_parameters
            if parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            and parameter.default is inspect.Parameter.empty
        }
        optional_named = tuple(
            parameter
            for parameter in production_parameters
            if parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            and parameter.default is not inspect.Parameter.empty
        )
        keyword_form = _both_bind(production, replacement, (), required_named)
        for parameter in optional_named:
            call_kwargs = dict(required_named)
            call_kwargs[parameter.name] = marker
            keyword_form = keyword_form and _both_bind(
                production, replacement, (), call_kwargs
            )
        if keyword_form:
            return True
        required_positional_args = tuple(
            marker
            for parameter in production_parameters
            if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
            and parameter.default is inspect.Parameter.empty
        )
        mixed_form = _both_bind(
            production,
            replacement,
            required_positional_args,
            required_keyword_only,
        )
        optional_keyword_parameters = tuple(
            parameter
            for parameter in production_parameters
            if parameter.kind is inspect.Parameter.KEYWORD_ONLY
            and parameter.default is not inspect.Parameter.empty
        ) + tuple(
            parameter
            for parameter in production_parameters
            if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
            and parameter.default is not inspect.Parameter.empty
        )
        for parameter in optional_keyword_parameters:
            call_kwargs = dict(required_keyword_only)
            call_kwargs[parameter.name] = marker
            mixed_form = mixed_form and _both_bind(
                production, replacement, required_positional_args, call_kwargs
            )
        if mixed_form:
            return True

    if not _both_bind(
        production, replacement, required_positionals, required_keyword_only
    ):
        return False
    for positional_count in range(
        len(required_positionals), len(positional_parameters) + 1
    ):
        call_args = tuple(marker for _ in range(positional_count))
        if not _both_bind(production, replacement, call_args, required_keyword_only):
            return False
    for parameter in production_parameters:
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            call_kwargs = dict(required_keyword_only)
            call_kwargs[parameter.name] = marker
            if not _both_bind(production, replacement, required_positionals, call_kwargs):
                return False
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            call_args = tuple(marker for _ in positional_parameters) + (marker,)
            keyword_only_required = {
                item.name: marker
                for item in production_parameters
                if item.kind is inspect.Parameter.KEYWORD_ONLY
                and item.default is inspect.Parameter.empty
            }
            if not _both_bind(
                production, replacement, call_args, keyword_only_required
            ):
                return False
        elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
            for positional_only in production_parameters:
                if positional_only.kind is not inspect.Parameter.POSITIONAL_ONLY:
                    continue
                call_kwargs = dict(required_keyword_only)
                call_kwargs[positional_only.name] = marker
                if not _both_bind(
                    production, replacement, required_positionals, call_kwargs
                ):
                    return False
    return True


def _both_bind(
    production: inspect.Signature,
    replacement: inspect.Signature,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> bool:
    try:
        production.bind(*args, **kwargs)
        replacement.bind(*args, **kwargs)
    except TypeError:
        return False
    return True


def install_signature_guard(monkeypatch: Any, nodeid: str) -> None:
    """Wrap ``MonkeyPatch.setattr`` and reject narrowed production doubles.

    Bound methods, static methods, class methods, and ``functools.partial``
    targets are inspected using the callable form seen at the patch target.
    Builtins and C functions are checked when ``inspect.signature`` supports
    them; otherwise they are skipped because their accepted parameters cannot
    be determined. Wrapping the method on the class also covers objects
    created by ``monkeypatch.context()`` and direct ``pytest.MonkeyPatch()``
    calls during the active test.
    """

    global _CURRENT_NODEID

    monkeypatch_class = type(monkeypatch)
    original_setattr = _ORIGINAL_MONKEYPATCH_SETATTR.get(monkeypatch_class)
    if original_setattr is None:
        original_setattr = monkeypatch_class.setattr
        _ORIGINAL_MONKEYPATCH_SETATTR[monkeypatch_class] = original_setattr

        def checked_setattr(
            instance: Any,
            target: object,
            name: object,
            value: object = _UNSET,
            raising: bool = True,
        ) -> Any:
            replacement = name if isinstance(target, str) and value is _UNSET else value
            active_nodeid = _CURRENT_NODEID
            if replacement is not _UNSET and active_nodeid is not None:
                _check_replacement(
                    target,
                    _UNSET if isinstance(target, str) and value is _UNSET else name,
                    replacement,
                    active_nodeid,
                )
            if value is _UNSET:
                return original_setattr(instance, target, name, raising=raising)
            return original_setattr(instance, target, name, value, raising=raising)

        monkeypatch_class.setattr = checked_setattr

    # xdist appends "@<group>" to the nodeid only under --dist loadgroup, so
    # key on the canonical nodeid; otherwise -n 0 misses every grouped row.
    _CURRENT_NODEID = strip_loadgroup_suffix(nodeid)


def _check_replacement(
    target: object,
    name: object,
    replacement: object,
    nodeid: str,
) -> None:
    census_path = os.environ.get(SIGNATURE_CENSUS_ENV)
    census_target = _census_target_label(target, name) if census_path else ""

    def record_skipped(description: str) -> None:
        if census_path:
            _write_signature_census(
                census_path,
                census_target,
                nodeid,
                None,
                mismatch_description=description,
            )

    if not callable(replacement) and not isinstance(
        replacement, (classmethod, staticmethod)
    ):
        record_skipped("replacement is not callable; signature check skipped")
        return
    resolved = _resolve_target(target, name)
    if resolved is None:
        record_skipped("target could not be resolved; signature check skipped")
        return
    target_object, attribute, target_path = resolved
    replacement_callable = _effective_callable(replacement, target_object)
    if not callable(replacement_callable):
        record_skipped(
            "replacement descriptor is not callable; signature check skipped"
        )
        return
    try:
        production_callable = getattr(target_object, attribute)
    except (AttributeError, TypeError):
        record_skipped("production callable could not be read; signature check skipped")
        return
    production_callable = _effective_callable(production_callable, target_object)
    if not callable(production_callable):
        record_skipped("target is not callable; signature check skipped")
        return
    target_name, production_signature, is_production = _cached_production_target(
        target_path, target_object, production_callable
    )
    if not is_production or target_name is None:
        record_skipped(
            "target is not a project production callable; signature check skipped"
        )
        return
    replacement_signature = _read_signature(replacement_callable)
    if production_signature is None or replacement_signature is None:
        record_skipped("signature is unavailable; signature check skipped")
        return
    conforms = signature_conforms(production_signature, replacement_signature)
    if census_path:
        mismatch_description = None
        if not conforms:
            mismatch_description = (
                f"production {production_signature} is incompatible with replacement "
                f"{replacement_signature}"
            )
        _write_signature_census(
            census_path,
            target_name,
            nodeid,
            conforms,
            mismatch_description=mismatch_description,
        )
        return
    if conforms:
        return
    violation = (target_name, nodeid)
    if violation in _ALLOWLIST:
        _LIVE_ALLOWLISTED_VIOLATIONS.add(violation)
        return
    raise TypeError(
        f"monkeypatch.setattr signature mismatch for {target_name} in {nodeid}: "
        f"production {production_signature} is incompatible with replacement "
        f"{replacement_signature}"
    )


def _census_target_label(target: object, name: object) -> str:
    if isinstance(target, str):
        return target
    if isinstance(name, str):
        if isinstance(target, ModuleType):
            return f"{target.__name__}.{name}"
        if isinstance(target, type):
            return f"{target.__module__}.{target.__qualname__}.{name}"
        owner_type = type(target)
        return f"{owner_type.__module__}.{owner_type.__qualname__}.{name}"
    return repr(target)


def _write_signature_census(
    path: str,
    target: str,
    nodeid: str,
    conforms: bool | None,
    *,
    mismatch_description: str | None = None,
) -> None:
    record: dict[str, object] = {
        "target": target,
        "nodeid": nodeid,
        "conforms": conforms,
    }
    if mismatch_description is not None:
        record["mismatch_description"] = mismatch_description
    encoded = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        written = os.write(descriptor, encoded)
        if written != len(encoded):
            raise OSError("short write while appending signature census record")
    finally:
        os.close(descriptor)


def _resolve_target(
    target: object,
    name: object,
) -> tuple[object, str, str] | None:
    if isinstance(target, str):
        cached = _STRING_TARGET_CACHE.get(target)
        if cached is None:
            cached = _resolve_dotted_target(target)
            if cached is None:
                return None
            _STRING_TARGET_CACHE[target] = cached
        target_object, attribute = cached
        return target_object, attribute, target
    if not isinstance(name, str):
        return None
    if isinstance(target, ModuleType):
        target_path = f"{target.__name__}.{name}"
    elif isinstance(target, type):
        target_path = f"{target.__module__}.{target.__qualname__}.{name}"
    else:
        owner_type = type(target)
        target_path = (
            f"{owner_type.__module__}.{owner_type.__qualname__}.{name}:instance:{id(target)}"
        )
    return target, name, target_path


def _resolve_dotted_target(path: str) -> tuple[object, str] | None:
    parts = path.split(".")
    for boundary in range(len(parts) - 1, 0, -1):
        try:
            value: object = importlib.import_module(".".join(parts[:boundary]))
        except ImportError:
            continue
        try:
            for part in parts[boundary:-1]:
                value = getattr(value, part)
        except AttributeError:
            continue
        return value, parts[-1]
    return None


def _effective_callable(value: object, target: object) -> object:
    if isinstance(value, (classmethod, staticmethod)):
        if isinstance(target, type):
            return value.__get__(None, target)
        return value.__func__
    return value


def _cached_production_target(
    target_path: str,
    target: object,
    value: object,
) -> tuple[str | None, inspect.Signature | None, bool]:
    cached = _PRODUCTION_TARGETS.get(target_path)
    if cached is not None:
        return cached
    target_name = target_path.partition(":instance:")[0]
    if not target_name:
        result = (None, None, False)
        _PRODUCTION_TARGETS[target_path] = result
        return result
    is_production = _is_production_callable(target, value)
    signature = _read_signature(value) if is_production else None
    result = (target_name, signature, is_production)
    _PRODUCTION_TARGETS[target_path] = result
    return result


def _is_production_callable(target: object, value: object) -> bool:
    raw = value
    while isinstance(raw, partial):
        raw = raw.func
    if isinstance(raw, (classmethod, staticmethod)):
        raw = raw.__func__
    if inspect.ismethod(raw):
        raw = raw.__func__
    if not (
        inspect.isfunction(raw)
        or inspect.isbuiltin(raw)
        or inspect.ismethoddescriptor(raw)
    ):
        return False
    try:
        source = inspect.getsourcefile(raw)
    except (TypeError, OSError):
        source = None
    if source is not None and _is_project_production_file(source):
        return True
    if source is not None:
        try:
            Path(source).resolve().relative_to(REPO_ROOT)
        except (OSError, ValueError):
            pass
        else:
            return False
    return _is_project_production_target(target)


def _is_project_production_file(path: str) -> bool:
    try:
        relative = Path(path).resolve().relative_to(REPO_ROOT)
    except (OSError, ValueError):
        return False
    return relative.parts[0] != "tests" and relative.name != "conftest.py"


def _is_project_production_target(target: object) -> bool:
    if isinstance(target, ModuleType):
        source = getattr(target, "__file__", None)
    else:
        try:
            source = inspect.getsourcefile(target if isinstance(target, type) else type(target))
        except (TypeError, OSError):
            source = None
    return source is not None and _is_project_production_file(source)


def _read_signature(value: object) -> inspect.Signature | None:
    try:
        return inspect.signature(value)
    except (TypeError, ValueError):
        return None


def _parse_allowlist(contents: str) -> frozenset[tuple[str, str]]:
    entries: set[tuple[str, str]] = set()
    for line_number, raw_line in enumerate(contents.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        nodeid, separator, target = line.rpartition("::")
        if not separator:
            raise AssertionError(
                f"signature double allowlist line {line_number} must contain nodeid::target"
            )
        nodeid = strip_loadgroup_suffix(nodeid)
        entry = (target, nodeid)
        if not target or not nodeid:
            raise AssertionError(
                f"signature double allowlist line {line_number} has an empty field"
            )
        if entry in entries:
            raise AssertionError(
                f"duplicate signature double allowlist entry on line {line_number}"
            )
        entries.add(entry)
    return frozenset(entries)


_ALLOWLIST = load_allowlist()
