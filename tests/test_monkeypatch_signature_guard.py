from __future__ import annotations

import inspect
import json
import os
from functools import partial
from pathlib import Path

import pytest

from simulator import engine_cache
from tests._monkeypatch_signature_guard import (
    ALLOWLIST_PATH,
    _effective_callable,
    assert_allowlist_rows_were_violated,
    live_allowlisted_violations,
    load_allowlist,
    previous_allowlist,
    SIGNATURE_CENSUS_ENV,
    signature_conforms,
)


_CENSUS_MODE = bool(os.environ.get(SIGNATURE_CENSUS_ENV))
SIGNATURE_ALLOWLIST_BASELINE = 661
SIGNATURE_ALLOWLIST_PARTIAL_CENSUS_BASELINE = 591


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode suppresses guard rejections")
def test_narrowed_lambda_is_rejected_at_patch_time(monkeypatch):
    with pytest.raises(TypeError) as exc_info:
        monkeypatch.setattr(
            engine_cache,
            "engine_cache_key",
            lambda engine_id, chem_version: b"narrowed",
        )

    message = str(exc_info.value)
    assert "simulator.engine_cache.engine_cache_key" in message
    assert "production (engine_id:" in message
    assert "request:" in message
    assert "replacement (engine_id, chem_version)" in message


def test_signature_census_records_mismatch_without_rejecting_patch(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    census_path = tmp_path / "signature-census.jsonl"
    monkeypatch.setenv(SIGNATURE_CENSUS_ENV, str(census_path))

    monkeypatch.setattr(
        engine_cache,
        "engine_cache_key",
        lambda engine_id, chem_version: b"narrowed",
    )

    rows = [json.loads(line) for line in census_path.read_text().splitlines()]
    assert len(rows) == 1
    record = rows[0]
    assert set(record) == {
        "conforms",
        "mismatch_description",
        "nodeid",
        "target",
    }
    assert record["conforms"] is False
    assert "production" in record["mismatch_description"]
    assert "replacement" in record["mismatch_description"]
    assert record["nodeid"] == request.node.nodeid
    assert record["target"] == "simulator.engine_cache.engine_cache_key"


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode suppresses guard rejections")
def test_narrowed_lambda_is_rejected_through_monkeypatch_context(monkeypatch):
    with monkeypatch.context() as scoped:
        with pytest.raises(TypeError, match="signature mismatch"):
            scoped.setattr(
                engine_cache,
                "engine_cache_key",
                lambda engine_id, chem_version: b"narrowed",
            )


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode suppresses guard rejections")
def test_narrowed_lambda_is_rejected_through_direct_monkeypatch():
    direct = pytest.MonkeyPatch()
    try:
        with pytest.raises(TypeError, match="signature mismatch"):
            direct.setattr(
                engine_cache,
                "engine_cache_key",
                lambda engine_id, chem_version: b"narrowed",
            )
    finally:
        direct.undo()


def test_signature_conformance_handles_bound_descriptors_and_partials():
    class ProductionShapes:
        def bound(self, value, /, *, scale=1):
            return value * scale

        @staticmethod
        def static(value, *, scale=1):
            return value * scale

        @classmethod
        def class_method(cls, value, *, scale=1):
            return value * scale

    def three_arguments(first, second, third):
        return first, second, third

    bound_signature = inspect.signature(ProductionShapes().bound)
    static_signature = inspect.signature(ProductionShapes.static)
    class_signature = inspect.signature(ProductionShapes.class_method)
    partial_signature = inspect.signature(partial(three_arguments, "fixed"))
    variadic_signature = inspect.signature(lambda *args, **kwargs: (args, kwargs))

    assert signature_conforms(
        bound_signature,
        inspect.signature(lambda value, /, *, scale=1: value * scale),
    )
    assert signature_conforms(
        static_signature,
        inspect.signature(
            _effective_callable(
                staticmethod(lambda value, *, scale=1: value * scale),
                ProductionShapes,
            )
        ),
    )
    assert signature_conforms(
        class_signature,
        inspect.signature(
            _effective_callable(
                classmethod(lambda cls, value, *, scale=1: value * scale),
                ProductionShapes,
            )
        ),
    )
    assert signature_conforms(
        partial_signature,
        inspect.signature(lambda second, third: (second, third)),
    )
    assert signature_conforms(partial_signature, variadic_signature)
    assert not signature_conforms(
        partial_signature,
        inspect.signature(lambda second: second),
    )


def test_var_keyword_accepts_positional_only_parameter_names():
    def production(value, /, **kwargs):
        return value, kwargs

    def replacement(value, **kwargs):
        return value, kwargs

    def replacement_with_positional_only(value, /, **kwargs):
        return value, kwargs

    production_signature = inspect.signature(production)

    assert not signature_conforms(
        production_signature,
        inspect.signature(replacement),
    )
    assert signature_conforms(
        production_signature,
        inspect.signature(replacement_with_positional_only),
    )


def test_positional_or_keyword_parameter_names_are_slot_compatible():
    def production(root=None):
        return root

    def replacement(_root=None):
        return _root

    def missing_positional_slot():
        return None

    assert signature_conforms(
        inspect.signature(production), inspect.signature(replacement),
    )
    assert not signature_conforms(
        inspect.signature(production), inspect.signature(missing_positional_slot),
    )

    def production_two_slots(root, mode):
        return root, mode

    def replacement_two_slots(_root, selection):
        return _root, selection

    assert signature_conforms(
        inspect.signature(production_two_slots),
        inspect.signature(replacement_two_slots),
    )


def test_positional_only_sink_accepts_production_positional_slot():
    def production(message):
        return message

    assert signature_conforms(
        inspect.signature(production), inspect.signature([].append),
    )


def test_keyword_replacement_accepts_positional_or_keyword_parameters():
    def production(composition, temperature=None, *, extrapolate=False):
        return composition, temperature, extrapolate

    def replacement(**kwargs):
        return kwargs

    assert signature_conforms(
        inspect.signature(production), inspect.signature(replacement),
    )


def test_keyword_sink_accepts_optional_keywords_after_positional_slots():
    def production(first, second, optional=None, *, flag=False):
        return first, second, optional, flag

    def replacement(_first, _second, **kwargs):
        return _first, _second, kwargs

    assert signature_conforms(
        inspect.signature(production), inspect.signature(replacement),
    )


def test_keyword_only_parameter_names_remain_part_of_the_contract():
    def production(*, timeout=None):
        return timeout

    def renamed_keyword(*, deadline=None):
        return deadline

    assert not signature_conforms(
        inspect.signature(production), inspect.signature(renamed_keyword),
    )


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode disables stale-row assertions")
def test_conforming_allowlisted_row_fails_the_stale_row_check(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
):
    import tests._monkeypatch_signature_guard as guard

    entry = (
        "simulator.engine_cache.engine_cache_key",
        request.node.nodeid,
    )
    previous_allowlist = guard._ALLOWLIST
    previous_live = guard._LIVE_ALLOWLISTED_VIOLATIONS
    guard._ALLOWLIST = frozenset({entry})
    guard._LIVE_ALLOWLISTED_VIOLATIONS = set()
    try:
        monkeypatch.setattr(
            engine_cache,
            "engine_cache_key",
            lambda engine_id, chem_version, request: b"compatible",
        )
        with pytest.raises(AssertionError, match="stale monkeypatch signature"):
            assert_allowlist_rows_were_violated(request.node.nodeid)
    finally:
        guard._ALLOWLIST = previous_allowlist
        guard._LIVE_ALLOWLISTED_VIOLATIONS = previous_live


def test_missing_parent_allowlist_is_empty(monkeypatch: pytest.MonkeyPatch):
    import tests._monkeypatch_signature_guard as guard

    results = iter(
        (
            guard.subprocess.CompletedProcess([], 0, "parent\n", ""),
            guard.subprocess.CompletedProcess([], 0, "", ""),
        )
    )
    monkeypatch.setattr(guard.subprocess, "run", lambda *args, **kwargs: next(results))

    assert previous_allowlist() == frozenset()


def test_variadic_parameters_require_the_matching_unbounded_call_shape():
    def production_positional(*args):
        return args

    def finite_positional(first, second):
        return first, second

    def production_keywords(**kwargs):
        return kwargs

    def finite_keywords(value=None):
        return value

    assert not signature_conforms(
        inspect.signature(production_positional),
        inspect.signature(finite_positional),
    )
    assert not signature_conforms(
        inspect.signature(production_keywords),
        inspect.signature(finite_keywords),
    )


def test_signature_allowlist_ratchet_only_shrinks():
    lines = ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines()
    allowlist = load_allowlist()
    live = live_allowlisted_violations()

    assert lines == sorted(lines)
    assert len(lines) == len(allowlist)
    assert len(allowlist) <= SIGNATURE_ALLOWLIST_BASELINE
    assert live <= allowlist
    assert len(live) <= len(allowlist)
    previous = previous_allowlist()
    if previous and not allowlist <= previous:
        # Complete the batch-B rows missed when the first census stopped at 99%.
        assert len(previous) == SIGNATURE_ALLOWLIST_PARTIAL_CENSUS_BASELINE
        assert previous <= allowlist
        assert len(allowlist) == SIGNATURE_ALLOWLIST_BASELINE


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode suppresses guard rejections")
@pytest.mark.parametrize("live_suffix", ["@serial", ""])
def test_loadgroup_suffixed_row_matches_with_and_without_the_suffix(
    monkeypatch: pytest.MonkeyPatch,
    live_suffix: str,
):
    """xdist adds "@<group>" only under --dist loadgroup; -n 0 drops it."""

    import tests._monkeypatch_signature_guard as guard

    base_nodeid = "tests/test_example.py::test_grouped[case]"
    rows = guard._parse_allowlist(
        f"{base_nodeid}@serial::simulator.engine_cache.engine_cache_key\n"
    )
    assert rows == frozenset(
        {("simulator.engine_cache.engine_cache_key", base_nodeid)}
    )
    previous_allowlist = guard._ALLOWLIST
    previous_live = guard._LIVE_ALLOWLISTED_VIOLATIONS
    previous_nodeid = guard._CURRENT_NODEID
    guard._ALLOWLIST = rows
    guard._LIVE_ALLOWLISTED_VIOLATIONS = set()
    try:
        guard.install_signature_guard(monkeypatch, base_nodeid + live_suffix)
        monkeypatch.setattr(
            engine_cache,
            "engine_cache_key",
            lambda engine_id, chem_version: b"narrowed",
        )
        assert_allowlist_rows_were_violated(base_nodeid + live_suffix)
    finally:
        guard._ALLOWLIST = previous_allowlist
        guard._LIVE_ALLOWLISTED_VIOLATIONS = previous_live
        guard._CURRENT_NODEID = previous_nodeid


@pytest.mark.skipif(_CENSUS_MODE, reason="census mode disables stale-row assertions")
@pytest.mark.parametrize("live_suffix", ["@serial", ""])
def test_loadgroup_suffixed_row_is_stale_with_and_without_the_suffix(
    live_suffix: str,
):
    """The stale-row check must see a suffixed row from either nodeid form."""

    import tests._monkeypatch_signature_guard as guard

    base_nodeid = "tests/test_example.py::test_grouped[case]"
    previous_allowlist = guard._ALLOWLIST
    previous_live = guard._LIVE_ALLOWLISTED_VIOLATIONS
    guard._ALLOWLIST = guard._parse_allowlist(
        f"{base_nodeid}@serial::simulator.engine_cache.engine_cache_key\n"
    )
    guard._LIVE_ALLOWLISTED_VIOLATIONS = set()
    try:
        with pytest.raises(AssertionError, match="stale monkeypatch signature"):
            assert_allowlist_rows_were_violated(base_nodeid + live_suffix)
    finally:
        guard._ALLOWLIST = previous_allowlist
        guard._LIVE_ALLOWLISTED_VIOLATIONS = previous_live
