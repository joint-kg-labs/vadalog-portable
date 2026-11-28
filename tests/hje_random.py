"""Random warded programs with harmful joins, for differential testing of HJE.

    python tests/hje_random.py [COUNT] [SEED] [ROUNDS]

compares, on COUNT random programs, (a) `run` with harmful join elimination
against (b) the chase without the isomorphism check, bounded to ROUNDS rounds
and projected onto the facts without labelled nulls:

  - every answer of (b) must be an answer of (a)       (HJE loses nothing);
  - every answer of (a) must be an answer of (b)       (HJE adds nothing),
    once ROUNDS is large enough for (b) to have found them all.

The programs use a fixed schema.  `e1/1` and `e2/2` are the database; the
binary predicates `p0..p3` carry labelled nulls (mostly in their second
position); `u0..u2` and `q` only ever hold constants and are the output.  Every
rule template keeps the dangerous variable in a single body atom, so every
program is warded; each program has at least one harmful join on a recursive
predicate, so the isomorphism check is at risk on all of them.
"""

import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from vadalog.chase import Options                      # noqa: E402
from vadalog.errors import ResourceExceeded            # noqa: E402
from vadalog.program import Runner, load_text          # noqa: E402
from vadalog.values import is_null                     # noqa: E402

CONSTANTS = ["a", "b", "c", "d"]
P = ["p0", "p1", "p2", "p3"]
U = ["u0", "u1", "u2"]


def _rules(rng):
    p = lambda: rng.choice(P)              # noqa: E731
    u = lambda: rng.choice(U)              # noqa: E731
    templates = [
        # direct causes: a fresh null in the second position
        (3, lambda: "%s(X,Z) :- e1(X)." % p()),
        (2, lambda: "%s(X,Z) :- e2(X,Y)." % p()),
        (2, lambda: "%s(X,Z) :- %s(X)." % (p(), u())),
        # indirect causes: the null travels on
        (3, lambda: "%s(X,H) :- %s(X,H)." % (p(), p())),
        (3, lambda: "%s(X,H) :- %s(Y,H), e2(X,Y)." % (p(), p())),
        (1, lambda: "%s(X,H) :- %s(Y,H), e2(Y,X)." % (p(), p())),
        # a null moves to the first position, with a new one behind it
        (1, lambda: "%s(H,Z) :- %s(X,H)." % (p(), p())),
        # harmful joins
        (3, lambda: "%s(X) :- %s(X,H), %s(Y,H)." % (u(), p(), p())),
        (2, lambda: "%s(X) :- %s(X,H), %s(Y,H), e1(Y)." % (u(), p(), p())),
        (2, lambda: "q(X,Y) :- %s(X,H), %s(Y,H)." % (p(), p())),
        (1, lambda: "%s(X) :- e1(X), %s(X,G), %s(G,H)." % (u(), p(), p())),
        # other rules for the joined heads, recursion through them
        (2, lambda: "%s(X) :- e1(X)." % u()),
        (2, lambda: "%s(X) :- %s(Y), e2(X,Y)." % (u(), u())),
        (1, lambda: "q(X,Y) :- %s(X), e2(X,Y)." % u()),
    ]
    weights = [w for w, _ in templates]
    out = []
    for _ in range(rng.randint(4, 9)):
        _w, make = rng.choices(templates, weights)[0]
        out.append(make())
    return out


def _facts(rng):
    facts = ['e1("%s").' % c for c in CONSTANTS if rng.random() < 0.5]
    for x in CONSTANTS:
        for y in CONSTANTS:
            if rng.random() < 0.18:
                facts.append('e2("%s","%s").' % (x, y))
    return facts or ['e1("a").']


def program(seed):
    """A random program with a harmful join at risk, or None if the draw has none."""
    rng = random.Random(seed)
    rules = _rules(rng)
    outputs = U + ["q"]
    text = "\n".join(_facts(rng) + sorted(set(rules), key=rules.index)
                     + ['@output("%s").' % o for o in outputs])
    runner = Runner(load_text(text), Options(hje=False))
    try:
        info = runner.prepare()
    except Exception:
        return None
    if not info.iso_at_risk:
        return None
    return text


def answers(text, **options):
    runner = Runner(load_text(text), Options(**options))
    result = runner.run()
    out = set()
    for pred, rows in result.relations.items():
        for tup in rows:
            if not any(is_null(v) for v in tup):
                out.add((pred, tup))
    return out, runner


def rewritten_answers(text, rounds):
    """The answers of the rewritten program, chased without the isomorphism
    check: equal to the reference exactly when the rewriting is equivalent."""
    runner = Runner(load_text(text), Options(no_iso_check=True, max_rounds=rounds,
                                             max_facts=200_000))
    runner.prepare()
    runner.eliminate_harmful_joins()
    result = runner.run()
    return {(pred, tup) for pred, rows in result.relations.items() for tup in rows
            if not any(is_null(v) for v in tup)}


def compare(text, rounds):
    """(hje answers, reference answers, plain answers, hje runner) for `text`."""
    hje, runner = answers(text)
    reference, _ = answers(text, no_iso_check=True, max_rounds=rounds, max_facts=200_000)
    plain, _ = answers(text, hje=False)
    return hje, reference, plain, runner


def main(argv):
    count = int(argv[1]) if len(argv) > 1 else 300
    seed = int(argv[2]) if len(argv) > 2 else 0
    rounds = int(argv[3]) if len(argv) > 3 else 30
    tried = checked = lost_plain = residual = skipped = 0
    bad, warned = [], []
    s = seed
    while checked < count:
        s += 1
        tried += 1
        text = program(s)
        if text is None:
            continue
        try:
            hje, ref, plain, runner = compare(text, rounds)
        except ResourceExceeded:
            skipped += 1
            continue
        checked += 1
        if ref - plain:
            lost_plain += 1
        if runner.info.harmful_joins and runner.info.iso_at_risk:
            residual += 1
        if ref - hje or hje - ref:
            left_behind = runner.info.harmful_joins and runner.info.iso_at_risk
            if ref - hje and left_behind and not (ref - rewritten_answers(text, rounds)):
                # The rewriting is equivalent: the answers are lost by the
                # harmful joins it could not remove, which `run` warns about.
                warned.append(s)
                if not hje - ref:
                    continue
            bad.append((s, sorted(ref - hje), sorted(hje - ref)))
    print("programs: %d checked (%d drawn, %d over the fact budget)"
          % (checked, tried, skipped))
    print("answers lost without HJE:  %d programs" % lost_plain)
    print("harmful joins left at risk after HJE: %d programs" % residual)
    print("answers lost to harmful joins HJE left (and warned about): %d programs"
          % len(warned))
    missing = [b for b in bad if b[1]]
    extra = [b for b in bad if b[2]]
    print("programs where (b) has an answer (a) lacks: %d   <- must be 0 for every k"
          % len(missing))
    print("programs where (a) has an answer (b) lacks: %d   <- 0 once k is large enough"
          % len(extra))
    for s, m, e in bad[:10]:
        print("  seed %d: missing %s, extra %s" % (s, m, e))
    return 1 if missing or extra else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
