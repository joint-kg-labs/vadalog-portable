"""Harmful join elimination (hje.py): regression, behaviour, differential tests.

T. Baldazzi, L. Bellomarini, E. Sallinger, P. Atzeni, "Eliminating Harmful
Joins in Warded Datalog+/-", RuleML+RR 2021.
"""

import os
import random
import sys
import time

import pytest

from harness import PROGRAMS, assert_answers, run  # noqa: F401
from vadalog import hje
from vadalog.ast import Atom, Const, Var
from vadalog.chase import Options
from vadalog.cli import main
from vadalog.errors import ResourceExceeded
from vadalog.program import Runner, load_text
from vadalog.values import is_null

sys.path.insert(0, os.path.dirname(__file__))
import hje_random  # noqa: E402

EXAMPLE_1 = """
a("x"). a("y").
g(A,G) :- a(A).
g(G,H) :- g(A,G).
q(X) :- a(X), g(X,G), g(G,H).
@output("q").
"""

EXAMPLE_2 = """
p("a"). p("b").
r(X,Y) :- p(X).
s(Y,Y2) :- r(X,Y), r(X2,Y2).
t(Y2,Z) :- s(Y,Y2).
t(Z,W) :- t(U,Z).
ans(X) :- r(X,Y), t(Y,W).
@output("ans").
"""

# Folding into the ancestor's *head*, as the paper writes it, adds
# c(X) :- c(Y), e(X,Y) and with it c("d"), because c("c") holds by the other
# rule for c.  Folding into a fresh definition does not.
FOLDING = """
k("c"). e("d","c"). g("u").
a(X,H) :- g(X).
a(X,H) :- a(Y,H), e(X,Y).
b(H) :- a(X,H).
c(X) :- a(X,H), b(H).
c(X) :- k(X).
@output("c").
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def runner(text, **options):
    r = Runner(load_text(text), Options(**options), base_dir=PROGRAMS)
    r.prepare()
    return r


def null_free(result):
    return {(p, t) for p, rows in result.relations.items() for t in rows
            if not any(is_null(v) for v in t)}


# -- the two examples of the task ------------------------------------------- #

def test_example_1():
    assert_answers(EXAMPLE_1, 'q("x"). q("y").')


def test_example_2():
    assert_answers(EXAMPLE_2, 'ans("a"). ans("b").')


@pytest.mark.parametrize("text, before, after", [
    (EXAMPLE_1, ['q("x").'], ['q("x").', 'q("y").']),
    (EXAMPLE_2, ['ans("a").'], ['ans("a").', 'ans("b").']),
])
def test_examples_cli(tmp_path, capsys, text, before, after):
    path = write(tmp_path, "e.vada", text)
    assert main(["run", "--no-hje", path]) == 0
    assert capsys.readouterr().out.split() == before
    assert main(["run", path]) == 0
    captured = capsys.readouterr()
    assert captured.out.split() == after
    assert "harmful" not in captured.err


def test_examples_are_harmless_after_the_rewriting():
    for text in (EXAMPLE_1, EXAMPLE_2):
        r = runner(text)
        assert r.hje_report is not None and r.hje_report.replaced
        assert r.info.harmful_joins == []
        assert r.program is not r.source_program


# -- folding ------------------------------------------------------------------ #

def test_folding_into_a_fresh_definition_is_sound():
    reference = run(FOLDING, no_iso_check=True, max_rounds=30)
    assert {t[0] for t in reference.relations["c"]} == {"u", "c"}
    assert_answers(FOLDING, 'c("u"). c("c").')
    r = runner(FOLDING)
    text = "\n".join(repr(rule) for rule in r.program.rules)
    assert "c_hje_d" in text                      # a definition was introduced
    assert "c(X) :- c(Y), e(X,Y)" not in text     # the paper's literal fold


def test_recursive_cause_terminates_by_folding():
    r = runner(FOLDING)
    folded = [rule for rule in r.program.rules
              if rule.head[0].name.startswith("c_hje_d")
              and any(l.atom.name == rule.head[0].name for l in rule.body)]
    assert folded


# -- grounding and the Dom test ---------------------------------------------- #

def test_grounding_rule_is_not_affected():
    r = runner(EXAMPLE_1)
    grounded = [rule for rule in r.program.rules if rule.head[0].name.endswith("_hje_g1")]
    assert len(grounded) == 1
    name = grounded[0].head[0].name
    assert (name, 1) not in r.info.affected       # the position Dom guards
    assert ("g", 1) in r.info.affected


def test_ground_matches_are_kept():
    # h is a constant in some facts of A and a null in others.
    assert_answers("""
        a("x"). a("y"). link("y","k"). m("k").
        g(A,G) :- a(A).
        g(A,K) :- link(A,K).
        g(G,H) :- g(A,G).
        q(X) :- a(X), g(X,G), g(G,H).
        r(X) :- g(X,K), m(K).
        @output("q"). @output("r").
    """, 'q("x"). q("y"). r("y").')


# -- recognition ----------------------------------------------------------------- #

def test_recognition_folds_an_isomorphic_rule():
    text = EXAMPLE_1.replace('@output("q").',
                             'w(Y) :- a(Y), g(Y,K), g(K,L).\n@output("q").\n@output("w").')
    r = runner(text)
    assert len(r.hje_report.recognised) == 1
    assert_answers(text, 'q("x"). q("y"). w("x"). w("y").')


# -- what is left alone ------------------------------------------------------------- #

def test_programs_without_risk_are_untouched():
    for text in ("""
        edge(1,2). edge(2,3).
        path(X,Y) :- edge(X,Y).
        path(X,Z) :- edge(X,Y), path(Y,Z).
        @output("path").
    """, """
        e("x").
        m(Z,X) :- e(X).
        h(Y,X) :- m(Y,X).
        c(X) :- h(Y,X), m(Y,Z).
        @output("c").
    """):
        r = runner(text)
        assert r.hje_report is None
        assert r.program is r.source_program


def test_no_hje_option():
    r = runner(EXAMPLE_1, hje=False)
    assert r.hje_report is None
    assert len(r.info.harmful_joins) == 1


def test_no_iso_check_does_not_rewrite():
    r = runner(EXAMPLE_1, no_iso_check=True, max_rounds=5)
    assert r.hje_report is None


def test_egds_are_not_rewritten(tmp_path, capsys):
    path = write(tmp_path, "egd.vada", EXAMPLE_1 + "\nX = Y :- q(X), q(Y), a(X), a(Y), X == Y.\n")
    r = runner(open(path).read())
    assert r.hje_report.skipped and "EGD" in r.hje_report.skipped[0][1]
    assert main(["run", path]) == 0
    assert "EGD" in capsys.readouterr().err


def test_aggregates_are_not_rewritten(capsys):
    text = EXAMPLE_1.replace("q(X) :- a(X), g(X,G), g(G,H).",
                             "q(X,N) :- a(X), g(X,G), g(G,H), N = count().")
    r = runner(text)
    assert r.hje_report.skipped
    assert "aggregates" in r.hje_report.skipped[0][1]
    result = r.run()
    assert any("harmful join" in w for w in result.warnings)


def test_strict_after_the_rewriting(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["run", "--strict", path]) == 0          # rewritten: nothing left
    text = EXAMPLE_1.replace("q(X) :- a(X), g(X,G), g(G,H).",
                             "q(X,N) :- a(X), g(X,G), g(G,H), N = count().")
    path = write(tmp_path, "agg.vada", text)
    assert main(["run", "--strict", path]) == 1
    assert "aggregates" in capsys.readouterr().err


def test_rule_budget(monkeypatch):
    monkeypatch.setattr(hje, "MIN_RULE_BUDGET", 1)
    monkeypatch.setattr(hje, "RULE_BUDGET_FACTOR", 0)
    r = runner(EXAMPLE_1)
    assert r.program is r.source_program
    assert "more than 1 rules" in r.hje_report.skipped[0][1]


# -- matching budget and --timeout ------------------------------------------------- #
#
# Folding tries to map the core of an ancestor onto the core of a node.  On
# cores with many atoms of the same shape a failing search used to try every
# arrangement before giving up, so the rewriting ran for minutes, and before the
# clock of --timeout started.

HANG = """
p1(X,Z,Y) :- p1(Z,Z,W), p1(Y,Z,X).
p1(M,Z,X) :- p1(Z,Y,"c"), p0(Z,Y), q(X,"c").
p0(Z,Z), q(Z,Z) :- p1(W,W,Z), e2("a",Y), p0(W,X).
"""

HANG_FACTS = """
p1("a","a","c"). p1("b","a","c"). p0("a","a"). p0("b","a"). q("c","c"). e2("a","x").
@output("p1"). @output("p0"). @output("q").
"""


def test_folding_search_does_not_hang(tmp_path, capsys):
    path = write(tmp_path, "hang.vada", HANG)
    started = time.monotonic()
    assert main(["run", path, "--timeout", "5"]) == 0
    assert time.monotonic() - started < 60
    err = capsys.readouterr().err
    assert "left the rule unchanged: folding the hu-tree takes more than %d matching steps" \
        % hje.MAX_MATCH_STEPS in err


def test_folding_search_gives_up_soundly():
    r = runner(HANG + HANG_FACTS)
    reasons = [why for _rule, why, _line in r.hje_report.skipped]
    assert any("matching steps" in why for why in reasons)
    result = r.run()
    assert any("harmful join" in w for w in result.warnings)
    reference = run(HANG + HANG_FACTS, no_iso_check=True, max_rounds=30)
    assert null_free(result) == null_free(reference)


def test_match_budget(monkeypatch):
    monkeypatch.setattr(hje, "MAX_MATCH_STEPS", 0)
    r = runner(EXAMPLE_1)
    assert r.program is r.source_program
    assert r.hje_report.skipped[0][1] == "folding the hu-tree takes more than 0 matching steps"
    result = r.run()
    assert {t[0] for t in result.relations["q"]} == {"x"}     # as with --no-hje
    assert any("harmful join" in w for w in result.warnings)


@pytest.mark.parametrize("text", [EXAMPLE_1, EXAMPLE_2, FOLDING])
def test_match_budget_leaves_room(monkeypatch, text):
    before = runner(text)
    monkeypatch.setattr(hje, "MAX_MATCH_STEPS", hje.MAX_MATCH_STEPS // 100)
    after = runner(text)
    assert not after.hje_report.skipped
    assert [repr(rule) for rule in after.program.rules] == \
        [repr(rule) for rule in before.program.rules]


def test_timeout_covers_the_rewriting():
    r = Runner(load_text(EXAMPLE_1), Options(timeout=5), base_dir=PROGRAMS)
    r.deadline = time.monotonic() - 1
    with pytest.raises(ResourceExceeded, match="eliminating harmful joins"):
        r.prepare()


def test_timeout_is_shared_with_the_chase():
    r = runner(EXAMPLE_1, timeout=5)
    assert r.deadline is not None
    r.deadline = time.monotonic() - 1               # the rewriting used it all up
    with pytest.raises(ResourceExceeded, match="--timeout"):
        r.run()


def test_timeout_cli(tmp_path, capsys, monkeypatch):
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(hje.time, "monotonic", lambda: next(clock))
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["run", path, "--timeout", "5"]) == 3
    err = capsys.readouterr().err
    assert "ran out of time (--timeout) while eliminating harmful joins" in err


def test_no_timeout_no_deadline():
    r = runner(EXAMPLE_1)
    assert r.deadline is None
    assert {t[0] for t in r.run().relations["q"]} == {"x", "y"}


# -- the isomorphism search ---------------------------------------------------------------- #

def _clause(*atoms):
    pos = [Atom(name, list(terms)) for sign, name, terms in atoms if sign == "+"]
    neg = [Atom(name, list(terms)) for sign, name, terms in atoms if sign == "-"]
    return hje._elements(hje.Clause(pos, neg, [], {}))


def _plain_isomorphisms(pattern, target):
    """The search without pruning: same order of elements and of candidates."""
    by_key = {}
    for idx, e in enumerate(target):
        by_key.setdefault(e[0], []).append(idx)
    order = sorted(range(len(pattern)), key=lambda i: len(by_key.get(pattern[i][0], ())))

    def search(k, theta, used):
        if k == len(order):
            yield dict(theta), set(used)
            return
        p_key, p_terms = pattern[order[k]][:2]
        for idx in by_key.get(p_key, ()):
            if idx in used:
                continue
            t, ok = dict(theta), True
            for a, b in zip(p_terms, target[idx][1]):
                if isinstance(a, Var) and isinstance(b, Var):
                    ok = t.setdefault(a.name, b.name) == b.name
                else:
                    ok = not isinstance(a, Var) and not isinstance(b, Var) and a.value == b.value
                if not ok:
                    break
            if ok and len(set(t.values())) == len(t):
                yield from search(k + 1, t, used | {idx})

    yield from search(0, {}, frozenset())


def _random_atoms(rng, count, names):
    atoms = []
    for _ in range(count):
        sign, name, arity = rng.choice([("+", "p", 2), ("+", "p", 2), ("+", "q", 1),
                                        ("+", "r", 3), ("-", "p", 2)])
        terms = [Var(rng.choice(names)) if rng.random() < 0.8 else Const(rng.choice("ab"))
                 for _ in range(arity)]
        atoms.append((sign, name, terms))
    return atoms


def test_isomorphisms_same_as_a_plain_search():
    rng = random.Random(7)
    found = 0
    for _ in range(3000):
        pattern = _clause(*_random_atoms(rng, rng.randint(1, 4), ["X", "Y", "Z", "W"]))
        target = _clause(*_random_atoms(rng, rng.randint(1, 7), ["A", "B", "C", "D", "E"]))
        expected = list(_plain_isomorphisms(pattern, target))
        assert list(hje._isomorphisms(pattern, target)) == expected
        found += bool(expected)
    assert found > 100                       # the cases are not all failures


def test_failing_search_is_cut_early():
    # seven interchangeable atoms, and one that fits nowhere once they are placed
    pattern = _clause(*[("+", "p", [Var("X"), Var("Y%d" % i)]) for i in range(7)],
                      ("+", "q", [Var("Y0"), Var("Z")]))
    target = _clause(*[("+", "p", [Var("A"), Var("B%d" % i)]) for i in range(8)],
                     *[("+", "q", [Var("C%d" % i), Var("D%d" % i)]) for i in range(10)])
    budget = [10 ** 9]
    assert list(hje._isomorphisms(pattern, target, budget)) == []
    assert 10 ** 9 - budget[0] <= 8         # the plain search tries 8! arrangements


def test_isomorphisms_budget():
    pattern = _clause(*[("+", "p", [Var("X"), Var("Y%d" % i)]) for i in range(3)])
    target = _clause(*[("+", "p", [Var("A"), Var("B%d" % i)]) for i in range(3)])
    assert len(list(hje._isomorphisms(pattern, target, [100]))) == 6
    with pytest.raises(hje.Unsupported, match="matching steps"):
        list(hje._isomorphisms(pattern, target, [4]))


@pytest.mark.parametrize("atom, shape", [
    (("+", "p", [Var("X"), Var("Y"), Var("X")]), (("+", "p", 3), (0, 1, 0))),
    (("+", "p", [Var("A"), Var("B"), Var("A")]), (("+", "p", 3), (0, 1, 0))),
    (("+", "p", [Var("X"), Var("X"), Var("Y")]), (("+", "p", 3), (0, 0, 1))),
    (("-", "p", [Const("c"), Var("X")]), (("-", "p", 2), (None, 0))),
])
def test_shape(atom, shape):
    assert hje._shape(_clause(atom)[0]) == shape


# -- explain --hje ---------------------------------------------------------------------- #

def test_explain_hje(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["explain", "--hje", path]) == 0
    out = capsys.readouterr().out
    assert out.startswith("% harmful join elimination: 1 rule(s) rewritten")
    assert "% rewritten: q(X) :- a(X), g(X,G), g(G,H)" in out
    assert '@library("hje:","nullManagement").' in out
    assert "hje:isnull" in out
    # the rewritten program is itself a program: run it as it is printed
    rewritten = write(tmp_path, "rewritten.vada", "\n".join(
        [line for line in out.splitlines() if not line.startswith("%")]
        + ['a("x"). a("y").', '@output("q").']))
    assert main(["run", "--strict", rewritten]) == 0
    assert capsys.readouterr().out.split() == ['q("x").', 'q("y").']


def test_explain_hje_harmless(tmp_path, capsys):
    path = write(tmp_path, "h.vada", "e(1,2).\np(X,Y) :- e(X,Y).\n@output(\"p\").")
    assert main(["explain", "--hje", path]) == 0
    assert capsys.readouterr().out.startswith("% no harmful joins")


def test_check_mentions_the_rewriting(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["check", path]) == 0
    out = capsys.readouterr().out
    assert "harmful join on G" in out
    assert "explain --hje" in out


# -- differential testing ----------------------------------------------------------------- #
#
# (a) `run` with HJE against (b) the chase without the isomorphism check bounded
# to k rounds, on null-free answers.  k = 30 is the documented bound: on these
# programs (b) stops changing from k = 10 on.

def _differential(count, first_seed, rounds):
    checked, s = 0, first_seed
    while checked < count:
        s += 1
        text = hje_random.program(s)
        if text is None:
            continue
        try:
            hje_answers, reference, _plain, r = hje_random.compare(text, rounds)
        except ResourceExceeded:
            continue                       # the bounded chase outgrew its budget
        checked += 1
        missing = reference - hje_answers
        if missing and r.info.harmful_joins and r.info.iso_at_risk:
            # answers lost to a join the rewriting left (and `run` warns about):
            # the rewriting itself must still be equivalent
            missing = reference - hje_random.rewritten_answers(text, rounds)
        assert not missing, "seed %d: (a) misses %s" % (s, sorted(missing))
        if rounds >= 10:
            extra = hje_answers - reference
            assert not extra, "seed %d: (a) adds %s" % (s, sorted(extra))


def test_differential_k30():
    _differential(600, 0, 30)


def test_differential_small_k_is_still_a_subset():
    # with a small bound (b) is incomplete, but never has an answer (a) lacks
    _differential(300, 50_000, 4)


def test_lubm_sample_matches_the_reference():
    path = os.path.join(os.path.dirname(__file__), "..", "benchmark", "LUBM",
                        "LUBM-sample.vada")
    if not os.path.isfile(path):
        pytest.skip("the benchmark directory is not part of this checkout")
    from vadalog.program import load_program
    hje_run = Runner(load_program(path), Options()).run()
    plain = Runner(load_program(path), Options(hje=False)).run()
    reference = Runner(load_program(path), Options(no_iso_check=True, max_rounds=30)).run()
    assert null_free(hje_run) == null_free(reference)
    assert null_free(plain) < null_free(reference)       # the check alone loses some
