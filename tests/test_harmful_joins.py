"""Harmful joins: detection, reporting, and the bounded reference chase.

The isomorphism check that makes the chase terminate is complete for warded
programs only when no rule joins on a labelled null.  These tests cover the
static analysis that finds such joins and the way `check` and `run` report
them, and the `--no-iso-check` reference chase.
"""

import pytest

from harness import PROGRAMS, run  # noqa: F401  (adds src/ to sys.path)
from vadalog.analysis import affected_positions, harmful_joins
from vadalog.cli import main
from vadalog.errors import StaticError
from vadalog.program import Runner, load_text
from vadalog.chase import Options

# Example 1: a harmful join on a null that the recursion creates without bound.
EXAMPLE_1 = """
a("x"). a("y").
g(A,G) :- a(A).
g(G,H) :- g(A,G).
q(X) :- a(X), g(X,G), g(G,H).
@output("q").
"""

# Example 2: a harmful join on a null created once per constant.
EXAMPLE_2 = """
p("a"). p("b").
r(X,Y) :- p(X).
s(Y,Y2) :- r(X,Y), r(X2,Y2).
t(Y2,Z) :- s(Y,Y2).
t(Z,W) :- t(U,Z).
ans(X) :- r(X,Y), t(Y,W).
@output("ans").
"""

HARMLESS = """
edge(1,2). edge(2,3).
path(X,Y) :- edge(X,Y).
path(X,Z) :- edge(X,Y), path(Y,Z).
@output("path").
"""


def prepared(text):
    runner = Runner(load_text(text), Options(hje=False), base_dir=PROGRAMS)
    return runner.prepare()


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def answers(result, pred):
    return sorted(repr(t) for t in result.relations[pred])


# -- the analysis ----------------------------------------------------------- #

def test_affected_positions_example_1():
    info = prepared(EXAMPLE_1)
    assert info.affected == {("g", 0), ("g", 1)}


def test_affected_positions_example_2():
    info = prepared(EXAMPLE_2)
    assert info.affected == {("r", 1), ("s", 0), ("s", 1), ("t", 0), ("t", 1)}


def test_harmful_join_example_1():
    info = prepared(EXAMPLE_1)
    [join] = info.harmful_joins
    assert join.var == "G"
    assert join.rule.head[0].name == "q"
    assert join.atoms == [1, 2]
    assert info.iso_at_risk


def test_harmful_join_example_2():
    info = prepared(EXAMPLE_2)
    [join] = info.harmful_joins
    assert (join.var, join.rule.head[0].name) == ("Y", "ans")
    assert info.iso_at_risk


def test_a_harmful_variable_in_one_atom_is_no_join():
    # Y2 in s(Y,Y2) :- r(X,Y), r(X2,Y2) is harmful but joins nothing.
    info = prepared(EXAMPLE_2)
    assert all(j.rule.head[0].name != "s" for j in info.harmful_joins)


def test_a_variable_with_one_unaffected_occurrence_is_harmless():
    info = prepared("""
        a("x").
        g(A,G) :- a(A).
        g(G,H) :- g(A,G).
        q(X) :- a(X), g(X,G), g(G,H), a(G).
        @output("q").
    """)
    assert info.harmful_joins == []


def test_no_existentials_no_affected_positions():
    info = prepared(HARMLESS)
    assert info.affected == set()
    assert info.harmful_joins == []
    assert not info.iso_at_risk


def test_skolem_assignment_is_a_source_of_nulls():
    info = prepared("""
        a("x").
        g(A,G) :- a(A), G = #f(A).
        g(G,H) :- g(A,G), H = #f(G).
        q(X) :- a(X), g(X,G), g(G,H).
        @output("q").
    """)
    assert ("g", 1) in info.affected
    assert [j.var for j in info.harmful_joins] == ["G"]


def test_a_copied_null_stays_a_null():
    info = prepared("""
        a("x").
        g(A,G) :- a(A).
        h(A,Y) :- g(A,G), Y = G.
        q(A) :- h(A,Y), h(B,Y).
        @output("q").
    """)
    assert ("h", 1) in info.affected
    assert [j.var for j in info.harmful_joins] == ["Y"]


def test_negated_atoms_do_not_make_a_variable_harmless():
    info = prepared("""
        a("x"). b("y").
        g(A,G) :- a(A).
        g(G,H) :- g(A,G).
        q(X) :- a(X), g(X,G), g(G,H), not b(G).
        @output("q").
    """)
    assert [j.var for j in info.harmful_joins] == ["G"]


def test_a_join_without_recursion_is_not_at_risk():
    info = prepared("""
        e("x").
        m(Z,X) :- e(X).
        h(Y,X) :- m(Y,X).
        c(X) :- h(Y,X), m(Y,Z).
        @output("c").
    """)
    assert [j.var for j in info.harmful_joins] == ["Y"]
    assert not info.iso_at_risk


def test_functions_on_rule_lists():
    program = load_text(EXAMPLE_1)
    prepared_info = Runner(program, Options(hje=False), base_dir=PROGRAMS).prepare()
    affected = affected_positions(program.rules)
    assert affected == prepared_info.affected
    assert [j.var for j in harmful_joins(program.rules)] == ["G"]


def test_describe():
    [join] = prepared(EXAMPLE_1).harmful_joins
    assert join.describe() == (
        "harmful join on G in rule q(X) :- a(X), g(X,G), g(G,H): "
        "isomorphism-based termination may lose answers (line 5)")


# -- check ------------------------------------------------------------------ #

def test_check_reports_each_harmful_join(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["check", path]) == 0
    out = capsys.readouterr().out
    assert "harmful:    1 join(s)" in out
    assert "harmful join on G in rule q(X) :- a(X), g(X,G), g(G,H): " \
           "isomorphism-based termination may lose answers" in out


def test_check_harmless_program(tmp_path, capsys):
    path = write(tmp_path, "h.vada", HARMLESS)
    assert main(["check", path]) == 0
    out = capsys.readouterr().out
    assert "harmful:    (none)" in out
    assert out.rstrip().endswith("ok")


def test_check_strict(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["check", "--strict", path]) == 1
    assert "harmful join" in capsys.readouterr().err
    path = write(tmp_path, "h.vada", HARMLESS)
    assert main(["check", "--strict", path]) == 0


# -- run ------------------------------------------------------------------------ #

def test_run_warns_on_harmful_joins(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["run", "--no-hje", path]) == 0
    err = capsys.readouterr().err
    assert "warning: harmful join on G in rule q(X)" in err


def test_run_strict_refuses_harmful_joins(tmp_path, capsys):
    path = write(tmp_path, "e2.vada", EXAMPLE_2)
    assert main(["run", "--strict", "--no-hje", path]) == 1
    err = capsys.readouterr().err
    assert "harmful join on Y in rule ans(X)" in err
    assert "--strict" in err


def test_run_strict_accepts_harmless_programs(tmp_path, capsys):
    path = write(tmp_path, "h.vada", HARMLESS)
    assert main(["run", "--strict", path]) == 0


def test_no_warning_when_nothing_can_be_suppressed(tmp_path, capsys):
    path = write(tmp_path, "c.vada", """
        e("x").
        m(Z,X) :- e(X).
        h(Y,X) :- m(Y,X).
        c(X) :- h(Y,X), m(Y,Z).
        @output("c").
    """)
    assert main(["run", "--strict", path]) == 0
    assert "harmful" not in capsys.readouterr().err


def test_strict_is_a_static_error():
    with pytest.raises(StaticError):
        run(EXAMPLE_1, strict=True, hje=False)


# -- the bounded reference chase --------------------------------------------- #

@pytest.mark.parametrize("text, pred, expected", [
    (EXAMPLE_1, "q", ["('x',)", "('y',)"]),
    (EXAMPLE_2, "ans", ["('a',)", "('b',)"]),
])
def test_no_iso_check_finds_every_answer(text, pred, expected):
    result = run(text, no_iso_check=True, max_rounds=12)
    assert answers(result, pred) == expected
    assert any("cut short" in w for w in result.warnings)
    assert not any("harmful join" in w for w in result.warnings)


def test_no_iso_check_keeps_isomorphic_copies():
    with_check = run(EXAMPLE_1, hje=False)
    without = run(EXAMPLE_1, no_iso_check=True, max_rounds=6)
    assert with_check.stats["suppressed"] > 0
    assert without.stats["suppressed"] == 0


def test_no_iso_check_terminating_program_is_unchanged():
    result = run(HARMLESS, no_iso_check=True, max_rounds=50)
    assert answers(result, "path") == ["(1, 2)", "(1, 3)", "(2, 3)"]
    assert not any("cut short" in w for w in result.warnings)


def test_no_iso_check_without_a_bound_warns(tmp_path, capsys):
    path = write(tmp_path, "h.vada", HARMLESS)
    assert main(["run", "--no-iso-check", path]) == 0
    assert "may not terminate" in capsys.readouterr().err


def test_max_rounds_is_still_an_error_with_the_check(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["run", "--max-rounds", "2", "--no-hje", path]) == 3


def test_bounded_chase_cli(tmp_path, capsys):
    path = write(tmp_path, "e1.vada", EXAMPLE_1)
    assert main(["run", "--no-iso-check", "--max-rounds", "12", path]) == 0
    captured = capsys.readouterr()
    assert captured.out.split() == ['q("x").', 'q("y").']
    assert "cut short" in captured.err
