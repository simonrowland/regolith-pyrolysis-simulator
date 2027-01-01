"""One owner for backend_status precedence, and one for the crash-point predicate.

These are anti-drift ratchets, not behaviour documentation. The defect they pin
was not a wrong line of code -- it was FOUR copies of the same rule, two of which
had quietly transposed `unavailable` and `out_of_domain`, and one of which had
dropped a clause from a predicate. Nothing failed, because nothing compared the
copies. So the tests compare the copies.
"""

from __future__ import annotations

import ast
import importlib
import pathlib

import pytest

from simulator.fidelity_vocabulary import UnknownFidelityVocabularyTokenError
from simulator.optimize.backend_status import (
    latest_backend_status_from_sequence,
)
from simulator.optimize.pool import (
    _latest_backend_status as _pool_latest_backend_status,
)
from simulator.optimize.study import (
    _latest_backend_status as _study_latest_backend_status,
)
from simulator.optimize.result_trust import (
    carrier_backend_status as _carrier_backend_status,
    carrier_worst_backend_status as _carrier_worst_backend_status,
)
from simulator.optimize.backend_status import backend_statuses_from_carrier

from simulator.chemistry.kernel.dto import (
    DEGRADING_INTENT_RESULT_STATUSES,
    FLATTERING_INTENT_RESULT_STATUSES,
    INTENT_RESULT_STATUSES,
    BACKEND_STATUS_PRECEDENCE,
    select_backend_status,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# The three tokens whose relative order is the rule under test. A module that
# spells all three in one literal is stating a precedence, and precedence has
# exactly one owner.
RANKED_TOKENS = frozenset(BACKEND_STATUS_PRECEDENCE)

# Sites allowed to spell the ordering. The kernel dto owns it; run_executor and
# melt_effect_adjustment import it. Nothing else may restate it.
PRECEDENCE_OWNER = "simulator/chemistry/kernel/dto.py"

# The crash-point rule and the boolean derived from it. Both are scanned,
# because a copy of either reopens the disagreement this file exists to stop.
CRASH_POINT_RULE_NAMES = frozenset({"carrier_has_crash_point", "crash_point_from_carrier"})

# The two key names ARE the rule's signature. Name-scanning cannot catch a
# renamed copy -- a review proved that by injecting one under another name --
# so the shape is matched instead. Verified against the tree: exactly one
# function mentions both keys, and it is the owner, so this fires on no
# correct code today.
CRASH_POINT_KEYS = frozenset({"out_of_domain_crash_point", "crash_point"})
CRASH_POINT_OWNER = "simulator/optimize/backend_status.py"


def _python_sources() -> list[pathlib.Path]:
    paths: list[pathlib.Path] = []
    for root in ("simulator", "engines", "openvapour", "web"):
        base = REPO_ROOT / root
        if base.exists():
            paths.extend(sorted(base.rglob("*.py")))
    return paths


def test_precedence_ordering_has_exactly_one_owner() -> None:
    """No production module may restate the ranked ordering as a literal.

    Counterfactual: before the unification this failed with three extra sites --
    simulator/optimize/evaluate.py, simulator/optimize/objective.py (both on a
    TRANSPOSED order) and simulator/run_executor.py.
    """
    offenders: list[str] = []
    for path in _python_sources():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == PRECEDENCE_OWNER:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        # Container literals are the OBVIOUS restatement, and they are not the
        # only one: an if/elif chain returning the tokens in order states the
        # same rule with no Tuple in sight. A NOT-FIXED review injected exactly
        # that and this test stayed green.
        #
        # The first attempt at closing that hole flagged any function MENTIONING
        # all three tokens. It fired on five functions of correct code --
        # magemin.equilibrate, vaporock.equilibrate, alphamelts._run_liquidus_finder
        # and a calibration report -- which all SET a status per engine outcome
        # rather than RANKING statuses against each other. A guard that fires on
        # correct work gets deleted, so the net is cast on the ranking SHAPE
        # instead: a token that is both TESTED and RETURNED in the same function
        # is being ranked, not assigned. Setters return a token they never test;
        # membership frozensets test tokens they never return.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            returned = {
                sub.value.value
                for sub in ast.walk(node)
                if isinstance(sub, ast.Return)
                and isinstance(sub.value, ast.Constant)
                and isinstance(sub.value.value, str)
            }
            tested = {
                const.value
                for branch in ast.walk(node)
                if isinstance(branch, ast.If)
                for const in ast.walk(branch.test)
                if isinstance(const, ast.Constant) and isinstance(const.value, str)
            }
            ranked_here = RANKED_TOKENS & returned & tested
            if ranked_here == RANKED_TOKENS:
                offenders.append(f"{rel}:{node.lineno} ({node.name}) [if/elif rank]")

            for sub in ast.walk(node):
                if not isinstance(sub, (ast.Tuple, ast.List)):
                    continue
                values = [
                    element.value
                    for element in sub.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str)
                ]
                if RANKED_TOKENS.issubset(set(values)):
                    offenders.append(f"{rel}:{sub.lineno} ({node.name}) [literal]")

        # module-level container literals, outside any function
        func_lines = {
            ln
            for fn in ast.walk(tree)
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            for ln in range(fn.lineno, (fn.end_lineno or fn.lineno) + 1)
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Tuple, ast.List)) or node.lineno in func_lines:
                continue
            values = [
                element.value
                for element in node.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            ]
            if RANKED_TOKENS.issubset(set(values)):
                offenders.append(f"{rel}:{node.lineno} [module literal]")
    assert offenders == [], (
        "backend_status precedence is restated outside its owner "
        f"({PRECEDENCE_OWNER}); import BACKEND_STATUS_PRECEDENCE instead: {offenders}"
    )


def test_unavailable_outranks_out_of_domain() -> None:
    """The direction that matters operationally.

    `out_of_domain` is a verdict about the RECIPE -- physically infeasible, so
    the optimizer prunes the candidate permanently. `unavailable` is a verdict
    about the TOOLING -- the engine was missing, so the candidate deserves a
    retry. Ranking them the other way converts a broken install into a physics
    conclusion about the process being designed.
    """
    assert select_backend_status(["out_of_domain", "unavailable"]) == "unavailable"
    assert select_backend_status(["unavailable", "out_of_domain"]) == "unavailable"
    assert BACKEND_STATUS_PRECEDENCE.index("unavailable") < BACKEND_STATUS_PRECEDENCE.index(
        "out_of_domain"
    )


@pytest.mark.parametrize(
    "statuses,expected",
    [
        (["ok", "not_converged"], "not_converged"),
        (["ok", "out_of_domain", "not_converged"], "out_of_domain"),
        (["ok", "out_of_domain", "unavailable"], "unavailable"),
        (["ok", "ok"], "ok"),
        ([], None),
        ([None, None], None),
        (["ok", None, "unavailable"], "unavailable"),
    ],
)
def test_selection_ranks_and_ignores_none(statuses, expected) -> None:
    assert select_backend_status(statuses) == expected


def test_selection_is_order_independent() -> None:
    """Ranking must not depend on the order the carriers happened to be walked in."""
    import itertools

    for permutation in itertools.permutations(["ok", "not_converged", "out_of_domain", "unavailable"]):
        assert select_backend_status(list(permutation)) == "unavailable"


def test_crash_point_predicate_has_exactly_one_definition() -> None:
    """Counterfactual: before the fix there were two, and they disagreed."""
    definitions: list[str] = []
    for path in _python_sources():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # Scan BOTH names. The first draft of this test scanned only
            # carrier_has_crash_point -- the derived boolean -- and not
            # crash_point_from_carrier, which is the actual rule. A NOT-FIXED
            # review pointed out it was therefore decorative for the thing it
            # most needed to protect.
            if node.name.lstrip("_") in CRASH_POINT_RULE_NAMES:
                definitions.append(
                    f"{path.relative_to(REPO_ROOT).as_posix()}:{node.lineno} ({node.name})"
                )
    assert len(definitions) == len(CRASH_POINT_RULE_NAMES), (
        "the crash-point rule and its derived predicate must have exactly one "
        f"definition each, found: {definitions}"
    )


def test_no_module_restates_the_crash_point_rule_under_another_name() -> None:
    """A renamed copy is still a copy, and the name scan cannot see it.

    `test_crash_point_predicate_has_exactly_one_definition` matches on function
    NAMES, so a NOT-FIXED review evaded it in one line by calling the old
    presence-based loop `_carrier_holds_crash_evidence`. It stayed green. Any
    name-based check has that hole by construction.

    So this matches the SHAPE instead: the pair of key names is the rule's
    signature, and a function that reaches for both of them is deciding what
    counts as crash evidence rather than asking the owner. Verified against the
    tree when written -- exactly one function mentions both keys and it is the
    owner -- so this fires on no correct code.
    """
    offenders: list[str] = []
    for path in _python_sources():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == CRASH_POINT_OWNER:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = {
                sub.value
                for sub in ast.walk(node)
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
            }
            if CRASH_POINT_KEYS.issubset(names):
                offenders.append(f"{rel}:{node.lineno} ({node.name})")
    assert offenders == [], (
        "the crash-point rule is restated outside its owner "
        f"({CRASH_POINT_OWNER}); call crash_point_from_carrier instead: {offenders}"
    )


def test_empty_crash_point_is_not_evidence_of_out_of_domain() -> None:
    """An empty placeholder must not synthesise a physics verdict.

    Pinned on BOTH optimizer modules, because the drift was that one of them
    had this and the other did not. `evaluate.py` was covered by
    test_empty_crash_point_placeholder_does_not_mark_backend_out_of_domain;
    `objective.py` was not, which is how it drifted.
    """
    # NB: `from simulator.optimize import evaluate` binds the public evaluate()
    # FUNCTION, which the package re-exports over the submodule of the same
    # name. import_module reaches the module itself.
    evaluate_module = importlib.import_module("simulator.optimize.evaluate")
    objective_module = importlib.import_module("simulator.optimize.objective")

    placeholder = {"backend_status": "ok", "crash_point": {}}
    populated = {"backend_status": "ok", "crash_point": {"temperature_C": 1400.0}}

    for module in (evaluate_module, objective_module):
        assert module._carrier_has_crash_point(placeholder) is False
        assert module._carrier_has_crash_point(populated) is True

    # ★ THE WALKER NO LONGER SYNTHESISES A STATUS FROM CRASH CONTENT, and this
    # assertion was deliberately changed when that moved. It previously read
    #     assert "out_of_domain" in _backend_statuses_from_carrier(populated)
    # which pinned the walker as the thing that turns crash evidence into a
    # verdict. That is precisely what made the optimizer's gate dead code: the
    # gate asks "may crash evidence promote this status?" of a status the
    # walker had ALREADY promoted, so its first clause fired and the gate never
    # ran. Only `unavailable` escaped, and only because it outranks the
    # synthesised token.
    #
    # The walker now reports what the engine SAID. Whether crash evidence
    # amounts to an out-of-domain verdict is decided in one gated place. So the
    # populated carrier must NOT produce a status here -- the predicate above
    # is what still sees it.
    for module in (evaluate_module, objective_module):
        assert "out_of_domain" not in module._backend_statuses_from_carrier(placeholder)
        assert "out_of_domain" not in module._backend_statuses_from_carrier(populated)
        assert module._backend_statuses_from_carrier(populated) == ("ok",)


def test_both_optimizer_modules_share_the_owner_objects() -> None:
    """Identity, not equality -- two equal copies are exactly what drifted."""
    # NB: `from simulator.optimize import evaluate` binds the public evaluate()
    # FUNCTION, which the package re-exports over the submodule of the same
    # name. import_module reaches the module itself.
    evaluate_module = importlib.import_module("simulator.optimize.evaluate")
    objective_module = importlib.import_module("simulator.optimize.objective")

    for name in (
        "_carrier_has_crash_point",
        "_backend_statuses_from_carrier",
        "_latest_backend_status_from_sequence",
        "_latest_backend_status",
        "_select_backend_status",
    ):
        assert getattr(evaluate_module, name) is getattr(objective_module, name), (
            f"{name} is not shared between evaluate and objective"
        )


def test_runner_aggregation_agrees_with_the_owner() -> None:
    """The runner assembles candidates; the owner ranks them. Same answer."""
    from simulator.run_executor import _aggregate_backend_status

    cases = [
        (["out_of_domain"], "unavailable"),
        (["unavailable"], "out_of_domain"),
        (["ok", "not_converged"], "ok"),
        ([], "ok"),
    ]
    for history, latest in cases:
        assert _aggregate_backend_status(history, latest) == select_backend_status(
            [*history, latest]
        )


def test_runner_aggregation_survives_a_non_iterable_history() -> None:
    from simulator.run_executor import _aggregate_backend_status

    assert _aggregate_backend_status(7, "ok") == "ok"


def test_runner_does_not_overrule_the_owner_with_a_typed_failure() -> None:
    """A typed failure is a CANDIDATE for the ranking, not a replacement for it.

    Both runner call sites used to compute the owner's answer and then discard
    it whenever a typed exception carried a status:

        backend_status = _aggregate_backend_status(history, latest)
        if honest is not None:
            backend_status = honest

    so a run whose history said `unavailable` reported `out_of_domain` after a
    domain-typed exception and `not_converged` after a timeout -- engine absence
    becoming a permanent physics claim about the recipe, which is the exact
    transposition the owner's derivation says must not happen.
    """
    from simulator.run_executor import _aggregate_backend_status

    # the defect: absence must survive a typed failure of lower precedence
    assert _aggregate_backend_status(
        ["unavailable"], "ok", exception_status="out_of_domain"
    ) == "unavailable"
    assert _aggregate_backend_status(
        ["unavailable"], "ok", exception_status="not_converged"
    ) == "unavailable"

    # ...without muting typed failures over an unremarkable history
    assert _aggregate_backend_status(
        ["ok"], "ok", exception_status="not_converged"
    ) == "not_converged"

    # ...and an UNRANKED token still wins, via the owner's last-value fallback.
    # This is why the candidate is appended last rather than first.
    assert _aggregate_backend_status(["ok"], "ok", exception_status="refused") == "refused"

    # no typed failure at all changes nothing
    assert _aggregate_backend_status(["ok"], "ok", exception_status=None) == "ok"


def test_no_call_site_overrides_the_aggregate_after_selecting_it() -> None:
    """Neither runner call site may assign over the owner's answer.

    ★ THIS IS STRUCTURAL BECAUSE THE BEHAVIOURAL TEST CANNOT REACH BOTH SITES.
    `run_executor` aggregates in two places -- the primary path and the
    degraded-envelope path -- and a bare failing session only exercises the
    second. Verified the hard way: reverting the PRIMARY site to its old
    post-selection override left every test green, including the behavioural
    b-264 test in test_run_executor.py, which only went red when the
    DEGRADED-ENVELOPE site was reverted. So one of the two sites had no
    behavioural coverage at all and a regression there would have landed
    silently.

    Rather than hunt for a fixture that reaches the primary path, the shape is
    matched. The predicate had to be narrowed once: a first version flagged any
    assignment to `backend_status` whose value tree CONTAINED a call to
    `_backend_status_from_honest_exception`, and that fired on the FIXED code,
    because the fix passes exactly that call as a keyword argument inside the
    aggregating call. A guard that flags the correct shape is worse than no
    guard.

    So it inspects the assigned value DIRECTLY rather than walking it: a bare
    rebind (`backend_status = honest_backend_status`) or an assignment straight
    from the honest-exception call is an override. The same call nested as an
    ARGUMENT is the fix, and is left alone.
    """
    source = (REPO_ROOT / "simulator" / "run_executor.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        targets = {t.id for t in node.targets if isinstance(t, ast.Name)}
        if "backend_status" not in targets:
            continue
        value = node.value
        # `backend_status = _backend_status_from_honest_exception(...)` -- the
        # assigned value IS the override. Nested-as-an-argument is the fix.
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "_backend_status_from_honest_exception"
        ):
            offenders.append(f"run_executor.py:{node.lineno} (direct override)")
        # `backend_status = honest_backend_status` -- the original shape
        if isinstance(value, ast.Name) and value.id.endswith("backend_status"):
            offenders.append(f"run_executor.py:{node.lineno} (rebind {value.id})")

    assert offenders == [], (
        "a runner call site assigns over the aggregated backend_status; the "
        f"typed failure must be passed INTO the selection instead: {offenders}"
    )


def test_the_operator_facing_view_agrees_with_the_engine() -> None:
    """The web badge must not issue a clean bill on evidence the engine aborts on.

    ★ THE FOURTH CONSUMER, and the one that showed the census was the wrong
    question. `web/routes._latest_backend_status` was an independent resolver:
    it returned the FIRST token it found, applied no precedence, and walked a
    different carrier set -- it never looked at `backend_diagnostics`, which the
    optimizer's walker does, while it did look at `result_blob`, which the
    optimizer's does not. Neither set contained the other.

    So one body of evidence produced three answers: the runner aborted the
    study, the optimizer pruned the candidate, and this view -- which feeds the
    operator's backend badge AND `certification_allowed` -- reported `ok`.

    Note what that means for the anti-drift guards above: they hunt for
    RESTATEMENTS of the rule, and this function restated nothing. It ignored
    the rule. A divergent ANSWER needs no divergent COPY, so "how many places
    restate this rule" is not the same question as "how many places answer it".
    That is why this test is behavioural rather than another AST sweep.
    """
    web_routes = importlib.import_module("web.routes")

    # ★ EXPLICIT EXPECTATIONS, NOT AGREEMENT WITH A HELPER THIS FIX ADDED.
    # A first draft compared web's answer against web's OWN new candidate
    # helper. Against the pre-fix module that test died on AttributeError --
    # red, but for the wrong reason: it would have passed for anyone who
    # reverted the behaviour while keeping the helper. The expected values are
    # written out instead, so the test fails on the DEFECT and not on a missing
    # symbol.
    cases = [
        # the reproduction: the disagreeing token sits where only the owner looks.
        # Pre-fix this returned 'ok' -- a clean bill on evidence the runner
        # aborts the study on and the optimizer prunes the candidate on.
        (
            {
                "per_hour": [{"backend_status": "ok"}],
                "backend_diagnostics": {"backend_status": "unavailable"},
            },
            "unavailable",
        ),
        # ranking, not order-of-arrival
        (
            {"per_hour": [{"backend_status": "unavailable"}, {"backend_status": "ok"}]},
            "unavailable",
        ),
        # a carrier key only the web side knows about must still be ranked
        (
            {"result_blob": {"backend_status": "unavailable"}, "backend_status": "ok"},
            "unavailable",
        ),
        # the ordinary healthy case is unchanged
        ({"per_hour": [{"backend_status": "ok"}]}, "ok"),
    ]

    for carrier, expected in cases:
        assert web_routes._latest_backend_status(carrier) == expected, carrier


@pytest.mark.parametrize("degrading", sorted(DEGRADING_INTENT_RESULT_STATUSES))
def test_a_degrading_status_survives_a_later_ok(degrading: str) -> None:
    """An earlier per-hour ok followed by a terminal refusal must report the refusal.

    The reducer walked BACKEND_STATUS_PRECEDENCE and then fell through to
    ``values[-1]`` for anything unranked, so POSITION decided: `refused`,
    `not_attempted`, `unsupported` and `non_authoritative` were all unranked and
    all reduced to `ok` whenever a later probe reported one. A refused run
    reported success.

    ★ The existing parametrised cases could not catch this. They pair `ok` with
    a token that IS ranked, so the precedence walk always answers before the
    fallback is reached; the four unranked tokens never appeared in a case at
    all. This asserts the ordering the old shape could not model -- degrading
    first, flattering last -- across EVERY degrading member, so a token cannot
    be fixed individually while its siblings stay broken.
    """
    assert select_backend_status([degrading, "ok"]) == degrading
    # and with the flattering token on both sides, so recency cannot rescue it
    assert select_backend_status(["ok", degrading, "ok"]) == degrading


@pytest.mark.parametrize("status", ["missing", "not_run"])
def test_runtime_only_non_certifying_status_survives_a_later_ok(status: str) -> None:
    """The fidelity vocabulary says, "Everything else in RuntimeStatus is a
    caveat of some kind," with ``ok`` the only certifying status. Its explicit
    ``missing`` and ``not_run`` degradations must survive a later ``ok``.
    """
    assert select_backend_status([status, "ok"]) == status


def test_unknown_status_fails_closed_before_a_later_ok() -> None:
    with pytest.raises(UnknownFidelityVocabularyTokenError):
        select_backend_status(["future_status", "ok"])


def test_status_partition_covers_the_vocabulary_exactly() -> None:
    """A new vocabulary token must not be able to default to unranked.

    DEGRADING is derived by subtracting FLATTERING from INTENT_RESULT_STATUSES
    rather than being listed, which is what makes a newly added token degrading
    by default. This pins that derivation: if someone adds a token AND adds it
    to FLATTERING, that is a deliberate act and this test still passes; if the
    subtraction is ever replaced by a hand-written list, this fails the moment
    the two drift.
    """
    assert (
        FLATTERING_INTENT_RESULT_STATUSES | DEGRADING_INTENT_RESULT_STATUSES
        == set(INTENT_RESULT_STATUSES)
    )
    assert not (FLATTERING_INTENT_RESULT_STATUSES & DEGRADING_INTENT_RESULT_STATUSES)
    assert FLATTERING_INTENT_RESULT_STATUSES == {"ok"}


def test_precedence_tuple_is_not_extended_to_cover_the_partition() -> None:
    """Lengthening the precedence would silently WEAKEN the ownership guard.

    test_precedence_ordering_has_exactly_one_owner flags a production literal
    only when it contains EVERY ranked token. RANKED_TOKENS is derived from
    BACKEND_STATUS_PRECEDENCE, so growing that tuple from three to seven makes
    the subset test strictly harder to trip -- a module restating the original
    three-token ordering would stop being flagged, and the guard would keep
    reporting clean while its coverage shrank.

    So the degrading fix deliberately lives in the REDUCER, not the tuple. This
    pins that decision, because "just add the missing tokens to the precedence"
    is the obvious next edit and it costs a guard.
    """
    assert BACKEND_STATUS_PRECEDENCE == (
        "unavailable",
        "out_of_domain",
        "not_converged",
    )
    assert RANKED_TOKENS < DEGRADING_INTENT_RESULT_STATUSES


@pytest.mark.parametrize("degrading", sorted(DEGRADING_INTENT_RESULT_STATUSES))
def test_every_sequence_reducer_agrees_with_the_owner(degrading: str) -> None:
    """EVERY reducer that answers "what was this run's status" must agree.

    ★ THE AST OWNERSHIP GUARD STRUCTURALLY CANNOT CATCH THESE. It matches
    modules that spell the ranked tokens in a literal or an if/elif chain -- but
    pool and study answered with ``value[-1]``, which names no token at all.
    Answering by POSITION restates the ordering without stating it, so the guard
    reported one owner while three consumers disagreed with it. A behavioural
    agreement test is the complement: the guard finds NEW copies that name
    tokens, this finds copies that answer by position.

    Verified divergence before the fix, from an independent coherence audit:

        unavailable -> ok    owner=unavailable    pool=ok    study=ok
        out_of_domain -> ok  owner=out_of_domain  pool=ok    study=ok

    The control (ok -> unavailable) agreed even when broken, which is why a
    single-case test would have missed it: position and severity give the same
    answer whenever the degrading token happens to come last.
    """
    sequence = [{"backend_status": degrading}, {"backend_status": "ok"}]
    expected = latest_backend_status_from_sequence(sequence)
    assert expected == degrading, "owner itself regressed"

    assert _pool_latest_backend_status(sequence) == expected, (
        f"pool reducer disagrees with the owner on {degrading!r}"
    )
    assert _study_latest_backend_status(sequence) == expected, (
        f"study reducer disagrees with the owner on {degrading!r}"
    )
    # ★ FOURTH SITE, and the one neither audit reported. result_trust reduced a
    # per_hour sequence with nested[-1], so a run that refused early and
    # recovered to ok reported ok -- in the module that decides whether a
    # result may be TRUSTED, where the failing hour is precisely the hour that
    # must survive. Found by grepping the SHAPE ([-1] near a status word) after
    # the audit named three others; the token-matching ownership guard cannot
    # see any of them.
    assert _carrier_backend_status(
        {"per_hour": [{"backend_status": degrading}, {"backend_status": "ok"}]}
    ) == expected, (
        f"result_trust carrier reducer disagrees with the owner on {degrading!r}"
    )
    # and the control: with the degrading token LAST, position and severity
    # coincide, so this must pass both before and after any fix
    control = [{"backend_status": "ok"}, {"backend_status": degrading}]
    assert _pool_latest_backend_status(control) == degrading
    assert _study_latest_backend_status(control) == degrading


# Branch pairs where the FLATTERING token sits in the branch the old body read
# first, so a return-on-first-branch reducer answers ok and never consults the
# worse sibling. Each tuple is (name, carrier-builder taking the degrading token).
_SIBLING_BRANCH_PAIRS = (
    ("top_level_vs_backend_diagnostics",
     lambda bad: {"backend_status": "ok", "backend_diagnostics": {"backend_status": bad}}),
    ("top_level_vs_per_hour",
     lambda bad: {"backend_status": "ok", "per_hour": [{"backend_status": bad}]}),
    ("per_hour_vs_backend_diagnostics",
     lambda bad: {"per_hour": [{"backend_status": "ok"}], "backend_diagnostics": {"backend_status": bad}}),
    ("per_hour_vs_trace",
     lambda bad: {"per_hour": [{"backend_status": "ok"}], "trace": {"backend_status": bad}}),
    ("trace_vs_diagnostics",
     lambda bad: {"trace": {"backend_status": "ok"}, "diagnostics": {"backend_status": bad}}),
)


@pytest.mark.parametrize("degrading", sorted(DEGRADING_INTENT_RESULT_STATUSES))
@pytest.mark.parametrize("pair_name,build", _SIBLING_BRANCH_PAIRS, ids=[p[0] for p in _SIBLING_BRANCH_PAIRS])
def test_carrier_reducer_ranks_across_branches_not_just_within_one(
    pair_name: str, build, degrading: str
) -> None:
    """The position defect above, one level UP: across branches, not within one.

    ★ THE SEQUENCE TEST ABOVE CANNOT CATCH THIS, and that is the whole point of
    a separate test rather than another case. That one hands the reducer ONE
    branch and checks it ranks inside it. This hands it TWO branches, each
    internally consistent, and checks it ranks across them. A reducer that
    returns from the first branch holding any status passes every sequence case
    and fails every case here.

    The old body returned from the first branch that produced anything:

        top-level backend_status -> return   (siblings never read)
        per_hour / hours         -> return   (trace/diagnostics never read)
        trace / backend_diagnostics / diagnostics

    so ``{per_hour: [ok], backend_diagnostics: unavailable}`` answered ok while
    the canonical collector answered unavailable. Measured 2026-08-31 against
    the canonical pair: FIVE branch pairs leaked, not the one the subsystem
    audit reported -- which is why this parametrises the pairs instead of
    pinning the reported one.

    Flattering direction, in the module that decides what counts as evidence:
    the failure the run actually had is the one that must survive the
    reduction, exactly as for the hour that failed.
    """
    carrier = build(degrading)

    # The owner's answer, built the canonical way: collect every branch, rank once.
    expected = select_backend_status(list(backend_statuses_from_carrier(carrier)))
    assert expected == degrading, (
        f"owner itself regressed on {pair_name}/{degrading!r}: got {expected!r}"
    )

    assert _carrier_worst_backend_status(carrier) == expected, (
        f"result_trust answered by BRANCH POSITION on {pair_name}: "
        f"got {_carrier_worst_backend_status(carrier)!r}, owner says {expected!r}"
    )


@pytest.mark.parametrize("pair_name,build", _SIBLING_BRANCH_PAIRS, ids=[p[0] for p in _SIBLING_BRANCH_PAIRS])
def test_carrier_reducer_does_not_become_pessimistic_across_branches(
    pair_name: str, build
) -> None:
    """Negative control for the test above -- it must not simply answer "worst".

    A reducer hard-wired to return the worst token in the vocabulary would pass
    every case above while being just as wrong. Feeding ok into BOTH branches
    must still answer ok, and an empty carrier must still answer None.

    This is the specificity half: the test above proves the probe can SEE a
    worse sibling, this proves it can still REJECT one that is not there.
    """
    healthy = build("ok")
    assert _carrier_worst_backend_status(healthy) == "ok", (
        f"{pair_name}: became pessimistic -- ok in both branches must stay ok"
    )
    assert _carrier_worst_backend_status({}) is None
    assert _carrier_worst_backend_status(None) is None


@pytest.mark.parametrize("degrading", sorted(DEGRADING_INTENT_RESULT_STATUSES))
def test_own_claim_and_worst_accessors_must_stay_distinct(degrading: str) -> None:
    """The two accessors answer DIFFERENT questions and must not be merged.

    ★ THIS TEST EXISTS BECAUSE MERGING THEM LOOKS LIKE A CLEAN FIX AND IS NOT.
    The m47 subsystem audit reported that `carrier_backend_status` ignores a
    worse sibling diagnostic, which is true. Making it rank across branches --
    the obvious fix -- silently disables the result store's carrier-disagreement
    gate, because that gate asks each carrier what IT claims and rejects when a
    reference and its own trace disagree. If the reference absorbs its trace's
    status they agree, and the contradiction becomes invisible.

    Confirmed by executing it: the merged version turned
    test_store_rejects_authority_and_status_carrier_disagreement_without_masking
    from passing to failing.

        carrier_backend_status       -> what does THIS carrier claim
        carrier_worst_backend_status -> worst anywhere in the SUBTREE

    A future reader who "simplifies" these into one function must fail here, not
    in a store test three modules away whose name mentions neither accessor.
    """
    # top-level claims ok; its own trace claims something worse
    carrier = {"backend_status": "ok", "trace": {"backend_status": degrading}}

    assert _carrier_backend_status(carrier) == "ok", (
        "own-claim accessor must report what the carrier itself claims -- the "
        "store's disagreement gate depends on it NOT absorbing the trace"
    )
    assert _carrier_worst_backend_status(carrier) == degrading, (
        "subtree accessor must surface the worse nested status"
    )
    assert _carrier_backend_status(carrier) != _carrier_worst_backend_status(carrier), (
        "the two accessors collapsed into one answer; the disagreement gate and "
        "the trust reduction can no longer both be served"
    )


def test_ranked_status_type_and_ordering_cannot_drift_apart() -> None:
    """The owner exports the ranking AND its type; they must stay identical.

    `dto.py` carries a runtime `assert` pinning these together at import, but
    `assert` is stripped under `python -O`, so the pin would silently vanish in
    an optimised interpreter. This test is the durable half.

    Why the pair exists at all: the ownership guard above forbids restating the
    ranked tokens outside the owner, and a caller needing them as a TYPE had
    nowhere to import one -- so it restated them, which is precisely what the
    guard flags. Exporting both representations removes the reason to copy.
    They are separate objects, so they can drift; drifting them reintroduces the
    transposed-order class the precedence comment documents.
    """
    from typing import get_args

    from simulator.chemistry.kernel.dto import (
        BACKEND_STATUS_PRECEDENCE,
        BackendStatusRanked,
    )

    assert get_args(BackendStatusRanked) == BACKEND_STATUS_PRECEDENCE, (
        "the ranked-status TYPE and the ranked-status ORDERING have drifted; "
        "they are two representations of one vocabulary and must be edited "
        f"together: {get_args(BackendStatusRanked)} vs {BACKEND_STATUS_PRECEDENCE}"
    )
    # Order is load-bearing, not just membership: the tuple encodes severity.
    assert list(get_args(BackendStatusRanked)) == list(BACKEND_STATUS_PRECEDENCE)
