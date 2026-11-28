"""Harmful join elimination (hje.py): regression, behaviour, differential tests.

T. Baldazzi, L. Bellomarini, E. Sallinger, P. Atzeni, "Eliminating Harmful
Joins in Warded Datalog+/-", RuleML+RR 2021.
"""

import os
import sys

import pytest

from harness import PROGRAMS, assert_answers, run  # noqa: F401
from vadalog import hje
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
